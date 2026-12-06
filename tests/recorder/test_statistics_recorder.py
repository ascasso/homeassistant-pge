"""Recorder-backed import tests.

Run:
  .venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.setup import async_setup_component

from custom_components.pge_energy import backfill
from custom_components.pge_energy import coordinator as coordinator_mod
from custom_components.pge_energy import statistics as stats_mod
from custom_components.pge_energy.api import _parse_usage_response
from custom_components.pge_energy.const import (
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_RETURN,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.day_validation import clip_hourly_to_local_day, validate_hourly_day
from custom_components.pge_energy.models import UsageInterval, UsageResolution, UsageResponse
from custom_components.pge_energy.statistics import (
    _as_utc_datetime,
    _build_consumption_metadata,
    _build_cost_metadata,
    _get_statistic_id,
    _stat_row,
    async_import_with_baseline,
    async_migrate_coarse_provenance,
    async_repair_suffix_sums,
    async_wait_recorder_queue,
    stage_coarse_totals,
)
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import local_day_bounds


def _interval(
    hour: int,
    kwh: float,
    amount: float | None = 0.1,
    *,
    day: int = 1,
    account_key: str = "recorderkey1234",
) -> UsageInterval:
    start = datetime(2025, 7, day, hour, 0, 0, tzinfo=UTC)
    return UsageInterval(
        account_key=account_key,
        resolution=UsageResolution.HOURLY,
        start=start,
        end=start + timedelta(hours=1),
        kwh=Decimal(str(kwh)),
        amount=Decimal(str(amount)) if amount is not None else None,
        temperature=None,
        usage_status="kWh-Delivered",
        interval_size=900,
        source_timestamp=None,
    )


def _row(
    account_key: str,
    start: datetime,
    kwh: float,
    *,
    resolution: UsageResolution = UsageResolution.HOURLY,
    end: datetime | None = None,
) -> UsageInterval:
    return UsageInterval(
        account_key=account_key,
        resolution=resolution,
        start=start,
        end=end or start + timedelta(hours=1),
        kwh=Decimal(str(kwh)),
        amount=None,
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


async def _read_rows(hass, statistic_id: str, start: datetime, end: datetime):
    return await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )


async def _wait_for_rows(hass, statistic_id: str, start: datetime, end: datetime, expected: int):
    """Direct external-statistics writes are queued; wait until every row is readable."""
    rows: list = []
    for _ in range(50):
        await async_wait_recorder_queue(hass)
        rows = (await _read_rows(hass, statistic_id, start, end)).get(statistic_id) or []
        if len(rows) >= expected:
            return rows
        await asyncio.sleep(0.05)
    return rows


@pytest.mark.asyncio
async def test_as_utc_datetime_from_unix_float():
    dt = _as_utc_datetime(1751328000.0)
    assert dt is not None
    assert dt.tzinfo is not None


@pytest.mark.asyncio
async def test_import_correction_exact_states_and_sums(recorder_mock, hass):
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recorderkey1234"
    intervals = [_interval(0, 1.0), _interval(1, 2.0)]
    assert await async_import_with_baseline(hass, account_key, intervals) == 2
    await hass.async_block_till_done()

    corrected = [_interval(0, 1.5), _interval(1, 2.0), _interval(2, 3.0)]
    assert await async_import_with_baseline(hass, account_key, corrected) == 3
    await hass.async_block_till_done()

    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    rows = await _read_rows(
        hass,
        sid,
        datetime(2025, 7, 1, tzinfo=UTC),
        datetime(2025, 7, 2, tzinfo=UTC),
    )
    assert sid in rows
    states = [float(r["state"]) for r in rows[sid]]
    sums = [float(r["sum"]) for r in rows[sid]]
    assert states == pytest.approx([1.5, 2.0, 3.0])
    assert sums == pytest.approx([1.5, 3.5, 6.5])

    cost_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    cost_rows = await _read_rows(
        hass,
        cost_id,
        datetime(2025, 7, 1, tzinfo=UTC),
        datetime(2025, 7, 2, tzinfo=UTC),
    )
    assert cost_id in cost_rows
    assert len(cost_rows[cost_id]) == 3
    assert float(cost_rows[cost_id][-1]["sum"]) == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_historical_insert_rebases_later_sums(recorder_mock, hass):
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recorderkeyhist1"
    later = [_interval(2, 2.0), _interval(3, 3.0)]
    assert await async_import_with_baseline(hass, account_key, later) == 2
    await hass.async_block_till_done()

    earlier = [_interval(0, 1.0), _interval(1, 1.0)]
    assert await async_import_with_baseline(hass, account_key, earlier) == 2
    await hass.async_block_till_done()

    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    rows = await _read_rows(
        hass,
        sid,
        datetime(2025, 7, 1, tzinfo=UTC),
        datetime(2025, 7, 2, tzinfo=UTC),
    )
    states = [float(r["state"]) for r in rows[sid]]
    sums = [float(r["sum"]) for r in rows[sid]]
    assert states == pytest.approx([1.0, 1.0, 2.0, 3.0])
    assert sums == pytest.approx([1.0, 2.0, 4.0, 7.0])


@pytest.mark.asyncio
async def test_repair_suffix_sums_after_dirty_marker(recorder_mock, hass):
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recorderkeyrepair"
    intervals = [_interval(0, 1.0), _interval(1, 2.0), _interval(2, 3.0)]
    assert await async_import_with_baseline(hass, account_key, intervals) == 3
    await hass.async_block_till_done()

    dirty_from = datetime(2025, 7, 1, 1, 0, 0, tzinfo=UTC)
    await async_repair_suffix_sums(hass, account_key, dirty_from)
    await hass.async_block_till_done()

    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    rows = await _read_rows(
        hass,
        sid,
        datetime(2025, 7, 1, tzinfo=UTC),
        datetime(2025, 7, 2, tzinfo=UTC),
    )
    sums = [float(r["sum"]) for r in rows[sid]]
    assert sums == pytest.approx([1.0, 3.0, 6.0])


@pytest.mark.parametrize("frontier_day", [date(2025, 7, 2), date(2025, 11, 2), date(2026, 3, 8)])
@pytest.mark.asyncio
async def test_coarse_frontier_rows_never_double_count(recorder_mock, hass, frontier_day):
    """Coarse totals and partial hours must never add up twice or lower the cumulative sum."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    day_start, day_end = local_day_bounds(frontier_day)
    prior_start, _ = local_day_bounds(frontier_day - timedelta(days=1))
    day_hours = int((day_end - day_start).total_seconds() // 3600)

    # 5 kWh is below the old 12 kWh size threshold, so that rule added partial
    # hours on top of it; the Store record now identifies any size of total.
    cases = {}
    for daily_total in (30.0, 5.0):
        cases[f"partial_then_daily_{daily_total:g}"] = (("hourly:3", "daily"), daily_total, daily_total)
        cases[f"daily_then_partial_{daily_total:g}"] = (("daily", "hourly:3"), daily_total, daily_total)
        cases[f"partial_daily_partial_{daily_total:g}"] = (
            ("hourly:3", "daily", "hourly:4"),
            daily_total,
            daily_total,
        )
        cases[f"partial_daily_full_{daily_total:g}"] = (
            ("hourly:3", "daily", "hourly:full"),
            daily_total,
            float(day_hours),
        )
        cases[f"daily_full_{daily_total:g}"] = (("daily", "hourly:full"), daily_total, float(day_hours))

    violations: list[str] = []
    for index, (name, (steps, daily_total, expected_total)) in enumerate(cases.items()):
        account_key = f"recorderfrontier{index:02d}"
        sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
        store = ImportStoreData(account_key=account_key)

        await async_import_with_baseline(
            hass,
            account_key,
            [_row(account_key, prior_start + timedelta(hours=hour), 1.0) for hour in range(2)],
        )
        await hass.async_block_till_done()
        prior_rows = await _read_rows(hass, sid, prior_start, day_start)
        baseline = float(prior_rows[sid][-1]["sum"])

        for step in steps:
            if step == "daily":
                batch = [_row(account_key, day_start, daily_total, resolution=UsageResolution.DAILY, end=day_end)]
            else:
                count = day_hours if step == "hourly:full" else int(step.rsplit(":", 1)[1])
                batch = [_row(account_key, day_start + timedelta(hours=hour), 1.0) for hour in range(count)]
            # Same order as a backfill batch: write-ahead, then import.
            stage_coarse_totals(store, batch, include_cost=True)
            await async_import_with_baseline(hass, account_key, batch, coarse_record=store)
            await hass.async_block_till_done()

        rows = (await _read_rows(hass, sid, day_start, day_end))[sid]
        states = [float(row["state"]) for row in rows]
        sums = [float(row["sum"]) for row in rows]
        if any(state < 0 for state in states):
            violations.append(f"{name} ({frontier_day}): negative state {states}")
        if any(later < earlier for earlier, later in zip(sums, sums[1:], strict=False)):
            violations.append(f"{name} ({frontier_day}): sum decreased {sums}")
        total = sums[-1] - baseline
        if total < 0 or total != pytest.approx(expected_total):
            violations.append(f"{name} ({frontier_day}): day total {total} != {expected_total}")

    assert not violations, "\n".join(violations)


@pytest.mark.asyncio
async def test_daily_total_never_replaces_a_complete_stored_hourly_day(recorder_mock, hass):
    """24 stored hours with a large midnight hour are real hourly detail, whatever the size."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recordercoarseimport"
    day_start, day_end = local_day_bounds(date(2025, 7, 2))
    states = [175.0, *[1.0] * 23]
    rows = []
    running = 0.0
    for hour, state in enumerate(states):
        running += state
        rows.append(_stat_row(day_start + timedelta(hours=hour), state, running))
    async_add_external_statistics(hass, _build_consumption_metadata(account_key), rows)

    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    assert len(await _wait_for_rows(hass, sid, day_start, day_end, 24)) == 24

    store = ImportStoreData(account_key=account_key)
    batch = [_row(account_key, day_start, 175.0, resolution=UsageResolution.DAILY, end=day_end)]
    stage_coarse_totals(store, batch, include_cost=True)
    result = await async_import_with_baseline(hass, account_key, batch, coarse_record=store)
    await async_wait_recorder_queue(hass)

    imported = (await _read_rows(hass, sid, day_start, day_end))[sid]
    assert [float(row["state"]) for row in imported] == states
    assert float(imported[-1]["sum"]) == pytest.approx(198.0)
    assert result.coarse_kwh.rejected == ("2025-07-02",)
    assert store.coarse_kwh_dates == {}


def _hour_with_cost(account_key: str, start: datetime, kwh: float, amount: float) -> UsageInterval:
    return UsageInterval(
        account_key=account_key,
        resolution=UsageResolution.HOURLY,
        start=start,
        end=start + timedelta(hours=1),
        kwh=Decimal(str(kwh)),
        amount=Decimal(str(amount)),
        temperature=None,
        usage_status="kWh-Delivered",
        interval_size=900,
        source_timestamp=None,
    )


@pytest.mark.parametrize("midnight_kwh", [12.0, 15.0, 60.0])
@pytest.mark.asyncio
async def test_issue_45_large_midnight_hour_survives_imports_and_a_start(recorder_mock, hass, midnight_kwh):
    """A complete hourly day with a big hour 0 (and $3.50) is kept through re-imports and a start."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = f"recorderissue45x{int(midnight_kwh):02d}"
    day = date(2025, 7, 2)
    day_start, day_end = local_day_bounds(day)
    batch = [_hour_with_cost(account_key, day_start, midnight_kwh, 3.50)] + [
        _hour_with_cost(account_key, day_start + timedelta(hours=hour), 1.0, 0.25) for hour in range(1, 24)
    ]
    kwh_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    expected_kwh = [midnight_kwh, *[1.0] * 23]
    expected_cost = [3.50, *[0.25] * 23]
    store = ImportStoreData(account_key=account_key, completed_local_dates=[day.isoformat()])

    async def _assert_day_intact() -> None:
        kwh_rows = (await _read_rows(hass, kwh_sid, day_start, day_end))[kwh_sid]
        cost_rows = (await _read_rows(hass, cost_sid, day_start, day_end))[cost_sid]
        assert [float(row["state"]) for row in kwh_rows] == pytest.approx(expected_kwh)
        assert [float(row["state"]) for row in cost_rows] == pytest.approx(expected_cost)
        assert float(kwh_rows[-1]["sum"]) == pytest.approx(midnight_kwh + 23.0)
        assert float(cost_rows[-1]["sum"]) == pytest.approx(3.50 + 23 * 0.25)

    for _ in range(2):
        await async_import_with_baseline(hass, account_key, batch, coarse_record=store)
        await async_wait_recorder_queue(hass)
        await _assert_day_intact()

    # Simulated start: the one-time migration reads the stored rows and changes nothing.
    assert await async_migrate_coarse_provenance(hass, account_key, store) is True
    assert store.coarse_kwh_dates == {}
    assert store.coarse_cost_dates == {}
    assert store.completed_local_dates == [day.isoformat()]

    # Partial correction hours afterwards still land as hourly values.
    await async_import_with_baseline(hass, account_key, batch[:5], coarse_record=store)
    await async_wait_recorder_queue(hass)
    await _assert_day_intact()


@pytest.mark.asyncio
async def test_tip_day_with_only_a_large_midnight_hour_takes_later_hours(recorder_mock, hass):
    """PGE publishes hour 0 first; a 13 kWh hour is not a total and later hours add to it."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recordertipday45"
    day_start, day_end = local_day_bounds(date(2025, 7, 2))
    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    store = ImportStoreData(account_key=account_key)

    await async_import_with_baseline(hass, account_key, [_row(account_key, day_start, 13.0)], coarse_record=store)
    await async_wait_recorder_queue(hass)
    assert await async_migrate_coarse_provenance(hass, account_key, store) is True
    assert store.coarse_kwh_dates == {}

    later = [_row(account_key, day_start + timedelta(hours=hour), 1.0) for hour in range(1, 6)]
    await async_import_with_baseline(hass, account_key, later, coarse_record=store)
    await async_wait_recorder_queue(hass)

    rows = (await _read_rows(hass, sid, day_start, day_end))[sid]
    assert [float(row["state"]) for row in rows] == [13.0, 1.0, 1.0, 1.0, 1.0, 1.0]
    assert float(rows[-1]["sum"]) == pytest.approx(18.0)


@pytest.mark.asyncio
async def test_migration_reopens_a_day_zeroed_by_the_old_size_rule(recorder_mock, hass):
    """The damaged shape is recorded as a total (safe) and the day is downloaded again."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recordermigrate45"
    day = date(2025, 7, 2)
    day_start, day_end = local_day_bounds(day)
    states = [15.0, *[0.0] * 23]
    rows = []
    running = 0.0
    for hour, state in enumerate(states):
        running += state
        rows.append(_stat_row(day_start + timedelta(hours=hour), state, running))
    async_add_external_statistics(hass, _build_consumption_metadata(account_key), rows)
    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    assert len(await _wait_for_rows(hass, sid, day_start, day_end, 24)) == 24

    store = ImportStoreData(account_key=account_key, completed_local_dates=[day.isoformat(), "2025-07-03"])
    assert await async_migrate_coarse_provenance(hass, account_key, store, include_cost=False) is True
    assert store.coarse_kwh_dates == {day.isoformat(): "daily"}
    assert store.completed_local_dates == ["2025-07-03"]

    # Read-only: the stored rows are untouched until the day is downloaded again.
    stored = (await _read_rows(hass, sid, day_start, day_end))[sid]
    assert [float(row["state"]) for row in stored] == states

    # The re-download brings the complete hourly day back and retires the entry.
    full = [_row(account_key, day_start, 15.0)] + [
        _row(account_key, day_start + timedelta(hours=hour), 1.0) for hour in range(1, 24)
    ]
    await async_import_with_baseline(hass, account_key, full, coarse_record=store)
    await async_wait_recorder_queue(hass)
    restored = (await _read_rows(hass, sid, day_start, day_end))[sid]
    assert [float(row["state"]) for row in restored] == [15.0, *[1.0] * 23]
    assert float(restored[-1]["sum"]) == pytest.approx(38.0)
    assert store.coarse_kwh_dates == {}


def _maybe_null_hour(account_key: str, start: datetime, kwh: float | None, amount: float | None) -> UsageInterval:
    return UsageInterval(
        account_key=account_key,
        resolution=UsageResolution.HOURLY,
        start=start,
        end=start + timedelta(hours=1),
        kwh=None if kwh is None else Decimal(str(kwh)),
        amount=None if amount is None else Decimal(str(amount)),
        temperature=None,
        usage_status="kWh-Delivered",
        interval_size=900,
        source_timestamp=None,
    )


@pytest.mark.asyncio
async def test_damaged_day_downloaded_again_with_a_null_hour_is_restored(recorder_mock, hass):
    """Review finding F1: a reopened damaged day comes back with one explicit null hour."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recordernullhour45"
    day = date(2025, 7, 2)
    day_start, day_end = local_day_bounds(day)
    kwh_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    for builder, first_state in ((_build_consumption_metadata, 15.0), (_build_cost_metadata, 3.0)):
        running = 0.0
        rows = []
        for hour, state in enumerate([first_state, *[0.0] * 23]):
            running += state
            rows.append(_stat_row(day_start + timedelta(hours=hour), state, running))
        async_add_external_statistics(hass, builder(account_key), rows)
    assert len(await _wait_for_rows(hass, kwh_sid, day_start, day_end, 24)) == 24
    assert len(await _wait_for_rows(hass, cost_sid, day_start, day_end, 24)) == 24

    store = ImportStoreData(account_key=account_key, completed_local_dates=[day.isoformat()])
    assert await async_migrate_coarse_provenance(hass, account_key, store) is True
    assert store.coarse_kwh_dates == {day.isoformat(): "daily"}
    assert store.coarse_cost_dates == {day.isoformat(): "daily"}
    assert store.completed_local_dates == []

    batch = [_maybe_null_hour(account_key, day_start, 15.0, 3.0)] + [
        _maybe_null_hour(
            account_key,
            day_start + timedelta(hours=hour),
            None if hour == 7 else 1.0,
            None if hour == 7 else 0.25,
        )
        for hour in range(1, 24)
    ]
    assert validate_hourly_day(day, batch, clip_boundary=False) == (True, "complete_with_gap")
    stage_coarse_totals(store, batch, include_cost=True)
    await async_import_with_baseline(hass, account_key, batch, coarse_record=store)
    await async_wait_recorder_queue(hass)

    kwh_rows = (await _read_rows(hass, kwh_sid, day_start, day_end))[kwh_sid]
    cost_rows = (await _read_rows(hass, cost_sid, day_start, day_end))[cost_sid]
    assert sum(float(row["state"]) for row in kwh_rows) == pytest.approx(37.0)
    assert sum(float(row["state"]) for row in cost_rows) == pytest.approx(3.0 + 22 * 0.25)
    assert float(kwh_rows[7]["state"]) == 0.0
    assert store.coarse_kwh_dates == {}
    assert store.coarse_cost_dates == {}


@pytest.mark.asyncio
async def test_monthly_total_over_a_month_of_daily_totals_is_kept_out(recorder_mock, hass):
    """Review finding F2: DAILY totals own September, so its MONTHLY total is not added."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recordermonthkept45"
    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    store = ImportStoreData(account_key=account_key)
    days = [date(2025, 9, offset) for offset in range(1, 31)]
    daily = [
        _row(
            account_key, local_day_bounds(day)[0], 20.0, resolution=UsageResolution.DAILY, end=local_day_bounds(day)[1]
        )
        for day in days
    ]
    stage_coarse_totals(store, daily, include_cost=False)
    await async_import_with_baseline(hass, account_key, daily, include_cost=False, coarse_record=store)
    await async_wait_recorder_queue(hass)
    assert store.coarse_kwh_dates == {day.isoformat(): "daily" for day in days}

    first, _ = local_day_bounds(days[0])
    october, _ = local_day_bounds(date(2025, 10, 1))
    monthly = [_row(account_key, first, 600.0, resolution=UsageResolution.MONTHLY, end=october)]
    # Same order as ``_async_import_batch``: write-ahead, import, put back kept days.
    staged = stage_coarse_totals(store, monthly, include_cost=False)
    assert store.coarse_kwh_dates["2025-09-01"] == "monthly"
    result = await async_import_with_baseline(hass, account_key, monthly, include_cost=False, coarse_record=store)
    staged.restore(store, kwh_days=result.coarse_kwh.kept, cost_days=result.coarse_cost.kept)
    await async_wait_recorder_queue(hass)

    assert result.coarse_kwh.kept == ("2025-09-01",)
    rows = (await _read_rows(hass, sid, first, october))[sid]
    assert sum(float(row["state"]) for row in rows) == pytest.approx(600.0)
    assert store.coarse_kwh_dates == {day.isoformat(): "daily" for day in days}


@pytest.mark.asyncio
async def test_partial_hours_wait_for_the_record_when_its_first_read_fails(recorder_mock, hass, monkeypatch):
    """Review finding on PR 71: a failed migration read must not let partial hours add to a DAILY total.

    Drives a backfill batch through a real coordinator, so the gate, the
    retried migration, and the import all run against the real recorder.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recorderpr71gate"
    day = date(2025, 7, 2)
    day_start, day_end = local_day_bounds(day)
    sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    # A DAILY total stored by an older version: one 30 kWh row at midnight, no record of it.
    async_add_external_statistics(hass, _build_consumption_metadata(account_key), [_stat_row(day_start, 30.0, 30.0)])
    assert len(await _wait_for_rows(hass, sid, day_start, day_end, 1)) == 1

    entry = MagicMock()
    entry.entry_id = "entry-pr71"
    entry.data = {"account_id": "acct", "account_key": account_key}
    entry.options = {"include_cost": False}
    coord = PGECoordinator(hass, entry, MagicMock(account_key=account_key), MagicMock())
    coord.async_refresh_lifetime_totals = AsyncMock()
    store = coord.import_store
    store.completed_local_dates = [day.isoformat()]  # the DAILY backfill closed the day
    assert store.coarse_provenance_migration_done is False

    # The migration's first recorder read fails; the import's own reads and
    # every later read work (the upgrade case in the finding).
    real_read = stats_mod._async_get_stats_map
    real_migrate = coordinator_mod.async_migrate_coarse_provenance
    migrations = {"count": 0}

    async def _failing_read(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("recorder read failed")

    async def _migrate(*args, **kwargs):
        migrations["count"] += 1
        if migrations["count"] > 1:
            return await real_migrate(*args, **kwargs)
        monkeypatch.setattr(stats_mod, "_async_get_stats_map", _failing_read)
        try:
            return await real_migrate(*args, **kwargs)
        finally:
            monkeypatch.setattr(stats_mod, "_async_get_stats_map", real_read)

    monkeypatch.setattr(coordinator_mod, "async_migrate_coarse_provenance", _migrate)
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())

    partial = [_row(account_key, day_start + timedelta(hours=5), 2.0)]

    async def _day_states() -> list[float]:
        await async_wait_recorder_queue(hass)
        rows = (await _read_rows(hass, sid, day_start, day_end)).get(sid) or []
        return [float(row["state"]) for row in rows]

    # The read fails: the batch is deferred and nothing is written (without
    # the gate the hour lands on top of the total: [30.0, 2.0]).
    result = await backfill._async_import_batch(hass, entry.entry_id, coord, partial)
    assert await _day_states() == [30.0]
    assert result == backfill.BATCH_DEFERRED
    assert migrations["count"] == 1
    assert store.coarse_provenance_migration_done is False
    assert store.dirty_from is None

    # The read works: the record is built first, then the partial hour defers to the total.
    assert await backfill._async_import_batch(hass, entry.entry_id, coord, partial) == backfill.BATCH_OK
    assert migrations["count"] == 2
    assert store.coarse_provenance_migration_done is True
    assert store.coarse_kwh_dates == {day.isoformat(): "daily"}
    states = await _day_states()
    assert sum(states) == pytest.approx(30.0)
    rows = (await _read_rows(hass, sid, day_start, day_end))[sid]
    assert float(rows[-1]["sum"]) == pytest.approx(30.0)


_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _raw_hour(day: date, hour: int, kwh: str, amount: float) -> dict:
    """One HOURLY ``getUsageCompare`` row (naive Pacific wall time)."""
    return {
        "intervalTime": f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year} {hour:02d}:00:00",
        "kwh": kwh,
        "intervalSize": 60,
        "usageStatus": "kWh-Delivered",
        "amount": amount,
        "startDate": None,
        "endDate": None,
        "temperature": "48",
    }


@pytest.mark.asyncio
async def test_fall_back_day_hourly_download_replaces_its_daily_total(recorder_mock, hass):
    """Fork issue 19: the 25-hour day that fell back to a DAILY total is downloaded hourly again.

    The owner's store: 2026-11-01 complete with ``"daily"``, 27.0 kWh and a 0.0
    cost (a zero total, not recorded) on the 07:00 UTC midnight row. PGE sent
    the repeated 01:00 hour once, so the parser adds an explicit null hour at
    09:00 UTC. The day keeps a real 12.5 kWh midnight hour (issue 45).
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recorderfallback19"
    day = date(2026, 11, 1)
    day_start, day_end = local_day_bounds(day)
    assert day_end - day_start == timedelta(hours=25)
    next_start, next_end = local_day_bounds(day + timedelta(days=1))
    prior_start, _ = local_day_bounds(day - timedelta(days=1))
    kwh_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    store = ImportStoreData(account_key=account_key, coarse_provenance_migration_done=True)

    # The day before (hourly), the parked DAILY total, the day after (hourly).
    prior = [_hour_with_cost(account_key, prior_start + timedelta(hours=h), 1.0, 0.25) for h in range(2)]
    await async_import_with_baseline(hass, account_key, prior, coarse_record=store)
    daily = [
        UsageInterval(
            account_key=account_key,
            resolution=UsageResolution.DAILY,
            start=day_start,
            end=day_end,
            kwh=Decimal("27.0"),
            amount=Decimal("0"),
            temperature=None,
            usage_status=None,
            interval_size=None,
            source_timestamp=None,
        )
    ]
    stage_coarse_totals(store, daily, include_cost=True)
    await async_import_with_baseline(hass, account_key, daily, coarse_record=store)
    after = [_hour_with_cost(account_key, next_start + timedelta(hours=h), 2.0, 0.5) for h in range(24)]
    await async_import_with_baseline(hass, account_key, after, coarse_record=store)
    await async_wait_recorder_queue(hass)
    assert store.coarse_kwh_dates == {"2026-11-01": "daily"}
    assert store.coarse_cost_dates == {}
    parked = (await _read_rows(hass, kwh_sid, day_start, day_end))[kwh_sid]
    assert [float(row["state"]) for row in parked] == [27.0]
    assert float((await _read_rows(hass, kwh_sid, next_start, next_end))[kwh_sid][-1]["sum"]) == pytest.approx(
        2.0 + 27.0 + 48.0
    )

    # The hourly download, parsed from the live shape (01:00 sent once).
    raw = [_raw_hour(day, hour, "12.5" if hour == 0 else "1.25", 3.50 if hour == 0 else 0.25) for hour in range(24)] + [
        _raw_hour(day + timedelta(days=1), 0, "2.0", 0.5)
    ]
    response = _parse_usage_response(
        {"data": {"getUsageCompare": {"hourlyUsageList": raw}}}, UsageResolution.HOURLY, account_key
    )
    clipped = clip_hourly_to_local_day(day, response.intervals)
    assert validate_hourly_day(day, clipped, clip_boundary=False) == (True, "complete_with_gap")
    stage_coarse_totals(store, clipped, include_cost=True)
    result = await async_import_with_baseline(hass, account_key, clipped, coarse_record=store)
    await async_wait_recorder_queue(hass)

    gap = datetime(2026, 11, 1, 9, tzinfo=UTC)
    kwh_rows = (await _read_rows(hass, kwh_sid, day_start, day_end))[kwh_sid]
    cost_rows = (await _read_rows(hass, cost_sid, day_start, day_end))[cost_sid]
    expected_starts = [s for s in (day_start + timedelta(hours=h) for h in range(25)) if s != gap]
    assert [_as_utc_datetime(row["start"]) for row in kwh_rows] == expected_starts
    assert [_as_utc_datetime(row["start"]) for row in cost_rows] == expected_starts
    assert [float(row["state"]) for row in kwh_rows] == pytest.approx([12.5, *[1.25] * 23])
    assert [float(row["state"]) for row in cost_rows] == pytest.approx([3.50, *[0.25] * 23])
    assert float(kwh_rows[-1]["sum"]) == pytest.approx(2.0 + 12.5 + 23 * 1.25)
    assert float(cost_rows[-1]["sum"]) == pytest.approx(0.5 + 3.50 + 23 * 0.25)
    assert result.coarse_kwh.retired == ("2026-11-01",)
    assert store.coarse_kwh_dates == {}
    assert store.coarse_cost_dates == {}

    # The day after moved with the new total: sums stay consistent and rising.
    later = (await _read_rows(hass, kwh_sid, next_start, next_end))[kwh_sid]
    sums = [float(row["sum"]) for row in later]
    assert sums == sorted(sums)
    assert sums[-1] == pytest.approx(2.0 + 12.5 + 23 * 1.25 + 48.0)
    later_cost = (await _read_rows(hass, cost_sid, next_start, next_end))[cost_sid]
    assert float(later_cost[-1]["sum"]) == pytest.approx(0.5 + 3.50 + 23 * 0.25 + 24 * 0.5)


@pytest.mark.asyncio
async def test_daily_total_over_a_complete_fall_back_hourly_day_is_rejected(recorder_mock, hass):
    """Fork issue 19: 24 stored hours (no row at the 09:00 UTC gap) keep the day; no record entry survives.

    The day can meet a DAILY total again after its hourly import, for example
    when an ack failure marks it failed and the same job's daily tier fetches it.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recorderfallback19r"
    day = date(2026, 11, 1)
    day_start, day_end = local_day_bounds(day)
    kwh_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    store = ImportStoreData(account_key=account_key, coarse_provenance_migration_done=True)

    raw = [_raw_hour(day, hour, "12.5" if hour == 0 else "1.25", 3.50 if hour == 0 else 0.25) for hour in range(24)] + [
        _raw_hour(day + timedelta(days=1), 0, "2.0", 0.5)
    ]
    response = _parse_usage_response(
        {"data": {"getUsageCompare": {"hourlyUsageList": raw}}}, UsageResolution.HOURLY, account_key
    )
    hourly = clip_hourly_to_local_day(day, response.intervals)
    await async_import_with_baseline(hass, account_key, hourly, coarse_record=store)
    await async_wait_recorder_queue(hass)

    daily = [
        UsageInterval(
            account_key=account_key,
            resolution=UsageResolution.DAILY,
            start=day_start,
            end=day_end,
            kwh=Decimal("27.0"),
            amount=Decimal("6.00"),
            temperature=None,
            usage_status=None,
            interval_size=None,
            source_timestamp=None,
        )
    ]
    stage_coarse_totals(store, daily, include_cost=True)
    assert store.coarse_kwh_dates == {"2026-11-01": "daily"}
    assert store.coarse_cost_dates == {"2026-11-01": "daily"}
    result = await async_import_with_baseline(hass, account_key, daily, coarse_record=store)
    await async_wait_recorder_queue(hass)

    assert result.coarse_kwh.rejected == ("2026-11-01",)
    assert result.coarse_cost.rejected == ("2026-11-01",)
    assert store.coarse_kwh_dates == {}
    assert store.coarse_cost_dates == {}
    kwh_rows = (await _read_rows(hass, kwh_sid, day_start, day_end))[kwh_sid]
    cost_rows = (await _read_rows(hass, cost_sid, day_start, day_end))[cost_sid]
    assert [float(row["state"]) for row in kwh_rows] == pytest.approx([12.5, *[1.25] * 23])
    assert [float(row["state"]) for row in cost_rows] == pytest.approx([3.50, *[0.25] * 23])
    assert float(kwh_rows[-1]["sum"]) == pytest.approx(12.5 + 23 * 1.25)


# --- A DAILY total over a day with PGE null hours (fork issue 170) ---------------------

NULL_DAY = date(2025, 12, 17)  # the owner's day with 6 null hours
NULL_HOURS = (0, 1, 2, 13, 14, 15)  # without the record, a null midnight takes the total
REAL_MIDNIGHT_DAY = date(2025, 12, 18)


def _null_hours_day(account_key: str, day: date, null_hours: tuple[int, ...]) -> list[UsageInterval]:
    """A complete_with_gap HOURLY day: a real 12.5 kWh / $3.50 hour, an exported hour, the rest 1.25 kWh."""
    day_start, _ = local_day_bounds(day)
    rows = []
    for hour in range(24):
        if hour in null_hours:
            kwh, amount = None, None
        elif hour == 18:
            kwh, amount = 12.5, 3.50
        elif hour == 12:
            kwh, amount = -0.75, -0.08  # net export: return and compensation, consumption 0
        else:
            kwh, amount = 1.25, 0.25
        rows.append(_maybe_null_hour(account_key, day_start + timedelta(hours=hour), kwh, amount))
    return rows


def _daily_total(account_key: str, day: date, kwh: str, amount: str) -> UsageInterval:
    day_start, day_end = local_day_bounds(day)
    return UsageInterval(
        account_key=account_key,
        resolution=UsageResolution.DAILY,
        start=day_start,
        end=day_end,
        kwh=Decimal(kwh),
        amount=Decimal(amount),
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


def _real_coordinator(hass, account_key: str, monkeypatch) -> PGECoordinator:
    entry = MagicMock()
    entry.entry_id = f"entry-{account_key}"
    entry.data = {"account_id": "acct", "account_key": account_key}
    entry.options = {"include_cost": True}
    coord = PGECoordinator(hass, entry, MagicMock(account_key=account_key), MagicMock())
    coord.async_refresh_lifetime_totals = AsyncMock()
    coord.import_store.coarse_provenance_migration_done = True
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())
    return coord


async def _series_states(hass, statistic_id: str, day: date) -> list[tuple[datetime, float, float]]:
    await async_wait_recorder_queue(hass)
    day_start, day_end = local_day_bounds(day)
    rows = (await _read_rows(hass, statistic_id, day_start, day_end)).get(statistic_id) or []
    return [(_as_utc_datetime(row["start"]), float(row["state"]), float(row["sum"])) for row in rows]


@pytest.mark.asyncio
async def test_daily_total_over_a_day_with_recorded_null_hours_is_rejected(recorder_mock, hass, monkeypatch):
    """Fork issue 170: 18 stored hours plus 6 recorded null hours keep the day; no total is written.

    Two days: one whose null hours include midnight (the total would land on an
    empty row) and one whose midnight hour is a real 12.5 kWh / $3.50 (issue 45).
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recordernull170"
    coord = _real_coordinator(hass, account_key, monkeypatch)
    store = coord.import_store
    kwh_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    return_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_RETURN)
    real_midnight_nulls = (3, 4, 5, 13, 14, 15)
    days = {NULL_DAY: NULL_HOURS, REAL_MIDNIGHT_DAY: real_midnight_nulls}

    hourly: list[UsageInterval] = []
    for day, nulls in days.items():
        rows = _null_hours_day(account_key, day, nulls)
        if day == REAL_MIDNIGHT_DAY:
            rows[0] = _maybe_null_hour(account_key, rows[0].start, 12.5, 3.50)
        assert validate_hourly_day(day, rows, clip_boundary=False) == (True, "complete_with_gap")
        hourly.extend(rows)
    isos = [day.isoformat() for day in days]
    assert await backfill._async_import_batch(hass, coord.entry.entry_id, coord, hourly, complete_days=isos) == (
        backfill.BATCH_OK
    )
    assert set(store.hourly_null_hours) == set(isos)
    assert store.hourly_null_hours[NULL_DAY.isoformat()] == sorted(
        (local_day_bounds(NULL_DAY)[0] + timedelta(hours=h)).isoformat() for h in NULL_HOURS
    )

    before = {
        sid: {day: await _series_states(hass, sid, day) for day in days} for sid in (kwh_sid, cost_sid, return_sid)
    }
    for day in days:
        assert len(before[kwh_sid][day]) == 18
        assert len(before[cost_sid][day]) == 18
    assert [state for _, state, _ in before[kwh_sid][REAL_MIDNIGHT_DAY]][0] == 12.5
    assert sum(state for _, state, _ in before[kwh_sid][NULL_DAY]) == pytest.approx(12.5 + 16 * 1.25)
    assert sum(state for _, state, _ in before[return_sid][NULL_DAY]) == pytest.approx(0.75)

    # The DAILY tier of the same job fetches both days (a soft ack failure marked them failed).
    store.completed_local_dates = []
    totals = [_daily_total(account_key, day, "33.0", "7.50") for day in days]
    assert await backfill._async_import_batch(hass, coord.entry.entry_id, coord, totals, complete_days=isos) == (
        backfill.BATCH_OK
    )

    for sid in (kwh_sid, cost_sid, return_sid):
        for day in days:
            assert await _series_states(hass, sid, day) == before[sid][day], (sid, day)
    assert store.coarse_kwh_dates == {}
    assert store.coarse_cost_dates == {}
    assert sorted(store.completed_local_dates) == isos
    assert set(store.hourly_null_hours) == set(isos)


@pytest.mark.asyncio
async def test_null_hour_day_keeps_its_hours_through_a_cost_ack_failure_and_a_reset(recorder_mock, hass, monkeypatch):
    """Both ways of issue 170, through the backfill tiers.

    1. The hourly tier imports the day, its cost ack fails (soft), the day is
       marked failed, and the same job's daily tier fetches its DAILY total.
    2. ``reset_import_checkpoint``, then the daily tier fetches the day again
       (as after a transient hourly fetch failure inside a full backfill).
    Each DAILY total is rejected and the day is completed.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "recordernull170t"
    coord = _real_coordinator(hass, account_key, monkeypatch)
    coord.async_persist_sync_progress = AsyncMock()
    coord.update_sync_progress(total=10, done=0)
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    store = coord.import_store
    iso = NULL_DAY.isoformat()
    kwh_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)

    async def _fetch(_coordinator, day):
        return day, _null_hours_day(account_key, day, NULL_HOURS)

    monkeypatch.setattr(backfill, "async_fetch_hourly_day", _fetch)
    real_ack = stats_mod.async_ack_external_statistics
    failed_acks: list[str] = []

    async def _ack(hass_, *, statistic_id, **kwargs):
        if statistic_id == cost_sid and not failed_acks:
            failed_acks.append(statistic_id)
            raise RuntimeError("cost ack timed out")
        return await real_ack(hass_, statistic_id=statistic_id, **kwargs)

    monkeypatch.setattr(stats_mod, "async_ack_external_statistics", _ack)

    assert await backfill._async_backfill_hourly(hass, coord.entry.entry_id, coord, NULL_DAY, NULL_DAY) is False
    assert failed_acks == [cost_sid]
    assert store.failed_local_dates == [iso]
    assert iso not in store.completed_local_dates
    assert iso in store.hourly_null_hours
    kwh_before = await _series_states(hass, kwh_sid, NULL_DAY)
    cost_before = await _series_states(hass, cost_sid, NULL_DAY)
    assert len(kwh_before) == 18
    assert len(cost_before) == 18
    assert kwh_before[-1][2] == pytest.approx(12.5 + 16 * 1.25)

    requests: list[UsageResolution] = []

    async def _daily(start, end, resolution):
        requests.append(resolution)
        return UsageResponse(resolution, [_daily_total(account_key, NULL_DAY, "33.0", "7.50")], None, None, None, None)

    coord.async_get_usage_with_auth_retry = _daily

    async def _daily_tier_rejects_the_total() -> None:
        assert await backfill._async_backfill_daily(hass, coord.entry.entry_id, coord, NULL_DAY, NULL_DAY) is False
        assert await _series_states(hass, kwh_sid, NULL_DAY) == kwh_before
        assert await _series_states(hass, cost_sid, NULL_DAY) == cost_before
        assert store.coarse_kwh_dates == {}
        assert store.coarse_cost_dates == {}
        assert store.completed_local_dates == [iso]
        assert store.failed_local_dates == []

    await _daily_tier_rejects_the_total()
    assert requests == [UsageResolution.DAILY]

    await coord.async_reset_checkpoint()
    assert store.completed_local_dates == []
    assert iso in store.hourly_null_hours  # not import progress: the reset keeps it
    await _daily_tier_rejects_the_total()
    assert requests == [UsageResolution.DAILY, UsageResolution.DAILY]


@pytest.mark.parametrize("migrated_by", ["start", "reset"])
@pytest.mark.asyncio
async def test_null_hour_day_stored_by_an_older_version_keeps_its_hours_after_a_reset(
    recorder_mock, hass, monkeypatch, migrated_by
):
    """Fork issue 170 review: a null-hour day completed hourly before the record existed.

    Once older than ``hourly_backfill_days`` it is never downloaded hourly
    again, so only the one-time migration can give it an entry. After
    ``reset_import_checkpoint`` the DAILY tier visits it with no fetch failure
    needed. The migration runs at start, or else first thing in the reset.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = f"recordernull170{migrated_by}"
    coord = _real_coordinator(hass, account_key, monkeypatch)
    coord.async_persist_sync_progress = AsyncMock()
    coord.update_sync_progress(total=10, done=0)
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    iso = NULL_DAY.isoformat()
    kwh_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_sid = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    nulls = (2, 3, 4, 13, 14, 15)

    hourly = _null_hours_day(account_key, NULL_DAY, nulls)
    hourly[0] = _maybe_null_hour(account_key, hourly[0].start, 12.5, 3.50)  # a real 12.5 kWh / $3.50 midnight
    assert validate_hourly_day(NULL_DAY, hourly, clip_boundary=False) == (True, "complete_with_gap")
    assert await backfill._async_import_batch(hass, coord.entry.entry_id, coord, hourly, complete_days=[iso]) == (
        backfill.BATCH_OK
    )
    # The Store as 0.14.4 left it: neither the record nor the migration flag.
    old = coord.import_store.to_dict()
    del old["hourly_null_hours"]
    del old["null_hours_migration_done"]
    coord._import_store = store = ImportStoreData.from_dict(old)
    assert store.hourly_null_hours == {}
    assert store.null_hours_migration_done is False
    assert store.completed_local_dates == [iso]

    kwh_before = await _series_states(hass, kwh_sid, NULL_DAY)
    cost_before = await _series_states(hass, cost_sid, NULL_DAY)
    assert len(kwh_before) == 18
    assert kwh_before[0][1] == 12.5
    assert cost_before[0][1] == pytest.approx(3.50)

    if migrated_by == "start":
        await coord.async_migrate_null_hours_if_needed()
        assert store.null_hours_migration_done is True
    await coord.async_reset_checkpoint()
    assert store.completed_local_dates == []
    assert store.hourly_null_hours == {
        iso: sorted((local_day_bounds(NULL_DAY)[0] + timedelta(hours=h)).isoformat() for h in nulls)
    }

    async def _daily(start, end, resolution):
        return UsageResponse(resolution, [_daily_total(account_key, NULL_DAY, "33.0", "7.50")], None, None, None, None)

    coord.async_get_usage_with_auth_retry = _daily
    assert await backfill._async_backfill_daily(hass, coord.entry.entry_id, coord, NULL_DAY, NULL_DAY) is False

    assert await _series_states(hass, kwh_sid, NULL_DAY) == kwh_before
    assert await _series_states(hass, cost_sid, NULL_DAY) == cost_before
    assert store.coarse_kwh_dates == {}
    assert store.completed_local_dates == [iso]
