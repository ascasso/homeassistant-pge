"""How Home Assistant widens a day or month statistics read (fork issue 186).

``statistics_during_period`` (``recorder/statistics.py``,
``_statistics_during_period_with_session``, "Align start_time and end_time with
the period") moves the start back to the start of its period and the end to
the end of the period that holds it, in Home Assistant's local time zone:

- ``day``: an exclusive end at exactly local midnight still adds the whole next
  day.
- ``month``: a start in the middle of a month brings back the whole month, and
  an end on the 1st at 00:00 adds the whole next month.
- ``hour`` is not widened: only rows that start inside ``[start, end)`` come
  back.

The /pge panel relies on this. ``fetchStatisticSeries`` in ``frontend/data.js``
drops every row that starts at or after the requested end, and the Usage tab
builds its totals and month buckets from rows that lie inside the range. The
frontend tests check that against a stand-in recorder,
``tests/frontend/ha_recorder_standin.mjs``, which copies the behaviour pinned
here. If a Home Assistant update changes this test, change the stand-in with it.

Run:
  .venv/bin/python -m pytest tests/recorder/test_statistics_period_alignment.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.pge_energy.statistics import (
    _build_consumption_metadata,
    _get_statistic_id,
    async_wait_recorder_queue,
)

PACIFIC = ZoneInfo("America/Los_Angeles")
ACCOUNT_KEY = "alignmentkey0001"
STAT_ID = _get_statistic_id(ACCOUNT_KEY, "_consumption")
# 1 kWh in every hour from 2026-09-28 through 2026-11-05 (Pacific), so the
# fall-back day 2026-11-01 (25 hours) is inside.
FIRST = datetime(2026, 9, 28, tzinfo=PACIFIC)
LAST = datetime(2026, 11, 6, tzinfo=PACIFIC)


def _pacific(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=PACIFIC)


async def _import_hours(hass: HomeAssistant) -> int:
    rows = []
    start = FIRST.astimezone(UTC)
    end = LAST.astimezone(UTC)
    total = 0.0
    while start < end:
        total += 1.0
        rows.append({"start": start, "state": 1.0, "sum": total})
        start += timedelta(hours=1)
    async_add_external_statistics(hass, _build_consumption_metadata(ACCOUNT_KEY), rows)
    for _ in range(50):
        await async_wait_recorder_queue(hass)
        found = await _read(hass, FIRST, LAST, "hour")
        if len(found) == len(rows):
            return len(rows)
        await asyncio.sleep(0.05)
    raise AssertionError("the imported rows never became readable")


async def _read(hass: HomeAssistant, start: datetime, end: datetime, period: str) -> list[dict[str, Any]]:
    result = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        start.astimezone(UTC),
        end.astimezone(UTC),
        {STAT_ID},
        period,
        None,
        {"change", "sum"},
    )
    return list(result.get(STAT_ID) or [])


def _starts(rows: list[dict[str, Any]]) -> list[datetime]:
    return [datetime.fromtimestamp(row["start"], tz=PACIFIC) for row in rows]


async def test_day_and_month_reads_are_widened_to_whole_local_periods(recorder_mock: Any, hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("America/Los_Angeles")
    assert await async_setup_component(hass, "homeassistant", {})
    assert await _import_hours(hass) > 0

    # Day: one day asked for, with an exclusive end at exactly midnight.
    day = await _read(hass, _pacific(2026, 10, 10), _pacific(2026, 10, 11), "day")
    assert _starts(day) == [_pacific(2026, 10, 10), _pacific(2026, 10, 11)]
    assert [row["change"] for row in day] == [24.0, 24.0]

    # Day: the 25-hour fall-back day asked for alone also brings the next day.
    fall_back = await _read(hass, _pacific(2026, 11, 1), _pacific(2026, 11, 2), "day")
    assert _starts(fall_back) == [_pacific(2026, 11, 1), _pacific(2026, 11, 2)]
    assert [row["change"] for row in fall_back] == [25.0, 24.0]

    # Day: a start in the middle of a day is moved back to that day's midnight.
    mid_day = await _read(hass, _pacific(2026, 10, 10) + timedelta(hours=15), _pacific(2026, 10, 11), "day")
    assert _starts(mid_day)[0] == _pacific(2026, 10, 10)
    assert mid_day[0]["change"] == 24.0

    # Month: a start in the middle of October brings the whole of October, and
    # an end on 2026-11-01 at 00:00 adds the whole of November (through the
    # last imported hour).
    month = await _read(hass, _pacific(2026, 10, 15), _pacific(2026, 11, 1), "month")
    assert _starts(month) == [_pacific(2026, 10, 1), _pacific(2026, 11, 1)]
    assert [row["change"] for row in month] == [31 * 24.0, 25.0 + 4 * 24.0]

    # Hour: not widened. Only rows that start inside [start, end) come back.
    hours = await _read(hass, _pacific(2026, 10, 10) + timedelta(minutes=30), _pacific(2026, 10, 11), "hour")
    assert _starts(hours)[0] == _pacific(2026, 10, 10) + timedelta(hours=1)
    assert _starts(hours)[-1] == _pacific(2026, 10, 10) + timedelta(hours=23)
    assert len(hours) == 23
