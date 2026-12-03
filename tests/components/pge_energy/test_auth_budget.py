"""Login budget in PGEAuthManager (fork issues 46 and 17)."""

from __future__ import annotations

import asyncio
import itertools
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pge_energy import auth as auth_module
from custom_components.pge_energy.api import PGEApiClient
from custom_components.pge_energy.auth import PGEAuthManager, get_login_budget
from custom_components.pge_energy.const import (
    DOMAIN,
    LOGIN_BUDGET_DATA_KEY,
    TOKEN_FRESH_WINDOW_SECONDS,
    TOKEN_RENEWAL_COOLDOWN_SECONDS,
    TOKEN_RENEWAL_MAX_UNACCEPTED,
    TOKEN_UNKNOWN_EXPIRY_LIFETIME_SECONDS,
)
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGERateLimitError,
    PGETokenRejectedError,
)
from custom_components.pge_energy.models import UsageResolution
from custom_components.pge_energy.portal_auth import PortalAuthResult

LOGIN = "custom_components.pge_energy.portal_auth.async_login_or_refresh"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(auth_module, "_monotonic", fake)
    return fake


def _login_mock(*, expires_in: timedelta | None = timedelta(hours=1)) -> AsyncMock:
    counter = itertools.count(1)

    async def _login(**_kwargs):
        expires_at = datetime.now(UTC) + expires_in if expires_in is not None else None
        return PortalAuthResult(
            access_token=f"t{next(counter)}",
            encrypted_person_id="enc",
            account_ids=["acct"],
            expires_at=expires_at,
            refresh_credential=None,
        )

    return AsyncMock(side_effect=_login)


def _manager(token: str = "old", *, expires_at: datetime | None = None, hass=None, email="user@example.com"):
    return PGEAuthManager(
        token,
        "enc",
        "acct",
        token_expires_at=expires_at,
        email=email,
        password="secret",
        auth_mode="credential",
        hass=hass,
    )


def _future() -> datetime:
    return datetime.now(UTC) + timedelta(hours=1)


@pytest.mark.asyncio
async def test_newer_token_is_reused_without_login(clock):
    mgr = _manager("new", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        token = await mgr.force_renew(rejected_token="old")
    assert token == "new"
    login.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_current_token_logs_in_once(clock):
    mgr = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        token = await mgr.force_renew(rejected_token="old")
    assert token == "t1"
    assert login.await_count == 1


@pytest.mark.asyncio
async def test_fresh_token_rejected_is_not_renewed(clock):
    mgr = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        first = await mgr.force_renew(rejected_token="old")
        clock.advance(TOKEN_FRESH_WINDOW_SECONDS - 1)
        with pytest.raises(PGETokenRejectedError) as err:
            await mgr.force_renew(rejected_token=first)
        # Legacy callers that pass nothing are held to the same rule.
        with pytest.raises(PGETokenRejectedError):
            await mgr.force_renew()
    assert login.await_count == 1
    assert isinstance(err.value, PGEAuthenticationError)
    assert err.value.retry_after is not None


@pytest.mark.asyncio
async def test_consecutive_rejections_open_cooldown_then_allow_one_probe(clock):
    mgr = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        token = "old"
        for _ in range(TOKEN_RENEWAL_MAX_UNACCEPTED):
            token = await mgr.force_renew(rejected_token=token)
            clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED

        with pytest.raises(PGETokenRejectedError):
            await mgr.force_renew(rejected_token=token)
        assert mgr.token_renewal_cooldown_remaining_seconds() > 0

        clock.advance(TOKEN_RENEWAL_COOLDOWN_SECONDS / 2)
        with pytest.raises(PGETokenRejectedError):
            await mgr.force_renew(rejected_token=token)
        # A forced login at the start of a job is paused as well.
        with pytest.raises(PGETokenRejectedError):
            await mgr.ensure_valid_token(force=True)
        assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED

        # After the pause exactly one more login is allowed.
        clock.advance(TOKEN_RENEWAL_COOLDOWN_SECONDS)
        token = await mgr.force_renew(rejected_token=token)
        assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED + 1
        clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        with pytest.raises(PGETokenRejectedError):
            await mgr.force_renew(rejected_token=token)
        assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED + 1


@pytest.mark.asyncio
async def test_budget_and_cooldown_warnings_do_not_name_the_login(clock, caplog):
    """SECURITY.md lists email addresses under never log."""
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy")
    mgr = _manager("old", expires_at=_future(), email="Owner.Name@Example.com")
    with patch(LOGIN, _login_mock()):
        token = await mgr.force_renew(rejected_token="old")
        with pytest.raises(PGETokenRejectedError):
            await mgr.force_renew(rejected_token=token)
        clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        token = await mgr.force_renew(rejected_token=token)
        clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        with pytest.raises(PGETokenRejectedError):
            await mgr.force_renew(rejected_token=token)
    mgr.mark_cognito_rate_limited(120)

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("PGE rejected a token obtained" in message for message in warnings)
    assert any("pausing logins" in message for message in warnings)
    assert any("rate-limit cooldown until" in message for message in warnings)
    logged = caplog.text.lower()
    assert "owner.name" not in logged
    assert "example.com" not in logged


@pytest.mark.asyncio
async def test_accepted_request_resets_the_count(clock):
    mgr = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        token = "old"
        for _ in range(TOKEN_RENEWAL_MAX_UNACCEPTED):
            token = await mgr.force_renew(rejected_token=token)
            clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        mgr.note_token_accepted(token)
        token = await mgr.force_renew(rejected_token=token)
    assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED + 1
    assert token == f"t{TOKEN_RENEWAL_MAX_UNACCEPTED + 1}"


@pytest.mark.asyncio
async def test_accepted_request_ends_a_pause(clock):
    mgr = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()):
        token = "old"
        for _ in range(TOKEN_RENEWAL_MAX_UNACCEPTED):
            token = await mgr.force_renew(rejected_token=token)
            clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        with pytest.raises(PGETokenRejectedError):
            await mgr.force_renew(rejected_token=token)
        mgr.note_token_accepted(token)
        assert mgr.token_renewal_cooldown_remaining_seconds() == 0
        await mgr.force_renew(rejected_token=token)


@pytest.mark.asyncio
async def test_forced_job_start_inside_window_reuses_token(clock):
    mgr = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        first = await mgr.ensure_valid_token(force=True)
        clock.advance(TOKEN_FRESH_WINDOW_SECONDS - 5)
        second = await mgr.ensure_valid_token(force=True)
        assert first == second == "t1"
        assert login.await_count == 1
        clock.advance(10)
        third = await mgr.ensure_valid_token(force=True)
    assert third == "t2"
    assert login.await_count == 2


@pytest.mark.asyncio
async def test_scheduled_logins_do_not_count_against_the_budget(clock):
    mgr = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        for _ in range(TOKEN_RENEWAL_MAX_UNACCEPTED + 2):
            await mgr.ensure_valid_token(force=True)
            clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        token = await mgr.force_renew(rejected_token=mgr.access_token)
    assert token == f"t{TOKEN_RENEWAL_MAX_UNACCEPTED + 3}"
    assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED + 3


@pytest.mark.asyncio
async def test_unknown_expiry_uses_default_lifetime(clock):
    mgr = _manager("old")
    with patch(LOGIN, _login_mock(expires_in=None)) as login:
        # A token from entry data with no expiry renews on first use.
        assert mgr.is_token_expired() is True
        await mgr.ensure_valid_token()
        assert login.await_count == 1
        for _ in range(20):
            clock.advance(10)
            await mgr.ensure_valid_token()
        assert login.await_count == 1
        clock.advance(TOKEN_UNKNOWN_EXPIRY_LIFETIME_SECONDS)
        await mgr.ensure_valid_token()
    assert login.await_count == 2


@pytest.mark.asyncio
async def test_expiry_already_past_on_arrival_counts_as_unknown(clock):
    mgr = _manager("old")
    with patch(LOGIN, _login_mock(expires_in=timedelta(minutes=-30))) as login:
        await mgr.ensure_valid_token()
        for _ in range(10):
            clock.advance(5)
            await mgr.ensure_valid_token()
    assert login.await_count == 1


@pytest.mark.asyncio
async def test_short_lived_token_is_not_expired_on_arrival(clock):
    # Lifetime shorter than twice the 300 s skew: the skew is capped at half.
    mgr = _manager("old")
    with patch(LOGIN, _login_mock(expires_in=timedelta(minutes=4))) as login:
        await mgr.ensure_valid_token()
        assert mgr.is_token_expired() is False
        await mgr.ensure_valid_token()
    assert login.await_count == 1


@pytest.mark.asyncio
async def test_concurrent_rejections_share_one_login(clock):
    mgr = _manager("old", expires_at=_future())
    started = asyncio.Event()
    release = asyncio.Event()
    inner = _login_mock()

    async def slow_login(**kwargs):
        started.set()
        await release.wait()
        return await inner(**kwargs)

    with patch(LOGIN, AsyncMock(side_effect=slow_login)) as login:
        first = asyncio.create_task(mgr.force_renew(rejected_token="old"))
        await started.wait()
        others = [asyncio.create_task(mgr.force_renew(rejected_token="old")) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        tokens = await asyncio.gather(first, *others)
    assert tokens == ["t1"] * 4
    assert login.await_count == 1


@pytest.mark.asyncio
async def test_budget_survives_a_new_manager_for_the_same_email(clock):
    """A reload builds a new manager; the count and the pause must carry over."""
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    before = _manager("old", expires_at=_future(), hass=hass)
    with patch(LOGIN, _login_mock()) as login:
        token = "old"
        for _ in range(TOKEN_RENEWAL_MAX_UNACCEPTED):
            token = await before.force_renew(rejected_token=token)
            clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        # Unload of the last entry drops hass.data[DOMAIN] only.
        hass.data.pop(DOMAIN)
        after = _manager(token, expires_at=_future(), hass=hass, email="USER@example.com ")
        with pytest.raises(PGETokenRejectedError):
            await after.force_renew(rejected_token=token)
    assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED
    assert LOGIN_BUDGET_DATA_KEY in hass.data


@pytest.mark.asyncio
async def test_unknown_expiry_token_keeps_its_age_across_reload(clock):
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    before = _manager("old", hass=hass)
    with patch(LOGIN, _login_mock(expires_in=None)) as login:
        token = await before.ensure_valid_token()
        after = _manager(token, hass=hass)
        clock.advance(30)
        assert await after.ensure_valid_token() == token
    assert login.await_count == 1


@pytest.mark.asyncio
async def test_without_hass_each_manager_has_its_own_budget(clock):
    first = _manager("old", expires_at=_future())
    second = _manager("old", expires_at=_future())
    with patch(LOGIN, _login_mock()) as login:
        token = "old"
        for _ in range(TOKEN_RENEWAL_MAX_UNACCEPTED):
            token = await first.force_renew(rejected_token=token)
            clock.advance(TOKEN_FRESH_WINDOW_SECONDS + 1)
        await second.force_renew(rejected_token="old")
    assert login.await_count == TOKEN_RENEWAL_MAX_UNACCEPTED + 1
    assert get_login_budget(None, "user@example.com") is None


@pytest.mark.asyncio
async def test_cognito_cooldown_calls_persist_callback():
    mgr = _manager("old", expires_at=_future())
    seen: list[datetime] = []
    mgr.on_cognito_rate_limited = seen.append
    until = mgr.mark_cognito_rate_limited(120)
    assert seen == [until]


@pytest.mark.asyncio
async def test_failing_persist_callback_does_not_break_login_path():
    mgr = _manager("old", expires_at=_future())
    mgr.on_cognito_rate_limited = MagicMock(side_effect=RuntimeError("disk"))
    with (
        patch(LOGIN, AsyncMock(side_effect=PGERateLimitError("throttled", retry_after=60))),
        pytest.raises(PGERateLimitError),
    ):
        await mgr.ensure_valid_token(force=True)
    assert mgr.cognito_rate_limit_remaining_seconds() > 0


def test_restore_cognito_cooldown_ignores_past_values():
    mgr = _manager("old", expires_at=_future())
    assert mgr.restore_cognito_rate_limit_until(datetime.now(UTC) - timedelta(seconds=1)) is False
    assert mgr.cognito_rate_limit_remaining_seconds() == 0
    assert mgr.restore_cognito_rate_limit_until(datetime.now(UTC) + timedelta(seconds=300)) is True
    assert mgr.cognito_rate_limit_remaining_seconds() > 0


def _usage_payload() -> dict:
    return {"data": {"getUsageCompare": {"isCustomerEnrolledInTOD": False, "hourlyUsageList": []}}}


def _response(status: int, json_data=None) -> AsyncMock:
    response = AsyncMock()
    response.status = status
    response.json = AsyncMock(return_value=json_data)
    response.text = AsyncMock(return_value="")
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    return response


@pytest.mark.asyncio
async def test_usage_success_marks_the_sent_token_accepted():
    mgr = MagicMock()
    mgr.snapshot.return_value = MagicMock(access_token="sent", encrypted_person_id="p", account_id="a")
    session = MagicMock()
    session.post = MagicMock(side_effect=[_response(200, _usage_payload())])
    client = PGEApiClient(session, auth_manager=mgr)
    now = datetime.now(UTC)
    await client.get_usage(UsageResolution.HOURLY, now - timedelta(days=1), now, "key")
    mgr.note_token_accepted.assert_called_once_with("sent")


@pytest.mark.asyncio
async def test_usage_graphql_error_does_not_mark_acceptance():
    mgr = MagicMock()
    mgr.snapshot.return_value = MagicMock(access_token="sent", encrypted_person_id="p", account_id="a")
    session = MagicMock()
    session.post = MagicMock(side_effect=[_response(200, {"errors": [{"message": "Unauthorized token"}]})])
    client = PGEApiClient(session, auth_manager=mgr)
    now = datetime.now(UTC)
    with pytest.raises(PGEAuthenticationError):
        await client.get_usage(UsageResolution.HOURLY, now - timedelta(days=1), now, "key")
    mgr.note_token_accepted.assert_not_called()
