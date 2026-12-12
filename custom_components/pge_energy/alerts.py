"""The ``pge_energy_alert`` surface: a bus event plus the Alerts event entity.

Every alert (Peak Time Rebate and, since fork issue 202, operations and
account-lifecycle alerts) is fired on the ``pge_energy_alert`` bus event and
also sent to the entry's Alerts event entity (``event.py``) through a
dispatcher signal, so it appears in the logbook and history, where bus events
never do.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ALERT_DOMAIN_EVENT = f"{DOMAIN}_alert"

# Payload keys the Alerts entity does not repeat in its attributes: the type
# is the entity's own ``event_type`` and the entry is the entity's entry.
ENTITY_OMITTED_KEYS = frozenset({"entry_id", "alert_type"})


def alert_signal(entry_id: str) -> str:
    """The dispatcher signal for one entry's Alerts event entity."""
    return f"{DOMAIN}_alert_{entry_id}"


def async_fire_pge_alert(hass: HomeAssistant, alert_type: str, **payload: Any) -> None:
    """Fire a pge_energy_alert domain event.

    Deduplication is the caller's responsibility (use a dedupe key based on
    account_key + alert_type + event_date/window_id).

    A payload with an ``entry_id`` is also sent to that entry's Alerts event
    entity as ``(alert_type, payload without entry_id)``. The entity is
    optional (it exists only while the entry is loaded): a signal nobody
    listens to does nothing, and a failure there never stops the bus event.
    """
    event_data = {
        "alert_type": alert_type,
        **payload,
    }
    hass.bus.async_fire(ALERT_DOMAIN_EVENT, event_data)
    entry_id = payload.get("entry_id")
    if not isinstance(entry_id, str) or not entry_id:
        return
    attributes = {key: value for key, value in event_data.items() if key not in ENTITY_OMITTED_KEYS}
    try:
        async_dispatcher_send(hass, alert_signal(entry_id), alert_type, attributes)
    except Exception as err:  # noqa: BLE001 - the bus event is the contract; the entity is a mirror
        _LOGGER.debug("PGE alert %s could not reach the Alerts entity: %s", alert_type, type(err).__name__)
