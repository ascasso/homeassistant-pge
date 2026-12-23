"""Store record of parked DAILY/MONTHLY totals: persistence, write-ahead, migration (issue 45)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.pge_energy import _async_post_setup_body, backfill
from custom_components.pge_energy import statistics as stats_mod
from custom_components.pge_energy.const import (
    COARSE_TIER_DAILY,
    COARSE_TIER_MONTHLY,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    DOMAIN,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
)
from custom_components.pge_energy.coordinator import PGECoordinator, clear_refresh_admission
from custom_components.pge_energy.models import UsageInterval, UsageResolution, UsageResponse
from custom_components.pge_energy.statistics import (
    CoarseReconcile,
    ImportBaselineResult,
    async_migrate_coarse_provenance,
    stage_coarse_totals,
)
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import local_day_bounds, today_local
from tests.loaded_entries import add_loaded_entry
from tests.save_store import bind_save

ACCOUNT_KEY = "keykeykeykeykeyk"
TODAY = date(2026, 12, 3)


def _interval(start: datetime, resolution: UsageResolution, kwh: str, amount: str | None = "1.00") -> UsageInterval:
    span = {
        UsageResolution.HOURLY: timedelta(hours=1),
        UsageResolution.DAILY: timedelta(days=1),
        UsageResolution.MONTHLY: timedelta(days=30),
    }[resolution]
    return UsageInterval(
        account_key=ACCOUNT_KEY,
        resolution=resolution,
        start=start,
        end=start + span,
        kwh=Decimal(kwh),
        amount=Decimal(amount) if amount is not None else None,
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


def _midnight(day: date) -> datetime:
    return local_day_bounds(day)[0]


def _slots(day: date) -> list[datetime]:
    start, end = local_day_bounds(day)
    return [start + timedelta(hours=h) for h in range(int((end - start).total_seconds() // 3600))]


# --- Store fields ---------------------------------------------------------------------


def test_store_round_trips_the_record():
    store = ImportStoreData(
        account_key="k",
        coarse_kwh_dates={"2026-11-20": COARSE_TIER_DAILY},
        coarse_cost_dates={"2026-09-01": COARSE_TIER_MONTHLY},
        coarse_provenance_migration_done=True,
    )
    loaded = ImportStoreData.from_dict(store.to_dict())
    assert loaded.coarse_kwh_dates == {"2026-11-20": COARSE_TIER_DAILY}
    assert loaded.coarse_cost_dates == {"2026-09-01": COARSE_TIER_MONTHLY}
    assert loaded.coarse_provenance_migration_done is True


def test_store_payload_from_before_the_record_loads_empty_and_unmigrated():
    payload = ImportStoreData(account_key="k").to_dict()
    for key in ("coarse_kwh_dates", "coarse_cost_dates", "coarse_provenance_migration_done"):
        payload.pop(key)
    loaded = ImportStoreData.from_dict(payload)
    assert loaded.coarse_kwh_dates == {}
    assert loaded.coarse_cost_dates == {}
    assert loaded.coarse_provenance_migration_done is False


def test_store_drops_malformed_record_entries():
    payload = ImportStoreData(account_key="k").to_dict()
    payload["coarse_kwh_dates"] = {"2026-11-20": "daily", "2026-11-21": "hourly", "2026-11-22": None}
    payload["coarse_cost_dates"] = ["2026-11-20"]
    loaded = ImportStoreData.from_dict(payload)
    assert loaded.coarse_kwh_dates == {"2026-11-20": COARSE_TIER_DAILY}
    assert loaded.coarse_cost_dates == {}


# --- Write-ahead staging --------------------------------------------------------------


def test_stage_lists_non_zero_totals_by_tier_and_undo_restores_the_record():
    daily_day = date(2026, 11, 20)
    zero_day = date(2026, 11, 21)
    monthly_day = date(2026, 9, 1)
    store = ImportStoreData(
        account_key="k",
        coarse_kwh_dates={daily_day.isoformat(): COARSE_TIER_MONTHLY, "2026-01-05": COARSE_TIER_DAILY},
    )
    intervals = [
        _interval(_midnight(daily_day), UsageResolution.DAILY, "30.0", "4.10"),
        _interval(_midnight(zero_day), UsageResolution.DAILY, "0", "0"),
        _interval(_midnight(monthly_day), UsageResolution.MONTHLY, "648.0", None),
        _interval(_slots(date(2026, 11, 22))[0], UsageResolution.HOURLY, "15.0", "3.50"),
    ]

    stage = stage_coarse_totals(store, intervals, include_cost=True)

    assert store.coarse_kwh_dates == {
        "2026-01-05": COARSE_TIER_DAILY,
        daily_day.isoformat(): COARSE_TIER_DAILY,
        monthly_day.isoformat(): COARSE_TIER_MONTHLY,
    }
    # The MONTHLY row has no amount, so no cost total is parked for it.
    assert store.coarse_cost_dates == {daily_day.isoformat(): COARSE_TIER_DAILY}

    stage.undo(store)
    assert store.coarse_kwh_dates == {
        daily_day.isoformat(): COARSE_TIER_MONTHLY,
        "2026-01-05": COARSE_TIER_DAILY,
    }
    assert store.coarse_cost_dates == {}


def test_stage_skips_cost_when_cost_import_is_off():
    store = ImportStoreData(account_key="k")
    stage_coarse_totals(
        store,
        [_interval(_midnight(date(2026, 11, 20)), UsageResolution.DAILY, "30.0", "4.10")],
        include_cost=False,
    )
    assert store.coarse_kwh_dates == {"2026-11-20": COARSE_TIER_DAILY}
    assert store.coarse_cost_dates == {}


class _FakeHass:
    def __init__(self) -> None:
        self.is_stopping = False

    def async_create_background_task(self, target, *, name=None, eager_start=False):  # noqa: ARG002
        return asyncio.get_running_loop().create_task(target)


def _batch_coordinator(store: ImportStoreData) -> SimpleNamespace:
    return SimpleNamespace(
        retired=False,
        _is_stale_backfill_generation=lambda: False,
        import_store=store,
        import_lock=asyncio.Lock(),
        account_key="acct",
        account_id="aid",
        entry=SimpleNamespace(options={}, data={}),
        async_refresh_lifetime_totals=AsyncMock(),
    )


async def test_batch_record_lands_in_the_durable_pre_import_save(monkeypatch):
    """The record of a DAILY total is on disk with dirty_from before the recorder write."""
    day = date(2026, 11, 20)
    store = ImportStoreData(account_key="k", coarse_provenance_migration_done=True)
    coord = _batch_coordinator(store)
    events: list[tuple[str, dict]] = []

    async def _record_save(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        events.append(("durable" if critical else "debounced", data.to_dict()))

    async def _record_import(*args, coarse_record=None, **kwargs):  # noqa: ARG001
        events.append(("import", {}))
        assert coarse_record is store
        return ImportBaselineResult(1)

    bind_save(coord, _record_save)
    monkeypatch.setattr(backfill, "async_import_with_baseline", _record_import)

    result = await backfill._async_import_batch(
        _FakeHass(), "entry1", coord, [_interval(_midnight(day), UsageResolution.DAILY, "30.0", "4.10")]
    )

    assert result == backfill.BATCH_OK
    assert [kind for kind, _ in events] == ["durable", "import", "debounced"]
    durable = events[0][1]
    assert durable["dirty_from"] is not None
    assert durable["coarse_kwh_dates"] == {day.isoformat(): COARSE_TIER_DAILY}
    assert durable["coarse_cost_dates"] == {day.isoformat(): COARSE_TIER_DAILY}


@pytest.mark.parametrize("kept", [True, False])
async def test_batch_puts_back_the_record_of_a_kept_day_before_the_post_import_save(monkeypatch, kept):
    """A MONTHLY total kept out of a month leaves the 1st's prior entry in the record."""
    first = date(2026, 9, 1).isoformat()
    store = ImportStoreData(
        account_key="k",
        coarse_kwh_dates={first: COARSE_TIER_DAILY},
        coarse_cost_dates={first: COARSE_TIER_DAILY},
        coarse_provenance_migration_done=True,
    )
    coord = _batch_coordinator(store)
    saves: list[tuple[bool, dict]] = []

    async def _record_save(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        saves.append((critical, data.to_dict()))

    outcome = CoarseReconcile(kept=(first,)) if kept else CoarseReconcile()

    async def _record_import(*args, coarse_record=None, **kwargs):  # noqa: ARG001
        # The write-ahead is in the record while the import runs.
        assert coarse_record.coarse_kwh_dates == {first: COARSE_TIER_MONTHLY}
        return ImportBaselineResult(1, coarse_kwh=outcome, coarse_cost=outcome)

    bind_save(coord, _record_save)
    monkeypatch.setattr(backfill, "async_import_with_baseline", _record_import)

    result = await backfill._async_import_batch(
        _FakeHass(),
        "entry1",
        coord,
        [_interval(_midnight(date(2026, 9, 1)), UsageResolution.MONTHLY, "600.0", "80.00")],
    )

    assert result == backfill.BATCH_OK
    expected = COARSE_TIER_DAILY if kept else COARSE_TIER_MONTHLY
    assert store.coarse_kwh_dates == {first: expected}
    assert store.coarse_cost_dates == {first: expected}
    post_import = saves[-1]
    assert post_import[0] is False
    assert post_import[1]["coarse_kwh_dates"] == {first: expected}
    assert post_import[1]["coarse_cost_dates"] == {first: expected}


async def test_deferred_batch_takes_back_its_staged_record(monkeypatch):
    day = date(2026, 11, 20)
    store = ImportStoreData(
        account_key="k",
        coarse_kwh_dates={"2026-01-05": COARSE_TIER_DAILY},
        coarse_provenance_migration_done=True,
    )
    coord = _batch_coordinator(store)

    async def _timeout_save(*args, **kwargs):  # noqa: ARG001
        raise TimeoutError

    record_import = AsyncMock()
    bind_save(coord, _timeout_save)
    monkeypatch.setattr(backfill, "async_import_with_baseline", record_import)

    result = await backfill._async_import_batch(
        _FakeHass(), "entry1", coord, [_interval(_midnight(day), UsageResolution.DAILY, "30.0", "4.10")]
    )

    assert result == backfill.BATCH_DEFERRED
    record_import.assert_not_awaited()
    assert store.dirty_from is None
    assert store.coarse_kwh_dates == {"2026-01-05": COARSE_TIER_DAILY}
    assert store.coarse_cost_dates == {}


# --- One-time migration ---------------------------------------------------------------


def _rows(values: dict[datetime, float]) -> dict[datetime, dict[str, float]]:
    return {start: {"state": value} for start, value in values.items()}


@pytest.fixture
def migration_env(monkeypatch):
    """Recorder reads from dicts; any statistics write fails the test."""
    maps: dict[str, dict[datetime, dict[str, float]]] = {}
    reads: list[str] = []
    saves: list[bool] = []

    async def _get_map(hass, statistic_id, start, end=None):  # noqa: ARG001
        reads.append(statistic_id)
        return maps.get(statistic_id, {})

    async def _save(*, critical=True):
        saves.append(critical)

    def _no_write(*args, **kwargs):  # noqa: ARG001
        raise AssertionError("the migration must not write statistics")

    monkeypatch.setattr(stats_mod, "_async_get_stats_map", _get_map)
    monkeypatch.setattr(stats_mod, "today_local", lambda: TODAY)
    monkeypatch.setattr(stats_mod, "async_add_external_statistics", _no_write)
    return SimpleNamespace(
        maps=maps,
        reads=reads,
        saves=saves,
        save=_save,
        kwh_id=f"{DOMAIN}:{ACCOUNT_KEY}{STATISTIC_ID_SUFFIX_CONSUMPTION}",
        cost_id=f"{DOMAIN}:{ACCOUNT_KEY}{STATISTIC_ID_SUFFIX_COST}",
    )


async def test_migration_builds_the_record_and_reopens_damaged_days(migration_env, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.pge_energy.statistics")
    damaged = date(2026, 11, 10)
    total_day = date(2026, 11, 11)
    open_day = date(2026, 11, 12)
    hourly = date(2026, 11, 13)
    month_first = date(2026, 9, 1)

    kwh: dict[datetime, float] = {}
    kwh.update(dict.fromkeys(_slots(damaged), 0.0))
    kwh[_midnight(damaged)] = 20.0
    kwh[_midnight(total_day)] = 25.0
    kwh[_midnight(open_day)] = 13.0
    kwh.update(dict.fromkeys(_slots(hourly), 1.0))
    kwh[_midnight(hourly)] = 60.0
    kwh[_midnight(month_first)] = 648.0
    cost = {_midnight(damaged): 3.5, _slots(damaged)[4]: 0.0}
    migration_env.maps[migration_env.kwh_id] = _rows(kwh)
    migration_env.maps[migration_env.cost_id] = _rows(cost)

    completed = [
        month_first.isoformat(),
        damaged.isoformat(),
        total_day.isoformat(),
        hourly.isoformat(),
        "2026-11-14",
    ]
    store = ImportStoreData(account_key=ACCOUNT_KEY, completed_local_dates=list(completed))

    assert await async_migrate_coarse_provenance(MagicMock(), ACCOUNT_KEY, store, save_store=migration_env.save) is True

    assert store.coarse_kwh_dates == {
        damaged.isoformat(): COARSE_TIER_DAILY,
        total_day.isoformat(): COARSE_TIER_DAILY,
        month_first.isoformat(): COARSE_TIER_MONTHLY,
    }
    assert store.coarse_cost_dates == {damaged.isoformat(): COARSE_TIER_DAILY}
    # Only the damaged day is downloaded again; the open day was never completed.
    assert store.completed_local_dates == [
        month_first.isoformat(),
        total_day.isoformat(),
        hourly.isoformat(),
        "2026-11-14",
    ]
    assert store.coarse_provenance_migration_done is True
    assert migration_env.saves == [False]
    assert "1 day(s) hold one midnight value" in caplog.text
    assert "2026-11-10 .. 2026-11-10" in caplog.text
    assert "3 kWh and 1 cost day total(s)" in caplog.text

    # Runs once: a second start reads nothing.
    migration_env.reads.clear()
    assert await async_migrate_coarse_provenance(MagicMock(), ACCOUNT_KEY, store, save_store=migration_env.save) is True
    assert migration_env.reads == []


async def test_migration_keeps_existing_record_entries(migration_env):
    day = date(2026, 11, 11)
    migration_env.maps[migration_env.kwh_id] = _rows({_midnight(day): 300.0, _midnight(date(2026, 11, 12)): 1.0})
    store = ImportStoreData(
        account_key=ACCOUNT_KEY,
        completed_local_dates=[day.isoformat()],
        coarse_kwh_dates={day.isoformat(): COARSE_TIER_MONTHLY},
    )
    await async_migrate_coarse_provenance(MagicMock(), ACCOUNT_KEY, store, include_cost=False)
    assert store.coarse_kwh_dates == {day.isoformat(): COARSE_TIER_MONTHLY}


async def test_migration_records_cost_totals_even_with_cost_import_off(migration_env):
    """Turning cost on later must still find its parked totals; only kWh reopens days."""
    kwh_day = date(2026, 11, 10)
    cost_day = date(2026, 11, 11)
    migration_env.maps[migration_env.kwh_id] = _rows({_midnight(kwh_day): 20.0, _slots(kwh_day)[3]: 0.0})
    migration_env.maps[migration_env.cost_id] = _rows({_midnight(cost_day): 3.5, _slots(cost_day)[3]: 0.0})
    store = ImportStoreData(
        account_key=ACCOUNT_KEY,
        completed_local_dates=[kwh_day.isoformat(), cost_day.isoformat()],
    )
    await async_migrate_coarse_provenance(MagicMock(), ACCOUNT_KEY, store, include_cost=False)
    assert migration_env.reads == [migration_env.kwh_id, migration_env.cost_id]
    assert store.coarse_kwh_dates == {kwh_day.isoformat(): COARSE_TIER_DAILY}
    assert store.coarse_cost_dates == {cost_day.isoformat(): COARSE_TIER_DAILY}
    assert store.completed_local_dates == [cost_day.isoformat()]


async def test_migration_on_clean_hourly_history_changes_nothing(migration_env, caplog):
    caplog.set_level(logging.WARNING, logger="custom_components.pge_energy.statistics")
    kwh: dict[datetime, float] = {}
    for offset in range(1, 4):
        kwh.update(dict.fromkeys(_slots(TODAY - timedelta(days=offset)), 1.0))
        kwh[_midnight(TODAY - timedelta(days=offset))] = 15.0
    migration_env.maps[migration_env.kwh_id] = _rows(kwh)
    completed = [(TODAY - timedelta(days=offset)).isoformat() for offset in range(1, 4)]
    store = ImportStoreData(account_key=ACCOUNT_KEY, completed_local_dates=list(completed))

    await async_migrate_coarse_provenance(MagicMock(), ACCOUNT_KEY, store)

    assert store.coarse_kwh_dates == {}
    assert store.completed_local_dates == completed
    assert "marked incomplete" not in caplog.text


async def test_migration_read_failure_retries_at_the_next_start(migration_env, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="custom_components.pge_energy.statistics")

    async def _fail(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("recorder down")

    monkeypatch.setattr(stats_mod, "_async_get_stats_map", _fail)
    store = ImportStoreData(account_key=ACCOUNT_KEY, completed_local_dates=["2026-11-10"])

    assert (
        await async_migrate_coarse_provenance(MagicMock(), ACCOUNT_KEY, store, save_store=migration_env.save) is False
    )
    assert store.coarse_provenance_migration_done is False
    assert store.completed_local_dates == ["2026-11-10"]
    assert migration_env.saves == []
    assert "migration read failed" in caplog.text


# --- Coordinator and setup wiring -----------------------------------------------------


def _make_coordinator(entry_id: str = "entry1") -> PGECoordinator:
    hass = MagicMock()
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.data = {CONF_ACCOUNT_ID: "acct", CONF_ACCOUNT_KEY: ACCOUNT_KEY, "correction_window": 1}
    auth = MagicMock()
    auth.account_key = ACCOUNT_KEY
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = ImportStoreData(account_key=ACCOUNT_KEY)
    return coord


async def test_coordinator_runs_the_migration_on_its_live_store_under_the_import_lock():
    coord = _make_coordinator()
    seen: list[tuple[bool, ImportStoreData]] = []

    async def _migrate(hass, account_key, store, *, include_cost, save_store):  # noqa: ARG001
        seen.append((coord.import_lock.locked(), store))
        store.coarse_provenance_migration_done = True
        return True

    with patch("custom_components.pge_energy.coordinator.async_migrate_coarse_provenance", _migrate):
        await coord.async_migrate_coarse_provenance_if_needed()
        await coord.async_migrate_coarse_provenance_if_needed()

    assert seen == [(True, coord.import_store)]


async def test_coordinator_migration_error_does_not_stop_setup(caplog):
    caplog.set_level(logging.ERROR, logger="custom_components.pge_energy.coordinator")
    coord = _make_coordinator()
    with patch(
        "custom_components.pge_energy.coordinator.async_migrate_coarse_provenance",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await coord.async_migrate_coarse_provenance_if_needed()
    assert "Coarse-total record migration failed" in caplog.text
    assert coord.import_store.coarse_provenance_migration_done is False


async def test_checkpoint_reset_keeps_the_record():
    coord = _make_coordinator()
    coord._import_store = ImportStoreData(
        account_key=ACCOUNT_KEY,
        completed_local_dates=["2026-11-10"],
        coarse_kwh_dates={"2026-11-11": COARSE_TIER_DAILY},
        coarse_cost_dates={"2026-09-01": COARSE_TIER_MONTHLY},
        coarse_provenance_migration_done=True,
    )
    with patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()):
        await coord.async_reset_checkpoint()
    store = coord.import_store
    assert store.completed_local_dates == []
    assert store.coarse_kwh_dates == {"2026-11-11": COARSE_TIER_DAILY}
    assert store.coarse_cost_dates == {"2026-09-01": COARSE_TIER_MONTHLY}
    assert store.coarse_provenance_migration_done is True


def _store_before_the_migration(day: date, **extra) -> ImportStoreData:
    """A Store as an older version left it: the coarse migration has not run yet."""
    return ImportStoreData.from_dict(
        {
            "account_key": ACCOUNT_KEY,
            "completed_local_dates": [day.isoformat()],
            "coarse_provenance_migration_done": False,
            "null_hours_migration_done": True,
            **extra,
        }
    )


async def test_checkpoint_reset_builds_the_record_before_it_clears_the_completed_days(migration_env):
    """Review finding on fork issue 170: a reset cleared the evidence the coarse migration needs.

    The migration takes a lone midnight value for a DAILY total only on a
    completed day. A reset made before the migration had run (its start read
    failed) cleared those days first, so the total went unrecorded, and
    partial hours imported later would land on top of it.
    """
    day = date(2025, 6, 10)
    migration_env.maps[migration_env.kwh_id] = _rows({_midnight(day): 30.0})  # a lone DAILY total
    coord = _make_coordinator()
    coord._import_store = _store_before_the_migration(day)

    with patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()):
        await coord.async_reset_checkpoint()

    store = coord.import_store
    assert store.coarse_kwh_dates == {day.isoformat(): COARSE_TIER_DAILY}
    assert store.coarse_provenance_migration_done is True
    assert store.completed_local_dates == []


async def test_checkpoint_reset_is_refused_while_the_record_cannot_be_built(migration_env, monkeypatch):
    day = date(2025, 6, 10)
    migration_env.maps[migration_env.kwh_id] = _rows({_midnight(day): 30.0})
    healthy_read = stats_mod._async_get_stats_map
    failures = {"left": 1}

    async def _flaky_read(*args, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("recorder down")
        return await healthy_read(*args, **kwargs)

    monkeypatch.setattr(stats_mod, "_async_get_stats_map", _flaky_read)
    coord = _make_coordinator()
    coord._import_store = _store_before_the_migration(day, target_start="2025-01-01")
    store = coord.import_store

    with patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()):
        with pytest.raises(
            UpdateFailed, match="Import checkpoint not reset.*DAILY and MONTHLY totals.*Try again later"
        ):
            await coord.async_reset_checkpoint()

        # Nothing was cleared, so the migration still has its input.
        assert store.completed_local_dates == [day.isoformat()]
        assert store.target_start == "2025-01-01"
        assert store.coarse_provenance_migration_done is False
        assert not coord._backfill_reserved

        await coord.async_reset_checkpoint()  # the recorder answers again

    assert store.coarse_kwh_dates == {day.isoformat(): COARSE_TIER_DAILY}
    assert store.completed_local_dates == []
    assert store.target_start is None


async def test_setup_builds_the_record_before_the_first_poll_and_the_auto_backfill():
    order: list[str] = []
    hass = MagicMock()
    hass.data = {}
    coord = _make_coordinator("entry-order")
    coord.hass = hass

    def _step(name: str) -> AsyncMock:
        return AsyncMock(side_effect=lambda *args, **kwargs: order.append(name))

    coord.async_migrate_coarse_provenance_if_needed = _step("migrate")
    coord.async_migrate_null_hours_if_needed = _step("null_hours")
    coord.async_start_tod = AsyncMock()
    coord.async_start_ptr = AsyncMock()
    coord.async_refresh = _step("first_refresh")
    coord.async_repair_dirty_if_needed = AsyncMock()
    coord.async_refresh_lifetime_totals = AsyncMock()
    entry = MagicMock()
    entry.entry_id = "entry-order"
    add_loaded_entry(hass, coord, entry=entry)
    with (
        patch("custom_components.pge_energy.async_cleanup_orphaned_billing_entity_mirrors", AsyncMock()),
        patch("custom_components.pge_energy.async_clear_bill_avg_temp_entity_statistics", AsyncMock()),
        patch("custom_components.pge_energy.async_remove_bill_pdf_parse_artifacts", AsyncMock()),
        patch("custom_components.pge_energy.async_reopen_fall_back_days", _step("reopen_fall_back")),
        patch("custom_components.pge_energy.async_migrate_signed_usage_split", AsyncMock()),
        patch("custom_components.pge_energy._async_maybe_start_auto_backfill", _step("auto_backfill")),
    ):
        await _async_post_setup_body(hass, entry, coord)

    # The fall-back reopen (fork issue 19) needs the record and must run
    # before the auto backfill decides whether history is incomplete. The
    # null-hour migration (fork issue 170) needs the coarse record and must
    # read completed days before anything imports a DAILY total.
    assert order == ["migrate", "null_hours", "reopen_fall_back", "first_refresh", "auto_backfill"]


# --- No reconciling import before the record is built (review finding on PR 71) -------


@pytest.fixture
def flaky_recorder_read(monkeypatch):
    """The migration's recorder read fails until ``state.ok`` is set; reads return no rows."""
    state = SimpleNamespace(ok=False, reads=0)

    async def _get_map(hass, statistic_id, start, end=None):  # noqa: ARG001
        state.reads += 1
        if not state.ok:
            raise RuntimeError("recorder down")
        return {}

    monkeypatch.setattr(stats_mod, "_async_get_stats_map", _get_map)
    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock())
    return state


def _hourly_day(day: date) -> list[UsageInterval]:
    day_start, day_end = local_day_bounds(day)
    rows: list[UsageInterval] = []
    cursor = day_start
    while cursor < day_end:
        rows.append(_interval(cursor, UsageResolution.HOURLY, "1.0", "0.10"))
        cursor += timedelta(hours=1)
    return rows


def _make_poll_coordinator() -> PGECoordinator:
    coord = _make_coordinator()
    coord.auth_manager.password_rejected = False
    coord.auth_manager.password_mfa_required = False
    coord.auth_manager.cognito_rate_limit_remaining_seconds = MagicMock(return_value=0.0)
    coord.auth_manager.ensure_valid_token = AsyncMock(return_value="tok")

    async def _usage(start, end, resolution=UsageResolution.HOURLY):  # noqa: ARG001
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_hourly_day(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=_usage)
    coord.async_refresh_lifetime_totals = AsyncMock()
    return coord


async def test_poll_defers_the_import_until_the_record_is_built(flaky_recorder_read, caplog):
    caplog.set_level(logging.WARNING, logger="custom_components.pge_energy")
    coord = _make_poll_coordinator()
    yesterday = (today_local() - timedelta(days=1)).isoformat()
    record_import = AsyncMock(return_value=ImportBaselineResult(1))
    clear_refresh_admission("entry1")
    with (
        patch("custom_components.pge_energy.coordinator.async_import_with_baseline", record_import),
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()),
        patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
    ):
        data = await coord._async_update_data()

        # Read failed: nothing reaches the recorder, the sensors keep the fetched hours.
        record_import.assert_not_awaited()
        assert flaky_recorder_read.reads >= 1
        assert coord.import_store.coarse_provenance_migration_done is False
        assert data["stale"] is True
        assert data["intervals"]
        assert coord.recent_intervals
        assert coord.import_store.dirty_from is None
        assert yesterday not in coord.import_store.completed_local_dates
        assert "Statistics import deferred: coarse-total record not built yet" in caplog.text

        # The read works again: the next poll builds the record, then imports.
        flaky_recorder_read.ok = True
        clear_refresh_admission("entry1")
        data = await coord._async_update_data()

    record_import.assert_awaited_once()
    assert record_import.await_args.kwargs["coarse_record"] is coord.import_store
    assert coord.import_store.coarse_provenance_migration_done is True
    assert yesterday in coord.import_store.completed_local_dates
    assert data.get("stale") is not True
    clear_refresh_admission("entry1")


async def test_backfill_batch_defers_until_the_record_is_built(flaky_recorder_read, monkeypatch):
    day = date(2026, 11, 20)
    coord = _make_coordinator()
    coord.async_refresh_lifetime_totals = AsyncMock()
    store = coord.import_store
    saves: list[dict] = []

    async def _record_save(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        saves.append(data.to_dict())

    record_import = AsyncMock(return_value=ImportBaselineResult(1))
    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", _record_save)
    monkeypatch.setattr(backfill, "async_import_with_baseline", record_import)
    batch = [_interval(_midnight(day), UsageResolution.DAILY, "30.0", "4.10")]

    result = await backfill._async_import_batch(_FakeHass(), "entry1", coord, batch)

    assert result == backfill.BATCH_DEFERRED
    record_import.assert_not_awaited()
    assert saves == []  # no write-ahead save, no marker
    assert store.dirty_from is None
    assert store.coarse_kwh_dates == {}
    assert store.coarse_cost_dates == {}
    assert store.coarse_provenance_migration_done is False

    flaky_recorder_read.ok = True
    result = await backfill._async_import_batch(_FakeHass(), "entry1", coord, batch)

    assert result == backfill.BATCH_OK
    record_import.assert_awaited_once()
    assert store.coarse_provenance_migration_done is True
    assert store.coarse_kwh_dates == {day.isoformat(): COARSE_TIER_DAILY}
    assert store.dirty_from is None


async def test_failed_day_retry_defers_until_the_record_is_built(flaky_recorder_read, monkeypatch, caplog):
    import custom_components.pge_energy as pge_root

    caplog.set_level(logging.WARNING, logger="custom_components.pge_energy")
    day = date(2026, 11, 20)
    coord = _make_coordinator()
    store = coord.import_store
    store.failed_local_dates = [day.isoformat()]

    async def _fetch(coordinator, fetch_day):  # noqa: ARG001
        return fetch_day, _hourly_day(fetch_day)[:2]

    record_import = AsyncMock(return_value=ImportBaselineResult(1))
    monkeypatch.setattr(pge_root, "async_fetch_hourly_day", _fetch)
    monkeypatch.setattr(pge_root, "validate_hourly_day", lambda *a, **k: (True, ""))  # noqa: ARG005
    monkeypatch.setattr(pge_root, "async_import_with_baseline", record_import)
    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock())

    await pge_root._async_retry_failed_ranges(MagicMock(), coord)

    record_import.assert_not_awaited()
    assert store.failed_local_dates == [day.isoformat()]
    assert day.isoformat() not in store.completed_local_dates
    assert store.dirty_from is None
    assert "Retry of failed days deferred" in caplog.text

    flaky_recorder_read.ok = True
    await pge_root._async_retry_failed_ranges(MagicMock(), coord)

    record_import.assert_awaited_once()
    assert store.coarse_provenance_migration_done is True
    assert store.failed_local_dates == []


def test_record_dates_are_pacific_local_days():
    """A total parked at local midnight is keyed by that local date, not the UTC date."""
    day = date(2026, 11, 20)
    start = _midnight(day)
    assert start.astimezone(UTC).date() == day  # 08:00 UTC, same date
    late = datetime(2026, 11, 21, 7, 30, tzinfo=UTC)  # 23:30 Pacific on the 20th
    store = ImportStoreData(account_key="k")
    stage_coarse_totals(store, [_interval(late, UsageResolution.DAILY, "5.0", "0.70")], include_cost=False)
    assert store.coarse_kwh_dates == {day.isoformat(): COARSE_TIER_DAILY}


# --- Reopen of fall-back days that hold a DAILY total, at each start (fork issue 19) --


@pytest.fixture
def reopen_coordinator(monkeypatch):
    """A coordinator on default options, today 2026-12-03 (hourly window 2025-12-03 .. 2026-12-02)."""
    monkeypatch.setattr("custom_components.pge_energy.options.today_local", lambda: TODAY)
    saves: list[tuple[list[str], bool]] = []

    async def _save(_hass, _entry_id, data, *, critical=True):
        saves.append((list(data.completed_local_dates), critical))

    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", _save)
    coord = _make_coordinator()
    coord.entry.options = {}
    coord.saves = saves
    return coord


def _reopen_store(**kwargs) -> ImportStoreData:
    return ImportStoreData(
        account_key=ACCOUNT_KEY,
        completed_local_dates=[
            "2025-11-02",  # fall-back day, daily, outside the 365-day hourly window
            "2026-10-31",
            "2026-11-01",  # fall-back day, daily, inside the window
            "2026-11-02",  # ordinary day, daily
            "2026-11-03",
        ],
        coarse_kwh_dates={
            "2025-11-02": COARSE_TIER_DAILY,
            "2026-11-01": COARSE_TIER_DAILY,
            "2026-11-02": COARSE_TIER_DAILY,
        },
        **kwargs,
    )


async def test_reopen_takes_back_a_daily_fall_back_day_inside_the_window(reopen_coordinator, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.pge_energy.backfill")
    coord = reopen_coordinator
    coord._import_store = _reopen_store(coarse_provenance_migration_done=True)
    seen_lock: list[bool] = []
    real_save = coord.async_save_store

    async def _save(*, critical=True):
        seen_lock.append(coord.import_lock.locked())
        return await real_save(critical=critical)

    coord.async_save_store = _save
    await backfill.async_reopen_fall_back_days(coord)

    store = coord.import_store
    assert store.completed_local_dates == ["2025-11-02", "2026-10-31", "2026-11-02", "2026-11-03"]
    # The record stays: the reconcile needs it to recognize the parked total.
    assert store.coarse_kwh_dates["2026-11-01"] == COARSE_TIER_DAILY
    assert seen_lock == [True]
    assert coord.saves == [(store.completed_local_dates, False)]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1 and "2026-11-01" in infos[0]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    # Run again with nothing to reopen: no change, no save.
    await backfill.async_reopen_fall_back_days(coord)
    assert len(coord.saves) == 1

    # The day was parked again (no hourly import retired the record): the
    # next start reopens it again. There is no one-time flag.
    store.completed_local_dates.append("2026-11-01")
    await backfill.async_reopen_fall_back_days(coord)
    assert "2026-11-01" not in store.completed_local_dates
    assert len(coord.saves) == 2


async def test_reopen_leaves_monthly_unrecorded_and_ordinary_days(reopen_coordinator):
    coord = reopen_coordinator
    coord._import_store = ImportStoreData(
        account_key=ACCOUNT_KEY,
        completed_local_dates=["2026-11-01", "2026-11-02"],
        coarse_kwh_dates={"2026-11-01": COARSE_TIER_MONTHLY, "2026-11-02": COARSE_TIER_DAILY},
        coarse_provenance_migration_done=True,
    )
    await backfill.async_reopen_fall_back_days(coord)
    assert coord.import_store.completed_local_dates == ["2026-11-01", "2026-11-02"]

    # A complete fall-back day with no kWh record is real hourly detail (or a
    # zero total, which is not recorded).
    coord._import_store = ImportStoreData(
        account_key=ACCOUNT_KEY,
        completed_local_dates=["2026-11-01"],
        coarse_cost_dates={"2026-11-01": COARSE_TIER_DAILY},
        coarse_provenance_migration_done=True,
    )
    await backfill.async_reopen_fall_back_days(coord)
    assert coord.import_store.completed_local_dates == ["2026-11-01"]
    assert coord.saves == []


async def test_reopen_follows_the_hourly_backfill_days_option(reopen_coordinator):
    coord = reopen_coordinator
    coord.entry.options = {"hourly_backfill_days": 30}
    coord._import_store = _reopen_store(coarse_provenance_migration_done=True)
    await backfill.async_reopen_fall_back_days(coord)
    # 2026-11-01 is 32 days before yesterday: outside a 30-day hourly window.
    assert "2026-11-01" in coord.import_store.completed_local_dates
    assert coord.saves == []


async def test_reopen_waits_for_the_coarse_record(reopen_coordinator):
    coord = reopen_coordinator
    coord._import_store = _reopen_store()
    await backfill.async_reopen_fall_back_days(coord)
    assert "2026-11-01" in coord.import_store.completed_local_dates
    assert coord.saves == []

    coord.import_store.coarse_provenance_migration_done = True
    await backfill.async_reopen_fall_back_days(coord)
    assert "2026-11-01" not in coord.import_store.completed_local_dates


async def test_reopen_does_nothing_on_a_retired_coordinator(reopen_coordinator):
    coord = reopen_coordinator
    coord._import_store = _reopen_store(coarse_provenance_migration_done=True)
    coord._retired = True
    await backfill.async_reopen_fall_back_days(coord)
    assert "2026-11-01" in coord.import_store.completed_local_dates
    assert coord.saves == []


async def test_reopen_save_timeout_is_not_a_warning(reopen_coordinator, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.backfill")
    coord = reopen_coordinator
    coord._import_store = _reopen_store(coarse_provenance_migration_done=True)
    coord.async_save_store = AsyncMock(side_effect=TimeoutError)
    await backfill.async_reopen_fall_back_days(coord)
    assert "2026-11-01" not in coord.import_store.completed_local_dates
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_reopen_other_error_is_one_warning(reopen_coordinator, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.backfill")
    coord = reopen_coordinator
    coord._import_store = _reopen_store(coarse_provenance_migration_done=True)
    coord.async_save_store = AsyncMock(side_effect=RuntimeError("disk"))
    await backfill.async_reopen_fall_back_days(coord)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "Fall-back day reopen failed" in warnings[0]


def test_fall_back_days_to_reopen_needs_a_window():
    store = _reopen_store()
    assert backfill.fall_back_days_to_reopen(store, None) == []
    assert backfill.fall_back_days_to_reopen(store, (date(2025, 11, 1), date(2026, 11, 30))) == [
        "2025-11-02",
        "2026-11-01",
    ]
