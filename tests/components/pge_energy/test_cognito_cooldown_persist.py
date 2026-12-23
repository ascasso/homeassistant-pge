"""The Cognito cooldown survives a reload and a restart (fork issue 17)."""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pge_energy import async_setup_entry, async_unload_entry
from custom_components.pge_energy.auth import PGEAuthManager
from custom_components.pge_energy.const import DOMAIN, LOGIN_BUDGET_DATA_KEY
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.exceptions import PGERateLimitError
from custom_components.pge_energy.store import ImportStoreData
from tests.loaded_entries import add_loaded_entry

LOGIN = "custom_components.pge_energy.portal_auth.async_login_or_refresh"
SAVE = "custom_components.pge_energy.coordinator.async_save_import_state"


def _hass() -> MagicMock:
    hass = MagicMock()
    hass.is_stopping = False
    hass.data = {}
    hass.async_create_background_task = MagicMock(
        side_effect=lambda coro, name="", eager_start=False: asyncio.create_task(coro)
    )
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.config_entries.async_update_entry = MagicMock()
    hass.services.async_remove = MagicMock()
    hass.services.has_service = MagicMock(return_value=True)
    return hass


def _manager(hass) -> PGEAuthManager:
    return PGEAuthManager(
        "tok",
        "enc",
        "acct",
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
        account_key="keykeykeykeykeyk",
        email="user@example.com",
        password="secret",
        auth_mode="credential",
        hass=hass,
    )


def _coordinator(hass, auth: PGEAuthManager) -> PGECoordinator:
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.options = {}
    entry.data = {"account_id": "acct", "account_key": "keykeykeykeykeyk"}
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = ImportStoreData(account_key="keykeykeykeykeyk")
    add_loaded_entry(hass, coord)
    return coord


@pytest.mark.asyncio
async def test_cooldown_is_saved_to_the_store_non_critically():
    hass = _hass()
    auth = _manager(hass)
    coord = _coordinator(hass, auth)
    save = AsyncMock()
    with patch(SAVE, save):
        until = auth.mark_cognito_rate_limited(900)
        await asyncio.sleep(0)
    assert coord.import_store.cognito_rate_limit_until == until.isoformat()
    save.assert_awaited_once()
    assert save.await_args.kwargs.get("critical") is False


@pytest.mark.asyncio
async def test_save_failure_is_contained():
    hass = _hass()
    auth = _manager(hass)
    _coordinator(hass, auth)
    with patch(SAVE, AsyncMock(side_effect=TimeoutError())):
        auth.mark_cognito_rate_limited(900)
        await asyncio.sleep(0)
    assert auth.cognito_rate_limit_remaining_seconds() > 0


@pytest.mark.asyncio
async def test_retired_coordinator_does_not_save():
    hass = _hass()
    auth = _manager(hass)
    coord = _coordinator(hass, auth)
    coord.retire()
    save = AsyncMock()
    with patch(SAVE, save):
        auth.mark_cognito_rate_limited(900)
        await asyncio.sleep(0)
    assert coord.import_store.cognito_rate_limit_until is None
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_cooldown_survives_unload_of_the_last_entry():
    hass = _hass()
    auth = _manager(hass)
    coord = _coordinator(hass, auth)
    with patch(SAVE, AsyncMock()):
        auth.mark_cognito_rate_limited(900)
        await asyncio.sleep(0)
    with patch("custom_components.pge_energy.async_flush_import_state", AsyncMock()):
        assert await async_unload_entry(hass, coord.entry) is True
    assert DOMAIN not in hass.data
    assert LOGIN_BUDGET_DATA_KEY in hass.data

    # A normal token check after reload respects the cooldown even with a live bearer.
    reloaded = _manager(hass)
    assert reloaded.cognito_rate_limit_remaining_seconds() > 0
    with patch(LOGIN, AsyncMock()) as login, pytest.raises(PGERateLimitError):
        await reloaded.ensure_valid_token()
    login.assert_not_awaited()


@pytest.mark.asyncio
async def test_cooldown_restored_from_store_after_restart(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO)
    until = datetime.now(UTC) + timedelta(minutes=10)
    hass = _hass()  # a restart starts with empty hass.data
    auth = _manager(hass)
    coord = _coordinator(hass, auth)
    coord.import_store.cognito_rate_limit_until = until.isoformat()

    coord.restore_cognito_rate_limit()

    assert auth.cognito_rate_limit_until() == until
    # The Store does not keep which service set the cooldown: Cognito or the
    # PGE API (fork issue 204).
    assert f"PGE login cooldown restored until {until.isoformat()}" in caplog.text
    assert "Cognito" not in caplog.text
    with patch(LOGIN, AsyncMock()) as login, pytest.raises(PGERateLimitError):
        await auth.ensure_valid_token(force=True)
    login.assert_not_awaited()
    assert coord.import_store.cognito_rate_limit_until == until.isoformat()


@pytest.mark.asyncio
async def test_past_cooldown_in_store_is_ignored():
    hass = _hass()
    auth = _manager(hass)
    coord = _coordinator(hass, auth)
    coord.import_store.cognito_rate_limit_until = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()

    coord.restore_cognito_rate_limit()

    assert auth.cognito_rate_limit_remaining_seconds() == 0
    assert coord.import_store.cognito_rate_limit_until is None


@pytest.mark.parametrize("raw", [None, "", "not a date", "2026-01-01T00:00:00"])
def test_unusable_store_value_is_dropped(raw):
    hass = _hass()
    auth = _manager(hass)
    coord = _coordinator(hass, auth)
    coord.import_store.cognito_rate_limit_until = raw
    coord.restore_cognito_rate_limit()
    assert coord.import_store.cognito_rate_limit_until is None
    assert auth.cognito_rate_limit_remaining_seconds() == 0


def test_store_field_round_trip_and_older_stores():
    data = ImportStoreData(account_key="k", cognito_rate_limit_until="2026-12-03T12:00:00+00:00")
    assert ImportStoreData.from_dict(data.to_dict()).cognito_rate_limit_until == "2026-12-03T12:00:00+00:00"
    legacy = data.to_dict()
    legacy.pop("cognito_rate_limit_until")
    assert ImportStoreData.from_dict(legacy).cognito_rate_limit_until is None
    legacy["cognito_rate_limit_until"] = 12345
    assert ImportStoreData.from_dict(legacy).cognito_rate_limit_until is None


def test_setup_restores_cooldown_after_loading_the_store():
    source = inspect.getsource(async_setup_entry)
    assert source.index("coordinator.async_load_store()") < source.index("coordinator.restore_cognito_rate_limit()")
