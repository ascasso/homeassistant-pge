"""Make a coordinator reachable the way set-up does it, on a mock ``hass``.

Set-up stores the coordinator in ``entry.runtime_data``; lookups by entry id
go through ``hass.config_entries.async_loaded_entries``. A ``MagicMock`` hass
has no entry registry, so this keeps a small list of entries on the mock and
answers ``async_loaded_entries`` and ``async_entries`` from it.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from homeassistant.config_entries import ConfigEntryState

from custom_components.pge_energy.const import DOMAIN


def _entries(hass: Any) -> list[Any]:
    config_entries = hass.config_entries
    entries = getattr(config_entries, "_pge_test_entries", None)
    if not isinstance(entries, list):
        entries = []
        config_entries._pge_test_entries = entries
        config_entries.async_loaded_entries.side_effect = lambda domain: [
            e for e in entries if e.domain == domain and e.state is ConfigEntryState.LOADED
        ]
        config_entries.async_entries.side_effect = lambda domain=None, *args, **kwargs: [
            e for e in entries if domain is None or e.domain == domain
        ]
    return entries


def add_loaded_entry(
    hass: Any,
    coordinator: Any,
    *,
    entry: Any = None,
    entry_id: str | None = None,
    state: ConfigEntryState = ConfigEntryState.LOADED,
) -> Any:
    """Attach ``coordinator`` to an entry and list the entry on ``hass``.

    The entry is ``entry``, else a new mock entry with ``entry_id``, else the
    coordinator's own ``entry``.
    """
    if entry is None and entry_id is not None:
        entry = MagicMock()
        entry.entry_id = entry_id
    if entry is None:
        entry = coordinator.entry
    entry.runtime_data = coordinator
    entry.domain = DOMAIN
    entry.state = state
    entries = _entries(hass)
    entries[:] = [e for e in entries if e.entry_id != entry.entry_id]
    entries.append(entry)
    return entry


def remove_entry(hass: Any, entry_id: str) -> None:
    """Drop one entry from the mock registry (as if it were removed)."""
    entries = _entries(hass)
    entries[:] = [e for e in entries if e.entry_id != entry_id]


def add_config_entry(
    hass: Any,
    entry_id: str,
    coordinator: Any,
    *,
    state: ConfigEntryState = ConfigEntryState.LOADED,
) -> Any:
    """On a real ``hass``: add a PGE entry holding ``coordinator`` in ``state``."""
    # Imported here: the component tests run without the Home Assistant plugin.
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, entry_id=entry_id, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = coordinator
    entry.mock_state(hass, state)
    return entry
