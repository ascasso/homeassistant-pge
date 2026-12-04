from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_USER
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import async_remove_entry
from custom_components.pge_energy.const import (
    DOMAIN,
    ENTRY_STATISTIC_SUFFIXES,
    LEGACY_BILL_PDF_STATISTIC_SUFFIXES,
)
from custom_components.pge_energy.statistics import entry_statistic_ids


def test_entry_statistic_ids_cover_usage_billing_and_legacy_pdf():
    ids = entry_statistic_ids("abcd1234efgh5678")
    # The 18 statistics of the removed bill PDF parser (fork issue 51) are still
    # cleared on removal, for an entry removed before its upgrade clean-up ran.
    assert len(LEGACY_BILL_PDF_STATISTIC_SUFFIXES) == 18
    assert len(ids) == len(set(ids)) == len(ENTRY_STATISTIC_SUFFIXES) + 18
    assert f"{DOMAIN}:abcd1234efgh5678_consumption" in ids
    assert f"{DOMAIN}:abcd1234efgh5678_return" in ids
    assert f"{DOMAIN}:abcd1234efgh5678_bill_pdf_amount_due" in ids
    assert f"{DOMAIN}:abcd1234efgh5678_bill_pdf_public_purpose_charge" in ids
    assert not any("_bill_pdf_" in suffix for suffix in ENTRY_STATISTIC_SUFFIXES)


def _hass(*other_entries: SimpleNamespace) -> MagicMock:
    hass = MagicMock(spec=HomeAssistant)
    hass.config_entries = MagicMock()
    hass.config_entries.async_entries = MagicMock(return_value=[_ENTRY_SELF, *other_entries])
    return hass


_ENTRY_SELF = SimpleNamespace(entry_id="removed", source=SOURCE_USER)


def _entry(data: dict) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "removed"
    entry.data = data
    return entry


@pytest.fixture
def removal_steps():
    """Patch the three removal steps; yields (clear statistics, remove state, remove panel)."""
    with (
        patch(
            "custom_components.pge_energy.async_clear_entry_statistics",
            new_callable=AsyncMock,
            return_value=True,
        ) as clear,
        patch(
            "custom_components.pge_energy.async_remove_import_state",
            new_callable=AsyncMock,
            return_value=True,
        ) as remove_state,
        patch(
            "custom_components.pge_energy.async_remove_panel_settings",
            new_callable=AsyncMock,
        ) as remove_panel,
    ):
        yield clear, remove_state, remove_panel


@pytest.mark.asyncio
async def test_async_remove_entry_clears_statistics_state_and_last_panel_settings(removal_steps):
    clear, remove_state, remove_panel = removal_steps
    hass = _hass()

    await async_remove_entry(hass, _entry({"account_key": "keykeykeykeykeyk", "account_id": "1234567890"}))

    clear.assert_awaited_once_with(hass, "keykeykeykeykeyk")
    remove_state.assert_awaited_once_with(hass, "removed")
    remove_panel.assert_awaited_once_with(hass)


@pytest.mark.asyncio
async def test_async_remove_entry_keeps_panel_settings_while_another_entry_exists(removal_steps):
    _clear, remove_state, remove_panel = removal_steps
    hass = _hass(SimpleNamespace(entry_id="other", source=SOURCE_USER))

    await async_remove_entry(hass, _entry({"account_key": "keykeykeykeykeyk"}))

    remove_state.assert_awaited_once_with(hass, "removed")
    remove_panel.assert_not_called()


@pytest.mark.asyncio
async def test_an_ignored_entry_does_not_keep_the_panel_settings(removal_steps):
    _clear, _remove_state, remove_panel = removal_steps
    hass = _hass(SimpleNamespace(entry_id="ignored", source=SOURCE_IGNORE))

    await async_remove_entry(hass, _entry({"account_key": "keykeykeykeykeyk"}))

    remove_panel.assert_awaited_once_with(hass)


@pytest.mark.asyncio
async def test_async_remove_entry_without_account_key_still_removes_its_state(removal_steps):
    clear, remove_state, remove_panel = removal_steps
    hass = _hass()

    await async_remove_entry(hass, _entry({"account_id": "1234567890"}))

    clear.assert_not_called()
    remove_state.assert_awaited_once_with(hass, "removed")
    remove_panel.assert_awaited_once_with(hass)


@pytest.mark.asyncio
async def test_a_failed_panel_settings_delete_does_not_fail_the_removal(removal_steps, caplog):
    _clear, _remove_state, remove_panel = removal_steps
    remove_panel.side_effect = OSError("read-only")

    await async_remove_entry(_hass(), _entry({"account_key": "keykeykeykeykeyk"}))

    assert "Could not delete the PGE panel settings" in caplog.text
