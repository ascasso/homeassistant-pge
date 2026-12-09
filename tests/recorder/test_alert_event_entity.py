"""The Alerts event entity on a real Home Assistant (fork issue 202).

``EventEntity`` is a ``RestoreEntity``: these tests add the real entity to a
real entity platform and check what Home Assistant does with it. They need
the homeassistant plugin:

  .venv/bin/python -m pytest tests/recorder/test_alert_event_entity.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockEntityPlatform,
    mock_restore_cache_with_extra_data,
)

from custom_components.pge_energy.alerts import ALERT_DOMAIN_EVENT, async_fire_pge_alert
from custom_components.pge_energy.const import (
    ALERT_NEW_BILL,
    ALERT_PTR_EVENT_STARTING,
    ALERT_TYPES,
    DOMAIN,
    ENTITY_UNIQUE_ALERTS,
)
from custom_components.pge_energy.event import PGEAlertsEvent

ENTRY_ID = "entry-one"
OTHER_ENTRY_ID = "entry-two"
ACCOUNT_KEY = "a1b2c3d4e5f6a7b8"
ENTITY_ID = "event.pge_test_alerts"
BILL = {"source": "billing", "bill_date": "2026-12-01", "amount": 123.45}


def _coordinator() -> MagicMock:
    coordinator = MagicMock()
    coordinator.account_key = ACCOUNT_KEY
    coordinator.account_id = "0000000000"
    # A failed poll with nothing retained: the entity still takes alerts.
    coordinator.last_update_success = False
    coordinator.has_retained_state = False
    return coordinator


async def _add_entity(hass: HomeAssistant) -> PGEAlertsEvent:
    # The registry entry first, so the entity id is the one a restore cache names.
    er.async_get(hass).async_get_or_create(
        "event", DOMAIN, f"{ACCOUNT_KEY}_{ENTITY_UNIQUE_ALERTS}", suggested_object_id="pge_test_alerts"
    )
    entity = PGEAlertsEvent(_coordinator(), ACCOUNT_KEY, ENTRY_ID)
    platform = MockEntityPlatform(hass, domain="event", platform_name=DOMAIN)
    await platform.async_add_entities([entity])
    await hass.async_block_till_done()
    assert entity.entity_id == ENTITY_ID
    return entity


def _bus_alerts(hass: HomeAssistant) -> list[Event]:
    seen: list[Event] = []

    @callback
    def _listener(event: Event) -> None:
        seen.append(event)

    hass.bus.async_listen(ALERT_DOMAIN_EVENT, _listener)
    return seen


async def test_event_types_cover_every_alert_type(hass: HomeAssistant) -> None:
    await _add_entity(hass)
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state != "unavailable"
    assert set(ALERT_TYPES) <= set(state.attributes["event_types"])
    assert ALERT_PTR_EVENT_STARTING in state.attributes["event_types"]


@pytest.mark.parametrize("alert_type", ALERT_TYPES)
async def test_every_alert_type_reaches_the_entity(hass: HomeAssistant, alert_type: str) -> None:
    await _add_entity(hass)
    before = hass.states.get(ENTITY_ID)
    assert before is not None
    assert before.state == "unknown"

    async_fire_pge_alert(hass, alert_type, entry_id=ENTRY_ID, account_key=ACCOUNT_KEY, **BILL)
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state != "unknown"
    assert state.attributes["event_type"] == alert_type
    assert state.attributes["amount"] == 123.45
    assert state.attributes["source"] == "billing"
    assert state.attributes["account_key"] == ACCOUNT_KEY
    # The entity's own id and type are not repeated as payload attributes.
    assert "entry_id" not in state.attributes
    assert "alert_type" not in state.attributes


async def test_another_entrys_alert_is_ignored(hass: HomeAssistant) -> None:
    await _add_entity(hass)

    async_fire_pge_alert(hass, ALERT_NEW_BILL, entry_id=OTHER_ENTRY_ID, account_key="other", **BILL)
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "unknown"
    assert state.attributes["event_type"] is None


async def test_alert_without_an_entry_id_only_fires_on_the_bus(hass: HomeAssistant) -> None:
    await _add_entity(hass)
    seen = _bus_alerts(hass)

    async_fire_pge_alert(hass, ALERT_NEW_BILL, account_key=ACCOUNT_KEY, **BILL)
    await hass.async_block_till_done()

    assert [event.data["alert_type"] for event in seen] == [ALERT_NEW_BILL]
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "unknown"


async def test_unknown_alert_type_never_raises_and_the_bus_event_still_fires(hass: HomeAssistant) -> None:
    await _add_entity(hass)
    seen = _bus_alerts(hass)

    async_fire_pge_alert(hass, "not_in_the_catalog", entry_id=ENTRY_ID, account_key=ACCOUNT_KEY)
    await hass.async_block_till_done()

    assert [event.data["alert_type"] for event in seen] == ["not_in_the_catalog"]
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "unknown"


async def test_signal_listener_is_removed_with_the_entity(hass: HomeAssistant) -> None:
    entity = await _add_entity(hass)
    await entity.async_remove()
    await hass.async_block_till_done()

    async_fire_pge_alert(hass, ALERT_NEW_BILL, entry_id=ENTRY_ID, account_key=ACCOUNT_KEY, **BILL)
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "unavailable"
    assert state.attributes.get("event_type") is None


async def test_last_alert_is_restored_without_firing_again(hass: HomeAssistant) -> None:
    stored: dict[str, Any] = {"last_event_type": ALERT_NEW_BILL, "last_event_attributes": dict(BILL)}
    mock_restore_cache_with_extra_data(hass, [(State(ENTITY_ID, "2026-12-08T10:00:00.000+00:00"), stored)])
    seen = _bus_alerts(hass)
    changes: list[Event] = []

    @callback
    def _record(event: Event) -> None:
        changes.append(event)

    hass.bus.async_listen("state_changed", _record)

    await _add_entity(hass)

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "2026-12-08T10:00:00.000+00:00"
    assert state.attributes["event_type"] == ALERT_NEW_BILL
    assert state.attributes["amount"] == 123.45
    # A restore writes the state once and sends no alert.
    assert seen == []
    assert [e.data["new_state"].state for e in changes if e.data["entity_id"] == ENTITY_ID] == [state.state]
