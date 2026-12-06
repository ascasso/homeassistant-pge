"""The crash-recovery transaction shared by the poll, backfill batches and retries (fork issue 52)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from custom_components.pge_energy.import_transaction import ImportOutcome, async_import_locked
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.store import ImportStoreData
from tests.save_store import bind_save

pytestmark = pytest.mark.asyncio

START = datetime(2026, 11, 20, 8, tzinfo=UTC)  # Pacific midnight
DAY = "2026-11-20"
NEXT_DAY = "2026-11-21"


class _Coordinator:
    """The attributes the transaction reads, with switches for each gate."""

    def __init__(self) -> None:
        self.import_store = ImportStoreData(account_key="k", coarse_provenance_migration_done=True)
        self.import_lock = asyncio.Lock()
        self.account_key = "acct"
        self.account_id = "aid"
        self.retired = False
        self.stale = False
        self.record_ready = True
        self.null_hours_ready = True
        self.null_hours_calls = 0
        self.repairs: list[tuple[bool, str | None]] = []  # (lock held, marker in memory)

    def _is_stale_backfill_generation(self) -> bool:
        return self.stale

    async def async_coarse_record_ready_locked(self) -> bool:
        return self.record_ready

    async def async_null_hours_ready_locked(self) -> bool:
        assert self.import_lock.locked()
        self.null_hours_calls += 1
        if self.null_hours_ready:
            self.import_store.null_hours_migration_done = True
        return self.null_hours_ready

    async def async_repair_dirty_if_needed(self) -> None:
        self.repairs.append((self.import_lock.locked(), self.import_store.dirty_from))


class _Recorder:
    """Records each save (with a snapshot of the store) and each import."""

    def __init__(self, *, save_error: BaseException | None = None, import_error: Exception | None = None) -> None:
        self.saves: list[tuple[bool, dict[str, Any]]] = []
        self.imports = 0
        self.save_error = save_error
        self.import_error = import_error
        self.result = ImportBaselineResult(1)

    async def save(self, hass: Any, entry_id: str, data: ImportStoreData, *, critical: bool = True) -> bool | None:
        if critical and self.save_error is not None:
            raise self.save_error
        self.saves.append((critical, data.to_dict()))
        return None

    async def import_(self, hass: Any, account_key: str, intervals: list[UsageInterval], **kwargs: Any) -> Any:
        self.imports += 1
        if self.import_error is not None:
            raise self.import_error
        return self.result


def _interval(start: datetime, resolution: UsageResolution = UsageResolution.HOURLY) -> UsageInterval:
    return UsageInterval(
        account_key="acct",
        resolution=resolution,
        start=start,
        end=start + (timedelta(hours=1) if resolution is UsageResolution.HOURLY else timedelta(days=1)),
        kwh=Decimal("30.0"),
        amount=Decimal("4.10"),
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


async def _run(
    coord: _Coordinator,
    recorder: _Recorder,
    intervals: list[UsageInterval],
    complete_days: tuple[str, ...] = (),
) -> Any:
    bind_save(coord, recorder.save)
    return await async_import_locked(
        object(),
        "entry1",
        coord,
        intervals,
        include_cost=True,
        import_statistics=recorder.import_,
        complete_days=complete_days,
    )


@pytest.mark.parametrize(
    ("gate", "outcome"),
    [
        ("stale", ImportOutcome.DEFERRED),
        ("retired", ImportOutcome.DEFERRED),
        ("marker", ImportOutcome.RECOVERY_PENDING),
        ("record", ImportOutcome.RECORD_PENDING),
    ],
)
async def test_each_gate_defers_before_any_save_or_import(gate: str, outcome: ImportOutcome) -> None:
    coord = _Coordinator()
    retained = "2026-11-01T08:00:00+00:00"
    if gate == "stale":
        coord.stale = True
    elif gate == "retired":
        coord.retired = True
    elif gate == "marker":
        coord.import_store.dirty_from = retained
    else:
        coord.import_store.coarse_provenance_migration_done = False
        coord.record_ready = False
    recorder = _Recorder()

    attempt = await _run(coord, recorder, [_interval(START)], (DAY,))

    assert attempt.outcome is outcome
    assert attempt.result is None and attempt.error is None
    assert recorder.saves == [] and recorder.imports == 0
    assert coord.import_store.dirty_from == (retained if gate == "marker" else None)
    assert coord.import_store.completed_local_dates == []
    assert coord.repairs == []  # the caller decides whether to repair a retained marker


@pytest.mark.parametrize("failure", ["timeout", "discarded"])
async def test_failed_durable_save_clears_the_marker_and_undoes_the_stage(failure: str) -> None:
    coord = _Coordinator()
    store = coord.import_store
    store.coarse_kwh_dates = {DAY: "monthly"}
    recorder = _Recorder(save_error=TimeoutError() if failure == "timeout" else None)
    if failure == "discarded":

        async def _discard(hass: Any, entry_id: str, data: ImportStoreData, *, critical: bool = True) -> bool:
            recorder.saves.append((critical, data.to_dict()))
            return False

        recorder.save = _discard

    attempt = await _run(coord, recorder, [_interval(START, UsageResolution.DAILY)], (DAY,))

    assert attempt.outcome is ImportOutcome.DEFERRED
    assert recorder.imports == 0
    assert store.dirty_from is None
    # The write-ahead went back to what it was.
    assert store.coarse_kwh_dates == {DAY: "monthly"}
    assert store.coarse_cost_dates == {}
    assert store.completed_local_dates == []
    if failure == "discarded":
        # The attempted save carried the marker and the staged daily entry.
        assert [critical for critical, _ in recorder.saves] == [True]
        assert recorder.saves[0][1]["dirty_from"] == START.isoformat()
        assert recorder.saves[0][1]["coarse_kwh_dates"] == {DAY: "daily"}


async def test_import_exception_keeps_the_marker_and_repairs_after_the_lock() -> None:
    coord = _Coordinator()
    error = RuntimeError("recorder exploded mid-import")
    recorder = _Recorder(import_error=error)

    attempt = await _run(coord, recorder, [_interval(START, UsageResolution.DAILY)], (DAY,))

    assert attempt.outcome is ImportOutcome.FATAL
    assert attempt.error is error
    # The marker reached disk and nothing cleared it there or in memory.
    assert [(critical, payload["dirty_from"]) for critical, payload in recorder.saves] == [(True, START.isoformat())]
    assert coord.import_store.dirty_from == START.isoformat()
    assert coord.import_store.completed_local_dates == []
    # The repair ran once, on the retained marker, with the lock released.
    assert coord.repairs == [(False, START.isoformat())]


async def test_hourly_import_exception_saves_nothing_and_settles_no_day() -> None:
    """No marker for an all-HOURLY import: the days stay incomplete for the next import (fork issue 52)."""
    coord = _Coordinator()
    coord.import_store.failed_local_dates = [NEXT_DAY]
    error = RuntimeError("recorder exploded mid-import")
    recorder = _Recorder(import_error=error)
    intervals = [_interval(START), _interval(START + timedelta(days=1))]

    attempt = await _run(coord, recorder, intervals, (DAY, NEXT_DAY))

    assert attempt.outcome is ImportOutcome.FATAL
    assert attempt.error is error
    assert recorder.imports == 1
    assert recorder.saves == []
    assert coord.import_store.dirty_from is None
    assert coord.import_store.completed_local_dates == []
    assert coord.import_store.failed_local_dates == [NEXT_DAY]
    assert coord.import_store.last_imported_start is None
    # The post-lock repair call finds no marker (the real repair returns at once).
    assert coord.repairs == [(False, None)]


@pytest.mark.parametrize("resolution", [UsageResolution.DAILY, UsageResolution.HOURLY])
async def test_success_clears_the_marker_and_lands_days_and_bounds_in_one_save(resolution: UsageResolution) -> None:
    coord = _Coordinator()
    store = coord.import_store
    store.failed_local_dates = [DAY]
    store.completed_local_dates = [NEXT_DAY]
    recorder = _Recorder()
    # The next day's cost ack failed: it is failed again, not completed.
    recorder.result = ImportBaselineResult(2, cost_failed_days=(NEXT_DAY,))
    intervals = [_interval(START, resolution), _interval(START + timedelta(days=1), resolution)]
    hourly = resolution is UsageResolution.HOURLY

    attempt = await _run(coord, recorder, intervals, (DAY, NEXT_DAY))

    assert attempt.outcome is ImportOutcome.OK
    assert attempt.result is recorder.result
    assert store.dirty_from is None
    assert store.completed_local_dates == [DAY]
    assert store.failed_local_dates == [NEXT_DAY]
    assert store.last_imported_start == START.isoformat()
    assert store.last_imported_end == intervals[-1].end.isoformat()
    if hourly:
        # No durable pre-import save: one enqueued save holding everything.
        assert [critical for critical, _ in recorder.saves] == [False]
    else:
        # The coarse write-ahead: one durable pre-import save, then one
        # enqueued save holding everything.
        assert [critical for critical, _ in recorder.saves] == [True, False]
        marker = recorder.saves[0][1]
        assert marker["dirty_from"] == START.isoformat()
        assert marker["completed_local_dates"] == [NEXT_DAY]
        assert marker["coarse_kwh_dates"] == {DAY: "daily", NEXT_DAY: "daily"}
    settled = recorder.saves[-1][1]
    assert settled["dirty_from"] is None
    assert settled["completed_local_dates"] == [DAY]
    assert settled["failed_local_dates"] == [NEXT_DAY]
    assert settled["last_imported_end"] == store.last_imported_end
    assert coord.repairs == []


def _null_hour(start: datetime) -> UsageInterval:
    return UsageInterval(
        account_key="acct",
        resolution=UsageResolution.HOURLY,
        start=start,
        end=start + timedelta(hours=1),
        kwh=None,
        amount=None,
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


def _day_with_nulls(day_start: datetime, null_hours: set[int]) -> list[UsageInterval]:
    return [
        _null_hour(day_start + timedelta(hours=h)) if h in null_hours else _interval(day_start + timedelta(hours=h))
        for h in range(24)
    ]


async def test_null_hours_of_complete_days_are_recorded_even_when_a_cost_ack_failed() -> None:
    """Fork issue 170: the record is in memory before the day is settled, failed or not, in the one enqueued save."""
    coord = _Coordinator()
    store = coord.import_store
    recorder = _Recorder()
    # The cost ack of DAY failed after its consumption rows landed.
    recorder.result = ImportBaselineResult(48, cost_failed_days=(DAY,))
    next_start = START + timedelta(days=1)
    intervals = _day_with_nulls(START, {2, 3}) + _day_with_nulls(next_start, {5})

    # NEXT_DAY did not validate as complete (still being published): not recorded.
    attempt = await _run(coord, recorder, intervals, (DAY,))

    assert attempt.outcome is ImportOutcome.OK
    expected = {DAY: [(START + timedelta(hours=h)).isoformat() for h in (2, 3)]}
    assert store.hourly_null_hours == expected
    assert store.failed_local_dates == [DAY]
    # No durable save of its own: the record rides on the enqueued save.
    assert [critical for critical, _ in recorder.saves] == [False]
    assert recorder.saves[0][1]["hourly_null_hours"] == expected


async def test_null_hours_are_not_recorded_when_the_import_fails() -> None:
    coord = _Coordinator()
    recorder = _Recorder(import_error=RuntimeError("consumption ack failed"))

    attempt = await _run(coord, recorder, _day_with_nulls(START, {2}), (DAY,))

    assert attempt.outcome is ImportOutcome.FATAL
    assert coord.import_store.hourly_null_hours == {}


@pytest.mark.parametrize("ready", [False, True])
async def test_coarse_import_waits_for_the_null_hour_migration(ready: bool) -> None:
    """Fork issue 170: an import with DAILY rows runs only once the null-hour record of older days exists."""
    coord = _Coordinator()
    coord.import_store.null_hours_migration_done = False  # a Store saved by an older version
    coord.null_hours_ready = ready
    recorder = _Recorder()

    attempt = await _run(coord, recorder, [_interval(START, UsageResolution.DAILY)], (DAY,))

    assert coord.null_hours_calls == 1
    if ready:
        assert attempt.outcome is ImportOutcome.OK
        assert recorder.imports == 1
    else:
        assert attempt.outcome is ImportOutcome.RECORD_PENDING
        assert recorder.saves == [] and recorder.imports == 0
        assert coord.import_store.dirty_from is None
        assert coord.import_store.coarse_kwh_dates == {}
        assert coord.import_store.completed_local_dates == []


async def test_hourly_import_does_not_wait_for_the_null_hour_migration() -> None:
    coord = _Coordinator()
    coord.import_store.null_hours_migration_done = False
    coord.null_hours_ready = False
    recorder = _Recorder()

    attempt = await _run(coord, recorder, [_interval(START)], (DAY,))

    assert attempt.outcome is ImportOutcome.OK
    assert coord.null_hours_calls == 0
    assert [critical for critical, _ in recorder.saves] == [False]
