"""Chunked backfill import (fork issue 52, step 3b).

The hourly tier fetches ``concurrency`` days at a time and imports the
validated days in one transaction per ``HOURLY_CHUNK_DAYS``; the daily tier in
one transaction per ``DAILY_CHUNK_MONTHS`` month windows. These tests run the
real transaction (``async_import_locked``) with the recorder import replaced.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.pge_energy import backfill
from custom_components.pge_energy.api import _parse_usage_response
from custom_components.pge_energy.backfill import (
    DAILY_CHUNK_MONTHS,
    HOURLY_CHUNK_DAYS,
    _async_backfill_daily,
    _async_backfill_hourly,
    _Chunk,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.exceptions import PGEAuthenticationError
from custom_components.pge_energy.models import UsageInterval, UsageResolution, UsageResponse
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import PGE_TZ, local_day_bounds
from tests.loaded_entries import add_loaded_entry

KEY = "keykeykeykeykeyk"
FIRST = date(2025, 3, 1)


def _coordinator(concurrency: int = 2) -> PGECoordinator:
    hass = MagicMock()
    hass.is_stopping = False
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {"account_id": "acct", "account_key": KEY}
    entry.options = {"backfill_concurrency": concurrency}
    auth = MagicMock()
    auth.account_key = KEY
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = ImportStoreData(account_key=KEY, coarse_provenance_migration_done=True)
    coord.async_update_listeners = MagicMock()
    coord.async_refresh_lifetime_totals = AsyncMock()
    coord.async_persist_sync_progress = AsyncMock()
    coord.update_sync_progress(total=100, done=0)
    add_loaded_entry(hass, coord)
    return coord


def _hour(day: date, hour: int, kwh: str = "1") -> UsageInterval:
    start, _ = local_day_bounds(day)
    start += timedelta(hours=hour)
    return UsageInterval(
        account_key=KEY,
        resolution=UsageResolution.HOURLY,
        start=start,
        end=start + timedelta(hours=1),
        kwh=Decimal(kwh),
        amount=Decimal("0.1"),
        temperature=None,
        usage_status="kWh-Delivered",
        interval_size=None,
        source_timestamp=None,
    )


def _days(n: int) -> list[date]:
    return [FIRST + timedelta(days=i) for i in range(n)]


class _Recorder:
    """Stands in for ``async_import_with_baseline``: records each transaction's days."""

    def __init__(self) -> None:
        self.calls: list[list[UsageInterval]] = []
        self.cost_failed: list[str] = []

    async def __call__(self, _hass, _key, intervals, **_kwargs) -> ImportBaselineResult:
        self.calls.append(list(intervals))
        return ImportBaselineResult(imported=len(intervals), cost_failed_days=tuple(self.cost_failed))

    def days(self, call: int) -> set[str]:
        return {iv.start.astimezone(PGE_TZ).date().isoformat() for iv in self.calls[call]}


@pytest.fixture
def recorder(monkeypatch) -> _Recorder:
    rec = _Recorder()
    monkeypatch.setattr(backfill, "async_import_with_baseline", rec)
    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock())
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    return rec


def _fake_fetch(monkeypatch, *, stop_after: int | None = None, on_fetch=None) -> list[date]:
    """Full 24-hour days; ``stop_after`` fetched days, then an auth error."""
    fetched: list[date] = []

    async def fetch(_coordinator, day):
        if stop_after is not None and len(fetched) >= stop_after:
            raise PGEAuthenticationError("Token expired or invalid")
        fetched.append(day)
        if on_fetch is not None:
            await on_fetch(day)
        return day, [_hour(day, h) for h in range(24)]

    monkeypatch.setattr(backfill, "async_fetch_hourly_day", fetch)
    return fetched


@pytest.mark.asyncio
async def test_hourly_imports_newest_first_in_30_day_chunks(monkeypatch, recorder):
    coord = _coordinator()
    days = _days(60)
    fetched = _fake_fetch(monkeypatch)

    assert await _async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1]) is False

    assert fetched == list(reversed(days))
    assert len(recorder.calls) == 2
    assert recorder.days(0) == {d.isoformat() for d in days[HOURLY_CHUNK_DAYS:]}
    assert recorder.days(1) == {d.isoformat() for d in days[:HOURLY_CHUNK_DAYS]}
    for call in recorder.calls:
        assert {iv.resolution for iv in call} == {UsageResolution.HOURLY}
    store = coord.import_store
    assert sorted(store.completed_local_dates) == [d.isoformat() for d in days]
    assert store.failed_local_dates == []
    assert store.dirty_from is None
    assert coord.sync_progress.done == 60


def test_a_chunk_refuses_rows_of_another_tier():
    chunk = _Chunk(UsageResolution.HOURLY)
    chunk.add([_hour(FIRST, 0)], [FIRST.isoformat()], [FIRST.isoformat()])
    daily = replace(_hour(FIRST, 0), resolution=UsageResolution.DAILY)
    with pytest.raises(ValueError, match="another resolution"):
        chunk.add([daily], [FIRST.isoformat()], [])
    assert len(chunk.intervals) == 1


@pytest.mark.asyncio
async def test_auth_stop_imports_the_collected_days(monkeypatch, recorder):
    coord = _coordinator()
    days = _days(60)
    fetched = _fake_fetch(monkeypatch, stop_after=10)

    with pytest.raises(PGEAuthenticationError):
        await _async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1])

    assert len(fetched) == 10
    assert len(recorder.calls) == 1
    assert recorder.days(0) == {d.isoformat() for d in fetched}
    store = coord.import_store
    assert sorted(store.completed_local_dates) == sorted(d.isoformat() for d in fetched)
    assert store.failed_local_dates == []
    assert store.dirty_from is None
    assert coord.sync_progress.done == 10


@pytest.mark.asyncio
async def test_cancel_imports_nothing_and_completes_nothing(monkeypatch, recorder):
    coord = _coordinator()
    days = _days(60)
    reached = asyncio.Event()

    async def on_fetch(_day):
        if len(fetched) > 10:
            reached.set()
            await asyncio.Event().wait()  # hang until cancelled

    fetched = _fake_fetch(monkeypatch, on_fetch=on_fetch)
    task = asyncio.create_task(_async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1]))
    await reached.wait()
    assert coord.sync_progress.done == 10  # progress moved while the chunk collected
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert recorder.calls == []
    store = coord.import_store
    assert store.completed_local_dates == []
    assert store.failed_local_dates == []
    assert store.dirty_from is None
    assert coord.sync_progress.done == 0  # the uncommitted days are taken back


@pytest.mark.asyncio
async def test_progress_moves_per_fetched_day_while_a_chunk_collects(monkeypatch, recorder):
    coord = _coordinator()
    days = _days(HOURLY_CHUNK_DAYS)
    seen: list[int] = []

    async def on_fetch(_day):
        seen.append(coord.sync_progress.done)

    _fake_fetch(monkeypatch, on_fetch=on_fetch)
    await _async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1])

    # Two days per fetch batch; the only import comes after the last batch.
    assert seen == [2 * (i // 2) for i in range(HOURLY_CHUNK_DAYS)]
    assert len(recorder.calls) == 1


@pytest.mark.asyncio
async def test_deferred_chunk_leaves_days_incomplete_not_failed(monkeypatch, recorder):
    coord = _coordinator()
    days = _days(40)
    _fake_fetch(monkeypatch)
    # Another importer's marker is still on disk: every transaction is recovery_pending.
    coord.import_store.dirty_from = "2025-01-01T00:00:00+00:00"
    coord.async_repair_dirty_if_needed = AsyncMock()

    assert await _async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1]) is False

    assert recorder.calls == []
    store = coord.import_store
    assert store.completed_local_dates == []
    assert store.failed_local_dates == []
    assert coord.sync_progress.done == 0


@pytest.mark.asyncio
async def test_cost_failure_inside_a_chunk_fails_only_that_day(monkeypatch, recorder):
    coord = _coordinator()
    days = _days(HOURLY_CHUNK_DAYS)
    _fake_fetch(monkeypatch)
    recorder.cost_failed = [days[5].isoformat()]

    assert await _async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1]) is False

    store = coord.import_store
    assert store.failed_local_dates == [days[5].isoformat()]
    assert len(store.completed_local_dates) == HOURLY_CHUNK_DAYS - 1
    assert coord.sync_progress.done == HOURLY_CHUNK_DAYS - 1


@pytest.mark.asyncio
async def test_daily_tier_imports_24_months_in_two_transactions(monkeypatch, recorder):
    coord = _coordinator()
    first, last = date(2022, 1, 1), date(2023, 12, 31)

    async def daily(start, end, resolution):
        day, rows = start.date(), []
        while day <= end.date():
            _, day_end = local_day_bounds(day)
            rows.append(replace(_hour(day, 0, "20"), resolution=resolution, end=day_end))
            day += timedelta(days=1)
        return UsageResponse(resolution, rows, None, None, None, None)

    coord.async_get_usage_with_auth_retry = daily

    assert await _async_backfill_daily(coord.hass, "entry1", coord, first, last) is False

    assert len(recorder.calls) == 2
    assert DAILY_CHUNK_MONTHS == 12
    assert min(recorder.days(1)) == "2023-01-01"
    for call in recorder.calls:
        assert {iv.resolution for iv in call} == {UsageResolution.DAILY}
    store = coord.import_store
    assert len(store.completed_local_dates) == (last - first).days + 1
    assert store.dirty_from is None


@pytest.mark.asyncio
async def test_days_completed_meanwhile_are_not_imported_again(monkeypatch, recorder):
    """A poll completed every fetched day before the flush: the chunk imports nothing."""
    coord = _coordinator()
    days = _days(4)

    async def poll_completes(day):
        coord.import_store.completed_local_dates.append(day.isoformat())

    _fake_fetch(monkeypatch, on_fetch=poll_completes)
    assert await _async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1]) is False

    assert recorder.calls == []
    assert coord.import_store.dirty_from is None
    assert coord.import_store.failed_local_dates == []
    assert coord.sync_progress.done == 4  # counted once, when fetched


@pytest.mark.asyncio
async def test_cancel_while_the_chunk_import_waits_takes_back_its_progress(monkeypatch, recorder):
    """A cancel that lands while the flush waits for import_lock unwinds the chunk's days."""
    coord = _coordinator()
    days = _days(4)
    _fake_fetch(monkeypatch)

    await coord.import_lock.acquire()  # a poll holds the lock
    task = asyncio.create_task(_async_backfill_hourly(coord.hass, "entry1", coord, days[0], days[-1]))
    for _ in range(200):
        if coord.sync_progress.done == len(days):
            break
        await asyncio.sleep(0)
    for _ in range(20):  # let the end-of-tier flush reach the lock
        await asyncio.sleep(0)
    assert coord.sync_progress.done == len(days)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    coord.import_lock.release()

    assert recorder.calls == []
    store = coord.import_store
    assert store.completed_local_dates == []
    assert store.dirty_from is None
    assert coord.sync_progress.done == 0  # the next tier cannot count these days twice


# --- The fall-back day downloaded hourly (fork issue 19) ------------------------------

FALL_BACK = date(2026, 11, 1)
FALL_BACK_TODAY = date(2026, 12, 3)
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _raw_hour(day: date, hour: int, kwh: str) -> dict:
    return {
        "intervalTime": f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year} {hour:02d}:00:00",
        "kwh": kwh,
        "intervalSize": 60,
        "usageStatus": "kWh-Delivered",
        "amount": 0.2,
        "startDate": None,
        "endDate": None,
        "temperature": "48",
    }


def _live_fall_back_response(start, end, resolution) -> UsageResponse:
    """What PGE sent for 2026-11-01: 01:00 once, plus the next-midnight boundary row."""
    assert resolution == UsageResolution.HOURLY
    assert (start, end + timedelta(milliseconds=1)) == local_day_bounds(FALL_BACK)
    rows = [_raw_hour(FALL_BACK, hour, "12.5" if hour == 0 else "1.25") for hour in range(24)]
    rows.append(_raw_hour(FALL_BACK + timedelta(days=1), 0, "1.0"))
    return _parse_usage_response(
        {"data": {"getUsageCompare": {"hourlyUsageList": rows}}},
        UsageResolution.HOURLY,
        KEY,
    )


def _fall_back_coordinator(store: ImportStoreData) -> tuple[PGECoordinator, list[tuple]]:
    coord = _coordinator()
    coord._import_store = store
    requests: list[tuple] = []

    async def usage(start, end, resolution):
        requests.append((start, end, resolution))
        return _live_fall_back_response(start, end, resolution)

    coord.async_get_usage_with_auth_retry = usage
    return coord, requests


@pytest.mark.asyncio
async def test_fall_back_day_completes_on_the_hourly_tier(monkeypatch, recorder):
    store = ImportStoreData(account_key=KEY, coarse_provenance_migration_done=True)
    coord, requests = _fall_back_coordinator(store)

    assert await _async_backfill_hourly(coord.hass, "entry1", coord, FALL_BACK, FALL_BACK) is False

    assert [r[2] for r in requests] == [UsageResolution.HOURLY]
    assert store.completed_local_dates == ["2026-11-01"]
    assert store.failed_local_dates == []
    assert len(recorder.calls) == 1
    imported = recorder.calls[0]
    assert len(imported) == 25
    assert {iv.resolution for iv in imported} == {UsageResolution.HOURLY}
    gaps = [iv for iv in imported if iv.kwh is None]
    assert [iv.start.isoformat() for iv in gaps] == ["2026-11-01T09:00:00+00:00"]


@pytest.mark.asyncio
async def test_reopened_fall_back_day_is_fetched_hourly_by_the_auto_backfill(monkeypatch, recorder):
    """Default options: the reopen lets the auto backfill start, and it takes the day hourly."""
    from custom_components import pge_energy

    monkeypatch.setattr("custom_components.pge_energy.options.today_local", lambda: FALL_BACK_TODAY)
    monkeypatch.setattr(backfill, "today_local", lambda: FALL_BACK_TODAY)
    yesterday = FALL_BACK_TODAY - timedelta(days=1)
    every_day = [date(2019, 1, 1) + timedelta(days=i) for i in range((yesterday - date(2019, 1, 1)).days + 1)]
    store = ImportStoreData(
        account_key=KEY,
        completed_local_dates=[d.isoformat() for d in every_day],
        coarse_kwh_dates={"2026-11-01": "daily"},
        coarse_provenance_migration_done=True,
    )
    coord, requests = _fall_back_coordinator(store)
    coord.entry.options = {}
    coord.auth_manager.auth_mode = "credential"
    coord.auth_manager.ensure_valid_token = AsyncMock(return_value="tok")
    coord.persist_auth_to_entry = MagicMock()
    daily_tier = AsyncMock(return_value=False)
    monthly_tier = AsyncMock(return_value=False)
    monkeypatch.setattr(backfill, "_async_backfill_daily", daily_tier)
    monkeypatch.setattr(backfill, "_async_backfill_monthly", monthly_tier)

    # Before the reopen nothing is incomplete: no auto backfill.
    started: list[tuple] = []

    def _watchdog(_hass, _entry_id, _coord, start, end):
        started.append((start, end))
        return backfill.async_backfill_range(coord.hass, "entry1", coord, start, end)

    tasks: list = []
    monkeypatch.setattr(pge_energy, "_async_backfill_with_watchdog", _watchdog)
    monkeypatch.setattr(pge_energy, "_start_backfill_task", lambda *a, coroutine, **k: tasks.append(coroutine))
    await pge_energy._async_maybe_start_auto_backfill(coord.hass, coord.entry, coord)
    assert started == [] and tasks == []

    await backfill.async_reopen_fall_back_days(coord)
    assert "2026-11-01" not in store.completed_local_dates

    await pge_energy._async_maybe_start_auto_backfill(coord.hass, coord.entry, coord)
    assert len(tasks) == 1
    await tasks[0]

    assert [(r[0], r[2]) for r in requests] == [(local_day_bounds(FALL_BACK)[0], UsageResolution.HOURLY)]
    daily_tier.assert_not_awaited()
    monthly_tier.assert_not_awaited()
    assert "2026-11-01" in store.completed_local_dates
    assert store.failed_local_dates == []
    assert len(recorder.calls) == 1
    assert len(recorder.calls[0]) == 25
