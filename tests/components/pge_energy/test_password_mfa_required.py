"""PGE turned on SMS MFA for an entry that stores a password (fork pull request 227).

A background password login that meets an MFA challenge fails closed: no
retry and no refresh in that call (each password login texts the phone), the
entry remembers it as ``password_mfa_required`` like a password reject, one
reauth prompt and one WARNING, and later polls renew only with the refresh
credential, never with the password.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.pge_energy import alerts as alerts_mod
from custom_components.pge_energy.auth import PGEAuthManager, clear_shared_password_mfa_required, get_login_budget
from custom_components.pge_energy.const import (
    ALERT_AUTH_FAILED,
    ALERT_AUTH_RECOVERED,
    AUTH_MODE_CREDENTIAL,
    CONF_PASSWORD,
    CONF_PASSWORD_MFA_REQUIRED,
    CONF_PASSWORD_REJECTED,
    CONF_REFRESH_CREDENTIAL,
)
from custom_components.pge_energy.coordinator import clear_refresh_admission
from custom_components.pge_energy.exceptions import PGEMfaUnsupportedError, PGEPasswordMfaRequiredError
from custom_components.pge_energy.portal_auth import async_login_or_refresh
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.time_util import today_local

from .test_coordinator import _full_day_intervals
from .test_password_reject import (
    _LOGIN,
    ACCOUNT_ID,
    ACCOUNT_KEY,
    EMAIL,
    OLD_PASSWORD,
    REFRESH,
    _assert_no_secrets,
    _coordinator,
    _entry_data,
    _manager,
    _manager_built_by_setup,
    _Portal,
    _result,
)
from .test_password_reject import _poll as _poll_in_this_task
from .test_portal_auth import _mock_session_post

_PASSWORD_STEP = "custom_components.pge_energy.portal_auth._cognito_password_auth"
_SMS_CHALLENGE = (200, {"ChallengeName": "SMS_MFA", "Session": "sms-SENTINEL-session"})


@pytest.fixture(autouse=True)
def _every_renewal_is_an_hour_later(monkeypatch):
    """As in ``test_password_reject``: the login budget is not under test."""

    clock = itertools.count(start=0, step=3600)
    monkeypatch.setattr("custom_components.pge_energy.auth._monotonic", lambda: float(next(clock)))


@pytest.fixture
def fired(monkeypatch) -> list[str]:
    sent: list[str] = []

    def _record(_hass, alert_type: str, **_payload: Any) -> None:
        sent.append(alert_type)

    monkeypatch.setattr(alerts_mod, "async_fire_pge_alert", _record)
    return sent


async def _poll(coord) -> dict:
    """One poll in a task of its own: the alert manager counts one auth failure per task."""
    return await asyncio.get_running_loop().create_task(_poll_in_this_task(coord))


def _mfa_warnings(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and ("asked for a verification code" in r.getMessage() or "asked another entry" in r.getMessage())
    ]


# --- portal_auth ------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_sms_challenge_makes_no_second_cognito_call():
    """With a refresh credential at hand the call still stops at the challenge."""
    session = _mock_session_post([_SMS_CHALLENGE])
    with (
        patch("custom_components.pge_energy.portal_auth.aiohttp.ClientSession", return_value=session),
        pytest.raises(PGEPasswordMfaRequiredError) as raised,
    ):
        await async_login_or_refresh(email="owner@example.com", password=OLD_PASSWORD, refresh_credential=REFRESH)
    assert session.post.call_count == 1
    assert session.post.call_args.kwargs["json"]["AuthFlow"] == "USER_PASSWORD_AUTH"
    assert "sms-SENTINEL-session" not in repr(raised.value)


# --- auth manager -----------------------------------------------------------


@pytest.mark.asyncio
async def test_mfa_challenge_stops_password_logins_and_is_persisted_at_once():
    mgr = _manager()
    persisted: list[bool] = []
    mgr.on_password_mfa_required = lambda: persisted.append(mgr.persistable_auth_data()[CONF_PASSWORD_MFA_REQUIRED])
    login = AsyncMock(side_effect=[PGEPasswordMfaRequiredError("code required"), _result(), _result()])
    with patch(_LOGIN, login):
        with pytest.raises(PGEPasswordMfaRequiredError):
            await mgr.ensure_valid_token(force=True)
        assert mgr.password_mfa_required is True
        assert persisted == [True]
        await mgr.ensure_valid_token(force=True)
        await mgr.force_renew()

    # The password went out once; later renewals use only the refresh credential.
    assert [c.kwargs["password"] for c in login.await_args_list] == [OLD_PASSWORD, None, None]
    assert all(c.kwargs["refresh_credential"] == REFRESH for c in login.await_args_list)
    assert mgr.password_rejected is False


@pytest.mark.asyncio
async def test_remembered_mfa_challenge_without_refresh_raises_without_network():
    mgr = _manager(refresh=None)
    mgr._password_mfa_required = True
    login = AsyncMock()
    with patch(_LOGIN, login), pytest.raises(PGEPasswordMfaRequiredError):
        await mgr.ensure_valid_token(force=True)
    login.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"),
    [({CONF_PASSWORD_MFA_REQUIRED: True}, True), ({CONF_PASSWORD_MFA_REQUIRED: False}, False), ({}, False)],
    ids=["stored-true", "stored-false", "absent"],
)
async def test_setup_passes_the_stored_mfa_flag_to_the_manager(stored, expected):
    mgr = await _manager_built_by_setup(_entry_data(**stored))
    assert mgr.password_mfa_required is expected
    login = AsyncMock(return_value=_result())
    with patch(_LOGIN, login):
        await mgr.ensure_valid_token(force=True)
    assert login.await_args.kwargs["password"] == (None if expected else OLD_PASSWORD)


# --- coordinator ------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_sms_challenge_fails_closed_with_one_reauth(caplog, fired):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=PGEMfaUnsupportedError("PGE account requires an unsupported MFA challenge"))
    coord = _coordinator(_manager())
    prior = _full_day_intervals(today_local() - timedelta(days=1))
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}

    with portal.patches():
        first = await _poll(coord)
        # No retry and no refresh in the poll that met the challenge.
        assert portal.passwords == [OLD_PASSWORD]
        assert portal.refreshes == []
        assert first["stale"] is True
        assert coord.recent_intervals == prior
        assert coord.entry.data[CONF_PASSWORD_MFA_REQUIRED] is True
        later = [await _poll(coord) for _ in range(2)]

    # Later polls renew with the refresh credential only, so no text is sent again.
    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == [REFRESH, REFRESH]
    for data in later:
        assert data.get("stale") is not True
        assert data["intervals"]
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert len(_mfa_warnings(caplog)) == 1
    # One auth_failed for the whole episode; nothing says it recovered.
    assert fired.count(ALERT_AUTH_FAILED) == 1
    assert ALERT_AUTH_RECOVERED not in fired
    # The password stays as typed until the user signs in with the code.
    assert coord.entry.data[CONF_PASSWORD] == OLD_PASSWORD
    assert coord.entry.data[CONF_PASSWORD_REJECTED] is False
    _assert_no_secrets(caplog, coord)


@pytest.mark.asyncio
async def test_background_sms_challenge_without_refresh_soft_fails_every_poll_with_one_prompt(caplog):
    caplog.set_level(logging.DEBUG)
    portal = _Portal(password_error=PGEMfaUnsupportedError("PGE account requires an unsupported MFA challenge"))
    data = {**_entry_data(), "correction_window": 2}
    data.pop(CONF_REFRESH_CREDENTIAL)
    coord = _coordinator(_manager(refresh=None), data=data)
    prior = _full_day_intervals(today_local() - timedelta(days=1))
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}

    with portal.patches():
        polls = [await _poll(coord) for _ in range(3)]

    assert portal.passwords == [OLD_PASSWORD]
    assert portal.refreshes == []
    assert all(p["stale"] is True for p in polls)
    assert coord.recent_intervals == prior
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert len(_mfa_warnings(caplog)) == 1
    assert "[PGEPasswordMfaRequiredError]" in (coord._last_api_error or "")
    _assert_no_secrets(caplog, coord)


@pytest.mark.asyncio
async def test_sms_challenge_from_a_renewal_inside_the_poll_soft_fails(caplog):
    """A renewal after a 401 in the correction loop is handled as one at poll start, not as unsupported MFA."""
    portal = _Portal()
    coord = _coordinator(_manager())
    prior = _full_day_intervals(today_local() - timedelta(days=1))
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}
    usage = AsyncMock(side_effect=PGEPasswordMfaRequiredError("code required"))

    with portal.patches(), patch.object(coord, "async_get_usage_with_auth_retry", usage):
        data = await _poll(coord)

    # The poll got past sign-in, stopped at the first day, and kept what it had.
    assert usage.await_count == 1
    assert data["stale"] is True
    assert coord.recent_intervals == prior
    assert "[PGEPasswordMfaRequiredError]" in (coord._last_api_error or "")
    assert len(_mfa_warnings(caplog)) == 1


# --- one login, two entries (review finding on pull request 227) ----------------


def _shared_manager(hass: SimpleNamespace, *, refresh: str | None = REFRESH) -> PGEAuthManager:
    """A password entry of the same login: the login budget lives in ``hass.data``, per email."""
    return PGEAuthManager(
        "old-bearer",
        "enc-person",
        ACCOUNT_ID,
        account_key=ACCOUNT_KEY,
        email=EMAIL,
        password=OLD_PASSWORD,
        refresh_credential=refresh,
        auth_mode=AUTH_MODE_CREDENTIAL,
        hass=hass,
    )


def _shared_coordinator(hass: SimpleNamespace, entry_id: str, *, refresh: str | None = REFRESH):
    data = {**_entry_data(), "correction_window": 2}
    if refresh is None:
        data.pop(CONF_REFRESH_CREDENTIAL)
    coord = _coordinator(_shared_manager(hass, refresh=refresh), data=data)
    coord.entry.entry_id = entry_id
    prior = _full_day_intervals(today_local() - timedelta(days=1))
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}
    return coord


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [REFRESH, None], ids=["with-refresh", "without-refresh"])
async def test_second_entry_of_the_login_sends_no_password_after_the_challenge(caplog, refresh):
    caplog.set_level(logging.DEBUG)
    hass = SimpleNamespace(data={})
    portal = _Portal(password_error=PGEMfaUnsupportedError("PGE account requires an unsupported MFA challenge"))
    first = _shared_coordinator(hass, "entryAabcdef")
    second = _shared_coordinator(hass, "entryBabcdef", refresh=refresh)

    with portal.patches():
        await _poll(first)
        assert portal.passwords == [OLD_PASSWORD]
        result = await _poll(second)
        await _poll(second)

    # One USER_PASSWORD_AUTH, so one text, for the whole login.
    assert portal.passwords == [OLD_PASSWORD]
    # The second entry's two polls renew with its refresh credential, when it has one.
    assert portal.refreshes == ([REFRESH, REFRESH] if refresh else [])
    assert (result.get("stale") is True) is (refresh is None)
    for coord in (first, second):
        # Each entry saves its own flag and asks for its own sign-in, once.
        assert coord.entry.data[CONF_PASSWORD_MFA_REQUIRED] is True
        assert coord.entry.data[CONF_PASSWORD] == OLD_PASSWORD
        coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    # One WARNING per entry; the second says it only took the challenge over.
    warnings = [r.getMessage() for r in _mfa_warnings(caplog)]
    assert len(warnings) == 2
    assert "entryAab" in warnings[0] and "logged in with the stored password" in warnings[0]
    assert "entryBab" in warnings[1] and "asked another entry of the same PGE login" in warnings[1]
    _assert_no_secrets(caplog, second)


@pytest.mark.asyncio
async def test_entries_of_one_login_polling_together_send_one_password(caplog):
    """Review finding on pull request 227: both first polls after a start run at once.

    Without a lock per login both send the password before the first answer
    (the SMS challenge) arrives, and PGE texts twice.
    """
    caplog.set_level(logging.DEBUG)
    hass = SimpleNamespace(data={})
    portal = _Portal(password_error=PGEMfaUnsupportedError("PGE account requires an unsupported MFA challenge"))
    answer_due = asyncio.Event()

    async def slow_password_step(*args, **kwargs):
        # The challenge answer arrives only after both polls had their chance to send.
        await answer_due.wait()
        return await _Portal.cognito_password(portal, *args, **kwargs)

    first = _shared_coordinator(hass, "entryAabcdef")
    second = _shared_coordinator(hass, "entryBabcdef")

    async def poll(coord) -> dict:
        # The module patches of ``_poll`` are entered once, outside: ``patch``
        # entered and left by two tasks at once restores the wrong original
        # and leaves a mock in place for every later test.
        clear_refresh_admission(coord.entry.entry_id)
        data = await coord._async_update_data()
        await asyncio.gather(*coord.reauth_tasks)
        return data

    base = "custom_components.pge_energy.coordinator"
    with (
        portal.patches(),
        patch(_PASSWORD_STEP, slow_password_step),
        patch(f"{base}.async_import_with_baseline", AsyncMock(return_value=ImportBaselineResult(1))),
        patch(f"{base}.async_save_import_state", AsyncMock(return_value=True)),
        patch(f"{base}.async_run_billing_sync", AsyncMock()),
    ):
        polls = asyncio.gather(
            asyncio.get_running_loop().create_task(poll(first)),
            asyncio.get_running_loop().create_task(poll(second)),
        )
        # Let both polls reach the login before Cognito answers.
        for _ in range(50):
            await asyncio.sleep(0)
        answer_due.set()
        await polls

    assert portal.passwords == [OLD_PASSWORD]
    for coord in (first, second):
        assert coord.entry.data[CONF_PASSWORD_MFA_REQUIRED] is True
        coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert len(_mfa_warnings(caplog)) == 2


@pytest.mark.asyncio
async def test_refresh_only_renewals_and_other_logins_do_not_wait_for_a_password_login():
    hass = SimpleNamespace(data={})
    held = _shared_manager(hass)
    refresh_only = _shared_manager(hass)
    refresh_only._password = None  # an SMS-style entry of the same login, without a password
    other_login = PGEAuthManager(
        "old-bearer",
        "enc-person",
        ACCOUNT_ID,
        account_key=ACCOUNT_KEY,
        email="someone-else@example.com",
        password=OLD_PASSWORD,
        refresh_credential=REFRESH,
        auth_mode=AUTH_MODE_CREDENTIAL,
        hass=hass,
    )
    login = AsyncMock(return_value=_result())
    budget = get_login_budget(hass, EMAIL)
    with patch(_LOGIN, login):
        async with budget.password_login_lock:
            # Both finish while this email's password login is held.
            await asyncio.wait_for(refresh_only.force_renew(), timeout=5)
            await asyncio.wait_for(other_login.force_renew(), timeout=5)
            waiting = asyncio.ensure_future(held.force_renew())
            for _ in range(10):
                await asyncio.sleep(0)
            assert not waiting.done()
        await waiting
    assert [c.kwargs["password"] for c in login.await_args_list] == [None, OLD_PASSWORD, OLD_PASSWORD]


@pytest.mark.asyncio
async def test_a_cancelled_password_login_releases_the_logins_lock():
    hass = SimpleNamespace(data={})
    mgr = _shared_manager(hass)
    started = asyncio.Event()

    async def hang(**_kwargs):
        started.set()
        await asyncio.Event().wait()

    with patch(_LOGIN, side_effect=hang):
        task = asyncio.ensure_future(mgr.force_renew())
        await started.wait()
        assert get_login_budget(hass, EMAIL).password_login_lock.locked()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not get_login_budget(hass, EMAIL).password_login_lock.locked()


@pytest.mark.asyncio
async def test_a_sign_in_without_a_code_clears_the_login_but_not_another_entry():
    hass = SimpleNamespace(data={})
    flagged = _shared_manager(hass)
    login = AsyncMock(side_effect=[PGEPasswordMfaRequiredError("code required"), _result(), _result()])
    with patch(_LOGIN, login):
        with pytest.raises(PGEPasswordMfaRequiredError):
            await flagged.ensure_valid_token(force=True)
        # Entry B was signed in again and met no challenge: its new manager may send the password.
        clear_shared_password_mfa_required(hass, EMAIL)
        signed_in_again = _shared_manager(hass)
        await signed_in_again.ensure_valid_token(force=True)
        # The first entry keeps its own flag until it is signed in itself.
        await flagged.ensure_valid_token(force=True)

    assert [c.kwargs["password"] for c in login.await_args_list] == [OLD_PASSWORD, OLD_PASSWORD, None]
    assert signed_in_again.password_mfa_required is False
    assert flagged.password_mfa_required is True
