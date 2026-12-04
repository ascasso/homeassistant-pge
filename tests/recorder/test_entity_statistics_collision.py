"""Characterization: the entity statistics mirror against Home Assistant's own compile.

Fork issue 52, step 2, and fork issue 35. The integration copies its hourly rows
onto the Lifetime import sensor's own statistic id (``_async_mirror_entity_statistics``),
the id Home Assistant also compiles from the sensor's states. These tests run
Home Assistant's real statistics compile next to rows the real import path
mirrored, and assert what happens today. Each test names today's behaviour and
says, in a ``PR 5`` comment, what to assert once the mirror is removed.

What the Home Assistant 2026.10.4 source says (``components/recorder``):

- ``_compile_statistics`` compiles one 5-minute period for every sensor in one
  session. At minute 55 the same session also adds an hourly row for every
  sensor that has short-term rows in that hour (``_compile_hourly_statistics``,
  a plain ``session.add_all``, no check for an existing row).
- A UNIQUE error on ``statistics(metadata_id, start_ts)`` is caught by
  ``filter_unique_constraint_integrity_error`` in ``session_scope``. It is logged
  ("Blocked attempt to insert duplicated statistic rows") and swallowed, and
  ``session.close()`` discards everything the session had not committed.
- ``compile_missing_statistics`` walks every period since the newest
  ``StatisticsRuns`` row in one session and commits only every 12 hours or when
  metadata changed, so the swallowed error also ends the walk.
- The sensor platform builds its sum chain from the last short-term row
  (``get_latest_short_term_statistics_with_session``) and starts it at 0. The
  mirror writes only the hourly table, with the integration's lifetime sum.

Clock: frozen at 04:01 UTC on 2025-07-01 when the recorder starts, so its first
``StatisticsRuns`` row is 03:55, and then moved with ``freezer.move_to``. It
ticks (``tick=True``) because a fully frozen clock stalls the recorder start
(see ``test_end_to_end.py``); every move lands a minute past a boundary, so the
few seconds that pass during a test never cross one. Nothing here sleeps, and
the recorder's own periodic and start-up compiles are off (the default for
``recorder_mock``), so the only compiles are the ones a test queues.

Run:
  .venv/bin/python -m pytest tests/recorder/test_entity_statistics_collision.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import StatisticsRuns
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.components.recorder.tasks import CompileMissingStatisticsTask
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.recorder import session_scope
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)
from sqlalchemy import func

from custom_components.pge_energy.const import DOMAIN, ENTITY_UNIQUE_ENERGY
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import async_import_with_baseline

START = datetime(2025, 7, 1, 4, 1, tzinfo=UTC)
pytestmark = pytest.mark.freeze_time(START, tick=True)

ACCOUNT_KEY = "collisionkey1234"
PGE_ENTITY = "sensor.pge_0000000000_energy"
OTHER_ENTITY = "sensor.unrelated_power"
# The hour the mirror and Home Assistant's compile both write.
H = datetime(2025, 7, 1, 10, tzinfo=UTC)
# Three hours later: the mirror cutoff (current hour minus 2 h) is then 11:00,
# so the mirrored row at H is written.
POLL = H + timedelta(hours=3, minutes=1)
BLOCKED = "Blocked attempt to insert duplicated statistic rows"


def _hour(start: datetime, kwh: float) -> UsageInterval:
    return UsageInterval(
        account_key=ACCOUNT_KEY,
        resolution=UsageResolution.HOURLY,
        start=start,
        end=start + timedelta(hours=1),
        kwh=Decimal(str(kwh)),
        amount=None,
        temperature=None,
        usage_status="kWh-Delivered",
        interval_size=900,
        source_timestamp=None,
    )


async def _setup(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    # The sensor integration registers the recorder platform that compiles
    # sensor statistics.
    assert await async_setup_component(hass, "sensor", {})
    entry = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{ACCOUNT_KEY}_{ENTITY_UNIQUE_ENERGY}",
        suggested_object_id="pge_0000000000_energy",
    )
    assert entry.entity_id == PGE_ENTITY
    await hass.async_block_till_done()


def _set_lifetime_import(hass: HomeAssistant, value: float) -> None:
    """The Lifetime import sensor as the integration publishes it."""
    hass.states.async_set(
        PGE_ENTITY,
        str(value),
        {
            "state_class": "total_increasing",
            "device_class": "energy",
            "unit_of_measurement": "kWh",
        },
    )


def _set_other(hass: HomeAssistant, value: float) -> None:
    """Any other sensor in the same Home Assistant, unrelated to PGE."""
    hass.states.async_set(
        OTHER_ENTITY,
        str(value),
        {"state_class": "measurement", "device_class": "power", "unit_of_measurement": "W"},
    )


async def _compile(hass: HomeAssistant, start: datetime) -> None:
    """Home Assistant's 5-minute compile for one period (hourly rows at :55)."""
    do_adhoc_statistics(hass, start=start)
    await async_wait_recording_done(hass)


async def _compile_missing(hass: HomeAssistant) -> None:
    """The catch-up compile Home Assistant queues once it has started."""
    get_instance(hass).queue_task(CompileMissingStatisticsTask())
    await async_wait_recording_done(hass)


async def _rows(hass: HomeAssistant, statistic_id: str, period: str, start: datetime, end: datetime) -> list[Any]:
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        period,
        None,
        {"state", "sum", "mean"},
    )
    return result.get(statistic_id, [])


async def _starts(
    hass: HomeAssistant, statistic_id: str, period: str, start: datetime, end: datetime
) -> list[datetime]:
    return [datetime.fromtimestamp(r["start"], UTC) for r in await _rows(hass, statistic_id, period, start, end)]


async def _newest_run(hass: HomeAssistant) -> datetime:
    def _read() -> datetime:
        with session_scope(hass=hass, read_only=True) as session:
            value = session.query(func.max(StatisticsRuns.start)).scalar()
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    return await get_instance(hass).async_add_executor_job(_read)


async def _mirror_hour_h(hass: HomeAssistant) -> None:
    """Run the real import for H; it mirrors the row onto PGE_ENTITY."""
    assert await async_import_with_baseline(hass, ACCOUNT_KEY, [_hour(H, 2.5)], include_cost=False) == 1
    await async_wait_recording_done(hass)
    mirrored = await _rows(hass, PGE_ENTITY, "hour", H, H + timedelta(hours=1))
    assert [(r["state"], r["sum"]) for r in mirrored] == [(2.5, 2.5)]


async def _states_in_hour_h(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(H + timedelta(minutes=1))
    _set_lifetime_import(hass, 1000.0)
    _set_other(hass, 250.0)
    await async_wait_recording_done(hass)


@pytest.mark.parametrize("mirror", [True, False], ids=["mirrored_row", "no_mirrored_row"])
async def test_mirrored_row_makes_compile_drop_every_sensors_hour(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    mirror: bool,
) -> None:
    """Today: one mirrored row at H throws away hour H's statistics for every sensor.

    ``no_mirrored_row`` is the same scenario without the import. It is the
    control: there the compile writes hour H for both sensors, so the
    ``mirrored_row`` asserts cannot pass because the compile never ran.
    """
    await _setup(hass)
    await _states_in_hour_h(hass, freezer)

    freezer.move_to(POLL)
    if mirror:
        await _mirror_hour_h(hass)

    caplog.set_level(logging.WARNING, logger="homeassistant.components.recorder")
    await _compile(hass, H + timedelta(minutes=55))

    other_hourly = await _starts(hass, OTHER_ENTITY, "hour", H, H + timedelta(hours=1))
    other_short = await _starts(hass, OTHER_ENTITY, "5minute", H, H + timedelta(hours=1))
    pge_hourly = await _rows(hass, PGE_ENTITY, "hour", H, H + timedelta(hours=1))
    blocked = [r for r in caplog.records if BLOCKED in r.getMessage()]

    if not mirror:
        # Control. Home Assistant alone writes hour H for both sensors and the
        # first compile of the lifetime sensor starts its sum at 0.
        assert other_hourly == [H]
        assert other_short == [H + timedelta(minutes=55)]
        assert [(r["state"], r["sum"]) for r in pge_hourly] == [(1000.0, 0.0)]
        assert await _newest_run(hass) == H + timedelta(minutes=55)
        assert blocked == []
        return

    # Today: the hourly insert for PGE_ENTITY hits the mirrored row, the
    # UNIQUE error is logged and swallowed, and the whole session is thrown
    # away. The unrelated sensor loses its hourly row for H and its 5-minute
    # row for H:55, and the period is not recorded as compiled.
    # PR 5 (mirror removed): the import writes no row on PGE_ENTITY, so assert
    # the control's outcome here: other_hourly == [H], other_short == [H:55],
    # pge_hourly is Home Assistant's own (1000.0, 0.0), the newest run is H:55,
    # and nothing is blocked.
    assert len(blocked) == 1
    assert other_hourly == []
    assert other_short == []
    assert [(r["state"], r["sum"]) for r in pge_hourly] == [(2.5, 2.5)]
    assert await _newest_run(hass) == START.replace(minute=0) - timedelta(minutes=5)


async def test_mirrored_row_ends_the_catch_up_compile_at_that_hour(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Today: the catch-up compile stops at the colliding hour, on every start.

    The scenario of fork issue 35: Home Assistant was down, the integration
    mirrored a published hour inside the gap before the catch-up compile
    reached it. The catch-up walks 04:00 to 12:55. The sensors have states from
    10:01, so 10:00 is the first period that compiles anything (and commits,
    because it adds metadata). 10:05 to 10:55 are compiled in the same open
    session, and 10:55 adds the hourly rows and collides.
    """
    await _setup(hass)
    await _states_in_hour_h(hass, freezer)
    freezer.move_to(POLL)
    await _mirror_hour_h(hass)
    caplog.set_level(logging.WARNING, logger="homeassistant.components.recorder")

    await _compile_missing(hass)

    # Today: only the 10:00 period (committed before the error) survives. The
    # rest of hour H is rolled back, and 11:00 to 12:55 are never compiled.
    # PR 5 (mirror removed): the walk reaches the end, so assert the newest
    # run is 12:55, other_short holds every period from 10:00 to 12:55 (36
    # rows), other_hourly == [10:00, 11:00, 12:00], and nothing is blocked.
    other_short = await _starts(hass, OTHER_ENTITY, "5minute", H, POLL)
    other_hourly = await _starts(hass, OTHER_ENTITY, "hour", H, POLL)
    assert other_short == [H]
    assert other_hourly == []
    assert await _newest_run(hass) == H
    assert len([r for r in caplog.records if BLOCKED in r.getMessage()]) == 1

    # Today: a second catch-up (the next Home Assistant start, before any
    # live compile has run) resumes after 10:00 and fails at 10:55 again, so
    # it makes no progress while the mirrored row is there.
    # PR 5: drop this part; the first walk already reached 12:55.
    await _compile_missing(hass)
    assert await _starts(hass, OTHER_ENTITY, "5minute", H, POLL) == [H]
    assert await _newest_run(hass) == H
    assert len([r for r in caplog.records if BLOCKED in r.getMessage()]) == 2


async def test_mirror_and_compile_leave_two_sum_chains_on_one_id(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Today: the hourly sum on PGE_ENTITY falls by the lifetime total at the boundary.

    The steady state: Home Assistant compiles each hour from the sensor's
    states, and a later poll mirrors PGE's published hours over the rows it
    already compiled (an UPDATE, no collision). The mirror stops two hours
    before now, so the newer rows keep Home Assistant's chain.

    - The Lifetime import sensor reads 90 kWh from 05:01 and 100 kWh from 11:01
      (the poll that imported 06:00 to 09:00).
    - Home Assistant compiles 05:00 to 11:00: its chain starts at 0 at the first
      compile, so 05:00 to 10:00 hold sum 0 and 11:00 holds sum 10.
    - The import writes 05:00 (90 kWh, everything before) and 06:00 to 09:00
      (1, 2, 3, 4 kWh): lifetime sums 90, 91, 93, 96, 100, mirrored onto
      05:00 to 09:00.
    """
    await _setup(hass)
    freezer.move_to(datetime(2025, 7, 1, 5, 1, tzinfo=UTC))
    _set_lifetime_import(hass, 90.0)
    await async_wait_recording_done(hass)
    freezer.move_to(datetime(2025, 7, 1, 11, 1, tzinfo=UTC))
    _set_lifetime_import(hass, 100.0)
    await async_wait_recording_done(hass)

    freezer.move_to(POLL)
    for hour in range(5, 12):
        await _compile(hass, datetime(2025, 7, 1, hour, 55, tzinfo=UTC))
    first = datetime(2025, 7, 1, 5, tzinfo=UTC)
    compiled = await _rows(hass, PGE_ENTITY, "hour", first, POLL)
    assert [r["sum"] for r in compiled] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 10.0]

    published = [_hour(first, 90.0)] + [_hour(first + timedelta(hours=i), float(i)) for i in range(1, 5)]
    assert await async_import_with_baseline(hass, ACCOUNT_KEY, published, include_cost=False) == 5
    await async_wait_recording_done(hass)

    rows = await _rows(hass, PGE_ENTITY, "hour", first, POLL)
    by_start = {datetime.fromtimestamp(r["start"], UTC): r["sum"] for r in rows}
    sums = [by_start[first + timedelta(hours=i)] for i in range(7)]
    # Today: 05:00-09:00 carry the integration's lifetime chain, 10:00-11:00
    # Home Assistant's. The hourly change at 10:00 is -100 kWh (the whole
    # lifetime total), and at 11:00 +10 kWh: the poll's 10 kWh, which
    # 06:00-09:00 already counted, so it is counted twice.
    # PR 5 (mirror removed): the import leaves PGE_ENTITY alone, so assert
    # sums == [0, 0, 0, 0, 0, 0, 10] (Home Assistant's chain only, no jump).
    assert sums == [90.0, 91.0, 93.0, 96.0, 100.0, 0.0, 10.0]
    steps = [round(b - a, 6) for a, b in zip(sums, sums[1:], strict=False)]
    assert steps == [1.0, 2.0, 3.0, 4.0, -100.0, 10.0]
