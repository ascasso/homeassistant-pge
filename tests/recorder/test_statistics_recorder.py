"""Recorder-backed import tests.

Run:
  .venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.setup import async_setup_component

from custom_components.pge_energy.const import (
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
)
from custom_components.pge_energy.day_validation import validate_hourly_day
from custom_components.pge_energy.models import UsageInterval, UsageResolution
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
