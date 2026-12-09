"""Home Assistant repairs for alert conditions (fork issue 202).

Two repairs, both warnings with nothing for the user to fix inside Home
Assistant (``is_fixable=False``), and not persistent:

- ``sync_stalled_<entry_id>``: ``alert_manager.sync_stalled_active`` holds
  (``sync_failed`` was sent, the failure run is at least
  ``SYNC_STALLED_REPAIR_HOURS`` old, and its reason is neither an auth reason,
  which Home Assistant's own reauth repair covers, nor a CAPTCHA).
- ``login_challenge_<entry_id>``: ``alert_manager.login_challenge_active``
  holds (the latest failed poll met a CAPTCHA, which the integration cannot
  answer).

``AlertManager.async_flush`` calls ``async_update_issues`` after a flush that
changed the alert state, so every failed poll re-evaluates the 72-hour
condition. Home Assistant forgets a non-persistent issue at restart (the
registry keeps only an inactive placeholder for its dismissed state), so
``PGECoordinator.async_load_store`` calls it once after the state is loaded.
Unload and entry removal call ``async_delete_issues``.

Nothing here may raise into the flush or the load: the repairs are a view of
the alert state, never part of a poll. The only placeholder is the entry
title, which the user's own UI already shows. The texts are in
``translations/en.json`` under ``issues``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import PGECoordinator

_LOGGER = logging.getLogger(__name__)

ISSUE_SYNC_STALLED = "sync_stalled"
ISSUE_LOGIN_CHALLENGE = "login_challenge"
ISSUE_KEYS: tuple[str, ...] = (ISSUE_SYNC_STALLED, ISSUE_LOGIN_CHALLENGE)


def issue_id(key: str, entry_id: str) -> str:
    """The registry id of one repair for one entry (one repair per entry and cause)."""
    return f"{key}_{entry_id}"


@callback
def async_update_issues(coordinator: PGECoordinator) -> None:
    """Create or delete the entry's alert repairs from its alert state; never raises."""
    try:
        if coordinator.retired:
            # Unload dropped the repairs; a flush that was already running must not bring them back.
            return
        hass = coordinator.hass
        entry = coordinator.entry
        alerts = coordinator.alerts
        active = {
            ISSUE_SYNC_STALLED: alerts.sync_stalled_active(),
            ISSUE_LOGIN_CHALLENGE: alerts.login_challenge_active(),
        }
        for key, holds in active.items():
            repair_id = issue_id(key, entry.entry_id)
            try:
                if holds:
                    ir.async_create_issue(
                        hass,
                        DOMAIN,
                        repair_id,
                        is_fixable=False,
                        is_persistent=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key=key,
                        translation_placeholders={"entry_title": entry.title},
                    )
                else:
                    ir.async_delete_issue(hass, DOMAIN, repair_id)
            except Exception as err:  # noqa: BLE001 - one repair must not stop the other
                _LOGGER.debug("PGE repair %s update failed: %s", key, type(err).__name__)
    except Exception as err:  # noqa: BLE001 - the repairs are a view, never part of a poll
        _LOGGER.debug("PGE repairs update failed: %s", type(err).__name__)


@callback
def async_delete_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete both repairs of one entry (unload, removal); never raises."""
    for key in ISSUE_KEYS:
        try:
            ir.async_delete_issue(hass, DOMAIN, issue_id(key, entry_id))
        except Exception as err:  # noqa: BLE001 - unload and removal must finish
            _LOGGER.debug("PGE repair %s delete failed: %s", key, type(err).__name__)
