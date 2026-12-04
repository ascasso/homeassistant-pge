"""The integration's import against Home Assistant's own statistics compile.

Fork issue 52, step 2, and fork issue 35. Up to 0.13 the integration copied its
hourly rows onto the Lifetime import sensor's own statistic id (the "mirror"),
the id Home Assistant also compiles from the sensor's states. Pull request 105
showed, with these scenarios, what that did: one mirrored row made Home
Assistant's compile drop that hour for every sensor in the install, ended the
catch-up compile at that hour on every start, and left two sum chains on one
id. 0.14 removed the mirror. These tests run Home Assistant's real compile next
to the real import path and assert that none of that happens any more.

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
  mirror wrote only the hourly table, with the integration's lifetime sum.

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
from homeassistant.components.recorder.models.statistics import StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import async_import_statistics, statistics_during_period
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
from custom_components.pge_energy.statistics import _get_statistic_id, async_import_with_baseline

START = datetime(2025, 7, 1, 4, 1, tzinfo=UTC)
pytestmark = pytest.mark.freeze_time(START, tick=True)

ACCOUNT_KEY = "collisionkey1234"
PGE_ENTITY = "sensor.pge_0000000000_energy"
PGE_EXTERNAL = _get_statistic_id(ACCOUNT_KEY, "_consumption")
OTHER_ENTITY = "sensor.unrelated_power"
# The hour the import and Home Assistant's compile both cover.
H = datetime(2025, 7, 1, 10, tzinfo=UTC)
# Three hours later: the removed mirror's cutoff (current hour minus 2 h) is
# then 11:00, so it would have written a row at H.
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


async def _import_hour_h(hass: HomeAssistant) -> None:
    """Run the real import for H: the external id gets the row, PGE_ENTITY none."""
    assert await async_import_with_baseline(hass, ACCOUNT_KEY, [_hour(H, 2.5)], include_cost=False) == 1
    await async_wait_recording_done(hass)
    imported = await _rows(hass, PGE_EXTERNAL, "hour", H, H + timedelta(hours=1))
    assert [(r["state"], r["sum"]) for r in imported] == [(2.5, 2.5)]
    assert await _rows(hass, PGE_ENTITY, "hour", H, H + timedelta(hours=1)) == []


async def _states_in_hour_h(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(H + timedelta(minutes=1))
    _set_lifetime_import(hass, 1000.0)
    _set_other(hass, 250.0)
    await async_wait_recording_done(hass)


async def test_import_leaves_every_sensors_compiled_hour_intact(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An import that covers hour H does not stop Home Assistant compiling H.

    Up to 0.13 the import mirrored a row onto PGE_ENTITY at H, the compile's
    hourly insert hit it, and the whole session (every sensor's rows for H)
    was thrown away.
    """
    await _setup(hass)
    await _states_in_hour_h(hass, freezer)

    freezer.move_to(POLL)
    await _import_hour_h(hass)

    caplog.set_level(logging.WARNING, logger="homeassistant.components.recorder")
    await _compile(hass, H + timedelta(minutes=55))

    # Home Assistant alone writes hour H for both sensors, and its first
    # compile of the lifetime sensor starts the sum at 0.
    assert await _starts(hass, OTHER_ENTITY, "hour", H, H + timedelta(hours=1)) == [H]
    assert await _starts(hass, OTHER_ENTITY, "5minute", H, H + timedelta(hours=1)) == [H + timedelta(minutes=55)]
    pge_hourly = await _rows(hass, PGE_ENTITY, "hour", H, H + timedelta(hours=1))
    assert [(r["state"], r["sum"]) for r in pge_hourly] == [(1000.0, 0.0)]
    assert await _newest_run(hass) == H + timedelta(minutes=55)
    assert [r for r in caplog.records if BLOCKED in r.getMessage()] == []


async def test_catch_up_compile_reaches_the_end_after_an_import(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The catch-up compile walks past an hour the import covered.

    The scenario of fork issue 35: Home Assistant was down, and the integration
    imported a published hour inside the gap before the catch-up compile
    reached it. The catch-up walks 04:00 to 12:55. The sensors have states from
    10:01, so 10:00 is the first period that compiles anything. Up to 0.13 the
    mirrored row made 10:55 collide: only 10:00 survived, 11:00 to 12:55 were
    never compiled, and every later catch-up failed at 10:55 again.
    """
    await _setup(hass)
    await _states_in_hour_h(hass, freezer)
    freezer.move_to(POLL)
    await _import_hour_h(hass)
    caplog.set_level(logging.WARNING, logger="homeassistant.components.recorder")

    await _compile_missing(hass)

    # Every period from 10:00 to 12:55 (36), and an hourly row for each hour.
    other_short = await _starts(hass, OTHER_ENTITY, "5minute", H, POLL)
    assert other_short == [H + timedelta(minutes=5 * i) for i in range(36)]
    other_hourly = await _starts(hass, OTHER_ENTITY, "hour", H, POLL)
    assert other_hourly == [H, H + timedelta(hours=1), H + timedelta(hours=2)]
    assert await _newest_run(hass) == H + timedelta(hours=2, minutes=55)
    assert [r for r in caplog.records if BLOCKED in r.getMessage()] == []


async def test_import_leaves_one_sum_chain_on_the_sensor_id(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The hourly sum on PGE_ENTITY is Home Assistant's chain alone: no jump.

    The steady state: Home Assistant compiles each hour from the sensor's
    states, and a later poll imports PGE's published hours. Up to 0.13 the
    poll mirrored them over the rows Home Assistant had compiled, so the older
    rows carried the integration's lifetime chain and the newer ones Home
    Assistant's, and the sum fell by the lifetime total at the boundary.

    - The Lifetime import sensor reads 90 kWh from 05:01 and 100 kWh from 11:01
      (the poll that imported 06:00 to 09:00).
    - Home Assistant compiles 05:00 to 11:00: its chain starts at 0 at the first
      compile, so 05:00 to 10:00 hold sum 0 and 11:00 holds sum 10.
    - The import writes 05:00 (90 kWh, everything before) and 06:00 to 09:00
      (1, 2, 3, 4 kWh): lifetime sums 90, 91, 93, 96, 100, on the external id
      only.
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

    # The control: the import ran, and its chain is on the external id.
    external = await _rows(hass, PGE_EXTERNAL, "hour", first, POLL)
    assert [r["sum"] for r in external] == [90.0, 91.0, 93.0, 96.0, 100.0]

    # Unchanged by the import: Home Assistant's chain, no jump at 10:00.
    rows = await _rows(hass, PGE_ENTITY, "hour", first, POLL)
    assert [r["sum"] for r in rows] == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 10.0]


async def test_import_leaves_the_rows_an_older_version_mirrored(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Upgrade from 0.13: the rows the mirror wrote stay as they were.

    Nothing deletes or rewrites them, so the one sum jump they leave at the
    last mirrored hour stays too (the README tells a user who charts the entity
    to fix it with Developer tools, Statistics, adjust sum).
    """
    await _setup(hass)
    freezer.move_to(POLL)
    first = datetime(2025, 7, 1, 5, tzinfo=UTC)
    # What 0.13's mirror left: the integration's lifetime chain on PGE_ENTITY.
    old = [
        {"start": first, "state": 90.0, "sum": 90.0},
        {"start": first + timedelta(hours=1), "state": 1.0, "sum": 91.0},
        {"start": first + timedelta(hours=2), "state": 2.0, "sum": 93.0},
    ]
    metadata = StatisticMetaData(
        has_mean=False,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name="Lifetime import",
        source="recorder",
        statistic_id=PGE_ENTITY,
        unit_class="energy",
        unit_of_measurement="kWh",
    )
    async_import_statistics(hass, metadata, old)
    await async_wait_recording_done(hass)
    before = await _rows(hass, PGE_ENTITY, "hour", first, POLL)
    assert [r["sum"] for r in before] == [90.0, 91.0, 93.0]

    published = [_hour(first + timedelta(hours=i), 5.0 + i) for i in range(3)]
    assert await async_import_with_baseline(hass, ACCOUNT_KEY, published, include_cost=False) == 3
    await async_wait_recording_done(hass)

    assert [r["sum"] for r in await _rows(hass, PGE_EXTERNAL, "hour", first, POLL)] == [5.0, 11.0, 18.0]
    assert await _rows(hass, PGE_ENTITY, "hour", first, POLL) == before
