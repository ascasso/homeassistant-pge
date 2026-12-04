"""The "Yesterday energy" sensor against Home Assistant's own statistics compile (fork issue 99).

A ``total`` sensor without ``last_reset`` gets ``new_state - old_state`` added to
its long-term sum on every compile, decreases included. "Yesterday energy"
drops at each day change (30 kWh, then 25 kWh), so its sum went down by 5 where
it should start a new day at 25. With ``last_reset`` at the start of the day the
value describes, Home Assistant starts a new cycle instead (``sensor/recorder.py``,
``compile_statistics``).

The state is written by the real sensor class (``async_write_ha_state``), so the
attributes Home Assistant records are the ones the integration publishes. The
compile is Home Assistant's real one, queued with ``do_adhoc_statistics``.

Clock: ``freezer`` moves across the Pacific day change (2025-07-02 07:00 UTC is
midnight in Los Angeles). It ticks (``tick=True``) because a fully frozen clock
stalls the recorder start (see ``test_end_to_end.py``); every move lands a minute
past a 5-minute boundary, so the few seconds a test takes never cross one.

Run:
  .venv/bin/python -m pytest tests/recorder/test_day_total_statistics.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.sensor import PGEYesterdayEnergySensor
from custom_components.pge_energy.time_util import PGE_TZ

START = datetime(2025, 7, 1, 4, 1, tzinfo=UTC)
pytestmark = pytest.mark.freeze_time(START, tick=True)

ENTITY_ID = "sensor.pge_0000000000_yesterday_energy"
# 23:01 on 2025-07-01 in Los Angeles: "yesterday" is 2025-06-30, 30 kWh.
BEFORE_MIDNIGHT = datetime(2025, 7, 2, 6, 1, tzinfo=UTC)
# 00:01 on 2025-07-02: "yesterday" is now 2025-07-01, 25 kWh.
AFTER_MIDNIGHT = datetime(2025, 7, 2, 7, 1, tzinfo=UTC)


def _hour(day: tuple[int, int, int], kwh: float) -> UsageInterval:
    start = datetime(*day, 9, tzinfo=PGE_TZ).astimezone(UTC)
    return UsageInterval(
        account_key="daytotalkey00000",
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


def _yesterday_sensor(hass: HomeAssistant) -> PGEYesterdayEnergySensor:
    coordinator = MagicMock()
    coordinator.account_key = "daytotalkey00000"
    coordinator.account_id = "0000000000"
    coordinator.recent_intervals = [_hour((2025, 6, 30), 30.0), _hour((2025, 7, 1), 25.0)]
    sensor = PGEYesterdayEnergySensor(coordinator, "daytotalkey00000")
    sensor.hass = hass
    sensor.entity_id = ENTITY_ID
    return sensor


async def _sums(hass: HomeAssistant) -> list[tuple[float, float]]:
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2025, 7, 2, 5, 0, tzinfo=UTC),
        datetime(2025, 7, 2, 9, 0, tzinfo=UTC),
        {ENTITY_ID},
        "5minute",
        None,
        {"state", "sum"},
    )
    return [(r["state"], r["sum"]) for r in result[ENTITY_ID]]


async def test_yesterday_energy_sum_does_not_go_down_at_the_day_change(
    recorder_mock: Any,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "sensor", {})
    sensor = _yesterday_sensor(hass)

    freezer.move_to(BEFORE_MIDNIGHT)
    sensor.async_write_ha_state()
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "30.0"
    assert state.attributes["state_class"] == "total"
    assert state.attributes["last_reset"] == "2025-06-30T07:00:00+00:00"
    await async_wait_recording_done(hass)
    do_adhoc_statistics(hass, start=BEFORE_MIDNIGHT.replace(minute=0))
    await async_wait_recording_done(hass)

    freezer.move_to(AFTER_MIDNIGHT)
    sensor.async_write_ha_state()
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "25.0"
    assert state.attributes["last_reset"] == "2025-07-01T07:00:00+00:00"
    await async_wait_recording_done(hass)
    do_adhoc_statistics(hass, start=AFTER_MIDNIGHT.replace(minute=0))
    await async_wait_recording_done(hass)

    rows = await _sums(hass)
    assert [state for state, _ in rows] == [30.0, 25.0]
    sums = [total for _, total in rows]
    # The first compile starts the sum at 0. The new day starts a new cycle at
    # 25 instead of adding 25 - 30 (the sum was -5 without last_reset).
    assert sums == [0.0, 25.0]
    assert sums == sorted(sums)
