"""A chunked hourly backfill on the real recorder (fork issue 52, step 3b).

Run:
  .venv/bin/python -m pytest tests/recorder/test_backfill_chunks.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.setup import async_setup_component

from custom_components.pge_energy import backfill
from custom_components.pge_energy.const import (
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_TEMPERATURE,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import (
    _get_statistic_id,
    async_import_with_baseline,
    async_wait_recorder_queue,
)
from custom_components.pge_energy.time_util import PGE_TZ, local_day_bounds

ACCOUNT_KEY = "recorderchunks52"
DAYS = 60
# 2025-03-09 is the 23-hour spring-forward day, inside the older chunk.
FIRST = date(2025, 3, 1)
BIG_MIDNIGHT_DAY = FIRST + timedelta(days=29)  # last day of the older chunk, next to the boundary
NULL_HOUR_DAY = FIRST + timedelta(days=30)  # first day of the newer chunk
NULL_HOUR = 5


def _day_rows(day: date) -> list[UsageInterval]:
    """Every hour of a local day; one 13.5 kWh / $3.50 midnight, one explicit null hour."""
    start, end = local_day_bounds(day)
    rows: list[UsageInterval] = []
    hour, at = 0, start
    while at < end:
        kwh: Decimal | None = Decimal("0.5") + Decimal(hour % 5) / 10
        amount: Decimal | None = Decimal("0.07") + Decimal(hour % 3) / 100
        if day == BIG_MIDNIGHT_DAY and hour == 0:
            kwh, amount = Decimal("13.5"), Decimal("3.5")
        if day == NULL_HOUR_DAY and hour == NULL_HOUR:
            kwh, amount = None, None
        rows.append(
            UsageInterval(
                account_key=ACCOUNT_KEY,
                resolution=UsageResolution.HOURLY,
                start=at,
                end=at + timedelta(hours=1),
                kwh=kwh,
                amount=amount,
                temperature=Decimal(50 + hour % 10),
                usage_status="kWh-Delivered",
                interval_size=None,
                source_timestamp=None,
            )
        )
        hour, at = hour + 1, at + timedelta(hours=1)
    return rows


async def _run_backfill(
    hass, monkeypatch, *, days: int = DAYS, on_fetch=None, save=None
) -> tuple[PGECoordinator, list[list[UsageInterval]], list[date]]:
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()
    entry = MagicMock()
    entry.entry_id = "entry-chunks"
    entry.data = {"account_id": "acct", "account_key": ACCOUNT_KEY}
    entry.options = {"include_cost": True}
    coord = PGECoordinator(hass, entry, MagicMock(account_key=ACCOUNT_KEY), MagicMock())
    coord.async_refresh_lifetime_totals = AsyncMock()
    coord.async_persist_sync_progress = AsyncMock()
    coord.import_store.coarse_provenance_migration_done = True

    fetched: list[date] = []

    async def fetch(_coordinator, day):
        fetched.append(day)
        if on_fetch is not None:
            await on_fetch(coord, day)
        return day, _day_rows(day)

    imports: list[list[UsageInterval]] = []
    real_import = backfill.async_import_with_baseline

    async def counting_import(hass_, key, intervals, **kwargs):
        imports.append(list(intervals))
        return await real_import(hass_, key, intervals, **kwargs)

    monkeypatch.setattr(backfill, "async_fetch_hourly_day", fetch)
    monkeypatch.setattr(backfill, "async_import_with_baseline", counting_import)
    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", save or AsyncMock())
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)

    last = FIRST + timedelta(days=days - 1)
    assert await backfill._async_backfill_hourly(hass, entry.entry_id, coord, FIRST, last) is False
    await async_wait_recorder_queue(hass)
    return coord, imports, fetched


async def _rows(hass, suffix: str) -> list[dict]:
    sid = _get_statistic_id(ACCOUNT_KEY, suffix)
    start, _ = local_day_bounds(FIRST)
    _, end = local_day_bounds(FIRST + timedelta(days=DAYS))
    result = await hass.async_add_executor_job(
        statistics_during_period, hass, start, end, {sid}, "hour", None, {"state", "sum", "mean"}
    )
    return result.get(sid) or []


@pytest.mark.asyncio
async def test_sixty_days_in_two_chunks_keep_sums_cumulative(recorder_mock, hass, monkeypatch):
    coord, imports, fetched = await _run_backfill(hass, monkeypatch)

    days = [FIRST + timedelta(days=i) for i in range(DAYS)]
    assert fetched == list(reversed(days))
    assert len(imports) == 2
    boundary, _ = local_day_bounds(days[30])
    assert min(iv.start for iv in imports[0]) == boundary  # the newer chunk went first
    assert max(iv.start for iv in imports[1]) < boundary
    assert sorted(coord.import_store.completed_local_dates) == [d.isoformat() for d in days]
    assert coord.import_store.dirty_from is None

    every_row = [iv for day in days for iv in _day_rows(day)]
    expected = {
        STATISTIC_ID_SUFFIX_CONSUMPTION: sum(float(iv.kwh) for iv in every_row if iv.kwh is not None),
        STATISTIC_ID_SUFFIX_COST: sum(float(iv.amount) for iv in every_row if iv.amount is not None),
        STATISTIC_ID_SUFFIX_RETURN: 0.0,
    }
    for suffix, total in expected.items():
        rows = await _rows(hass, suffix)
        assert rows, suffix
        running = 0.0
        for row in rows:
            running += float(row["state"])
            assert float(row["sum"]) == pytest.approx(running, abs=1e-6), (suffix, row["start"])
        assert running == pytest.approx(total, abs=1e-6)

    consumption = {
        datetime.fromtimestamp(row["start"], UTC): float(row["state"])
        for row in await _rows(hass, STATISTIC_ID_SUFFIX_CONSUMPTION)
    }
    big_start, _ = local_day_bounds(BIG_MIDNIGHT_DAY)
    null_start, _ = local_day_bounds(NULL_HOUR_DAY)
    # The 13.5 kWh midnight is a real hour, not a DAILY total: its day keeps all 24 hours.
    assert consumption[big_start] == pytest.approx(13.5)
    assert consumption[big_start + timedelta(hours=1)] == pytest.approx(0.6)
    # The explicit null hour is not written as zero.
    assert null_start + timedelta(hours=NULL_HOUR) not in consumption
    assert consumption[null_start + timedelta(hours=NULL_HOUR + 1)] == pytest.approx(0.6)
    assert len(await _rows(hass, STATISTIC_ID_SUFFIX_TEMPERATURE)) == len(every_row)


@pytest.mark.asyncio
async def test_sixty_day_backfill_writes_rows_linear_in_days(recorder_mock, hass, monkeypatch, recorder_rows):
    await _run_backfill(hass, monkeypatch)

    # Two 30-day chunks: the newer writes its 30 days, the older its 30 days
    # plus the newer 30 days' cumulative tail; temperature writes incoming
    # rows only. Measured: 7,910 rows (consumption, return and cost 2,157
    # each, temperature 1,439, over 1,439 hours). Two-day batches wrote 68,336.
    assert recorder_rows.total_written <= 6 * 24 * DAYS


@pytest.mark.asyncio
async def test_sixty_day_backfill_makes_no_durable_store_write(recorder_mock, hass, monkeypatch):
    """The hourly tier saves its days through the debounced writer only (fork issue 52, step 5).

    Measured: before the change the two chunks made 2 critical saves (the
    pre-import marker) and 4 enqueued ones; now 0 critical and 4 enqueued
    (settled days, then the tier checkpoint, per chunk).
    """
    saves: list[bool] = []

    async def count(_hass, _entry_id, _data, *, critical=True):
        saves.append(critical)

    coord, imports, _fetched = await _run_backfill(hass, monkeypatch, save=count)

    assert len(imports) == 2
    assert len(coord.import_store.completed_local_dates) == DAYS
    # (critical, enqueued)
    assert (saves.count(True), saves.count(False)) == (0, 4)


@pytest.mark.asyncio
async def test_a_day_a_poll_completes_while_the_chunk_holds_it_keeps_the_poll_values(recorder_mock, hass, monkeypatch):
    """The chunk fetched a day; a poll then imported newer values and completed it."""
    polled_day = FIRST + timedelta(days=5)
    poll_rows = [replace(iv, kwh=Decimal("2"), amount=Decimal("0.3")) for iv in _day_rows(polled_day)]

    async def poll_after_fetch(coord, day):
        # Days are fetched newest first; the oldest is fetched last, after polled_day.
        if day != FIRST:
            return
        async with coord.import_lock:
            await async_import_with_baseline(hass, ACCOUNT_KEY, poll_rows, coarse_record=coord.import_store)
            coord.import_store.completed_local_dates.append(polled_day.isoformat())

    coord, imports, _fetched = await _run_backfill(hass, monkeypatch, days=10, on_fetch=poll_after_fetch)

    assert len(imports) == 1
    assert polled_day not in {iv.start.astimezone(PGE_TZ).date() for iv in imports[0]}
    assert len(coord.import_store.completed_local_dates) == 10

    by_start = {
        datetime.fromtimestamp(row["start"], UTC): row for row in await _rows(hass, STATISTIC_ID_SUFFIX_CONSUMPTION)
    }
    polled_start, polled_end = local_day_bounds(polled_day)
    polled = [row for start, row in by_start.items() if polled_start <= start < polled_end]
    assert len(polled) == 24
    assert all(float(row["state"]) == pytest.approx(2.0) for row in polled)
    other_start, _ = local_day_bounds(polled_day + timedelta(days=1))
    assert float(by_start[other_start]["state"]) == pytest.approx(0.5)  # the backfill's value
    running = 0.0
    for start in sorted(by_start):
        running += float(by_start[start]["state"])
        assert float(by_start[start]["sum"]) == pytest.approx(running, abs=1e-6)


# --- Fall-back day: a failed hourly re-download is retried at the next start ---------

FALL_BACK = date(2026, 11, 1)
FALL_BACK_TODAY = date(2026, 12, 3)
FALL_BACK_KEY = "recorderfallback19b"
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _fall_back_daily_total() -> UsageInterval:
    start, end = local_day_bounds(FALL_BACK)
    return UsageInterval(
        account_key=FALL_BACK_KEY,
        resolution=UsageResolution.DAILY,
        start=start,
        end=end,
        kwh=Decimal("27.0"),
        amount=Decimal("0"),
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


def _fall_back_hourly_response():
    """The live 2026-11-01 shape: 01:00 sent once, plus the next-midnight boundary row."""
    from custom_components.pge_energy.api import _parse_usage_response

    def row(day: date, hour: int, kwh: str, amount: float) -> dict:
        return {
            "intervalTime": f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year} {hour:02d}:00:00",
            "kwh": kwh,
            "intervalSize": 60,
            "usageStatus": "kWh-Delivered",
            "amount": amount,
            "temperature": "48",
        }

    rows = [row(FALL_BACK, h, "12.5" if h == 0 else "1.25", 3.5 if h == 0 else 0.25) for h in range(24)]
    rows.append(row(FALL_BACK + timedelta(days=1), 0, "2.0", 0.5))
    return _parse_usage_response(
        {"data": {"getUsageCompare": {"hourlyUsageList": rows}}}, UsageResolution.HOURLY, FALL_BACK_KEY
    )


@pytest.mark.asyncio
async def test_fall_back_day_parked_again_after_a_failed_download_is_reopened_next_start(
    recorder_mock, hass, monkeypatch
):
    """Fork issue 19: the reopen has no one-time flag, so one transient failure is not final.

    Start 1 reopens the day, its hourly fetch fails once, and the same job's
    daily tier parks the DAILY total again. Start 2 reopens it again and the
    hourly download replaces the total. Start 3 reopens nothing.
    """
    from custom_components.pge_energy.exceptions import PGEConnectionError
    from custom_components.pge_energy.models import UsageResponse
    from custom_components.pge_energy.statistics import stage_coarse_totals

    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()
    monkeypatch.setattr("custom_components.pge_energy.options.today_local", lambda: FALL_BACK_TODAY)
    monkeypatch.setattr(backfill, "today_local", lambda: FALL_BACK_TODAY)
    saves = AsyncMock(return_value=True)
    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", saves)
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)

    entry = MagicMock()
    entry.entry_id = "entry-fallback"
    entry.data = {"account_id": "acct", "account_key": FALL_BACK_KEY}
    entry.options = {}
    auth = MagicMock(account_key=FALL_BACK_KEY, auth_mode="credential")
    auth.ensure_valid_token = AsyncMock(return_value="tok")
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord.async_refresh_lifetime_totals = AsyncMock()
    coord.async_persist_sync_progress = AsyncMock()
    coord.persist_auth_to_entry = MagicMock()
    store = coord.import_store
    store.coarse_provenance_migration_done = True

    # The owner's store: the day was completed through the DAILY tier.
    parked = [_fall_back_daily_total()]
    stage_coarse_totals(store, parked, include_cost=True)
    await async_import_with_baseline(hass, FALL_BACK_KEY, parked, coarse_record=store)
    await async_wait_recorder_queue(hass)
    store.completed_local_dates = [FALL_BACK.isoformat()]
    assert store.coarse_kwh_dates == {"2026-11-01": "daily"}

    hourly_calls: list[int] = []

    async def usage(start, end, resolution=UsageResolution.HOURLY):
        if resolution == UsageResolution.HOURLY:
            hourly_calls.append(1)
            if len(hourly_calls) == 1:
                raise PGEConnectionError("timeout")  # one transient failure
            return _fall_back_hourly_response()
        assert resolution == UsageResolution.DAILY
        return UsageResponse(UsageResolution.DAILY, [_fall_back_daily_total()], None, None, None, None)

    coord.async_get_usage_with_auth_retry = usage
    day_start, day_end = local_day_bounds(FALL_BACK)

    async def start_and_sync() -> None:
        await backfill.async_reopen_fall_back_days(coord)
        await backfill.async_backfill_range(hass, entry.entry_id, coord, day_start, day_end - timedelta(milliseconds=1))
        await async_wait_recorder_queue(hass)

    kwh_sid = _get_statistic_id(FALL_BACK_KEY, STATISTIC_ID_SUFFIX_CONSUMPTION)

    async def kwh_rows() -> list[dict]:
        result = await hass.async_add_executor_job(
            statistics_during_period, hass, day_start, day_end, {kwh_sid}, "hour", None, {"state", "sum"}
        )
        return result.get(kwh_sid) or []

    # Start 1: reopened, hourly fails, the daily tier parks the total again.
    await start_and_sync()
    assert store.completed_local_dates == ["2026-11-01"]
    assert store.coarse_kwh_dates == {"2026-11-01": "daily"}
    assert [float(r["state"]) for r in await kwh_rows()] == [27.0]

    # Start 2: reopened again; the hourly download replaces the total.
    await start_and_sync()
    assert len(hourly_calls) == 2
    assert store.completed_local_dates == ["2026-11-01"]
    assert store.coarse_kwh_dates == {}
    rows = await kwh_rows()
    gap = datetime(2026, 11, 1, 9, tzinfo=UTC)
    assert gap.timestamp() not in [r["start"] for r in rows]
    assert [float(r["state"]) for r in rows] == pytest.approx([12.5, *[1.25] * 23])
    assert float(rows[-1]["sum"]) == pytest.approx(12.5 + 23 * 1.25)

    # Start 3: nothing left to reopen, nothing saved by the reopen.
    saves.reset_mock()
    await backfill.async_reopen_fall_back_days(coord)
    assert store.completed_local_dates == ["2026-11-01"]
    saves.assert_not_called()
