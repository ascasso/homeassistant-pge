"""Alert repairs: sync_stalled and login_challenge (fork issue 202).

These run on a real Home Assistant with its real issue registry. The alert
state is built by hand; the conditions themselves are tested in
``test_alert_manager.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant import loader
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_test_home_assistant,
)

from custom_components.pge_energy import async_remove_entry, async_unload_entry
from custom_components.pge_energy import issues as issues_mod
from custom_components.pge_energy.alert_state import AlertState, FailureStreak
from custom_components.pge_energy.const import (
    AUTH_MODE_CREDENTIAL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_AUTH_MODE,
    CONF_BEARER_TOKEN,
    CONF_EMAIL,
    CONF_ENCRYPTED_PERSON_ID,
    DOMAIN,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.store import ImportStoreData

ENTRY_ID = "entry-repairs-1"
TITLE = "PGE 1071234567"
STALLED_ID = f"sync_stalled_{ENTRY_ID}"
CHALLENGE_ID = f"login_challenge_{ENTRY_ID}"
TRANSLATIONS = Path(__file__).parents[3] / "custom_components" / "pge_energy" / "translations" / "en.json"


def _hours_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


def _stalled_state(hours: float = 100, reason: str = "connection") -> AlertState:
    return AlertState(usage=FailureStreak(count=40, since=_hours_ago(hours), reason=reason, alerted=True))


def _challenge_state(*, alerted: bool = False, hours: float = 1) -> AlertState:
    return AlertState(usage=FailureStreak(count=2, since=_hours_ago(hours), reason="login_challenge", alerted=alerted))


def _add_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_AUTH_MODE: AUTH_MODE_CREDENTIAL,
            CONF_BEARER_TOKEN: "tok",
            CONF_ENCRYPTED_PERSON_ID: "enc-person",
            CONF_ACCOUNT_ID: "1071234567",
            CONF_ACCOUNT_KEY: "abcd1234abcd1234",
            CONF_EMAIL: "user@example.com",
        },
        title=TITLE,
        unique_id="1071234567",
        entry_id=ENTRY_ID,
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    return entry


def _coordinator(hass, entry, state: AlertState | None = None) -> PGECoordinator:
    auth = MagicMock()
    auth.account_key = "abcd1234abcd1234"
    auth.auth_mode = AUTH_MODE_CREDENTIAL
    auth.password_rejected = False
    auth.password_mfa_required = False
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = ImportStoreData(account_key="abcd1234abcd1234")
    if state is not None:
        coord._import_store.alert_state = state
    entry.runtime_data = coord
    return coord


def _ids(hass) -> list[str]:
    return sorted(issue_id for (domain, issue_id) in ir.async_get(hass).issues if domain == DOMAIN)


def _issue(hass, issue_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def _stop(hass) -> None:
    await hass.async_stop(force=True)
    await hass.async_block_till_done()
    await asyncio.get_running_loop().shutdown_default_executor()


async def test_sync_stalled_is_created_and_cleared_with_its_condition():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry, _stalled_state())

        issues_mod.async_update_issues(coord)

        issue = _issue(hass, STALLED_ID)
        assert issue is not None
        assert _ids(hass) == [STALLED_ID]
        assert issue.severity is ir.IssueSeverity.WARNING
        assert issue.is_fixable is False
        assert issue.is_persistent is False
        assert issue.translation_key == "sync_stalled"
        assert issue.translation_placeholders == {"entry_title": TITLE}

        # A flush that changes nothing leaves it as it is (same created time).
        issues_mod.async_update_issues(coord)
        assert _issue(hass, STALLED_ID) == issue

        # A sync succeeded: the streak is gone and so is the repair.
        coord._import_store.alert_state = AlertState()
        issues_mod.async_update_issues(coord)
        assert _ids(hass) == []
        await _stop(hass)


async def test_sync_stalled_waits_for_the_alert_and_72_hours_and_a_non_auth_reason():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry)
        young = _stalled_state(hours=71)
        no_alert = _stalled_state()
        no_alert.usage.alerted = False
        for state in (
            young,
            no_alert,
            _stalled_state(reason="auth"),
            _stalled_state(reason="password_rejected"),
            _stalled_state(reason="mfa_unsupported"),
            _stalled_state(reason="login_challenge"),
        ):
            coord._import_store.alert_state = state
            issues_mod.async_update_issues(coord)
            assert _issue(hass, STALLED_ID) is None
        # Once the run is old enough, a later flush creates it.
        coord._import_store.alert_state = _stalled_state(hours=73)
        issues_mod.async_update_issues(coord)
        assert _ids(hass) == [STALLED_ID]
        await _stop(hass)


async def test_login_challenge_is_created_and_cleared_with_its_condition():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry, _challenge_state())

        issues_mod.async_update_issues(coord)

        issue = _issue(hass, CHALLENGE_ID)
        assert issue is not None
        assert _ids(hass) == [CHALLENGE_ID]
        assert issue.severity is ir.IssueSeverity.WARNING
        assert issue.is_fixable is False
        assert issue.is_persistent is False
        assert issue.translation_key == "login_challenge"
        assert issue.translation_placeholders == {"entry_title": TITLE}

        # Another failure reason replaces the CAPTCHA; a normal poll ends the run.
        coord._import_store.alert_state = AlertState(
            usage=FailureStreak(count=3, since=_hours_ago(1), reason="connection", alerted=False)
        )
        issues_mod.async_update_issues(coord)
        assert _ids(hass) == []
        coord._import_store.alert_state = _challenge_state()
        issues_mod.async_update_issues(coord)
        assert _ids(hass) == [CHALLENGE_ID]
        coord._import_store.alert_state = AlertState()
        issues_mod.async_update_issues(coord)
        assert _ids(hass) == []
        await _stop(hass)


async def test_a_long_captcha_run_has_one_repair_not_two():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry, _challenge_state(alerted=True, hours=100))
        issues_mod.async_update_issues(coord)
        assert _ids(hass) == [CHALLENGE_ID]
        await _stop(hass)


async def test_repairs_are_per_entry_and_a_dismissal_survives_an_update():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry, _stalled_state())
        issues_mod.async_update_issues(coord)
        ir.async_get(hass).async_ignore(DOMAIN, STALLED_ID, True)
        dismissed = _issue(hass, STALLED_ID)
        assert dismissed is not None and dismissed.dismissed_version is not None
        # The next failed poll's flush must not bring a dismissed repair back.
        issues_mod.async_update_issues(coord)
        again = _issue(hass, STALLED_ID)
        assert again is not None and again.dismissed_version == dismissed.dismissed_version
        await _stop(hass)


async def test_a_retired_coordinator_leaves_the_repairs_alone():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry, _stalled_state())
        coord.retire()
        issues_mod.async_update_issues(coord)
        assert _ids(hass) == []
        await _stop(hass)


def test_the_translations_carry_title_and_description_with_matching_placeholders():
    texts = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))["issues"]
    assert sorted(texts) == ["login_challenge", "sync_stalled"]
    for key, entry in texts.items():
        assert set(entry) == {"title", "description"}, key
        used = set(re.findall(r"{(\w+)}", entry["title"] + entry["description"]))
        assert used == {"entry_title"}, key
        assert TITLE in entry["description"].format(entry_title=TITLE)
    # Plain text: nothing outside ASCII, and the CAPTCHA text makes no promise.
    assert all(ch.isascii() for ch in json.dumps(texts, ensure_ascii=False))
    challenge = texts["login_challenge"]["description"]
    assert "not known whether" in challenge
    assert "will clear" not in challenge


async def test_translation_keys_resolve_in_home_assistant():
    """Home Assistant's own loader finds the title and description under ``issues`` by translation key."""
    from homeassistant.helpers.translation import async_get_translations

    async with async_test_home_assistant(load_registries=False) as hass:
        # Let the loader find this repository's integration (the plugin hides custom ones).
        hass.data.pop(loader.DATA_CUSTOM_COMPONENTS, None)
        texts = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))
        translations = await async_get_translations(hass, "en", "issues", [DOMAIN])
        for key in ("sync_stalled", "login_challenge"):
            assert translations[f"component.{DOMAIN}.issues.{key}.title"] == texts["issues"][key]["title"]
            assert translations[f"component.{DOMAIN}.issues.{key}.description"] == texts["issues"][key]["description"]
        await _stop(hass)


async def test_the_repairs_are_recreated_at_load():
    """Home Assistant forgets non-persistent issues at restart; the stored alert state brings them back."""
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry)
        stored = _stalled_state()
        coord.async_refresh_lifetime_totals = AsyncMock()
        with (
            patch(
                "custom_components.pge_energy.coordinator.async_load_import_state",
                AsyncMock(return_value=ImportStoreData(account_key="abcd1234abcd1234", alert_state=stored)),
            ),
            patch(
                "custom_components.pge_energy.coordinator.async_refresh_billing_lifetime_totals",
                AsyncMock(return_value=(0.0, 0.0)),
            ),
        ):
            assert _ids(hass) == []
            await coord.async_load_store()
        assert _ids(hass) == [STALLED_ID]

        # A state with no repair condition creates none.
        fresh = _coordinator(hass, entry)
        fresh.async_refresh_lifetime_totals = AsyncMock()
        issues_mod.async_delete_issues(hass, ENTRY_ID)
        with (
            patch(
                "custom_components.pge_energy.coordinator.async_load_import_state",
                AsyncMock(return_value=ImportStoreData(account_key="abcd1234abcd1234")),
            ),
            patch(
                "custom_components.pge_energy.coordinator.async_refresh_billing_lifetime_totals",
                AsyncMock(return_value=(0.0, 0.0)),
            ),
        ):
            await fresh.async_load_store()
        assert _ids(hass) == []
        await _stop(hass)


def _create_both(hass, entry) -> PGECoordinator:
    coord = _coordinator(hass, entry, _stalled_state())
    issues_mod.async_update_issues(coord)
    coord._import_store.alert_state = _challenge_state()
    # Both repairs, as if one cause followed the other without a flush between.
    ir.async_create_issue(
        hass,
        DOMAIN,
        STALLED_ID,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="sync_stalled",
        translation_placeholders={"entry_title": TITLE},
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        CHALLENGE_ID,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="login_challenge",
        translation_placeholders={"entry_title": TITLE},
    )
    assert _ids(hass) == [CHALLENGE_ID, STALLED_ID]
    return coord


def _unload_patches(unload_ok: bool):
    return (
        patch("custom_components.pge_energy.async_flush_import_state", AsyncMock()),
        patch("custom_components.pge_energy.async_announce_entry_unloaded"),
        patch("custom_components.pge_energy.async_teardown_panel"),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
            AsyncMock(return_value=unload_ok),
        ),
    )


async def test_unload_deletes_both_repairs():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        _create_both(hass, entry)
        flush, announce, teardown, unload = _unload_patches(True)
        with flush, announce, teardown, unload:
            assert await async_unload_entry(hass, entry) is True
        assert _ids(hass) == []
        await _stop(hass)


async def test_a_failed_unload_keeps_the_repairs():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _create_both(hass, entry)
        flush, announce, teardown, unload = _unload_patches(False)
        with flush, announce, teardown, unload:
            assert await async_unload_entry(hass, entry) is False
        assert _ids(hass) == [CHALLENGE_ID, STALLED_ID]
        assert coord.retired is False
        await _stop(hass)


async def test_removal_deletes_both_repairs():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        _create_both(hass, entry)
        with (
            patch("custom_components.pge_energy.async_clear_entry_statistics", AsyncMock(return_value=True)),
            patch("custom_components.pge_energy.async_remove_import_state", AsyncMock(return_value=True)),
            patch("custom_components.pge_energy.async_remove_panel_settings", AsyncMock()),
        ):
            await async_remove_entry(hass, entry)
        assert _ids(hass) == []
        await _stop(hass)


async def test_a_failing_registry_call_does_not_raise(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.issues")
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        coord = _coordinator(hass, entry, _stalled_state())
        boom = RuntimeError("registry broke for user@example.com")
        with (
            patch.object(issues_mod.ir, "async_create_issue", side_effect=boom),
            patch.object(issues_mod.ir, "async_delete_issue", side_effect=boom),
        ):
            issues_mod.async_update_issues(coord)
            coord._import_store.alert_state = AlertState()
            issues_mod.async_update_issues(coord)
            issues_mod.async_delete_issues(hass, ENTRY_ID)
        # DEBUG, by class name only: neither the message nor an address is logged.
        messages = [r.getMessage() for r in caplog.records if r.name == issues_mod.__name__]
        assert messages
        assert all("RuntimeError" in m for m in messages)
        assert not any("user@example.com" in m for m in messages)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

        # A coordinator whose alert manager itself breaks is contained too.
        broken = MagicMock()
        broken.retired = False
        broken.alerts.sync_stalled_active.side_effect = RuntimeError("x")
        issues_mod.async_update_issues(broken)
        await _stop(hass)
