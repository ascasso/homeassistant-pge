"""Tests for coalesced/deduplicated import-state saves (#33).

Covers the guarantees of ``store.py``:
- non-critical saves coalesce into one debounced disk write,
- content-hash dedupe skips unchanged payloads (and skips ``last_commit``),
- critical saves are on disk when they return, or raise ``TimeoutError``,
- a stalled disk holds no caller past one timeout window, and callers during
  a known stall fail at once,
- writes never overlap and the newest state lands last,
- a retired coordinator's object never reaches disk, except through unload's
  final flush,
- unload keeps the coordination until a running write drains.

The tests wait on tasks and conditions, not on wall-clock time (fork issue 110):
under heavy CPU load the event loop can stall for tens of milliseconds, which
broke assertions that a write had or had not happened after a fixed sleep. A
fake clock stands in for ``time.monotonic`` in ``store.py``, so a stall backoff
lasts until a test moves it, and only a call that must outlive a held write
runs with the short save window (``_HeldStore.short_window``).
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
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
    async_remove_import_state,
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

    async def async_remove(self):
        self.saves.append(None)


class _Clock:
    """``time.monotonic`` for ``store.py``: moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _fast_debounce(monkeypatch):
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_DEBOUNCE_SECONDS", 0.02)
    # A write that is not held always finishes inside this window, however
    # loaded the machine is. A call meant to outlive a held write uses the
    # short window instead.
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 5.0)


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(store_mod, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


@pytest.fixture(autouse=True)
def _reset_registry():
    yield
    for state in list(store_mod._SAVE_STATES.values()):
        # Real teardown never cancels a running write; tests must not leak
        # pending tasks into a closing event loop.
        for task in (state.timer, state.running, state.queued):
            if task is not None and not task.done():
                task.cancel()
    store_mod._SAVE_STATES.clear()
    store_mod._STORES.clear()


def _pending_writes(entry_id: str = "entry1") -> set[asyncio.Task]:
    state = store_mod._SAVE_STATES.get(entry_id)
    if state is None:
        return set()
    return {task for task in (state.running, state.queued) if task is not None and not task.done()}


async def _drain(entry_id: str = "entry1") -> None:
    """Wait until no write of the entry is running or queued.

    Waits on the write tasks themselves. Their done callbacks (such as the
    release that ``discard_store_cache`` adds) run before ``asyncio.wait``
    returns, because they were added first.
    """
    while pending := _pending_writes(entry_id):
        await asyncio.wait(pending)


async def _debounce_fired(entry_id: str = "entry1") -> None:
    """Wait for the debounce timer to end and for the write it queued."""
    timer = store_mod._SAVE_STATES[entry_id].timer
    assert timer is not None
    await timer
    await _drain(entry_id)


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
    await _debounce_fired()
    assert patched_store.calls == 1
    assert patched_store.saves[0]["sync_done"] == 5


async def test_saves_spread_over_the_debounce_window_make_one_write(patched_store, monkeypatch):
    """Saves that yield between them still coalesce until the window ends.

    The window is long, so the saves land inside it however slow the loop is.
    """
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_DEBOUNCE_SECONDS", 60.0)
    hass = _FakeHass()
    data = ImportStoreData(account_key="k")
    timers = set()
    for i in range(3):
        data.sync_done = i + 1
        await async_save_import_state(hass, "entry1", data, critical=False)
        timers.add(store_mod._SAVE_STATES["entry1"].timer)
        await asyncio.sleep(0.005)
    assert patched_store.calls == 0
    assert len(timers) == 1  # one window for the whole burst, not one per save
    assert not _pending_writes()

    await async_flush_import_state(hass, "entry1")
    assert patched_store.calls == 1
    assert patched_store.saves[0]["sync_done"] == 3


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


class _HeldStore(_FakeStore):
    """Records each write's start and end; a write can be held until released.

    ``hold`` lists the 1-based write numbers that wait for ``release``.
    """

    def __init__(self, hold: tuple[int, ...] = (1,)) -> None:
        super().__init__()
        self.hold = hold
        self.release = asyncio.Event()
        self.order: list[str] = []
        self.fail_first = False

    async def async_save(self, payload):
        self.calls += 1
        number = self.calls
        self.order.append(f"start:{payload['sync_done']}")
        if number in self.hold:
            await self.release.wait()
        if self.fail_first and number == 1:
            self.order.append(f"failed:{payload['sync_done']}")
            raise OSError("storage went away mid-write")
        self.saves.append(payload)
        self.order.append(f"done:{payload['sync_done']}")

    @staticmethod
    @contextlib.contextmanager
    def short_window():
        """Run a call that must outlive a held write with a 50 ms save window.

        Every other call keeps the 5-second window, so a write that is not
        held never times out on a loaded machine. The fake clock keeps the
        stall backoff this call starts until the test moves the clock.
        """
        previous = store_mod.IMPORT_STATE_SAVE_TIMEOUT
        store_mod.IMPORT_STATE_SAVE_TIMEOUT = SHORT_WINDOW
        try:
            yield
        finally:
            store_mod.IMPORT_STATE_SAVE_TIMEOUT = previous


SHORT_WINDOW = 0.05


@pytest.fixture
def held_store():
    held = _HeldStore()
    with patch.object(store_mod, "_store_for_entry", return_value=held):
        yield held


async def test_a_stalled_write_bounds_every_caller_and_defers_the_rest(held_store):
    """One timeout window, then every save and load fails at once until the write ends."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    loop = asyncio.get_running_loop()

    begun = loop.time()
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    assert loop.time() - begun < 1.0
    assert store_mod.import_state_backoff_remaining("entry1") > 0

    # These calls have the 5-second window: one that opened a window would
    # wait all of it before raising.
    begun = loop.time()
    for index in range(10):
        data.sync_done = index + 2
        with pytest.raises(TimeoutError):
            await async_save_import_state(hass, "entry1", data, critical=True)
    with pytest.raises(TimeoutError):
        await async_load_import_state(hass, "entry1")
    assert await async_save_import_state(hass, "entry1", data, critical=False) is None
    assert loop.time() - begun < 2.5  # no caller opened another window
    assert held_store.calls == 1

    held_store.release.set()
    await _drain()
    # The stalled write ended before the next began; one write landed the newest state.
    assert held_store.order == ["start:1", "done:1", "start:11", "done:11"]
    assert store_mod.import_state_backoff_remaining("entry1") == 0
    assert (await async_load_import_state(hass, "entry1")).sync_done == 11


async def test_after_the_backoff_a_caller_waits_one_more_window(held_store, clock):
    """A write that outlives the backoff costs the next caller one window, not more."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    clock.now += SHORT_WINDOW + 0.01  # the backoff ends; the write is still running
    assert store_mod.import_state_backoff_remaining("entry1") == 0

    begun = asyncio.get_running_loop().time()
    data.sync_done = 2
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    assert 0.04 < asyncio.get_running_loop().time() - begun < 1.0
    assert store_mod.import_state_backoff_remaining("entry1") > 0
    held_store.release.set()
    await _drain()
    assert held_store.order == ["start:1", "done:1", "start:2", "done:2"]


async def test_a_write_queued_behind_a_stall_lands_what_the_object_holds_then(held_store):
    """A coarse marker save that failed is undone in memory before the queued write lands."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    data.dirty_from = "2024-03-01T00:00:00-08:00"
    data.coarse_kwh_dates["2024-03-01"] = "daily"
    with pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    data.dirty_from = None  # the import's undo
    data.coarse_kwh_dates.clear()

    held_store.release.set()
    await _drain()
    assert all(saved["dirty_from"] is None for saved in held_store.saves)
    assert all(saved["coarse_kwh_dates"] == {} for saved in held_store.saves)


async def test_reset_lands_after_stalled_pre_reset_write(held_store):
    """A pre-reset write that stalls cannot land after the reset's save (fork issue 87)."""
    hass = _FakeHass()
    data = ImportStoreData(
        account_key="k",
        sync_status="backfilling",
        completed_local_dates=["2024-01-01"],
        dirty_from="2024-01-01T00:00:00-08:00",
        ptr_scheduled_event={"start": "2024-07-01T17:00:00-07:00"},
        sync_done=7,
    )
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)

    reset_import_progress(data)  # the reset runs on the same object while that write is stalled
    with pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    held_store.release.set()
    await _drain()

    assert held_store.order == ["start:7", "done:7", "start:None", "done:None"]
    last = held_store.saves[-1]
    assert last["completed_local_dates"] == []
    assert last["dirty_from"] is None
    assert last["sync_status"] is None
    assert last["ptr_scheduled_event"] == {"start": "2024-07-01T17:00:00-07:00"}


async def test_concurrent_critical_saves_never_overlap(monkeypatch):
    """Two saves at once: the second write starts only after the first ends, newest last."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 5.0)
    held = _HeldStore(hold=(1,))
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=held):
        data = ImportStoreData(account_key="k", sync_done=1)
        first = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        while held.calls == 0:
            await asyncio.sleep(0)
        data.sync_done = 2
        second = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        data.sync_done = 3
        third = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        await asyncio.sleep(0.01)
        held.release.set()
        assert await asyncio.gather(first, second, third) == [True, True, True]

    # The two later saves shared one queued write, which serialized the newest state.
    assert held.order == ["start:1", "done:1", "start:3", "done:3"]


async def test_reverted_payload_after_a_timed_out_write_is_rewritten(held_store):
    """Dedupe compares with what is on disk, including a timed-out write that landed."""
    hass = _FakeHass()
    held_store.hold = (2,)
    data = ImportStoreData(account_key="k", sync_done=1)
    assert await async_save_import_state(hass, "entry1", data, critical=True) is True

    data.dirty_from = "2024-02-01"
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    held_store.release.set()
    await _drain()  # the timed-out write lands the marker

    data.dirty_from = None  # back to the first payload
    assert await async_save_import_state(hass, "entry1", data, critical=True) is True
    assert held_store.calls == 3
    assert held_store.saves[-1]["dirty_from"] is None


async def test_a_failed_write_is_rewritten_by_the_next_save(held_store):
    """A write that raised leaves the on-disk content unknown, so dedupe must not skip."""
    hass = _FakeHass()
    held_store.fail_first = True
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    held_store.release.set()
    await _drain()
    assert held_store.order == ["start:1", "failed:1"]

    assert await async_save_import_state(hass, "entry1", data, critical=True) is True
    assert held_store.saves[-1]["sync_done"] == 1


async def test_a_noncritical_save_never_waits_for_a_slow_disk(held_store):
    """Background saves return at once; the debounced write queues behind the stall."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    for index in range(5):
        data.sync_done = index + 2
        assert await async_save_import_state(hass, "entry1", data, critical=False) is None
    await store_mod._SAVE_STATES["entry1"].timer  # the debounced write is queued now
    assert _pending_writes()
    assert held_store.calls == 1

    held_store.release.set()
    await _drain()
    assert held_store.order == ["start:1", "done:1", "start:6", "done:6"]


async def test_load_reads_the_file_only_after_a_running_write(held_store):
    """A reload inside the first window waits for the write, then reads what it wrote."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=9)
    saver = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
    while held_store.calls == 0:
        await asyncio.sleep(0)
    loader = asyncio.create_task(async_load_import_state(hass, "entry1"))
    await asyncio.sleep(0.01)
    assert not loader.done()
    held_store.release.set()
    assert await saver is True
    assert (await loader).sync_done == 9


async def test_unload_keeps_the_coordination_until_a_running_write_drains(held_store):
    """A prompt reload orders its writes behind the old one; an idle unload drops it all."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    state = store_mod._SAVE_STATES["entry1"]

    discard_store_cache("entry1")
    assert store_mod._SAVE_STATES.get("entry1") is state
    assert store_mod.import_state_backoff_remaining("entry1") > 0

    # The reload's load claims the state; the drain must not drop it.
    with pytest.raises(TimeoutError):
        await async_load_import_state(hass, "entry1")
    held_store.release.set()
    await _drain()
    assert store_mod._SAVE_STATES.get("entry1") is state
    assert (await async_load_import_state(hass, "entry1")).sync_done == 1

    discard_store_cache("entry1")
    assert "entry1" not in store_mod._SAVE_STATES


async def test_an_unclaimed_drained_state_is_released(held_store):
    """With no reload, the coordination goes once the running write finishes."""
    hass = _FakeHass()
    held_store.fail_first = True
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    discard_store_cache("entry1")
    assert "entry1" in store_mod._SAVE_STATES
    held_store.release.set()
    await _drain()
    assert "entry1" not in store_mod._SAVE_STATES


async def test_unload_flush_during_a_stall_lands_the_final_state_afterwards(held_store):
    """The retiring object's final flush times out, then lands once; later saves do not."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)
    data.sync_done = 2
    data.retired = True
    with pytest.raises(TimeoutError):
        await async_flush_import_state(hass, "entry1", retiring=data)
    discard_store_cache("entry1")
    held_store.release.set()
    await _drain()
    assert held_store.order == ["start:1", "done:1", "start:2", "done:2"]

    data.sync_done = 3
    assert await async_flush_import_state(hass, "entry1", retiring=data) is True
    assert await async_save_import_state(hass, "entry1", data, critical=True) is False
    assert held_store.calls == 2


async def test_debounced_save_queued_before_reset_writes_reset_state(patched_store):
    """A coalesced save registered before the reset serializes the reset state."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", completed_local_dates=["2024-05-01"], sync_status="complete")
    await async_save_import_state(hass, "entry1", data, critical=False)
    reset_import_progress(data)
    await _debounce_fired()  # the debounced writer fires after the reset

    assert patched_store.calls == 1
    assert patched_store.saves[-1]["completed_local_dates"] == []
    assert patched_store.saves[-1]["sync_status"] is None


async def test_critical_save_waiting_when_reset_runs_writes_reset_state():
    """A save called before the reset but still queued lands the reset state."""
    ordered = _HeldStore()
    hass = _FakeHass()
    with patch.object(store_mod, "_store_for_entry", return_value=ordered):
        data = ImportStoreData(account_key="k", completed_local_dates=["2024-05-01"])
        data.dirty_from = "2024-05-01T00:00:00-08:00"
        data.sync_done = 1
        first = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        while ordered.calls == 0:  # first write in flight
            await asyncio.sleep(0)
        data.sync_done = 2  # a pre-reset change the queued save is called for
        queued = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        while store_mod._SAVE_STATES["entry1"].queued is None:  # queued behind it
            await asyncio.sleep(0)
        reset_import_progress(data)
        reset_save = asyncio.create_task(async_save_import_state(hass, "entry1", data, critical=True))
        await asyncio.sleep(0)
        ordered.release.set()
        assert await asyncio.gather(first, queued, reset_save) == [True, True, True]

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
        assert state is not None and state.timer is not None
        discard_store_cache("entry9")
        await asyncio.sleep(0.05)
        assert "entry9" not in store_mod._SAVE_STATES
        assert state.timer.cancelled()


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
    while patched_store.calls == 0:  # the debounced write is inside store.async_save
        await asyncio.sleep(0.005)
    flushed = asyncio.create_task(async_flush_import_state(hass, "entryX"))
    await asyncio.sleep(0.05)
    flushed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flushed
    assert flushed.cancelled()
    await _drain("entryX")  # let the in-flight writer finish; no inline duplicate
    assert patched_store.calls == 1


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
    await store_mod._SAVE_STATES["entry1"].timer  # the writer wakes after retire
    assert not _pending_writes()
    assert patched_store.calls == 0

    assert await async_flush_import_state(coord.hass, "entry1", retiring=coord.import_store) is True
    assert patched_store.calls == 1
    assert patched_store.saves[-1]["completed_local_dates"] == ["2026-01-01"]

    coord.import_store.completed_local_dates.append("2026-01-02")
    assert await coord.async_save_store(critical=False) is False
    discard_store_cache("entry1")
    await asyncio.sleep(store_mod.IMPORT_STATE_SAVE_DEBOUNCE_SECONDS * 3)
    assert patched_store.calls == 1


async def test_a_save_queued_behind_a_stall_of_an_unloaded_coordinator_is_not_written():
    """A critical save queued behind a stalled write; unload retires before it runs."""
    held = _HeldStore()
    with patch.object(store_mod, "_store_for_entry", return_value=held):
        coord = _coordinator()
        coord.import_store.sync_done = 1
        with held.short_window(), pytest.raises(TimeoutError):
            await coord.async_save_store()
        coord.import_store.sync_done = 2
        with pytest.raises(TimeoutError):
            await coord.async_save_store()
        assert store_mod._SAVE_STATES["entry1"].queued is not None

        coord.retire()
        held.release.set()
        await _drain()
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


async def test_removal_deletes_the_file_after_a_running_write(held_store):
    """A write still running at removal lands first; the delete comes after it."""
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    first = asyncio.ensure_future(async_save_import_state(hass, "entry1", data, critical=True))
    while held_store.calls == 0:  # the write holds the lock
        await asyncio.sleep(0)
    data.sync_done = 2
    await async_save_import_state(hass, "entry1", data, critical=False)  # debounce timer
    timer = store_mod._SAVE_STATES["entry1"].timer

    removal = asyncio.ensure_future(async_remove_import_state(hass, "entry1"))
    await asyncio.sleep(0.01)
    assert not removal.done()  # waits behind the running write
    held_store.release.set()
    assert await removal is True
    await first
    with pytest.raises(asyncio.CancelledError):
        await timer  # the removal cancelled the debounce

    # The running write landed, then the file was deleted; nothing wrote after it.
    assert held_store.saves[-1] is None
    assert held_store.order == ["start:1", "done:1"]
    assert "entry1" not in store_mod._SAVE_STATES
    assert "entry1" not in store_mod._STORES


async def test_removal_leaves_the_file_when_a_write_stalls(held_store, caplog):
    hass = _FakeHass()
    data = ImportStoreData(account_key="k", sync_done=1)
    with held_store.short_window(), pytest.raises(TimeoutError):
        await async_save_import_state(hass, "entry1", data, critical=True)

    assert await async_remove_import_state(hass, "entry1") is False
    assert "left the file of removed entry" in caplog.text
    assert None not in held_store.saves
    held_store.release.set()
    await _drain()


async def test_removal_with_no_state_in_memory_deletes_the_file(patched_store):
    assert await async_remove_import_state(_FakeHass(), "entry1") is True
    assert patched_store.saves == [None]
