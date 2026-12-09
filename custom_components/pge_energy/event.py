"""PGE Energy Alerts event entity (fork issue 202).

One ``event`` entity per account entry. Every ``pge_energy_alert`` (see
``alerts.async_fire_pge_alert``) that carries this entry's id is mirrored
here, so the alert shows in the logbook and history and an automation can
trigger on the entity as well as on the bus event. Home Assistant's
``EventEntity`` restores its last event on a restart without firing it
again.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .alerts import alert_signal
from .const import ALERT_TYPES, ENTITY_UNIQUE_ALERTS
from .coordinator import PGEConfigEntry, PGECoordinator
from .entity import PGEBaseEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PGEConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([PGEAlertsEvent(coordinator, coordinator.account_key, entry.entry_id)])


class PGEAlertsEvent(PGEBaseEntity, EventEntity):
    """The last alert sent for this entry, with its payload as attributes."""

    _attr_translation_key = "alerts"
    _attr_event_types = list(ALERT_TYPES)
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str, entry_id: str) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_ALERTS}"

    @property
    def available(self) -> bool:
        # An alert about a failing poll must still reach the entity.
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, alert_signal(self._entry_id), self._handle_alert))

    @callback
    def _handle_alert(self, alert_type: str, attributes: dict[str, Any]) -> None:
        try:
            self._trigger_event(alert_type, attributes)
        except ValueError:
            # A type outside the catalog: the bus event still went out.
            _LOGGER.debug("PGE Alerts entity ignored an unknown alert type")
            return
        self.async_write_ha_state()
