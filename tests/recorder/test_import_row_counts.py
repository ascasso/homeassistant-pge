"""Rows an import writes and reads on the real recorder (fork issue 52, step 3a).

Run:
  .venv/bin/python -m pytest tests/recorder/test_import_row_counts.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from homeassistant.components.recorder import statistics as recorder_statistics
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.setup import async_setup_component

from custom_components.pge_energy.const import (
    STATISTIC_ID_SUFFIX_COMPENSATION,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_TEMPERATURE,
)
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import (
    _as_utc_datetime,
    _get_statistic_id,
    async_import_with_baseline,
    async_wait_recorder_queue,
    stage_coarse_totals,
)
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import local_day_bounds
from tests.recorder.row_counter import RecorderRowCounter

_CUMULATIVE = (
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_COMPENSATION,
)
_READ_FROM = datetime(2025, 1, 1, tzinfo=UTC)
_READ_TO = datetime(2025, 9, 1, tzinfo=UTC)


def _iv(
    account_key: str,
    start: datetime,
    kwh: float | None,
    amount: float | None = None,
    temperature: float | None = None,
    *,
    resolution: UsageResolution = UsageResolution.HOURLY,
    end: datetime | None = None,
) -> UsageInterval:
    return UsageInterval(
        account_key=account_key,
        resolution=resolution,
        start=start,
        end=end or start + timedelta(hours=1),
        kwh=None if kwh is None else Decimal(str(kwh)),
        amount=None if amount is None else Decimal(str(amount)),
        temperature=None if temperature is None else Decimal(str(temperature)),
        usage_status="kWh-Delivered",
        interval_size=900,
        source_timestamp=None,
    )


def _hourly_day(
    account_key: str,
    day: date,
    kwh: float | None,
    amount: float | None = None,
    temperature: float | None = None,
) -> list[UsageInterval]:
    day_start, _ = local_day_bounds(day)
    return [
        _iv(
            account_key,
            day_start + timedelta(hours=hour),
            kwh,
            amount,
            None if temperature is None else temperature + hour * 0.5,
        )
        for hour in range(24)
    ]


def _coarse(
    account_key: str,
    first: date,
    last: date,
    kwh: float,
    amount: float,
    temperature: float | None,
    resolution: UsageResolution,
) -> UsageInterval:
    start, _ = local_day_bounds(first)
    _, end = local_day_bounds(last)
    return _iv(account_key, start, kwh, amount, temperature, resolution=resolution, end=end)


def _apply_expected(expected: dict[str, dict[datetime, float]], intervals: Iterable[UsageInterval]) -> None:
    """What the recorder must hold after an import, written out independently of the code."""
    for iv in intervals:
        start = iv.start.astimezone(UTC)
        hourly = iv.resolution == UsageResolution.HOURLY
        if iv.temperature is not None:
            expected[STATISTIC_ID_SUFFIX_TEMPERATURE][start] = float(iv.temperature)
        if iv.kwh is None:
            continue
        kwh = float(iv.kwh)
        expected[STATISTIC_ID_SUFFIX_CONSUMPTION][start] = max(kwh, 0.0)
        if hourly:
            expected[STATISTIC_ID_SUFFIX_RETURN][start] = max(-kwh, 0.0)
        if iv.amount is not None:
            amount = float(iv.amount)
            expected[STATISTIC_ID_SUFFIX_COST][start] = max(amount, 0.0)
            if hourly and kwh < 0 and amount < 0:
                expected[STATISTIC_ID_SUFFIX_COMPENSATION][start] = -amount


async def _stored(hass, statistic_id: str) -> list[dict]:
    result = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        _READ_FROM,
        _READ_TO,
        {statistic_id},
        "hour",
        None,
        {"state", "sum", "mean", "min", "max"},
    )
    return result.get(statistic_id) or []


async def _import(hass, account_key: str, store: ImportStoreData, intervals: list[UsageInterval]) -> None:
    stage_coarse_totals(store, intervals, include_cost=True)
    await async_import_with_baseline(hass, account_key, intervals, coarse_record=store)
    await async_wait_recorder_queue(hass)


@pytest.mark.asyncio
async def test_mixed_history_keeps_every_state_and_sum(recorder_mock, hass):
    """Same input, same rows: states, sums and temperatures across tiers, gaps, and re-imports.

    Covers a real 12 kWh hour at midnight, a null hour that still carries a
    temperature, hours with no temperature, an export hour, a MONTHLY total
    more than 40 days before the next row, a DAILY total between hourly days,
    a temperature-only correction of a day with later days stored, and a
    partial correction of the newest day.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    key = "recorderrows52mix"
    store = ImportStoreData(account_key=key)
    expected: dict[str, dict[datetime, float]] = {
        suffix: {} for suffix in (*_CUMULATIVE, STATISTIC_ID_SUFFIX_TEMPERATURE)
    }

    d2_start, _ = local_day_bounds(date(2025, 7, 2))
    day2 = [_iv(key, d2_start, 12.0, 3.50, 70.0)]
    for hour in range(1, 24):
        start = d2_start + timedelta(hours=hour)
        if hour == 7:
            day2.append(_iv(key, start, None, None, 60.0))
        elif hour in (10, 11, 12):
            day2.append(_iv(key, start, 1.0, 0.25, None))
        else:
            day2.append(_iv(key, start, 1.0, 0.25, 70.0 + hour * 0.5))
    day3 = _hourly_day(key, date(2025, 7, 3), 1.5, 0.30, 72.0)
    day3[13] = _iv(key, day3[13].start, -0.5, -0.05, 80.0)
    monthly = _coarse(key, date(2025, 4, 1), date(2025, 4, 30), 600.0, 90.0, 50.0, UsageResolution.MONTHLY)
    day1 = _hourly_day(key, date(2025, 6, 20), 1.0, 0.20, 65.0)
    day2_temps = [
        dataclasses.replace(iv, temperature=None if iv.temperature is None else iv.temperature + 1) for iv in day2
    ]
    daily = _coarse(key, date(2025, 6, 25), date(2025, 6, 25), 30.0, 6.0, 71.0, UsageResolution.DAILY)
    correction = [_iv(key, iv.start, 2.0, 0.40, 73.0) for iv in day3[:5]]

    for batch in (day2, day3, [monthly], day1, day2_temps, [daily], correction):
        await _import(hass, key, store, batch)
        _apply_expected(expected, batch)

    for suffix in _CUMULATIVE:
        sid = _get_statistic_id(key, suffix)
        rows = await _stored(hass, sid)
        want = sorted(expected[suffix].items())
        assert [_as_utc_datetime(row["start"]) for row in rows] == [start for start, _ in want], suffix
        assert [float(row["state"]) for row in rows] == pytest.approx([state for _, state in want]), suffix
        running = 0.0
        sums = []
        for _, state in want:
            running += state
            sums.append(running)
        assert [float(row["sum"]) for row in rows] == pytest.approx(sums), suffix

    temp_rows = await _stored(hass, _get_statistic_id(key, STATISTIC_ID_SUFFIX_TEMPERATURE))
    want_temp = sorted(expected[STATISTIC_ID_SUFFIX_TEMPERATURE].items())
    assert [_as_utc_datetime(row["start"]) for row in temp_rows] == [start for start, _ in want_temp]
    for row, (_, value) in zip(temp_rows, want_temp, strict=True):
        # Home Assistant returns no state for a mean-only series.
        assert row.get("state") is None
        assert float(row["mean"]) == pytest.approx(value)
        assert float(row["min"]) == pytest.approx(value)
        assert float(row["max"]) == pytest.approx(value)
        assert row.get("sum") is None
    # The scenario really has the shapes it claims.
    assert expected[STATISTIC_ID_SUFFIX_CONSUMPTION][d2_start.astimezone(UTC)] == 12.0
    assert (d2_start + timedelta(hours=7)).astimezone(UTC) not in expected[STATISTIC_ID_SUFFIX_CONSUMPTION]
    assert (d2_start + timedelta(hours=7)).astimezone(UTC) in expected[STATISTIC_ID_SUFFIX_TEMPERATURE]
    assert (d2_start + timedelta(hours=10)).astimezone(UTC) not in expected[STATISTIC_ID_SUFFIX_TEMPERATURE]
    assert len(expected[STATISTIC_ID_SUFFIX_COMPENSATION]) == 1


@pytest.mark.asyncio
async def test_temperature_reimport_writes_only_the_incoming_day(
    recorder_mock, hass, recorder_rows: RecorderRowCounter
):
    """A new temperature for one day writes and reads that day only; later days keep their values."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    key = "recorderrows52temp"
    days = [date(2025, 7, 1) + timedelta(days=offset) for offset in range(5)]
    for day in days:
        await async_import_with_baseline(hass, key, _hourly_day(key, day, 1.0, None, 60.0))
    await async_wait_recorder_queue(hass)

    temp_sid = _get_statistic_id(key, STATISTIC_ID_SUFFIX_TEMPERATURE)
    recorder_rows.reset()
    await async_import_with_baseline(hass, key, _hourly_day(key, days[1], 1.0, None, 90.0))
    await async_wait_recorder_queue(hass)

    assert recorder_rows.written[temp_sid] == 24
    assert recorder_rows.read[temp_sid] == 24  # the ack of the written rows, nothing more
    assert recorder_rows.read_calls[temp_sid] == 1

    rows = await _stored(hass, temp_sid)
    assert len(rows) == 5 * 24
    by_day = [[float(row["mean"]) for row in rows[i * 24 : (i + 1) * 24]] for i in range(5)]
    hours = [hour * 0.5 for hour in range(24)]
    assert by_day[1] == pytest.approx([90.0 + h for h in hours])
    for index in (0, 2, 3, 4):
        assert by_day[index] == pytest.approx([60.0 + h for h in hours])


@pytest.mark.asyncio
async def test_poll_anchor_reads_a_day_not_the_whole_history(recorder_mock, hass, recorder_rows: RecorderRowCounter):
    """A 7-day correction window over 60 stored days reads rows linear in the window."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    key = "recorderrows52poll"
    first = date(2025, 5, 1)
    days = [first + timedelta(days=offset) for offset in range(60)]
    history = [iv for day in days for iv in _hourly_day(key, day, 1.0)]
    await async_import_with_baseline(hass, key, history)
    await async_wait_recorder_queue(hass)

    sid = _get_statistic_id(key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    window = [iv for day in days[-7:] for iv in _hourly_day(key, day, 1.0)]
    window_start = window[0].start.astimezone(UTC)
    recorder_rows.reset()
    await async_import_with_baseline(hass, key, window)
    await async_wait_recorder_queue(hass)

    # Stored-row read + ack (7 x 24 each), the 1-day anchor window, two last-row reads.
    assert recorder_rows.read[sid] <= 2 * 7 * 24 + 24 + 2
    assert all(
        call.start is not None and call.start >= window_start - timedelta(days=1) for call in recorder_rows.period_reads
    )

    rows = await _stored(hass, sid)
    assert len(rows) == 60 * 24
    assert float(rows[-1]["sum"]) == pytest.approx(60 * 24.0)


@pytest.mark.asyncio
async def test_anchor_finds_a_monthly_total_before_a_long_gap(recorder_mock, hass, recorder_rows: RecorderRowCounter):
    """No row in the 40 days before the insert: the lookup widens and anchors on the MONTHLY total."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    key = "recorderrows52gap"
    store = ImportStoreData(account_key=key)
    monthly = _coarse(key, date(2025, 4, 1), date(2025, 4, 30), 600.0, 90.0, None, UsageResolution.MONTHLY)
    await _import(hass, key, store, [monthly])
    await _import(hass, key, store, _hourly_day(key, date(2025, 7, 5), 1.0))

    sid = _get_statistic_id(key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    inserted = _hourly_day(key, date(2025, 7, 1), 2.0)
    changed_from = inserted[0].start.astimezone(UTC)
    recorder_rows.reset()
    await _import(hass, key, store, inserted)

    anchor_reads = [
        call for call in recorder_rows.period_reads if call.statistic_id == sid and call.end == changed_from
    ]
    assert [(call.start, call.rows) for call in anchor_reads] == [
        (changed_from - timedelta(days=1), 0),
        (changed_from - timedelta(days=40), 0),
        (datetime(2019, 1, 1, tzinfo=UTC), 1),
    ]

    rows = await _stored(hass, sid)
    states = [float(row["state"]) for row in rows]
    assert states == pytest.approx([600.0, *[2.0] * 24, *[1.0] * 24])
    sums = [float(row["sum"]) for row in rows]
    assert sums[1] == pytest.approx(602.0)
    assert sums[24] == pytest.approx(648.0)
    assert sums[-1] == pytest.approx(672.0)


@pytest.mark.asyncio
async def test_each_import_writes_every_row_once(recorder_mock, hass, recorder_rows: RecorderRowCounter):
    """The ack's first verify sees the rows the import just queued, so nothing is written twice (fork issue 106).

    The recorder's own ``async_block_till_done`` returned while its thread was
    still running the import it had taken off the queue; the first verify then
    missed rows and the ack wrote them again.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    key = "recorderrows106once"
    days = [date(2025, 7, 1) + timedelta(days=offset) for offset in range(6)]
    recorder_rows.reset()
    for day in days:
        await async_import_with_baseline(hass, key, _hourly_day(key, day, 1.0, 0.25, 60.0))

    assert recorder_rows.rewritten == {}
    assert recorder_rows.retry_read == {}
    for suffix in (STATISTIC_ID_SUFFIX_CONSUMPTION, STATISTIC_ID_SUFFIX_COST, STATISTIC_ID_SUFFIX_TEMPERATURE):
        assert recorder_rows.written[_get_statistic_id(key, suffix)] == len(days) * 24, suffix


@pytest.mark.asyncio
async def test_ack_rewrites_a_write_the_recorder_dropped(
    recorder_mock, hass, recorder_rows: RecorderRowCounter, monkeypatch: pytest.MonkeyPatch
):
    """Home Assistant can swallow a failed import job; the ack writes those rows again, once."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    key = "recorderrows106drop"
    cost_sid = _get_statistic_id(key, STATISTIC_ID_SUFFIX_COST)
    real_import = recorder_statistics.import_statistics
    dropped: list[str] = []

    def drop_first_cost_job(instance, metadata, statistics, table):
        # The recorder thread runs this; report success without writing, as a swallowed error does.
        if metadata["statistic_id"] == cost_sid and not dropped:
            dropped.append(cost_sid)
            return True
        return real_import(instance, metadata, statistics, table)

    monkeypatch.setattr(recorder_statistics, "import_statistics", drop_first_cost_job)
    recorder_rows.reset()
    await async_import_with_baseline(hass, key, _hourly_day(key, date(2025, 7, 1), 1.0, 0.25))

    assert dropped == [cost_sid]
    assert recorder_rows.rewritten == {cost_sid: 24}
    rows = await _stored(hass, cost_sid)
    assert [float(row["state"]) for row in rows] == pytest.approx([0.25] * 24)
    assert float(rows[-1]["sum"]) == pytest.approx(6.0)
