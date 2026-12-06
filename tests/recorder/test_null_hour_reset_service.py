"""The reset_import_checkpoint service refuses while the null-hour record cannot be built (fork issue 170).

Run:
  .venv/bin/python -m pytest tests/recorder/test_null_hour_reset_service.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import logging
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant

import custom_components.pge_energy as pge
from custom_components.pge_energy import coordinator as coordinator_mod
from custom_components.pge_energy import statistics as stats_mod
from custom_components.pge_energy.const import DOMAIN
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.store import ImportStoreData
from tests.loaded_entries import add_config_entry

ENTRY = "01ENTRYNULLHOURSRESETAAAAA"
ACCOUNT_KEY = "recordernullreset"
DAY = date(2025, 12, 17)


@pytest.mark.asyncio
async def test_a_refused_reset_logs_the_error_and_clears_nothing(hass: HomeAssistant, monkeypatch, caplog) -> None:
    caplog.set_level(logging.ERROR, logger="custom_components.pge_energy")
    pge._async_setup_services(hass)
    entry = MagicMock()
    entry.entry_id = ENTRY
    entry.data = {"account_id": "acct", "account_key": ACCOUNT_KEY}
    entry.options = {}
    coord = PGECoordinator(hass, entry, MagicMock(account_key=ACCOUNT_KEY), MagicMock())
    # A Store an older version saved: no null-hour flag, one completed day.
    coord._import_store = store = ImportStoreData.from_dict(
        {
            "account_key": ACCOUNT_KEY,
            "completed_local_dates": [DAY.isoformat()],
            "coarse_provenance_migration_done": True,
            "target_start": "2025-01-01",
        }
    )
    add_config_entry(hass, ENTRY, coord)
    save = AsyncMock()
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", save)

    async def _read(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("recorder down")

    monkeypatch.setattr(stats_mod, "_async_get_stats_map", _read)

    await hass.services.async_call(DOMAIN, "reset_import_checkpoint", {"entry_id": ENTRY}, blocking=True)

    assert "reset_import_checkpoint failed: Import checkpoint not reset" in caplog.text
    assert "Import checkpoint reset for" not in caplog.text
    assert store.completed_local_dates == [DAY.isoformat()]
    assert store.target_start == "2025-01-01"
    assert store.null_hours_migration_done is False
    save.assert_not_awaited()
