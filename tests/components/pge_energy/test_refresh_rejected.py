"""An SMS entry whose refresh credential PGE rejected (fork pull request 227, review finding 1).

The bearer kept after the rejection still looks valid locally. It must not be
handed out again, and ``auth_recovered`` is sent only after PGE accepted a
request, never because a poll found a bearer that had not expired yet.
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.pge_energy import alerts as alerts_mod
from custom_components.pge_energy.alert_state import FailureStreak
from custom_components.pge_energy.auth import PGEAuthManager
from custom_components.pge_energy.const import (
    ALERT_AUTH_FAILED,
    ALERT_AUTH_RECOVERED,
    AUTH_MODE_CREDENTIAL,
    CONF_DEVICE_KEY,
)
from custom_components.pge_energy.exceptions import PGEAuthenticationError, PGERefreshRejectedError
from custom_components.pge_energy.time_util import today_local

from .test_coordinator import _full_day_intervals
from .test_password_reject import (
    _LOGIN,
    ACCOUNT_ID,
    ACCOUNT_KEY,
    EMAIL,
    REFRESH,
    _coordinator,
    _entry_data,
    _result,
    _usage,
)
from .test_password_reject import _poll as _poll_in_this_task

DEVICE = "device-SENTINEL-key"
KEPT_BEARER = "kept-SENTINEL-bearer"


@pytest.fixture(autouse=True)
def _every_renewal_is_an_hour_later(monkeypatch):
    clock = itertools.count(start=0, step=3600)
    monkeypatch.setattr("custom_components.pge_energy.auth._monotonic", lambda: float(next(clock)))


@pytest.fixture
def fired(monkeypatch) -> list[str]:
    sent: list[str] = []

    def _record(_hass, alert_type: str, **_payload: Any) -> None:
        sent.append(alert_type)

    monkeypatch.setattr(alerts_mod, "async_fire_pge_alert", _record)
    return sent


def _sms_manager() -> PGEAuthManager:
    """An entry that signed in with an SMS code: no password, a device-bound refresh, a bearer an hour from expiry."""
    return PGEAuthManager(
        KEPT_BEARER,
        "enc-person",
        ACCOUNT_ID,
        account_key=ACCOUNT_KEY,
        email=EMAIL,
        refresh_credential=REFRESH,
        device_key=DEVICE,
        auth_mode=AUTH_MODE_CREDENTIAL,
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def _sms_coordinator(mgr: PGEAuthManager):
    data = {**_entry_data(), "correction_window": 2, CONF_DEVICE_KEY: DEVICE}
    data.pop("password")
    coord = _coordinator(mgr, data=data)
    # Downloaded earlier: a failed poll keeps it.
    prior = _full_day_intervals(today_local() - timedelta(days=1))
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}
    return coord


async def _poll(coord) -> dict:
    """Each poll in a task of its own: the alert manager counts one auth failure per task."""
    return await asyncio.get_running_loop().create_task(_poll_in_this_task(coord))


@pytest.mark.asyncio
async def test_two_polls_after_a_rejected_refresh_send_one_auth_failed_and_no_recovery(fired):
    mgr = _sms_manager()
    coord = _sms_coordinator(mgr)
    assert mgr.password_mode is False
    assert mgr.is_token_expired() is False
    # PGE no longer accepts the kept bearer, and Cognito refuses the refresh credential.
    coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    login = AsyncMock(side_effect=PGERefreshRejectedError("PGE refresh credential rejected"))
    with patch(_LOGIN, login):
        first = await _poll(coord)
        usage_requests = coord.client.get_usage.await_count
        second = await _poll(coord)

    assert first["stale"] is True and second["stale"] is True
    login.assert_awaited_once()
    assert login.await_args.kwargs["password"] is None
    assert login.await_args.kwargs["device_key"] == DEVICE
    # The second poll did not send the kept bearer again: it still looks valid
    # locally, but no renewal is possible until new credentials are saved.
    assert mgr.is_token_expired() is False
    assert coord.client.get_usage.await_count == usage_requests
    with pytest.raises(PGERefreshRejectedError):
        await mgr.ensure_valid_token()
    assert fired.count(ALERT_AUTH_FAILED) == 1
    assert ALERT_AUTH_RECOVERED not in fired
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert "[PGERefreshRejectedError]" in (coord._last_api_error or "")


@pytest.mark.asyncio
async def test_a_kept_bearer_ends_the_auth_streak_only_after_pge_accepts_a_request(fired):
    mgr = _sms_manager()
    coord = _sms_coordinator(mgr)
    # An earlier poll failed to log in and sent auth_failed.
    coord.import_store.alert_state.auth = FailureStreak(
        since=datetime.now(UTC).isoformat(), count=1, alerted=True, reason="auth"
    )
    coord._reauth_requested = True
    seen_pending: list[bool] = []

    async def usage(*args):
        seen_pending.append(coord._auth_recovery_pending)
        return await _usage(*args)

    coord.client.get_usage = AsyncMock(side_effect=usage)
    login = AsyncMock()
    with patch(_LOGIN, login):
        data = await _poll(coord)

    login.assert_not_awaited()
    assert data.get("stale") is not True
    # Nothing at poll start proved the kept bearer works; the first accepted request did.
    assert seen_pending[0] is True
    assert coord._auth_recovery_pending is False
    assert coord._reauth_requested is False
    assert fired == [ALERT_AUTH_RECOVERED]


@pytest.mark.asyncio
async def test_a_renewed_token_pge_rejects_again_sends_no_recovery(fired):
    """Review finding on pull request 227: every refresh works, PGE rejects every token.

    The token a refresh returned is in hand at the next poll's start and has
    not expired, but PGE never accepted a request with it: no auth_recovered.
    """
    mgr = _sms_manager()
    coord = _sms_coordinator(mgr)
    coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    tokens = (f"renewed-SENTINEL-{n}" for n in itertools.count())
    login = AsyncMock(side_effect=lambda **_kwargs: _result(token=next(tokens)))
    with patch(_LOGIN, login):
        for _ in range(3):
            data = await _poll(coord)
            assert data["stale"] is True
            assert mgr.is_token_expired() is False

    assert login.await_count >= 1
    assert fired.count(ALERT_AUTH_FAILED) == 1
    assert ALERT_AUTH_RECOVERED not in fired
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)


@pytest.mark.asyncio
@pytest.mark.parametrize("learned", ["password_rejected", "password_mfa_required"])
async def test_an_auth_problem_learned_mid_poll_keeps_the_streak_open(fired, learned):
    """The poll started clean, then the password was rejected (or another entry met an SMS
    challenge) before the first accepted usage request: no auth_recovered, the prompt stays."""
    mgr = _sms_manager()
    coord = _sms_coordinator(mgr)
    coord.import_store.alert_state.auth = FailureStreak(
        since=datetime.now(UTC).isoformat(), count=1, alerted=True, reason="auth"
    )
    coord._reauth_requested = True

    async def usage(*args):
        setattr(mgr, f"_{learned}", True)
        return await _usage(*args)

    coord.client.get_usage = AsyncMock(side_effect=usage)
    with patch(_LOGIN, AsyncMock()):
        await _poll(coord)

    assert ALERT_AUTH_RECOVERED not in fired
    assert coord._reauth_requested is True
