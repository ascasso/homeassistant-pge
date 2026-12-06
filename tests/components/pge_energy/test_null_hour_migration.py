"""One-time null-hour record for days an older version completed hourly (fork issue 170)."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.pge_energy import coordinator as coordinator_mod
from custom_components.pge_energy import statistics as stats_mod
from custom_components.pge_energy.const import (
    COARSE_TIER_DAILY,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    DOMAIN,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.statistics import (
    NULL_HOURS_MIGRATION_READ_DAYS,
    _reconcile_coarse_fine_rows,
    async_migrate_null_hours,
)
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import local_day_bounds

pytestmark = pytest.mark.asyncio

ACCOUNT_KEY = "keykeykeykeykeyk"
KWH_ID = f"{DOMAIN}:{ACCOUNT_KEY}{STATISTIC_ID_SUFFIX_CONSUMPTION}"
TODAY = date(2026, 12, 5)
DAY = date(2025, 12, 17)
FALL_BACK = date(2025, 11, 2)


def _slots(day: date) -> list[datetime]:
    start, end = local_day_bounds(day)
    return [start + timedelta(hours=h) for h in range(int((end - start).total_seconds() // 3600))]


def _hourly_day(day: date, missing: tuple[int, ...], *, midnight: float = 12.5) -> dict[datetime, float]:
    """Stored rows of a day completed hourly: no row at ``missing``, a real 12.5 kWh midnight hour."""
    return {slot: (midnight if hour == 0 else 1.25) for hour, slot in enumerate(_slots(day)) if hour not in missing}


def _isos(day: date, hours: tuple[int, ...]) -> list[str]:
    slots = _slots(day)
    return sorted(slots[h].astimezone(UTC).isoformat() for h in hours)


def _store(*days: date, **kwargs) -> ImportStoreData:
    # ``from_dict`` without the flag: a Store an older version saved.
    data = {"account_key": ACCOUNT_KEY, "completed_local_dates": [d.isoformat() for d in days]}
    store = ImportStoreData.from_dict(data)
    for name, value in kwargs.items():
        setattr(store, name, value)
    return store


@pytest.fixture
def env(monkeypatch):
    """Recorder reads from a dict, honouring the read window; any statistics write fails the test."""
    rows: dict[datetime, float] = {}
    reads: list[tuple[datetime, datetime | None]] = []
    saves: list[bool] = []
    fail = {"count": 0}

    async def _get_map(hass, statistic_id, start, end=None):  # noqa: ARG001
        assert statistic_id == KWH_ID
        reads.append((start, end))
        if fail["count"]:
            fail["count"] -= 1
            raise RuntimeError("recorder down")
        return {s: {"state": v} for s, v in rows.items() if s >= start and (end is None or s < end)}

    async def _save(*, critical=True):
        saves.append(critical)

    def _no_write(*args, **kwargs):  # noqa: ARG001
        raise AssertionError("the migration must not write statistics")

    monkeypatch.setattr(stats_mod, "_async_get_stats_map", _get_map)
    monkeypatch.setattr(stats_mod, "today_local", lambda: TODAY)
    monkeypatch.setattr(stats_mod, "async_add_external_statistics", _no_write)
    return SimpleNamespace(rows=rows, reads=reads, saves=saves, save=_save, fail=fail)


async def _migrate(env, store: ImportStoreData) -> bool:
    return await async_migrate_null_hours(MagicMock(), ACCOUNT_KEY, store, save_store=env.save)


# --- Store field ---------------------------------------------------------------------


async def test_flag_is_false_for_an_older_stores_dict_and_true_for_a_new_store():
    assert ImportStoreData().null_hours_migration_done is True
    assert ImportStoreData.from_dict(None).null_hours_migration_done is True
    assert ImportStoreData.from_dict({"account_key": "k"}).null_hours_migration_done is False
    done = ImportStoreData(null_hours_migration_done=True).to_dict()
    assert ImportStoreData.from_dict(done).null_hours_migration_done is True


# --- What is recorded ----------------------------------------------------------------


async def test_missing_hours_of_a_completed_hourly_day_are_recorded(env, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.pge_energy.statistics")
    env.rows.update(_hourly_day(DAY, (2, 3, 4, 13, 14, 15)))
    store = _store(DAY)

    assert await _migrate(env, store) is True

    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2, 3, 4, 13, 14, 15))}
    assert store.null_hours_migration_done is True
    assert env.saves == [False]
    assert "1 of 1 completed day(s)" in caplog.text
    assert ACCOUNT_KEY[:8] not in caplog.text

    # Runs once: a second call reads nothing.
    env.reads.clear()
    assert await _migrate(env, store) is True
    assert env.reads == []


async def test_a_null_midnight_hour_is_recorded(env):
    """No row at midnight is a missing slot, not a stored zero."""
    env.rows.update(_hourly_day(DAY, (0, 1)))
    store = _store(DAY)
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (0, 1))}


async def test_a_day_with_every_hour_stored_gets_no_entry(env):
    env.rows.update(_hourly_day(DAY, ()))
    store = _store(DAY)
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {}
    assert store.null_hours_migration_done is True


async def test_a_coarse_listed_day_holding_a_total_gets_no_entry(env):
    slots = _slots(DAY)
    env.rows.update(dict.fromkeys(slots[1:20], 0.0))
    env.rows[slots[0]] = 30.0
    store = _store(DAY, coarse_kwh_dates={DAY.isoformat(): COARSE_TIER_DAILY})
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {}


async def test_a_coarse_listed_day_with_hourly_rows_and_missing_hours_gets_an_entry(env):
    """A stale entry (failed write-ahead, lost save) beside hourly rows protects nothing by itself."""
    env.rows.update(_hourly_day(DAY, (2, 3)))
    store = _store(DAY, coarse_kwh_dates={DAY.isoformat(): COARSE_TIER_DAILY})
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2, 3))}


async def test_a_completed_hourly_day_with_a_stale_coarse_entry_is_still_protected(env):
    """Review finding: the reconcile decides on the stored rows and the null-hour record, not the coarse entry."""
    env.rows.update(_hourly_day(DAY, (2,)))
    store = _store(DAY, coarse_kwh_dates={DAY.isoformat(): COARSE_TIER_DAILY})
    assert await _migrate(env, store) is True

    midnight = _slots(DAY)[0]
    null_hours = {datetime.fromisoformat(raw) for raw in store.hourly_null_hours.get(DAY.isoformat(), ())}
    overlay = {midnight: 30.0}
    result = _reconcile_coarse_fine_rows(
        {start: {"state": state} for start, state in env.rows.items()},
        overlay,
        coarse_starts={midnight: COARSE_TIER_DAILY},
        record=dict(store.coarse_kwh_dates),
        null_hours=null_hours,
    )
    assert result.rejected == (DAY.isoformat(),)
    assert overlay == {}


async def test_a_stored_zero_midnight_row_is_not_taken_for_null_hours(env):
    """A zero DAILY total over a partial day writes 0.0 on midnight and is not recorded (fork issue 183)."""
    env.rows.update(_hourly_day(DAY, (14, 15, 16, 17, 18, 19, 20, 21, 22, 23), midnight=0.0))
    store = _store(DAY)
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {}


@pytest.mark.parametrize("shape", ["no_rows", "total_with_zeroed_hours", "lone_total"])
async def test_a_day_with_fewer_than_two_non_zero_rows_is_not_recorded(env, shape):
    slots = _slots(DAY)
    if shape == "total_with_zeroed_hours":
        env.rows.update(dict.fromkeys(slots[1:20], 0.0))
        env.rows[slots[0]] = 30.0
    elif shape == "lone_total":
        env.rows[slots[0]] = 30.0
    store = _store(DAY)
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {}


async def test_a_day_not_completed_is_not_read(env):
    env.rows.update(_hourly_day(DAY, (2,)))
    store = _store()
    store.failed_local_dates = [DAY.isoformat()]
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {}
    assert env.reads == []


async def test_an_existing_entry_is_left_alone(env):
    env.rows.update(_hourly_day(DAY, (2, 3)))
    existing = _isos(DAY, (2,))
    store = _store(DAY, hourly_null_hours={DAY.isoformat(): existing})
    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {DAY.isoformat(): existing}
    assert env.reads == []


@pytest.mark.parametrize(("missing", "expected"), [((2,), ()), ((2, 5), (5,))])
async def test_the_second_fall_back_hour_is_left_out(env, missing, expected):
    """It is exempt without a record (fork issue 19); other missing hours are still recorded."""
    slots = _slots(FALL_BACK)
    assert len(slots) == 25
    assert slots[2] == datetime(2025, 11, 2, 9, tzinfo=UTC)
    env.rows.update(_hourly_day(FALL_BACK, missing))
    store = _store(FALL_BACK)
    assert await _migrate(env, store) is True
    if expected:
        assert store.hourly_null_hours == {FALL_BACK.isoformat(): _isos(FALL_BACK, expected)}
    else:
        assert store.hourly_null_hours == {}


async def test_today_and_malformed_dates_are_no_candidates(env):
    store = _store(TODAY)
    store.completed_local_dates.append("not-a-date")
    assert await _migrate(env, store) is True
    assert env.reads == []


async def test_candidates_are_read_in_windows(env):
    early = [date(2025, 1, 1) + timedelta(days=i) for i in range(0, NULL_HOURS_MIGRATION_READ_DAYS + 5, 5)]
    late = date(2025, 11, 20)
    for day in [*early, late]:
        env.rows.update(_hourly_day(day, (7,)))
    store = _store(*early, late)

    assert await _migrate(env, store) is True

    assert len(store.hourly_null_hours) == len(early) + 1
    assert len(env.reads) == 3
    for start, end in env.reads:
        assert end is not None
        assert end - start <= timedelta(days=NULL_HOURS_MIGRATION_READ_DAYS, hours=1)


# --- Read failure, retry, coordinator wiring -----------------------------------------


async def test_a_read_failure_leaves_the_flag_unset_and_the_next_call_retries(env, caplog):
    caplog.set_level(logging.WARNING, logger="custom_components.pge_energy.statistics")
    env.rows.update(_hourly_day(DAY, (2,)))
    env.fail["count"] = 1
    store = _store(DAY)

    assert await _migrate(env, store) is False
    assert store.null_hours_migration_done is False
    assert store.hourly_null_hours == {}
    assert env.saves == []
    assert "Null-hour record migration read failed" in caplog.text

    assert await _migrate(env, store) is True
    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2,))}


def _coordinator(store: ImportStoreData) -> PGECoordinator:
    hass = MagicMock()
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {CONF_ACCOUNT_ID: "acct", CONF_ACCOUNT_KEY: ACCOUNT_KEY}
    entry.options = {}
    auth = MagicMock()
    auth.account_key = ACCOUNT_KEY
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = store
    coord.async_update_listeners = MagicMock()
    return coord


async def test_start_runs_it_under_the_import_lock_and_retries_next_start(env, monkeypatch):
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())
    env.rows.update(_hourly_day(DAY, (2,)))
    store = _store(DAY)
    coord = _coordinator(store)
    locked: list[bool] = []
    real = stats_mod.async_migrate_null_hours

    async def _migrate_spy(*args, **kwargs):
        locked.append(coord.import_lock.locked())
        return await real(*args, **kwargs)

    monkeypatch.setattr(coordinator_mod, "async_migrate_null_hours", _migrate_spy)
    env.fail["count"] = 1

    await coord.async_migrate_null_hours_if_needed()  # first start: the read fails
    assert store.null_hours_migration_done is False

    await coord.async_migrate_null_hours_if_needed()  # next start
    assert store.null_hours_migration_done is True
    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2,))}
    assert locked == [True, True]


async def test_it_does_not_wait_for_the_coarse_record(env, monkeypatch):
    """A failed coarse migration must not also block this one (and, with it, every reset)."""
    env.rows.update(_hourly_day(DAY, (2,)))
    store = _store(DAY)
    assert store.coarse_provenance_migration_done is False
    coord = _coordinator(store)
    coarse = AsyncMock(return_value=False)
    monkeypatch.setattr(coordinator_mod, "async_migrate_coarse_provenance", coarse)
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())

    async with coord.import_lock:
        assert await coord.async_null_hours_ready_locked() is True
    coarse.assert_not_awaited()
    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2,))}


async def test_a_reset_runs_the_migration_before_clearing_completed_days(env, monkeypatch):
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())
    env.rows.update(_hourly_day(DAY, (2, 3)))
    store = _store(DAY, coarse_provenance_migration_done=True)
    coord = _coordinator(store)

    await coord.async_reset_checkpoint()

    assert store.completed_local_dates == []
    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2, 3))}
    assert store.null_hours_migration_done is True


async def test_a_reset_is_refused_while_the_migration_fails_and_runs_once_it_works(env, monkeypatch):
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())
    env.rows.update(_hourly_day(DAY, (2,)))
    env.fail["count"] = 1
    store = _store(DAY, coarse_provenance_migration_done=True, target_start="2025-01-01")
    coord = _coordinator(store)

    with pytest.raises(UpdateFailed, match="Import checkpoint not reset.*recorder read failed.*Try again later"):
        await coord.async_reset_checkpoint()

    # Nothing was cleared, so the migration still has its input.
    assert store.completed_local_dates == [DAY.isoformat()]
    assert store.target_start == "2025-01-01"
    assert store.null_hours_migration_done is False
    assert not coord._backfill_reserved

    await coord.async_reset_checkpoint()  # the recorder answers again

    assert store.null_hours_migration_done is True
    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2,))}
    assert store.completed_local_dates == []
    assert store.target_start is None


async def test_reset_during_a_read_failure_does_not_drop_old_days_from_the_migration(env, monkeypatch):
    """Review finding: a reset that cleared the completed days left the migration nothing to read.

    The next attempt then found no candidate, set the flag with nothing
    recorded, and the backfill after the reset zeroed the day's hours.
    """
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())
    env.rows.update(_hourly_day(DAY, (2,)))
    store = _store(DAY, coarse_provenance_migration_done=True)
    coord = _coordinator(store)
    env.fail["count"] = 1

    with pytest.raises(UpdateFailed):
        await coord.async_reset_checkpoint()
    # Recorder healthy again: the next import with DAILY rows retries the migration.
    async with coord.import_lock:
        assert await coord.async_null_hours_ready_locked() is True

    assert store.hourly_null_hours == {DAY.isoformat(): _isos(DAY, (2,))}
