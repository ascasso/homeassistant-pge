"""Home Assistant repairs for alert conditions (fork issue 202).

A stub for now: ``AlertManager.async_flush`` calls ``async_update_issues``
after a flush that changed the alert state, and the repairs
(``sync_stalled``, ``login_challenge``) arrive in a later change, which
replaces this function. The conditions are read with
``alert_manager.sync_stalled_active`` and ``alert_manager.login_challenge_active``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback

if TYPE_CHECKING:
    from .coordinator import PGECoordinator


@callback
def async_update_issues(coordinator: PGECoordinator) -> None:
    """Create or delete the entry's alert repairs from its alert state. Does nothing yet."""
