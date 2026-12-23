"""A password PGE definitely rejected is remembered, reported once, and not sent again."""

from __future__ import annotations

import asyncio
import itertools
import logging
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant

import custom_components.pge_energy as pge_integration
from custom_components.pge_energy.auth import PGEAuthManager
from custom_components.pge_energy.config_flow import PGEConfigFlow, PGEOptionsFlow
from custom_components.pge_energy.const import (
    AUTH_MODE_CREDENTIAL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_AUTH_MODE,
    CONF_BEARER_TOKEN,
    CONF_EMAIL,
    CONF_ENCRYPTED_PERSON_ID,
    CONF_PASSWORD,
    CONF_PASSWORD_REJECTED,
    CONF_REFRESH_CREDENTIAL,
)
from custom_components.pge_energy.coordinator import PGECoordinator, clear_refresh_admission
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGEPasswordRejectedError,
    PGERateLimitError,
)
from custom_components.pge_energy.models import UsageResolution, UsageResponse
from custom_components.pge_energy.portal_auth import PortalAuthResult, async_login_or_refresh
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import local_day_bounds, today_local

from .test_coordinator import _full_day_intervals
from .test_portal_auth import _mock_session_post

# Synthetic values. Each must stay out of every log line.
EMAIL = "owner@example.com"
OLD_PASSWORD = "pw-SENTINEL-old"
NEW_PASSWORD = "pw-SENTINEL-new"
REFRESH = "refresh-SENTINEL-cred"
ACCOUNT_ID = "5550001234"
ACCOUNT_KEY = "keykeykeykeykeyk"
BEARER = "bearer-SENTINEL-token"
SECRETS = (EMAIL, OLD_PASSWORD, NEW_PASSWORD, REFRESH, ACCOUNT_ID, BEARER)

_LOGIN = "custom_components.pge_energy.portal_auth.async_login_or_refresh"


@pytest.fixture(autouse=True)
def _every_renewal_is_an_hour_later(monkeypatch):
    """Keep the login budget out of these tests.

    The budget reuses a token obtained less than a minute ago and does not
    renew one that young. These tests renew back to back to count what each
    renewal sends, so every look at the clock is an hour after the last one.
    """
    clock = itertools.count(start=0, step=3600)
    monkeypatch.setattr("custom_components.pge_energy.auth._monotonic", lambda: float(next(clock)))


def _result(*, token: str = BEARER, password_rejected: bool = False, refresh: str | None = REFRESH):
    return PortalAuthResult(
        access_token=token,
        encrypted_person_id="enc-person",
        account_ids=[ACCOUNT_ID],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        refresh_credential=refresh,
        password_rejected=password_rejected,
    )


def _manager(*, refresh: str | None = REFRESH, password_rejected: bool = False) -> PGEAuthManager:
    return PGEAuthManager(
        "old-bearer",
        "enc-person",
        ACCOUNT_ID,
        account_key=ACCOUNT_KEY,
        email=EMAIL,
        password=OLD_PASSWORD,
        refresh_credential=refresh,
        auth_mode=AUTH_MODE_CREDENTIAL,
        password_rejected=password_rejected,
    )


# --- Auth manager -----------------------------------------------------------


@pytest.mark.asyncio
async def test_after_reject_renewals_send_no_password():
    mgr = _manager()
    login = AsyncMock(side_effect=[_result(password_rejected=True), _result(), _result()])
    with patch(_LOGIN, login):
        await mgr.ensure_valid_token(force=True)
        assert mgr.password_rejected is True
        await mgr.ensure_valid_token(force=True)
        await mgr.force_renew()

    passwords = [call.kwargs["password"] for call in login.await_args_list]
    assert passwords == [OLD_PASSWORD, None, None]
    assert all(call.kwargs["refresh_credential"] == REFRESH for call in login.await_args_list)


@pytest.mark.asyncio
async def test_reject_without_refresh_credential_stops_all_network_calls():
    mgr = _manager(refresh=None)
    login = AsyncMock(side_effect=PGEPasswordRejectedError("PGE login rejected (incorrect username or password)"))
    with patch(_LOGIN, login):
        with pytest.raises(PGEPasswordRejectedError):
            await mgr.ensure_valid_token(force=True)
        assert login.await_count == 1
        assert mgr.password_rejected is True

        with pytest.raises(PGEPasswordRejectedError):
            await mgr.ensure_valid_token(force=True)
        with pytest.raises(PGEPasswordRejectedError):
            await mgr.force_renew()
    # The rejected password was sent exactly once.
    assert login.await_count == 1


@pytest.mark.asyncio
async def test_remembered_reject_without_refresh_raises_without_network():
    mgr = _manager(refresh=None, password_rejected=True)
    login = AsyncMock()
    with patch(_LOGIN, login), pytest.raises(PGEPasswordRejectedError):
        await mgr.ensure_valid_token(force=True)
    login.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_auth_errors_do_not_set_the_reject():
    mgr = _manager()
    login = AsyncMock(side_effect=PGEAuthenticationError("PGE Apigee token exchange failed (HTTP 500)"))
    with patch(_LOGIN, login), pytest.raises(PGEAuthenticationError):
        await mgr.ensure_valid_token(force=True)
    assert mgr.password_rejected is False
    login2 = AsyncMock(return_value=_result())
    with patch(_LOGIN, login2):
        await mgr.ensure_valid_token(force=True)
    assert login2.await_args.kwargs["password"] == OLD_PASSWORD


@pytest.mark.asyncio
async def test_upgrade_stops_reporting_a_legacy_reject_when_refresh_works():
    fresh = _manager()
    assert fresh.persistable_auth_data()[CONF_PASSWORD_REJECTED] is False

    mgr = _manager()
    with patch(_LOGIN, AsyncMock(return_value=_result(password_rejected=True))):
        await mgr.ensure_valid_token(force=True)
    persisted = mgr.persistable_auth_data()
    assert persisted[CONF_PASSWORD_REJECTED] is True

    restored = await _manager_built_by_setup({**_entry_data(), **persisted})
    assert restored.password_rejected is False
    login = AsyncMock(return_value=_result())
    with patch(_LOGIN, login):
        await restored.ensure_valid_token(force=True)
    assert login.await_args.kwargs["password"] is None


# --- Setup builds the manager from entry data --------------------------------


class _SetupStoppedError(Exception):
    pass


async def _manager_built_by_setup(entry_data: dict) -> PGEAuthManager:
    """Run setup up to the auth manager and return the manager it built."""
    built: list[PGEAuthManager] = []

    def _capture(*args, **kwargs):
        built.append(PGEAuthManager(*args, **kwargs))
        raise _SetupStoppedError

    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = dict(entry_data)
    entry.options = {}
    with patch.object(pge_integration, "PGEAuthManager", side_effect=_capture), pytest.raises(_SetupStoppedError):
        await pge_integration.async_setup_entry(MagicMock(), entry)
    return built[0]


def _entry_data(**extra) -> dict:
    return {
        CONF_AUTH_MODE: AUTH_MODE_CREDENTIAL,
        CONF_ACCOUNT_ID: ACCOUNT_ID,
        CONF_ACCOUNT_KEY: ACCOUNT_KEY,
        CONF_ENCRYPTED_PERSON_ID: "enc-person",
        CONF_BEARER_TOKEN: "old-bearer",
        CONF_EMAIL: EMAIL,
        CONF_PASSWORD: OLD_PASSWORD,
        CONF_REFRESH_CREDENTIAL: REFRESH,
        **extra,
    }


@pytest.mark.parametrize("has_refresh", [True, False])
async def test_setup_discards_legacy_password_before_polling(has_refresh):
    entry = MagicMock()
    entry.data = _entry_data(**{CONF_PASSWORD_REJECTED: True})
    if not has_refresh:
        del entry.data[CONF_REFRESH_CREDENTIAL]
    hass = MagicMock()
    hass.config_entries.async_update_entry.side_effect = lambda e, *, data: setattr(e, "data", data)
    with (
        patch.object(pge_integration, "PGEAuthManager", side_effect=_SetupStoppedError),
        pytest.raises(_SetupStoppedError),
    ):
        await pge_integration.async_setup_entry(hass, entry)
    assert CONF_PASSWORD not in entry.data
    assert not entry.data.get(CONF_PASSWORD_REJECTED)
    assert entry.data[CONF_ACCOUNT_KEY] == ACCOUNT_KEY
    coord = _coordinator(await _manager_built_by_setup(entry.data), data=entry.data)
    prior = _full_day_intervals(today_local() - timedelta(days=1))
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}
    login = AsyncMock(return_value=_result())
    with patch(_LOGIN, login):
        response = await _poll(coord)
    if has_refresh:
        assert login.await_args.kwargs["password"] is None
        assert login.await_args.kwargs["refresh_credential"] == REFRESH
        coord.entry.async_start_reauth.assert_not_called()
    else:
        login.assert_not_awaited()
        coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
        assert response["stale"] and coord.recent_intervals == prior


# --- Saving new credentials clears the reject --------------------------------


def _flow_entry() -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.options = {}
    entry.data = _entry_data(**{CONF_PASSWORD_REJECTED: True})
    return entry


def _bind_flow_hass(flow, entry) -> MagicMock:
    flow.hass = MagicMock()
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.config_entries.async_reload = AsyncMock()
    flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)
    return flow.hass.config_entries.async_update_entry


def _reauth_flow(entry) -> tuple[PGEConfigFlow, MagicMock]:
    flow = PGEConfigFlow()
    update = _bind_flow_hass(flow, entry)
    flow.context = {"source": "reauth", "entry_id": entry.entry_id}
    return flow, update


def _options_flow(entry) -> tuple[PGEOptionsFlow, MagicMock]:
    flow = PGEOptionsFlow()
    update = _bind_flow_hass(flow, entry)
    flow.handler = entry.entry_id
    return flow, update


async def _submit(kind: str, flow, user_input: dict):
    if kind == "reauth":
        return await flow.async_step_reauth_credential(user_input)
    return await flow.async_step_credentials(user_input)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reauth", "options"])
async def test_saving_new_credentials_clears_the_reject(kind):
    entry = _flow_entry()
    flow, update = _reauth_flow(entry) if kind == "reauth" else _options_flow(entry)
    login = AsyncMock(return_value=_result(token="flow-bearer"))
    with (
        patch("custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh", login),
        patch(
            "custom_components.pge_energy.config_flow._async_discover_billing_ids",
            AsyncMock(return_value={}),
        ),
    ):
        result = await _submit(
            kind,
            flow,
            {CONF_ACCOUNT_ID: ACCOUNT_ID, CONF_EMAIL: EMAIL, CONF_PASSWORD: NEW_PASSWORD},
        )
    assert result["type"] == "abort"
    # The flow validated with the typed password only, never the stored refresh credential.
    assert login.await_args.kwargs["refresh_credential"] is None
    assert login.await_args.kwargs["use_srp"] is True
    saved = update.call_args.kwargs["data"]
    assert CONF_PASSWORD not in saved
    assert saved[CONF_REFRESH_CREDENTIAL] == REFRESH
    assert saved[CONF_PASSWORD_REJECTED] is False

    # A later poll must use only the new session, without sending another SMS.
    mgr = await _manager_built_by_setup(saved)
    assert mgr.password_rejected is False
    renew = AsyncMock(return_value=_result())
    with patch(_LOGIN, renew):
        await mgr.ensure_valid_token(force=True)
    assert renew.await_args.kwargs["password"] is None
    assert renew.await_args.kwargs["refresh_credential"] == REFRESH


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reauth", "options", "user"])
async def test_wrong_password_in_a_flow_is_invalid_auth(kind):
    """A typed wrong password is a form error, whatever the edited entry remembers."""
    session = _mock_session_post(
        [(400, {"__type": "NotAuthorizedException", "message": "Incorrect username or password."})]
    )
    entry = _flow_entry()
    if kind == "reauth":
        flow, update = _reauth_flow(entry)
    elif kind == "options":
        flow, update = _options_flow(entry)
    else:
        flow = PGEConfigFlow()
        update = _bind_flow_hass(flow, entry)
    with patch("custom_components.pge_energy.portal_auth.aiohttp.ClientSession", return_value=session):
        user_input = {CONF_ACCOUNT_ID: ACCOUNT_ID, CONF_EMAIL: EMAIL, CONF_PASSWORD: "pw-SENTINEL-typo"}
        if kind == "user":
            result = await flow.async_step_credential(user_input)
        else:
            result = await _submit(kind, flow, user_input)
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}
    # The initial SRP request was refused; the stored refresh credential was not used.
    assert session.post.call_count == 1
    assert session.post.call_args.kwargs["json"]["AuthFlow"] == "USER_SRP_AUTH"
    update.assert_not_called()


# --- Coordinator ------------------------------------------------------------


def _coordinator(mgr: PGEAuthManager, *, data: dict | None = None) -> PGECoordinator:
    # Spec the double so a read of an attribute Home Assistant does not have
    # fails here as it would on a real instance (fork issues 61 and 130).
    hass = MagicMock(spec=HomeAssistant)
    entry = MagicMock()
    entry.entry_id = "entry1abcdef"
    entry.title = f"PGE {ACCOUNT_ID}"
    entry.options = {}
    entry.data = data if data is not None else {**_entry_data(), "correction_window": 2}

    def _update_entry(target, *, data=None, **_kwargs):
        if data is not None:
            target.data = dict(data)
        return True

    hass.config_entries.async_update_entry = MagicMock(side_effect=_update_entry)
    flows: list[asyncio.Task] = []

    def _schedule(coro):
        task = asyncio.get_running_loop().create_task(coro)
        flows.append(task)
        return task

    hass.async_create_task = MagicMock(side_effect=_schedule)
    # The login cooldown save is not under test; close it so it is not left unawaited.
    hass.async_create_background_task = MagicMock(side_effect=lambda coro, **_kwargs: coro.close())
    hass.config_entries.flow.async_init = AsyncMock()
    coord = PGECoordinator(hass, entry, mgr, MagicMock())
    # The record of parked totals is built: these tests are not about its migration.
    coord._import_store = ImportStoreData(account_key=ACCOUNT_KEY, coarse_provenance_migration_done=True)
    coord.client.get_usage = AsyncMock(side_effect=_usage)
    coord.reauth_tasks = flows  # type: ignore[attr-defined]
    return coord


@pytest.mark.asyncio
async def test_token_save_preserves_changed_entry_password():
    mgr = _manager()
    coord = _coordinator(mgr)
    coord.hass.config_entries.async_update_entry(coord.entry, data={**coord.entry.data, CONF_PASSWORD: NEW_PASSWORD})

    with patch(_LOGIN, AsyncMock(return_value=_result())):
        await mgr.ensure_valid_token(force=True)
    coord.persist_auth_to_entry()

    assert coord.entry.data[CONF_BEARER_TOKEN] == BEARER
    assert coord.entry.data[CONF_PASSWORD] == NEW_PASSWORD


async def _usage(_resolution, start, _end, _account_key):
    day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
    return UsageResponse(
        resolution=UsageResolution.HOURLY,
        intervals=_full_day_intervals(day) if day != today_local() else [],
        total_kwh=None,
        total_cost=None,
        is_tod=None,
        acct_type=None,
    )


async def _poll(coord: PGECoordinator) -> dict:
    """One scheduled poll; real polls are hours apart, past the reload-loop window."""
    clear_refresh_admission(coord.entry.entry_id)
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.pge_energy.coordinator.async_import_with_baseline",
                AsyncMock(return_value=ImportBaselineResult(1)),
            )
        )
        stack.enter_context(
            patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock(return_value=True))
        )
        stack.enter_context(patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()))
        data = await coord._async_update_data()
    tasks = coord.reauth_tasks  # type: ignore[attr-defined]
    if tasks:
        await asyncio.gather(*tasks)
    return data


class _Portal:
    """Cognito stand-in below ``async_login_or_refresh``: counts what was sent.

    ``password_error`` is what the Cognito password step raises; ``None`` means
    Cognito accepted the password. ``refresh_error`` is what the refresh step
    raises while it is set (a connection error, a throttle, a challenge).
    """

    def __init__(
        self,
        *,
        password_error: Exception | None = None,
        refresh_ok: bool = True,
        refresh_error: Exception | None = None,
    ) -> None:
        self.password_error = password_error
        self.refresh_ok = refresh_ok
        self.refresh_error = refresh_error
        self.passwords: list[str] = []
        self.refreshes: list[str] = []

    async def cognito_password(self, _session, *, email, password, allow_sms_mfa=False, use_srp=False):
        assert not use_srp
        self.passwords.append(password)
        if self.password_error is not None:
            raise self.password_error
        return {"IdToken": "id-token"}

    async def complete(self, _session, _auth_result, *, host_resolver=None, confirm_device=False):
        assert not confirm_device
        return _result(token=f"pw-bearer-{len(self.passwords)}")

    async def refresh(self, _session, *, refresh_credential, device_key=None, host_resolver=None):
        assert device_key is None
        self.refreshes.append(refresh_credential)
        if self.refresh_error is not None:
            raise self.refresh_error
        if not self.refresh_ok:
            raise PGEAuthenticationError("PGE refresh credential rejected")
        return _result(token=f"rf-bearer-{len(self.refreshes)}")

    def patches(self) -> ExitStack:
        stack = ExitStack()
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        base = "custom_components.pge_energy.portal_auth"
        stack.enter_context(patch(f"{base}.aiohttp.ClientSession", return_value=session))
        stack.enter_context(patch(f"{base}._cognito_password_auth", self.cognito_password))
        stack.enter_context(patch(f"{base}._complete_password_login", self.complete))
        stack.enter_context(patch(f"{base}._refresh_with_cognito_token", self.refresh))
        return stack


_WRONG_PASSWORD = PGEPasswordRejectedError("PGE login rejected (incorrect username or password)")


def _reject_warnings(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.levelno == logging.WARNING and "rejected the stored password" in r.getMessage()
    ]


def _assert_no_secrets(caplog, coord: PGECoordinator) -> None:
    exposed = "\n".join(
        [caplog.text, coord._last_api_error or "", coord.sync_progress.error or ""]
        + [str(r.args) for r in caplog.records]
    )
    for secret in SECRETS:
        assert secret not in exposed


@pytest.mark.asyncio
async def test_reject_with_working_refresh_prompts_once_and_keeps_data_flowing(caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=_WRONG_PASSWORD)
    coord = _coordinator(_manager())
    with portal.patches(), freeze_time(real_asyncio=True) as clock:
        first = await _poll(coord)
        later = []
        for _ in range(3):
            clock.tick(timedelta(hours=2))
            later.append(await _poll(coord))

    # The rejected password went out once; each expiry was renewed by refresh.
    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == [REFRESH] * 4
    for data in (first, *later):
        assert data.get("stale") is not True
        assert data["intervals"]
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert len(_reject_warnings(caplog)) == 1
    assert coord.entry.data[CONF_PASSWORD_REJECTED] is True
    # The stored password stays as typed; only the flag says not to send it.
    assert coord.entry.data[CONF_PASSWORD] == OLD_PASSWORD
    _assert_no_secrets(caplog, coord)


@pytest.mark.asyncio
async def test_reject_without_refresh_soft_fails_and_persists(caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=_WRONG_PASSWORD)
    data = {**_entry_data(), "correction_window": 2}
    data.pop(CONF_REFRESH_CREDENTIAL)
    coord = _coordinator(_manager(refresh=None), data=data)
    yesterday = today_local() - timedelta(days=1)
    prior = _full_day_intervals(yesterday)
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}

    with portal.patches():
        first = await _poll(coord)
        second = await _poll(coord)

    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == []
    assert first["stale"] is True and second["stale"] is True
    assert coord.recent_intervals == prior
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    # Persisted without a renewed token, so a restart does not send it again.
    assert coord.entry.data[CONF_PASSWORD_REJECTED] is True
    assert "[PGEPasswordRejectedError]" in (coord._last_api_error or "")
    _assert_no_secrets(caplog, coord)


@pytest.mark.asyncio
async def test_refresh_failing_later_takes_the_auth_failed_path(caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=_WRONG_PASSWORD)
    coord = _coordinator(_manager())
    with portal.patches(), freeze_time(real_asyncio=True) as clock:
        await _poll(coord)
        portal.refresh_ok = False
        clock.tick(timedelta(hours=2))
        data = await _poll(coord)

    assert portal.passwords == [OLD_PASSWORD]
    assert data["stale"] is True
    assert "Authentication failed: PGE refresh credential rejected [PGEAuthenticationError]" in (
        coord._last_api_error or ""
    )
    # The prompt opened for the reject is still the one the user needs.
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    _assert_no_secrets(caplog, coord)


@pytest.mark.asyncio
async def test_remembered_reject_after_restart_prompts_once_without_sending_password(caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal()
    coord = _coordinator(
        _manager(password_rejected=True),
        data={**_entry_data(**{CONF_PASSWORD_REJECTED: True}), "correction_window": 2},
    )
    with portal.patches(), freeze_time(real_asyncio=True) as clock:
        await _poll(coord)
        clock.tick(timedelta(hours=2))
        await _poll(coord)
    assert portal.passwords == []
    assert portal.refreshes == [REFRESH, REFRESH]
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert len(_reject_warnings(caplog)) == 1


@pytest.mark.asyncio
async def test_reject_with_working_refresh_sends_one_auth_failed_alert_across_polls_and_reloads(monkeypatch):
    """Fork issue 202: one ``auth_failed`` per reject, none after a reload; no usage failure.

    Each poll runs in a task of its own, as Home Assistant's refreshes do, so
    the auth streak counts one failure per poll.
    """
    from custom_components.pge_energy import alerts as alerts_mod
    from custom_components.pge_energy.alert_state import FailureStreak

    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        alerts_mod, "async_fire_pge_alert", lambda _hass, alert_type, **payload: sent.append((alert_type, payload))
    )

    async def _poll_in_task(target: PGECoordinator) -> dict:
        return await asyncio.get_running_loop().create_task(_poll(target))

    portal = _Portal(password_error=_WRONG_PASSWORD)
    coord = _coordinator(_manager())
    with portal.patches():
        results = [await _poll_in_task(coord) for _ in range(4)]

    for data in results:
        assert data.get("stale") is not True
    assert [alert_type for alert_type, _payload in sent] == ["auth_failed"]
    payload = sent[0][1]
    assert payload["reason"] == "password_rejected"
    assert payload["source"] == "login"
    assert payload["entry_id"] == coord.entry.entry_id
    for secret in SECRETS:
        assert secret not in repr(payload)
    state = coord.import_store.alert_state
    assert (state.auth.count, state.auth.reason, state.auth.alerted) == (4, "password_rejected", True)
    # Every poll got data on the refresh credential: no usage failure.
    assert state.usage == FailureStreak()

    # Reload: unload retires the coordinator, the new one loads the saved state.
    coord.retire()
    saved = ImportStoreData.from_dict(coord.import_store.to_dict())
    reloaded = _coordinator(
        _manager(password_rejected=True),
        data={**_entry_data(**{CONF_PASSWORD_REJECTED: True}), "correction_window": 2},
    )
    reloaded._import_store = saved
    with portal.patches():
        for _ in range(2):
            data = await _poll_in_task(reloaded)
            assert data.get("stale") is not True

    assert [alert_type for alert_type, _payload in sent] == ["auth_failed"]
    assert reloaded.import_store.alert_state.auth.count == 6
    assert reloaded.import_store.alert_state.usage == FailureStreak()
    # The reload's own prompt is Home Assistant's business; the alert is not repeated.
    reloaded.entry.async_start_reauth.assert_called_once_with(reloaded.hass)


@pytest.mark.asyncio
async def test_accepted_password_still_resets_the_reauth_latch():
    portal = _Portal()
    coord = _coordinator(_manager())
    coord._reauth_requested = True
    with portal.patches():
        await _poll(coord)
    assert portal.passwords == [OLD_PASSWORD]
    assert coord._reauth_requested is False
    coord.entry.async_start_reauth.assert_not_called()
    assert coord.entry.data[CONF_PASSWORD_REJECTED] is False


def _retain(coord: PGECoordinator) -> list:
    prior = _full_day_intervals(today_local() - timedelta(days=1))
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}
    return prior


# --- The reject is kept when the refresh then fails for another reason --------

_OTHER_REFRESH_FAILURES = [
    PGEConnectionError("PGE API unreachable"),
    PGERateLimitError("PGE Cognito rate limited", retry_after=60.0),
    PGECaptchaUnsupportedError("PGE login requires CAPTCHA/device challenge; unsupported"),
]
_OTHER_REFRESH_IDS = ["connection", "throttle", "challenge"]


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_error", _OTHER_REFRESH_FAILURES, ids=_OTHER_REFRESH_IDS)
async def test_login_reports_the_reject_before_a_refresh_that_fails_for_another_reason(refresh_error):
    portal = _Portal(password_error=_WRONG_PASSWORD, refresh_error=refresh_error)
    seen: list[str] = []
    with portal.patches(), pytest.raises(type(refresh_error)) as err:
        await async_login_or_refresh(
            email=EMAIL,
            password=OLD_PASSWORD,
            refresh_credential=REFRESH,
            on_password_rejected=lambda: seen.append("rejected"),
        )
    # The refresh error keeps its own type and meaning (cooldown, challenge) ...
    assert err.value is refresh_error
    # ... and the caller still learned that the password was rejected.
    assert seen == ["rejected"]
    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == [REFRESH]


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [REFRESH, None], ids=["refresh works", "no refresh credential"])
async def test_login_reports_a_reject_once_in_the_ordinary_cases(refresh):
    portal = _Portal(password_error=_WRONG_PASSWORD)
    seen: list[str] = []
    with portal.patches():
        if refresh is None:
            with pytest.raises(PGEPasswordRejectedError):
                await async_login_or_refresh(
                    email=EMAIL,
                    password=OLD_PASSWORD,
                    refresh_credential=None,
                    on_password_rejected=lambda: seen.append("rejected"),
                )
        else:
            result = await async_login_or_refresh(
                email=EMAIL,
                password=OLD_PASSWORD,
                refresh_credential=refresh,
                on_password_rejected=lambda: seen.append("rejected"),
            )
            assert result.password_rejected is True
    assert seen == ["rejected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("password_error", [None, PGEAuthenticationError("PGE account appears locked")])
async def test_login_does_not_report_a_reject_without_one(password_error):
    portal = _Portal(password_error=password_error)
    seen: list[str] = []
    with portal.patches():
        result = await async_login_or_refresh(
            email=EMAIL,
            password=OLD_PASSWORD,
            refresh_credential=REFRESH,
            on_password_rejected=lambda: seen.append("rejected"),
        )
    assert seen == []
    assert result.password_rejected is False


@pytest.mark.asyncio
async def test_manager_keeps_the_reject_when_the_refresh_has_no_connection():
    portal = _Portal(password_error=_WRONG_PASSWORD, refresh_error=PGEConnectionError("PGE API unreachable"))
    mgr = _manager()
    saved: list[bool] = []
    mgr.on_password_rejected = lambda: saved.append(mgr.persistable_auth_data()[CONF_PASSWORD_REJECTED])
    with portal.patches():
        with pytest.raises(PGEConnectionError):
            await mgr.ensure_valid_token(force=True)
        assert mgr.password_rejected is True
        # The owner of the entry was told at once, with the flag already set.
        assert saved == [True]
        portal.refresh_error = None
        await mgr.ensure_valid_token(force=True)
        await mgr.force_renew()
    # The rejected password went out once and never again.
    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == [REFRESH, REFRESH, REFRESH]
    assert saved == [True]


@pytest.mark.asyncio
async def test_manager_keeps_the_reject_when_the_refresh_is_throttled():
    portal = _Portal(
        password_error=_WRONG_PASSWORD,
        refresh_error=PGERateLimitError("PGE Cognito rate limited", retry_after=60.0),
    )
    mgr = _manager()
    with portal.patches(), pytest.raises(PGERateLimitError):
        await mgr.ensure_valid_token(force=True)
    assert mgr.password_rejected is True
    assert mgr.persistable_auth_data()[CONF_PASSWORD_REJECTED] is True
    # The throttle still opens its cooldown.
    assert mgr.cognito_rate_limit_remaining_seconds() > 0


@pytest.mark.asyncio
async def test_a_failing_save_does_not_break_the_login_path():
    portal = _Portal(password_error=_WRONG_PASSWORD)
    mgr = _manager()
    mgr.on_password_rejected = MagicMock(side_effect=RuntimeError("entry gone"))
    with portal.patches():
        await mgr.ensure_valid_token(force=True)
    assert mgr.password_rejected is True
    assert mgr.access_token == "rf-bearer-1"


@pytest.mark.asyncio
async def test_poll_writes_the_reject_to_the_entry_even_when_the_refresh_fails(caplog):
    """Review finding on fork pull request 59."""
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=_WRONG_PASSWORD, refresh_error=PGEConnectionError("PGE API unreachable"))
    coord = _coordinator(_manager())
    prior = _retain(coord)
    with portal.patches():
        first = await _poll(coord)
        # The poll failed on the connection, so no prompt yet ...
        assert first["stale"] is True
        assert coord.recent_intervals == prior
        coord.entry.async_start_reauth.assert_not_called()
        # ... but the entry already says not to send this password again.
        assert coord.entry.data[CONF_PASSWORD_REJECTED] is True
        assert coord.entry.data[CONF_PASSWORD] == OLD_PASSWORD

        portal.refresh_error = None
        second = await _poll(coord)

    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == [REFRESH, REFRESH]
    assert second.get("stale") is not True
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert len(_reject_warnings(caplog)) == 1
    _assert_no_secrets(caplog, coord)


# --- A refusal that is not a definite reject keeps the refresh fallback -------

_REFUSAL_CAUSES = ["PGE account appears locked", "PGE account appears disabled", "PGE login not authorized"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", _REFUSAL_CAUSES)
async def test_refusal_with_working_refresh_keeps_the_password_and_the_data(cause, caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=PGEAuthenticationError(cause))
    mgr = _manager()
    coord = _coordinator(mgr)
    with portal.patches(), freeze_time(real_asyncio=True) as clock:
        first = await _poll(coord)
        clock.tick(timedelta(hours=2))
        polls = [first, await _poll(coord)]

    # Tokens come from the refresh credential, and the password is tried again at each renewal.
    assert portal.passwords == [OLD_PASSWORD, OLD_PASSWORD]
    assert portal.refreshes == [REFRESH, REFRESH]
    assert mgr.access_token == "rf-bearer-2"
    for data in polls:
        assert data.get("stale") is not True
        assert data["intervals"]
    assert mgr.password_rejected is False
    assert coord.entry.data[CONF_PASSWORD_REJECTED] is False
    coord.entry.async_start_reauth.assert_not_called()
    assert not _reject_warnings(caplog)
    _assert_no_secrets(caplog, coord)


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", _REFUSAL_CAUSES)
async def test_refusal_without_refresh_is_a_plain_auth_failure(cause, caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=PGEAuthenticationError(cause))
    data = {**_entry_data(), "correction_window": 2}
    data.pop(CONF_REFRESH_CREDENTIAL)
    mgr = _manager(refresh=None)
    coord = _coordinator(mgr, data=data)
    prior = _retain(coord)
    with portal.patches():
        result = await _poll(coord)

    assert result["stale"] is True
    assert coord.recent_intervals == prior
    assert portal.refreshes == []
    assert coord._last_api_error == f"Authentication failed: {cause} [PGEAuthenticationError]"
    assert mgr.password_rejected is False
    assert coord.entry.data.get(CONF_PASSWORD_REJECTED) is not True
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    _assert_no_secrets(caplog, coord)


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", _REFUSAL_CAUSES)
async def test_refusal_then_rejected_refresh_keeps_both_causes(cause, caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=PGEAuthenticationError(cause), refresh_ok=False)
    mgr = _manager()
    coord = _coordinator(mgr)
    _retain(coord)
    with portal.patches():
        result = await _poll(coord)

    assert result["stale"] is True
    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == [REFRESH]
    assert coord._last_api_error == (
        f"Authentication failed: {cause}; the refresh credential failed too: "
        "PGE refresh credential rejected [PGEAuthenticationError]"
    )
    assert mgr.password_rejected is False
    assert coord.entry.data.get(CONF_PASSWORD_REJECTED) is not True
    _assert_no_secrets(caplog, coord)
