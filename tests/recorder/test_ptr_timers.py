"""Peak Time Rebate window timers on a real Home Assistant (fork issue 157).

The unit tests in ``tests/components/pge_energy/test_ptr_events.py`` called the
timer callbacks directly on the test loop. Home Assistant runs a timer callback
that is not marked ``@callback`` in a worker thread, where firing an event
raises, so no window alert was ever sent and those tests could not see it.
These tests let Home Assistant's own timer machinery run the callbacks.

Clock: ``freezer`` with ``tick=True``, as in ``test_day_total_statistics.py``.
It moves the wall clock and the event loop's clock together, so
``async_fire_time_changed`` runs every handle that is due at the new instant.
A late timer (the loop's monotonic clock behind the wall clock after a clock
step or a host suspend) is simulated by arming each window timer an hour after
its instant: only the 5-minute recheck can then deliver the alert on time.

Run:
  .venv/bin/python -m pytest tests/recorder/test_ptr_timers.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.pge_energy import ptr_events
from custom_components.pge_energy.alerts import ALERT_DOMAIN_EVENT
from custom_components.pge_energy.const import (
    ALERT_PTR_EVENT_ACTIVE,
    ALERT_PTR_EVENT_ENDED,
    ALERT_PTR_EVENT_STARTING,
    DOMAIN,
)
from custom_components.pge_energy.ptr_events import PtrEventCoordinator

# 16:00 Pacific (PDT) on a Wednesday. The window runs 17:00-20:00 Pacific, and
# the starting warning is due at 16:45.
NOW = datetime(2026, 7, 15, 23, 0, tzinfo=UTC)
WARN = datetime(2026, 7, 15, 23, 45, tzinfo=UTC)
START = datetime(2026, 7, 16, 0, 0, tzinfo=UTC)
END = datetime(2026, 7, 16, 3, 0, tzinfo=UTC)
pytestmark = pytest.mark.freeze_time(NOW, tick=True)

WINDOW = {"start": "2026-07-15T17:00:00-07:00", "end": "2026-07-15T20:00:00-07:00", "label": "test"}
TIMER_DELAY = timedelta(hours=1)

STARTING = ALERT_PTR_EVENT_STARTING
ACTIVE = ALERT_PTR_EVENT_ACTIVE
ENDED = ALERT_PTR_EVENT_ENDED


@dataclass
class Rig:
    """A coordinator factory, the alerts sent, and the account coordinator stub."""

    hass: HomeAssistant
    freezer: FrozenDateTimeFactory
    entry: MockConfigEntry
    parent: MagicMock
    alerts: list[str] = field(default_factory=list)
    started: list[PtrEventCoordinator] = field(default_factory=list)

    async def start(self) -> PtrEventCoordinator:
        coordinator = PtrEventCoordinator(self.hass, self.entry, self.parent)
        self.started.append(coordinator)
        await coordinator.async_start()
        return coordinator

    async def at(self, when: datetime) -> None:
        """Move both clocks to ``when`` and run every handle due by then."""
        self.freezer.move_to(when)
        async_fire_time_changed(self.hass, when)
        await self.hass.async_block_till_done()


@pytest.fixture
async def rig(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> AsyncIterator[Rig]:
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="ptr_timers_entry")
    entry.add_to_hass(hass)
    parent = MagicMock()
    parent.account_key = "ptrtimerskey0000"
    parent.import_store.ptr_scheduled_event = dict(WINDOW)
    parent.import_store.ptr_detected_event = None
    parent.async_persist_sensor_snapshots = AsyncMock()
    parent.async_update_listeners = MagicMock()
    rig = Rig(hass=hass, freezer=freezer, entry=entry, parent=parent)

    @callback
    def _record(event: Event[dict[str, Any]]) -> None:
        rig.alerts.append(event.data["alert_type"])

    unsub = hass.bus.async_listen(ALERT_DOMAIN_EVENT, _record)
    yield rig
    for coordinator in rig.started:
        await coordinator.async_stop()
    unsub()


@pytest.fixture
def late_timers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Arm every window timer an hour after its instant, as after a host suspend."""

    def _late(hass: HomeAssistant, action: Callable[[datetime], Any], point: datetime) -> Callable[[], None]:
        return async_track_point_in_utc_time(hass, action, point + TIMER_DELAY)

    monkeypatch.setattr(ptr_events, "async_track_point_in_utc_time", _late)


def _late_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.getMessage().startswith("Peak Time Rebate alert")
    ]


async def test_timers_send_each_alert_once_on_the_event_loop(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    coordinator = await rig.start()

    await rig.at(WARN + timedelta(seconds=1))
    assert rig.alerts == [STARTING]

    rig.parent.async_update_listeners.reset_mock()
    await rig.at(START + timedelta(seconds=1))
    assert rig.alerts == [STARTING, ACTIVE]
    assert coordinator.event_active is True
    rig.parent.async_update_listeners.assert_called_once()

    rig.parent.async_update_listeners.reset_mock()
    await rig.at(END + timedelta(seconds=1))
    assert rig.alerts == [STARTING, ACTIVE, ENDED]
    assert coordinator.event_active is False
    rig.parent.async_update_listeners.assert_called_once()

    await rig.at(END + timedelta(hours=2))
    assert rig.alerts == [STARTING, ACTIVE, ENDED]
    assert _late_records(caplog) == []


@pytest.mark.usefixtures("late_timers")
async def test_recheck_sends_what_a_late_timer_has_not(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    coordinator = await rig.start()

    await rig.at(WARN + timedelta(minutes=2))
    assert rig.alerts == [STARTING]

    rig.parent.async_update_listeners.reset_mock()
    await rig.at(START + timedelta(minutes=3))
    assert rig.alerts == [STARTING, ACTIVE]
    assert coordinator.event_active is True
    rig.parent.async_update_listeners.assert_called_once()

    await rig.at(END + timedelta(minutes=4))
    assert rig.alerts == [STARTING, ACTIVE, ENDED]
    assert coordinator.event_active is False

    # Past the instants the late timers were armed for: nothing is sent twice.
    await rig.at(END + timedelta(hours=2))
    assert rig.alerts == [STARTING, ACTIVE, ENDED]

    records = _late_records(caplog)
    assert len(records) == 3
    assert "ptr_event_starting" in records[0]
    assert "2026-07-15T16:45:00-07:00 and was sent 120 s late" in records[0]
    assert "2026-07-15T17:00:00-07:00 and was sent 180 s late" in records[1]
    assert "2026-07-15T20:00:00-07:00 and was sent 240 s late" in records[2]


@pytest.mark.usefixtures("late_timers")
async def test_warning_after_the_start_is_skipped(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    await rig.start()

    await rig.at(START + timedelta(minutes=2))
    assert rig.alerts == [ACTIVE]

    records = _late_records(caplog)
    assert len(records) == 2
    assert "ptr_event_starting" in records[0]
    assert "was skipped 1020 s late, because the window had already started" in records[0]
    assert "ptr_event_active" in records[1]
    assert "was sent 120 s late" in records[1]


@pytest.mark.usefixtures("late_timers")
async def test_a_window_missed_whole_sends_only_the_end(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    await rig.start()

    await rig.at(END + timedelta(minutes=2))
    assert rig.alerts == [ENDED]

    records = _late_records(caplog)
    assert [("was skipped" in record, "was sent" in record) for record in records] == [
        (True, False),
        (True, False),
        (False, True),
    ]
    assert "because the window had already ended" in records[1]


async def test_a_restart_inside_the_window_sends_nothing_already_past(rig: Rig) -> None:
    first = await rig.start()
    await first.async_stop()

    rig.freezer.move_to(START + timedelta(minutes=30))
    await rig.start()
    await rig.at(START + timedelta(minutes=40))
    assert rig.alerts == []

    await rig.at(END + timedelta(seconds=1))
    assert rig.alerts == [ENDED]


async def test_setting_the_same_window_again_does_not_repeat_an_alert(rig: Rig) -> None:
    coordinator = await rig.start()
    await rig.at(WARN + timedelta(seconds=1))
    assert rig.alerts == [STARTING]

    rig.parent.import_store.ptr_scheduled_event = {**WINDOW, "label": "renamed"}
    await coordinator.async_refresh()
    await rig.at(START + timedelta(seconds=1))
    assert rig.alerts == [STARTING, ACTIVE]


async def test_a_new_window_starts_the_alerts_again(rig: Rig) -> None:
    coordinator = await rig.start()
    await rig.at(WARN + timedelta(seconds=1))
    await rig.at(START + timedelta(seconds=1))
    assert rig.alerts == [STARTING, ACTIVE]

    rig.parent.import_store.ptr_scheduled_event = {
        "start": "2026-07-15T18:00:00-07:00",
        "end": "2026-07-15T20:00:00-07:00",
        "label": "moved",
    }
    await coordinator.async_refresh()
    await rig.at(START + timedelta(minutes=46))
    await rig.at(START + timedelta(hours=1, seconds=1))
    assert rig.alerts == [STARTING, ACTIVE, STARTING, ACTIVE]


async def test_a_recheck_with_nothing_new_does_not_notify(rig: Rig) -> None:
    coordinator = await rig.start()
    rig.parent.async_update_listeners.assert_called_once()

    rig.parent.async_update_listeners.reset_mock()
    recompute = MagicMock(wraps=coordinator._sync_window)
    coordinator._sync_window = recompute  # type: ignore[method-assign]
    await rig.at(NOW + timedelta(minutes=5, seconds=1))
    await rig.at(NOW + timedelta(minutes=10, seconds=2))
    assert recompute.call_count == 2
    rig.parent.async_update_listeners.assert_not_called()


async def test_nothing_runs_after_stop(rig: Rig) -> None:
    coordinator = await rig.start()
    await coordinator.async_stop()
    rig.parent.async_update_listeners.reset_mock()

    await rig.at(END + timedelta(seconds=1))
    assert rig.alerts == []
    rig.parent.async_update_listeners.assert_not_called()
