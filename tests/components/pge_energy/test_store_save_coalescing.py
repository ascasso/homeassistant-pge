"""Tests for coalesced/deduplicated import-state saves (#33).

Covers the slow-storage resilience layer in ``store.py``:
- non-critical saves coalesce into one debounced disk write,
- content-hash dedupe skips unchanged payloads (and skips ``last_commit``),
- critical saves stay synchronous/durable (crash-safety checkpoints),
- timeouts never abort backfill batches (log-and-continue),
- pending writers are flushed/cancelled on clear/unload.
"""

from __future__ import annotations

import ast
import asyncio
import gc
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import backfill
from custom_components.pge_energy import store as store_mod
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.models import SyncProgressSnapshot, UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.store import (
    ImportStoreData,
    async_flush_import_state,
    async_load_import_state,
    async_save_import_state,
    discard_store_cache,
    reset_import_progress,
)
from tests.save_store import bind_save


def _hourly_interval(start: datetime, resolution: UsageResolution = UsageResolution.HOURLY) -> UsageInterval:
    """A real interval: the batch reads resolution and kWh to stage coarse totals."""
    return UsageInterval(
        account_key="acct",
        resolution=resolution,
        start=start,
        end=start + (timedelta(hours=1) if resolution is UsageResolution.HOURLY else timedelta(days=1)),
        kwh=Decimal("1.0"),
        amount=Decimal("0.1"),
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


class _FakeHass:
    """Just enough hass for the debounced-writer scheduling path."""

    def __init__(self) -> None:
        self.is_stopping = False

    def async_create_background_task(self, target, *, name=None, eager_start=False):  # noqa: ARG002
        return asyncio.get_running_loop().create_task(target)


class _FakeStore:
    def __init__(self) -> None:
        self.hass = None
        self.saves: list[dict] = []
        self.calls = 0
        self.delay = 0.0

    async def async_save(self, payload):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        self.saves.append(payload)

    async def async_load(self):
        return self.saves[-1] if self.saves else None


@pytest.fixture(autouse=True)
def _fast_debounce(monkeypatch):
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_DEBOUNCE_SECONDS", 0.02)
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 5.0)


@pytest.fixture(autouse=True)
def _reset_registry():
    yield
    for state in list(store_mod._SAVE_STATES.values()):
        if state.task is not None and not state.task.done():
            state.task.cancel()
        if state.inflight is not None and not state.inflight.done():
            # Real teardown never cancels executor-backed writes, but tests must
            # not leak pending tasks into a closing event loop.
            state.inflight.cancel()
        follow = state.follow_task
        if follow is not None and not follow.done():
            follow.cancel()
    store_mod._SAVE_STATES.clear()
    store_mod._STORES.clear()


@pytest.fixture
def fake_store():
    return _FakeStore()


@pytest.fixture
def patched_store(fake_store):
    with patch.object(store_mod, "_store_for_entry", return_value=fake_store):
        yield fake_store


async def test_burst_noncritical_saves_coalesce_into_one_write(patched_store):
    """A rapid sequence of non-critical saves results in fewer writes than calls."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    for i in range(10):
        data.completed_local_dates.append(f"2024-01-{i + 1:02d}")
        await async_save_import_state(hass, "entry1", data, critical=False)
    # Writer still inside the debounce window: nothing written yet.
    assert patched_store.calls == 0
    await async_flush_import_state(hass, "entry1")
    assert patched_store.calls == 1
    # Final payload wins: all ten days are present.
    assert len(patched_store.saves[-1]["completed_local_dates"]) == 10


async def test_noncritical_burst_writes_once_after_debounce(patched_store):
    """Even without an explicit flush the single writer persists the latest state."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    for i in range(5):
        data.sync_done = i + 1
        await async_save_import_state(hass, "entry1", data, critical=False)
    await asyncio.sleep(0.15)
    assert patched_store.calls == 1
    assert patched_store.saves[0]["sync_done"] == 5


async def test_critical_save_is_durable_before_caller_proceeds(patched_store):
    """critical=True writes inline: the payload is on disk when the await returns."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", dirty_from="2024-01-01T00:00:00-08:00")
    await async_save_import_state(hass, "entry1", data, critical=True)
    assert patched_store.calls == 1
    assert patched_store.saves[0]["dirty_from"] == "2024-01-01T00:00:00-08:00"


@pytest.mark.parametrize(
    ("resolution", "expected"),
    [
        (UsageResolution.DAILY, ["save", "import", "save"]),
        # An all-HOURLY batch has no pre-import save (fork issue 52).
        (UsageResolution.HOURLY, ["import", "save"]),
    ],
)
async def test_dirty_checkpoint_persisted_before_recorder_import(monkeypatch, resolution, expected):
    """Coarse batch order: checkpoint save → recorder import → completion save."""
    order: list[str] = []
    coord = SimpleNamespace(
        retired=False,
        _is_stale_backfill_generation=lambda: False,
        import_store=ImportStoreData(account_key="k", coarse_provenance_migration_done=True),
        import_lock=asyncio.Lock(),
        account_key="acct",
        account_id="aid",
        entry=SimpleNamespace(options={}, data={}),
        async_refresh_lifetime_totals=AsyncMock(),
    )
    interval = _hourly_interval(datetime(2024, 1, 1, tzinfo=UTC), resolution)

    async def _record_save(hass, entry_id, data, **kwargs):  # noqa: ARG001
        order.append("save")

    async def _record_import(*args, **kwargs):  # noqa: ARG002, ARG001
        order.append("import")
        return ImportBaselineResult(1)

    bind_save(coord, _record_save)
    monkeypatch.setattr(backfill, "async_import_with_baseline", _record_import)

    ok = await backfill._async_import_batch(_FakeHass(), "entry1", coord, [interval])
    assert ok == backfill.BATCH_OK
    assert order == expected


async def test_batch_deferred_when_preimport_checkpoint_times_out(monkeypatch):
    """A timed-out pre-import checkpoint defers a coarse batch — recorder untouched."""
    coord = SimpleNamespace(
        retired=False,
        _is_stale_backfill_generation=lambda: False,
        import_store=ImportStoreData(account_key="k", coarse_provenance_migration_done=True),
        import_lock=asyncio.Lock(),
        account_key="acct",
        account_id="aid",
        entry=SimpleNamespace(options={}, data={}),
        async_refresh_lifetime_totals=AsyncMock(),
    )
    interval = _hourly_interval(datetime(2024, 1, 1, tzinfo=UTC), UsageResolution.DAILY)

    async def _timeout_save(*args, **kwargs):  # noqa: ARG001
        raise TimeoutError

    record_import = AsyncMock(return_value=SimpleNamespace(cost_failed_days=[]))
    bind_save(coord, _timeout_save)
    monkeypatch.setattr(backfill, "async_import_with_baseline", record_import)

    ok = await backfill._async_import_batch(_FakeHass(), "entry1", coord, [interval])
    assert ok == backfill.BATCH_DEFERRED
    record_import.assert_not_awaited()  # never import without a durable dirty_from
    # In-memory marker must be cleared so a later debounced progress save
    # cannot persist a phantom dirty_from that never reached disk.
    assert coord.import_store.dirty_from is None


async def test_deferred_batch_progress_save_does_not_persist_phantom_dirty(monkeypatch):
    """A progress save after a deferred coarse batch must not write dirty_from."""
    store = ImportStoreData(account_key="k", coarse_provenance_migration_done=True)
    coord = SimpleNamespace(
        retired=False,
        _is_stale_backfill_generation=lambda: False,
        import_store=store,
        import_lock=asyncio.Lock(),
        account_key="acct",
        account_id="aid",
        entry=SimpleNamespace(options={}, data={}),
        async_refresh_lifetime_totals=AsyncMock(),
    )
    interval = _hourly_interval(datetime(2024, 1, 1, tzinfo=UTC), UsageResolution.DAILY)
    saved_payloads: list[ImportStoreData] = []

    async def _timeout_then_record(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        if critical:
            raise TimeoutError
        # Capture a snapshot of the fields that matter for the phantom leak.
        saved_payloads.append(
            ImportStoreData(
                account_key=data.account_key,
                dirty_from=data.dirty_from,
                failed_local_dates=list(data.failed_local_dates),
            )
        )

    bind_save(coord, _timeout_then_record)
    monkeypatch.setattr(
        backfill,
        "async_import_with_baseline",
        AsyncMock(return_value=SimpleNamespace(cost_failed_days=[])),
    )

    ok = await backfill._async_import_batch(_FakeHass(), "entry1", coord, [interval])
    assert ok == backfill.BATCH_DEFERRED
    assert store.dirty_from is None

    # Mimic the hourly caller after DEFERRED: progress save only, days stay
    # incomplete and are not classified as failed.
    await backfill._async_save_checkpoint(coord)
    assert saved_payloads, "expected a debounced progress save after DEFERRED"
    assert all(payload.dirty_from is None for payload in saved_payloads)
    assert store.failed_local_dates == []


def _tier_coord(store: ImportStoreData) -> SimpleNamespace:
    return SimpleNamespace(
        retired=False,
        _is_stale_backfill_generation=lambda: False,
        import_store=store,
        import_lock=asyncio.Lock(),
        account_key="acct",
        account_id="aid",
        entry=SimpleNamespace(options={}, data={}),
        async_refresh_lifetime_totals=AsyncMock(),
        update_sync_progress=MagicMock(),
        async_persist_sync_progress=AsyncMock(),
        async_get_usage_with_auth_retry=AsyncMock(),
        sync_progress=SyncProgressSnapshot(),
    )


async def test_hourly_deferred_does_not_mark_days_failed(monkeypatch):
    """A deferred hourly batch stays incomplete — not classified as failed."""
    day = date(2024, 1, 15)
    store = ImportStoreData(account_key="k")
    coord = _tier_coord(store)
    interval = SimpleNamespace(
        start=datetime(2024, 1, 15, 8, tzinfo=UTC),
        end=datetime(2024, 1, 15, 9, tzinfo=UTC),
        resolution=UsageResolution.HOURLY,
    )

    async def _fetch(_coordinator, fetched_day):
        return fetched_day, [interval]

    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    monkeypatch.setattr(backfill, "_concurrency", lambda _c: 1)
    monkeypatch.setattr(backfill, "async_fetch_hourly_day", _fetch)
    monkeypatch.setattr(backfill, "clip_hourly_to_local_day", lambda _d, iv: iv)
    monkeypatch.setattr(backfill, "validate_hourly_day", lambda *_a, **_k: (True, "ok"))
    monkeypatch.setattr(backfill, "explicit_gap_intervals", lambda _clipped: [])
    monkeypatch.setattr(backfill, "is_invalid_closed_day", lambda *_a, **_k: False)
    monkeypatch.setattr(backfill, "_async_import_batch", AsyncMock(return_value=backfill.BATCH_DEFERRED))
    bind_save(coord, AsyncMock())

    await backfill._async_backfill_hourly(_FakeHass(), "entry1", coord, day, day)
    assert store.failed_local_dates == []
    assert day.isoformat() not in store.completed_local_dates


async def test_hourly_failed_still_marks_days_failed(monkeypatch):
    """A real recorder import failure still records the day as failed."""
    day = date(2024, 1, 15)
    store = ImportStoreData(account_key="k")
    coord = _tier_coord(store)
    interval = SimpleNamespace(
        start=datetime(2024, 1, 15, 8, tzinfo=UTC),
        end=datetime(2024, 1, 15, 9, tzinfo=UTC),
        resolution=UsageResolution.HOURLY,
    )

    async def _fetch(_coordinator, fetched_day):
        return fetched_day, [interval]

    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    monkeypatch.setattr(backfill, "_concurrency", lambda _c: 1)
    monkeypatch.setattr(backfill, "async_fetch_hourly_day", _fetch)
    monkeypatch.setattr(backfill, "clip_hourly_to_local_day", lambda _d, iv: iv)
    monkeypatch.setattr(backfill, "validate_hourly_day", lambda *_a, **_k: (True, "ok"))
    monkeypatch.setattr(backfill, "explicit_gap_intervals", lambda _clipped: [])
    monkeypatch.setattr(backfill, "is_invalid_closed_day", lambda *_a, **_k: False)
    monkeypatch.setattr(backfill, "_async_import_batch", AsyncMock(return_value=backfill.BATCH_FAILED))
    bind_save(coord, AsyncMock())

    await backfill._async_backfill_hourly(_FakeHass(), "entry1", coord, day, day)
    assert day.isoformat() in store.failed_local_dates
    assert day.isoformat() not in store.completed_local_dates


async def test_daily_deferred_does_not_mark_days_failed(monkeypatch):
    """A deferred daily batch stays incomplete — not classified as failed."""
    from decimal import Decimal

    from custom_components.pge_energy.models import UsageInterval, UsageResolution, UsageResponse

    day = date(2024, 1, 15)
    store = ImportStoreData(account_key="k")
    coord = _tier_coord(store)
    start = datetime(2024, 1, 15, 8, tzinfo=UTC)
    iv = UsageInterval(
        account_key="k",
        resolution=UsageResolution.DAILY,
        start=start,
        end=start + timedelta(days=1),
        kwh=Decimal("1"),
        amount=Decimal("0.1"),
        temperature=None,
        usage_status="kWh-Delivered",
        interval_size=None,
        source_timestamp=None,
    )
    coord.async_get_usage_with_auth_retry = AsyncMock(
        return_value=UsageResponse(
            resolution=UsageResolution.DAILY,
            intervals=[iv],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )
    )
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    monkeypatch.setattr(backfill, "_async_import_batch", AsyncMock(return_value=backfill.BATCH_DEFERRED))
    bind_save(coord, AsyncMock())

    await backfill._async_backfill_daily(_FakeHass(), "entry1", coord, day, day)
    assert store.failed_local_dates == []
    assert day.isoformat() not in store.completed_local_dates


@pytest.mark.parametrize("resolution", [UsageResolution.DAILY, UsageResolution.HOURLY])
async def test_postimport_checkpoint_is_enqueued_not_inline(monkeypatch, resolution):
    """Post-import saves ride the debounced writer instead of blocking the tier."""
    calls: list[str] = []
    coord = SimpleNamespace(
        retired=False,
        _is_stale_backfill_generation=lambda: False,
        import_store=ImportStoreData(account_key="k", coarse_provenance_migration_done=True),
        import_lock=asyncio.Lock(),
        account_key="acct",
        account_id="aid",
        entry=SimpleNamespace(options={}, data={}),
        async_refresh_lifetime_totals=AsyncMock(),
    )
    interval = _hourly_interval(datetime(2024, 1, 1, tzinfo=UTC), resolution)
    criticals: list[bool] = []

    async def _record_save(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        criticals.append(critical)
        if not critical:
            return
        calls.append("durable")

    async def _record_import(*args, **kwargs):  # noqa: ARG002, ARG001
        return ImportBaselineResult(1)

    bind_save(coord, _record_save)
    monkeypatch.setattr(backfill, "async_import_with_baseline", _record_import)

    ok = await backfill._async_import_batch(_FakeHass(), "entry1", coord, [interval])
    assert ok == backfill.BATCH_OK
    if resolution is UsageResolution.HOURLY:
        assert calls == []  # no inline durable write at all (fork issue 52)
        assert criticals == [False]
    else:
        assert calls == ["durable"]  # exactly one inline durable write: pre-import
        assert criticals == [True, False]  # post-import save enqueued debounced


async def test_timeout_matrix_critical_raises_noncritical_swallows(monkeypatch, patched_store):
    """Timeout re-raises for critical callers and is swallowed for cosmetic ones."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.05)
    patched_store.delay = 10.0
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")

    with pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    # The timed-out write keeps running behind the shield and is tracked per
    # entry so later writes can order behind it.
    state = store_mod._SAVE_STATES["entry1"]
    assert state.inflight is not None and not state.inflight.done()

    # Non-critical schedules the writer; the writer must await the parked
    # in-flight operation instead of starting a newer overlapping write, so
    # its bounded wait also times out against the SAME stuck write.
    await async_save_import_state(hass, "entry1", data, critical=False)
    await asyncio.sleep(0.3)
    assert patched_store.calls == 1  # newer write deferred; original still parked


class _OrderedStore(_FakeStore):
    """Fake store recording start/finish order with per-write delays."""

    def __init__(self) -> None:
        super().__init__()
        self.delays: list[float] = []
        self.order: list[str] = []

    async def async_save(self, payload):
        self.calls += 1
        self.order.append(f"start:{payload['sync_done'] or 'empty'}")
        delay = self.delays[min(len(self.saves), len(self.delays) - 1)] if self.delays else 0.0
        if delay:
            await asyncio.sleep(delay)
        self.saves.append(payload)
        self.order.append(f"done:{payload['sync_done'] or 'empty'}")

    async def async_load(self):
        return self.saves[-1] if self.saves else None


async def test_next_write_awaits_parked_inflight_before_writing(monkeypatch):
    """A later save waits out the timed-out executor write — never overlaps."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    ordered.delays = [0.1, 0.0]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 1
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        state = store_mod._SAVE_STATES["entry1"]
        assert state.inflight is not None and not state.inflight.done()
        assert ordered.order == ["start:1"]

        data.sync_done = 2
        started = asyncio.get_running_loop().time()
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        assert asyncio.get_running_loop().time() - started < 0.03
        follow = store_mod._SAVE_STATES["entry1"].follow_task
        assert follow is not None
        await follow

    # Payload 1 finished BEFORE payload 2 started: strict on-disk ordering.
    # The second save deferred immediately and one follower wrote it.
    assert ordered.order == ["start:1", "done:1", "start:2", "done:2"]
    assert ordered.saves[-1]["sync_done"] == 2
    assert store_mod._SAVE_STATES["entry1"].inflight is None


async def test_reset_lands_after_stalled_pre_reset_write(monkeypatch):
    """A pre-reset write that stalls cannot land after the reset's save (fork issue 87)."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    ordered.delays = [0.1, 0.0]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(
            account_key="k",
            sync_status="backfilling",
            completed_local_dates=["2024-01-01"],
            dirty_from="2024-01-01T00:00:00-08:00",
            ptr_scheduled_event={"start": "2024-07-01T17:00:00-07:00"},
        )
        data.sync_done = 7
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        assert ordered.order == ["start:7"]

        # The reset runs while that write is stalled, on the same object.
        reset_import_progress(data)
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        follow = store_mod._SAVE_STATES["entry1"].follow_task
        assert follow is not None
        await follow  # the stalled write finishes, then the follower writes

    assert ordered.order == ["start:7", "done:7", "start:empty", "done:empty"]
    assert ordered.saves[0]["completed_local_dates"] == ["2024-01-01"]  # stale write landed first
    last = ordered.saves[-1]
    assert last["completed_local_dates"] == []
    assert last["dirty_from"] is None
    assert last["sync_status"] is None
    assert last["ptr_scheduled_event"] == {"start": "2024-07-01T17:00:00-07:00"}


async def test_debounced_save_queued_before_reset_writes_reset_state(patched_store):
    """A coalesced save registered before the reset serializes the reset state."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", completed_local_dates=["2024-05-01"], sync_status="complete")
    await async_save_import_state(hass, "entry1", data, critical=False)
    reset_import_progress(data)
    await asyncio.sleep(0.1)  # the debounced writer fires after the reset

    assert patched_store.calls == 1
    assert patched_store.saves[-1]["completed_local_dates"] == []
    assert patched_store.saves[-1]["sync_status"] is None


async def test_critical_save_waiting_when_reset_runs_writes_reset_state(monkeypatch):
    """A save called before the reset but still queued lands the reset state."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 5.0)
    ordered = _OrderedStore()
    ordered.delays = [0.1, 0.0]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k", completed_local_dates=["2024-05-01"])
        data.dirty_from = "2024-05-01T00:00:00-08:00"
        data.sync_done = 1
        first = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        await asyncio.sleep(0.02)  # first write in flight
        data.sync_done = 2  # a pre-reset change the queued save is called for
        queued = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        await asyncio.sleep(0.01)  # queued behind it
        reset_import_progress(data)
        await async_save_import_state(hass, "entry1", data, critical=True)
        await first
        await queued

    assert ordered.saves[0]["completed_local_dates"] == ["2024-05-01"]
    for later in ordered.saves[1:]:
        assert later["completed_local_dates"] == []
        assert later["dirty_from"] is None
    assert ordered.saves[-1]["completed_local_dates"] == []


async def test_content_dedupe_skips_unchanged_payload_and_last_commit(patched_store):
    """Identical payloads hit dedupe: no second write, no last_commit bump."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=3)
    await async_save_import_state(hass, "entry1", data, critical=True)
    first_commit = data.last_commit
    assert patched_store.calls == 1

    await async_save_import_state(hass, "entry1", data, critical=True)
    assert patched_store.calls == 1  # deduped
    assert data.last_commit == first_commit

    data.sync_done = 4  # mutation changes the payload → real write again
    await async_save_import_state(hass, "entry1", data, critical=True)
    assert patched_store.calls == 2
    assert patched_store.saves[-1]["sync_done"] == 4


async def test_discard_store_cache_cancels_pending_task(fake_store):
    """Unloading drops per-entry save coordination and cancels the writer."""
    hass = _FakeHass()

    class _HassStore(_FakeStore):
        def __init__(self):
            super().__init__()
            self.hass = hass

    with patch.object(store_mod, "_store_for_entry", return_value=_HassStore()):
        data = ImportStoreData(account_key="k")
        await async_save_import_state(hass, "entry9", data, critical=False)
        state = store_mod._SAVE_STATES.get("entry9")
        assert state is not None and state.task is not None
        discard_store_cache("entry9")
        await asyncio.sleep(0.05)
        assert "entry9" not in store_mod._SAVE_STATES
        assert state.task.cancelled() or state.task.done()


async def test_flush_after_pending_critical_supersedes_debounced_state(patched_store):
    """Flush lands the newest shared state durably even mid-debounce."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    await async_save_import_state(hass, "entry1", data, critical=False)
    data.newest_interval = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    await async_flush_import_state(hass, "entry1", data=data)
    assert patched_store.calls == 1
    assert patched_store.saves[0]["newest_interval"] == data.newest_interval


async def test_flush_reraises_caller_cancellation(patched_store):
    """Watchdog/shutdown cancellation of flush propagates — no extra 60s write."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    patched_store.delay = 0.5
    await async_save_import_state(hass, "entryX", data, critical=False)
    await asyncio.sleep(0.06)  # writer entered store.async_save (writing=True)
    flushed = asyncio.create_task(async_flush_import_state(hass, "entryX"))
    await asyncio.sleep(0.05)
    flushed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flushed
    assert flushed.cancelled()
    await asyncio.sleep(0.55)  # let the in-flight writer finish; no inline duplicate
    assert patched_store.calls == 1


async def test_reverted_payload_after_completed_timeout_is_rewritten(monkeypatch):
    """A completed timed-out write invalidates dedupe: reverts force a rewrite."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    ordered.delays = [0.0, 0.1, 0.0]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 1
        await async_save_import_state(hass, "entry1", data, critical=True)
        baseline_hash = store_mod._SAVE_STATES["entry1"].last_written_hash
        assert baseline_hash is not None

        data.dirty_from = "2024-02-01"
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        # The parked executor-side write finishes BETWEEN saves.
        await asyncio.sleep(0.08)
        state = store_mod._SAVE_STATES["entry1"]
        assert state.inflight is not None and state.inflight.done()

        # Revert memory to the pre-timeout payload: digest matches the old
        # hash, but the disk now holds the timed-out content — must rewrite.
        data.dirty_from = None
        await async_save_import_state(hass, "entry1", data, critical=True)

    assert ordered.calls == 3
    assert ordered.saves[-1]["dirty_from"] is None
    state = store_mod._SAVE_STATES["entry1"]
    assert state.inflight is None
    assert state.last_written_hash is not None


async def test_discard_keeps_coordination_until_parked_write_drains(monkeypatch):
    """Unload drops the Store but orders reload writes behind the parked one."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    ordered.delays = [0.09, 0.0]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 1
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        state = store_mod._SAVE_STATES["entry1"]

        discard_store_cache("entry1")
        # The Store is dropped immediately; coordination survives until drain.
        assert "entry1" not in store_mod._STORES
        assert store_mod._SAVE_STATES.get("entry1") is state

        # A prompt reload starts fresh saves that must order behind the old write.
        # The known stall defers immediately; the follower lands payload 2 after it.
        data.sync_done = 2
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        follow = store_mod._SAVE_STATES["entry1"].follow_task
        assert follow is not None
        await follow
        assert ordered.order == ["start:1", "done:1", "start:2", "done:2"]

        await asyncio.sleep(0.01)  # drain callback fires — but the reload SAVED,
        # claiming the state, so it must NOT have been released by the callback.
        assert store_mod._SAVE_STATES.get("entry1") is state

        # A later unload with nothing parked cleans up normally.
        discard_store_cache("entry1")
        assert "entry1" not in store_mod._SAVE_STATES


async def test_concurrent_timeout_keeps_single_tracked_write(monkeypatch):
    """Per-entry lock: a second concurrent save reconciles instead of overlapping."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    # The parked write outlives the timeout. The follower's write must not,
    # or this test waits forever on the next retry.
    ordered.delays = [0.15, 0.0]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data_a = ImportStoreData(account_key="k")
        data_a.sync_done = 1
        data_b = ImportStoreData(account_key="k")
        data_b.sync_done = 2

        results = await asyncio.gather(
            async_save_import_state(hass, "entry1", data_a, critical=True),
            async_save_import_state(hass, "entry1", data_b, critical=True),
            return_exceptions=True,
        )
        assert all(isinstance(r, TimeoutError) for r in results)

        state = store_mod._SAVE_STATES["entry1"]
        # Exactly ONE filesystem write is parked and tracked: the concurrent
        # caller deferred behind it instead of overwriting state.inflight.
        assert ordered.calls == 1
        assert state.inflight is not None and not state.inflight.done()
        follow = state.follow_task
        assert follow is not None
        await follow
        assert ordered.order == ["start:1", "done:1", "start:2", "done:2"]


async def test_load_awaits_parked_write_before_hydrating(monkeypatch):
    """A prompt reload reads the file only after the parked write lands."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.08)
    ordered = _OrderedStore()
    ordered.delays = [0.12]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 9
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        assert ordered.saves == []  # write still parked

        with pytest.raises(TimeoutError):
            await async_load_import_state(hass, "entry1")
        await asyncio.sleep(0.08)
        loaded = await async_load_import_state(hass, "entry1")
        assert loaded.sync_done == 9  # hydrated AFTER the parked write landed
        assert ordered.order == ["start:9", "done:9"]


class _FirstWriteFailsStore(_OrderedStore):
    """First save stalls past any window then fails executor-side."""

    def __init__(self) -> None:
        super().__init__()
        self._first_attempt_started = False

    async def async_save(self, payload):
        if not self._first_attempt_started:
            self._first_attempt_started = True
            self.calls += 1
            self.order.append(f"start:{payload['sync_done']}")
            await asyncio.sleep(0.15)
            raise OSError("storage went away mid-write")
        await super().async_save(payload)


async def test_reconcile_retrieves_completed_failed_parked_write(monkeypatch):
    """Awaiting an already-failed parked task retrieves its exception cleanly."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _FirstWriteFailsStore()
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 1
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)

        # Let the parked write FAIL on disk before the next save.
        await asyncio.sleep(0.12)
        state = store_mod._SAVE_STATES["entry1"]
        assert state.inflight.done()

        data.sync_done = 2
        await async_save_import_state(hass, "entry1", data, critical=True)
        assert ordered.saves[-1]["sync_done"] == 2
        assert store_mod._SAVE_STATES["entry1"].inflight is None
        assert store_mod._SAVE_STATES["entry1"].last_written_hash is not None


async def test_load_raises_when_parked_write_exceeds_window(monkeypatch):
    """Reload must abort (setup retries) rather than read a stale file."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.05)
    ordered = _OrderedStore()
    ordered.delays = [0.4]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 3
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)

        with pytest.raises(TimeoutError):
            await async_load_import_state(hass, "entry1")
        assert ordered.saves == []  # nothing was read mid-write or overwritten


async def test_deferred_critical_save_writes_state_at_write_time(monkeypatch):
    """A deferred critical save lands what the object holds when the follower writes."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    ordered.delays = [0.09, 0.0]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        shared = ImportStoreData(account_key="k")
        shared.sync_done = 1
        shared.dirty_from = "2024-03-01T00:00:00-08:00"
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", shared, critical=True)

        # Concurrent critical checkpoint while the parked write drains; the
        # shared dirty_from is cleared before the follower writes.
        saver = asyncio.create_task(async_save_import_state(hass, "entry1", shared, critical=True))
        await asyncio.sleep(0.005)
        shared.dirty_from = None
        with pytest.raises(TimeoutError):
            await saver
        follow = store_mod._SAVE_STATES["entry1"].follow_task
        assert follow is not None
        await follow

    assert ordered.saves[0]["dirty_from"] == "2024-03-01T00:00:00-08:00"
    assert ordered.saves[-1]["dirty_from"] is None


async def test_discard_consumes_completed_failed_inflight(monkeypatch):
    """Unloading right after a parked write failed must retrieve its exception."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _FirstWriteFailsStore()
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 1
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        await asyncio.sleep(0.12)  # the parked write fails on disk
        assert store_mod._SAVE_STATES["entry1"].inflight.done()

        discard_store_cache("entry1")
        assert "entry1" not in store_mod._SAVE_STATES


async def test_critical_save_after_flush_writer_wait_writes_live_state(patched_store):
    """A critical save waits out the busy writer, then writes the live state once."""
    hass = _FakeHass()
    patched_store.delay = 0.4
    shared = ImportStoreData(account_key="k")
    await async_save_import_state(hass, "entry1", shared, critical=False)
    await asyncio.sleep(0.06)  # writer entered store.async_save (writing=True)
    assert store_mod._SAVE_STATES["entry1"].writing is True

    shared.dirty_from = "2024-04-01T00:00:00-08:00"
    crit = asyncio.create_task(async_save_import_state(hass, "entry1", shared, critical=True))
    await asyncio.sleep(0.01)  # now blocked on the writer task
    shared.dirty_from = None  # mutation before the critical write starts
    await crit

    # Serialized when it writes: the mutation is in, no requeue is needed.
    assert patched_store.saves[-1]["dirty_from"] is None
    await asyncio.sleep(0.5)
    assert patched_store.calls == 2


async def test_newer_state_survives_a_critical_save_behind_a_busy_writer(patched_store):
    """Newer shared state is on disk last when a critical save waits out the writer."""
    hass = _FakeHass()
    patched_store.delay = 0.05
    shared = ImportStoreData(account_key="k")
    shared.sync_done = 1
    await async_save_import_state(hass, "entry1", shared, critical=False)
    await asyncio.sleep(0.06)  # writer entered store.async_save (writing=True)
    assert store_mod._SAVE_STATES["entry1"].writing is True

    # Critical checkpoint called at sync_done=1 waits out the busy writer...
    crit = asyncio.create_task(async_save_import_state(hass, "entry1", shared, critical=True))
    await asyncio.sleep(0.01)
    # ...while a non-critical save marks newer state the writer will consume.
    shared.sync_done = 2
    await async_save_import_state(hass, "entry1", shared, critical=False)
    await crit
    await asyncio.sleep(0.35)

    # Writer(1), then newer(2) from the critical save or the queued writer;
    # either way nothing newer is ever lost.
    sync_values = [s.get("sync_done") for s in patched_store.saves]
    assert sync_values[-1] == 2
    assert patched_store.saves[-1]["sync_done"] == 2


async def test_deferred_write_keeps_dirty_for_retry(monkeypatch):
    """A deferred/timed-out pass keeps dirty so the newest payload is retried."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    hass = _FakeHass()

    class _SlowOnceStore:
        """First write stalls past the window; later writes are instant."""

        def __init__(self) -> None:
            self.saves: list[dict] = []
            self.calls = 0

        async def async_save(self, payload):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(0.15)  # outlast the timeout window once
            self.saves.append(payload)

    slow = _SlowOnceStore()
    with patch.object(store_mod, "_store_for_entry", return_value=slow):
        shared = ImportStoreData(account_key="k")
        shared.sync_done = 1
        await async_save_import_state(hass, "entry1", shared, critical=False)
        await asyncio.sleep(0.09)  # pass deferred (timeout) and re-dirtied

        # Newer progress saved to memory only; the re-dirtied writer retries
        # and lands it without any additional save call.
        shared.sync_done = 2
        await asyncio.sleep(0.4)

    assert [w.get("sync_done") for w in slow.saves][-1] == 2


async def test_load_serializes_with_queued_critical_write(monkeypatch):
    """A known stall fails the reload immediately; the read happens after it lands."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    ordered.delays = [0.09, 0.02]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        first = ImportStoreData(account_key="k")
        first.sync_done = 1
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", first, critical=True)

        second = ImportStoreData(account_key="k")
        second.sync_done = 2
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", second, critical=True)
        with pytest.raises(TimeoutError):
            await async_load_import_state(hass, "entry1")
        assert ordered.saves == []
        follow = store_mod._SAVE_STATES["entry1"].follow_task
        assert follow is not None
        await follow
        loaded = await async_load_import_state(hass, "entry1")

    assert loaded.sync_done == 2
    assert ordered.order == ["start:1", "done:1", "start:2", "done:2"]


async def test_load_claims_state_against_drain_callback(monkeypatch):
    """A draining parked write must not drop coordination a reload is using."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.06)
    ordered = _OrderedStore()
    ordered.delays = [0.07]
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k")
        data.sync_done = 1
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        discard_store_cache("entry1")  # arms the drain callback (draining=True)
        assert store_mod._SAVE_STATES["entry1"].draining is True

        # The load claims the state before refusing the stalled read, so the
        # drain callback must not drop coordination the reload is using.
        with pytest.raises(TimeoutError):
            await async_load_import_state(hass, "entry1")
        await asyncio.sleep(0.03)
        assert store_mod._SAVE_STATES.get("entry1") is not None
        loaded = await async_load_import_state(hass, "entry1")
        assert loaded.sync_done == 1

        # And the claimed state still cleans up on unload.
        discard_store_cache("entry1")
        assert "entry1" not in store_mod._SAVE_STATES


async def test_flush_cancels_stuck_midwrite_writer_instead_of_awaiting_forever(
    monkeypatch,
):
    """A writing debounced writer must not hang flush past the save window."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.3)

    class _FirstCallStalls(_FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.release_first = asyncio.Event()

        async def async_save(self, payload):
            self.calls += 1
            if self.calls == 1:
                # Stall only the writer's executor task; the flush's own
                # inline write must order behind the parked task, not this.
                await self.release_first.wait()
            self.saves.append(payload)

    stall_store = _FirstCallStalls()
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    data.sync_done = 1
    with patch.object(store_mod, "_store_for_entry", return_value=stall_store):
        await async_save_import_state(hass, "entry1", data, critical=False)
        state = store_mod._SAVE_STATES["entry1"]
        while not (state.task and not state.task.done() and state.writing):
            await asyncio.sleep(0.01)
        writer = state.task

        flush_task = asyncio.get_running_loop().create_task(async_flush_import_state(hass, "entry1"))
        # Regression guard: without the mid-write cancel this wait never
        # completes because the retrying writer never exits its loop.
        done, _ = await asyncio.wait({flush_task}, timeout=2.0)
        assert done, "flush hung awaiting a stuck mid-write debounced writer"
        # Bounded outcome: the flush reconciles behind the still-parked
        # executor write and its critical wait times out (never hangs).
        with pytest.raises(TimeoutError):
            flush_task.result()
        assert writer.done()
        # The writer task was taken over: no orphaned coordination remains.
        assert state.task is None

        stall_store.release_first.set()


async def test_parked_write_retries_defer_promptly(monkeypatch):
    """Ten saves behind one stalled write must not each open a fresh timeout window."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.05)
    release = asyncio.Event()
    started = asyncio.Event()

    class _Held(_OrderedStore):
        async def async_save(self, payload):
            self.calls += 1
            self.order.append(f"start:{payload.get('sync_done')}")
            started.set()
            await release.wait()
            self.saves.append(payload)
            self.order.append(f"done:{payload.get('sync_done')}")

    held = _Held()
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=held):
        first = ImportStoreData(account_key="k")
        first.sync_done = 1
        saver = asyncio.create_task(async_save_import_state(hass, "entry1", first, critical=True))
        await started.wait()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(saver, 1.0)
        assert held.calls == 1

        begun = asyncio.get_running_loop().time()
        for index in range(10):
            later = ImportStoreData(account_key="k")
            later.sync_done = index + 2
            with pytest.raises(TimeoutError):
                await async_save_import_state(hass, "entry1", later, critical=True)
        elapsed = asyncio.get_running_loop().time() - begun
        assert elapsed < 0.05
        assert held.calls == 1
        state = store_mod._SAVE_STATES["entry1"]
        assert state.inflight is not None and not state.inflight.done()
        assert state.deferred_obj is not None
        assert state.deferred_obj.sync_done == 11

        release.set()
        follow = state.follow_task
        assert follow is not None
        await follow
        assert held.calls == 2
        assert held.order == ["start:1", "done:1", "start:11", "done:11"]
        assert held.saves[-1]["sync_done"] == 11


async def test_storage_cooldown_survives_reload(monkeypatch):
    """Unload keeps the stall, and the next save still defers until that write finishes."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.05)
    release = asyncio.Event()

    class _Held(_OrderedStore):
        async def async_save(self, payload):
            self.calls += 1
            self.order.append("start")
            await release.wait()
            self.saves.append(payload)
            self.order.append("done")

    held = _Held()
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=held):
        data = ImportStoreData(account_key="k")
        data.sync_done = 1
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        discard_store_cache("entry1")
        assert "entry1" in store_mod._SAVE_STATES
        assert store_mod.import_state_backoff_remaining("entry1") > 0

        begun = asyncio.get_running_loop().time()
        data.sync_done = 2
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
        assert asyncio.get_running_loop().time() - begun < 0.03
        assert held.calls == 1

        release.set()
        follow = store_mod._SAVE_STATES["entry1"].follow_task
        assert follow is not None
        await follow
        assert held.calls == 2
        assert held.saves[-1]["sync_done"] == 2


async def test_unload_flush_lands_pending_save_of_retiring_object(patched_store):
    """Unload retires the store object first; its own final flush must still land."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    data.completed_local_dates.append("2026-01-01")
    await async_save_import_state(hass, "entry1", data, critical=False)
    assert patched_store.calls == 0  # still inside the debounce window

    # Same order as async_unload_entry: retire before the first await, flush later.
    data.retired = True
    assert await async_flush_import_state(hass, "entry1", retiring=data) is True
    assert patched_store.calls == 1
    assert patched_store.saves[-1]["completed_local_dates"] == ["2026-01-01"]

    # A late task of the retired coordinator is still rejected, before and
    # after the store cache is dropped.
    data.completed_local_dates.append("2026-01-02")
    assert await async_save_import_state(hass, "entry1", data, critical=True) is False
    assert await async_flush_import_state(hass, "entry1") is False
    discard_store_cache("entry1")
    assert await async_save_import_state(hass, "entry1", data, critical=True) is False
    assert patched_store.calls == 1


async def test_flush_naming_another_object_does_not_bypass_retirement(patched_store):
    """``retiring`` applies only when it is the cached flush target."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    data.completed_local_dates.append("2026-01-01")
    await async_save_import_state(hass, "entry1", data, critical=False)
    data.retired = True

    other = ImportStoreData(account_key="k")
    assert await async_flush_import_state(hass, "entry1", retiring=other) is False
    assert patched_store.calls == 0


async def test_retired_marker_does_not_reject_a_later_store_object(patched_store):
    """A freed retired object must not make a later live object look retired.

    CPython reuses the address of a freed object, so a marker kept as ``id()``
    matches a new store object allocated at that address and discards every
    save it makes. Allocate enough objects that one lands on the old address.
    """
    hass = _FakeHass()
    old = ImportStoreData(account_key="k")
    old.retired = True
    discard_store_cache("entry1")
    del old
    gc.collect()

    later = [ImportStoreData(account_key="k") for _ in range(256)]
    for index, candidate in enumerate(later):
        candidate.completed_local_dates.append(f"day-{index}")
        assert await async_save_import_state(hass, "entry1", candidate, critical=True) is True
    assert patched_store.calls == len(later)


async def test_every_retired_generation_stays_rejected(patched_store):
    """A save held across two reloads must not overwrite the live store.

    A ``download_bill_pdf`` call still running across two reloads holds the
    store of coordinator A while B is retired after it. Both stay rejected;
    the live C saves. Restoring B (failed unload) does not un-retire A.
    """
    hass = _FakeHass()
    gen_a = ImportStoreData(account_key="k")
    gen_b = ImportStoreData(account_key="k")
    gen_c = ImportStoreData(account_key="k")
    gen_a.retired = True
    gen_b.retired = True

    gen_a.completed_local_dates.append("stale-a")
    gen_b.completed_local_dates.append("stale-b")
    assert await async_save_import_state(hass, "entry1", gen_a, critical=True) is False
    assert await async_save_import_state(hass, "entry1", gen_b, critical=True) is False
    assert await async_save_import_state(hass, "entry1", gen_c, critical=True) is True
    assert patched_store.calls == 1

    gen_b.retired = False
    assert await async_save_import_state(hass, "entry1", gen_a, critical=True) is False
    assert await async_save_import_state(hass, "entry1", gen_b, critical=True) is True
    assert patched_store.calls == 2


async def test_failed_unload_restores_the_retired_object(patched_store):
    """A failed platform unload puts the same live object back in service."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    data.retired = True
    assert await async_save_import_state(hass, "entry1", data, critical=True) is False

    data.retired = False
    data.completed_local_dates.append("2026-01-01")
    assert await async_save_import_state(hass, "entry1", data, critical=True) is True
    assert patched_store.calls == 1


# --- Saves go through the coordinator (fork issue 52) ---------------------------


def _coordinator(entry_id: str = "entry1") -> PGECoordinator:
    """A coordinator after load: its own Store object, a hass that runs tasks."""
    hass = MagicMock(spec=HomeAssistant)
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.data = {"account_id": "acct", "account_key": "keykeykeykeykeyk"}
    coord = PGECoordinator(hass, entry, MagicMock(account_key="keykeykeykeykeyk"), MagicMock())
    coord.hass = _FakeHass()
    coord._import_store = ImportStoreData(account_key="keykeykeykeykeyk")
    return coord


async def test_a_service_call_across_two_reloads_cannot_save_an_old_generation(patched_store):
    """A ``download_bill_pdf`` call still holding coordinator A after two reloads.

    A and B were unloaded; only the live C writes.
    """
    gen_a, gen_b, gen_c = _coordinator(), _coordinator(), _coordinator()
    gen_a.retire()
    gen_b.retire()

    gen_a.import_store.completed_local_dates.append("stale-a")
    gen_b.import_store.completed_local_dates.append("stale-b")
    assert await gen_a.async_save_store() is False
    assert await gen_b.async_save_store(critical=False) is False
    assert await gen_c.async_save_store() is True
    assert patched_store.calls == 1
    assert patched_store.saves[-1]["completed_local_dates"] == []


async def test_a_save_waiting_for_the_store_lock_at_unload_is_discarded(patched_store):
    """The save passed the coordinator's check before unload retired it."""
    coord = _coordinator()
    patched_store.delay = 0.05
    coord.import_store.sync_done = 1
    first = asyncio.create_task(coord.async_save_store())
    while patched_store.calls == 0:
        await asyncio.sleep(0)
    coord.import_store.sync_done = 2
    waiting = asyncio.create_task(coord.async_save_store())
    await asyncio.sleep(0)
    assert store_mod._SAVE_STATES["entry1"].lock.locked()

    coord.retire()
    assert await first is True
    assert await waiting is False
    assert patched_store.calls == 1
    assert patched_store.saves[-1]["sync_done"] == 1


async def test_a_debounced_save_queued_before_unload_lands_only_through_the_unload_flush(patched_store):
    """The writer that wakes after retire writes nothing; unload's flush lands the state."""
    coord = _coordinator()
    coord.import_store.completed_local_dates.append("2026-01-01")
    assert await coord.async_save_store(critical=False) is None

    coord.retire()
    await asyncio.sleep(store_mod.IMPORT_STATE_SAVE_DEBOUNCE_SECONDS * 3)
    assert patched_store.calls == 0

    assert await async_flush_import_state(coord.hass, "entry1", retiring=coord.import_store) is True
    assert patched_store.calls == 1
    assert patched_store.saves[-1]["completed_local_dates"] == ["2026-01-01"]

    coord.import_store.completed_local_dates.append("2026-01-02")
    assert await coord.async_save_store(critical=False) is False
    discard_store_cache("entry1")
    await asyncio.sleep(store_mod.IMPORT_STATE_SAVE_DEBOUNCE_SECONDS * 3)
    assert patched_store.calls == 1


async def test_a_deferred_save_of_an_unloaded_coordinator_is_not_written_by_the_follower(monkeypatch):
    """A critical save parked behind a stalled write; unload retires before it drains."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.05)
    release = asyncio.Event()

    class _Held(_FakeStore):
        async def async_save(self, payload):
            self.calls += 1
            await release.wait()
            self.saves.append(payload)

    held = _Held()
    with patch.object(store_mod, "_store_for_entry", return_value=held):
        coord = _coordinator()
        coord.import_store.sync_done = 1
        with pytest.raises(TimeoutError):
            await coord.async_save_store()
        coord.import_store.sync_done = 2
        with pytest.raises(TimeoutError):
            await coord.async_save_store()
        state = store_mod._SAVE_STATES["entry1"]
        assert state.deferred_obj is coord.import_store

        coord.retire()
        release.set()
        follow = state.follow_task
        assert follow is not None
        await follow
        assert held.calls == 1
        assert held.saves[-1]["sync_done"] == 1


async def test_a_failed_unload_puts_the_coordinator_back_in_service(patched_store):
    coord = _coordinator()
    coord.retire()
    assert await coord.async_save_store() is False

    coord.unretire()
    coord.import_store.completed_local_dates.append("2026-01-01")
    assert await coord.async_save_store() is True
    assert patched_store.calls == 1


def _save_references(tree: ast.AST) -> list[str]:
    """Where a module names ``async_save_import_state``: "import" or the enclosing function."""
    found: list[str] = []

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ImportFrom) and any(a.name == "async_save_import_state" for a in child.names):
                found.append("import")
            if (isinstance(child, ast.Name) and child.id == "async_save_import_state") or (
                isinstance(child, ast.Attribute) and child.attr == "async_save_import_state"
            ):
                found.append(function)
            inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else function
            visit(child, inner)

    visit(tree, "<module>")
    return found


def test_only_the_coordinator_saves_the_import_store():
    """Every production save goes through ``PGECoordinator.async_save_store``.

    That method refuses a save from an unloaded coordinator. A module that
    called ``async_save_import_state`` itself would bypass it.
    """
    package = Path(store_mod.__file__).parent
    found = {
        path.name: refs
        for path in sorted(package.rglob("*.py"))
        if path.name != "store.py" and (refs := _save_references(ast.parse(path.read_text())))
    }
    assert found == {"coordinator.py": ["import", "async_save_store"]}
