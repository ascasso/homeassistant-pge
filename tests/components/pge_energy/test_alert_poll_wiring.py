"""The usage poll and the auth paths report to the alert manager (fork issue 202, slice B).

Each test drives ``PGECoordinator._async_update_data`` and reads what it left in
``import_store.alert_state`` and what the alert flush sent. Every poll runs in
a task of its own, as Home Assistant's interval and debounced refreshes do:
the manager counts at most one auth failure per task.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.pge_energy import alerts as alerts_mod
from custom_components.pge_energy.alert_state import FailureStreak
from custom_components.pge_energy.coordinator import (
    PGECoordinator,
    claim_refresh_admission,
    clear_refresh_admission,
)
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGELoginConnectionError,
    PGEMfaUnsupportedError,
    PGEPasswordRejectedError,
    PGERateLimitError,
    PGESchemaError,
    PGETokenRejectedError,
)
from custom_components.pge_energy.import_transaction import ImportAttempt, ImportOutcome
from custom_components.pge_energy.models import UsageResolution, UsageResponse
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.time_util import local_day_bounds, today_local

from .test_coordinator import _bind_reauth, _full_day_intervals, _make_coordinator, _retain_usage

# Text a server could send; it must never reach an alert payload.
SERVER_TEXT = "Server said: account 0000012345 is locked for jane@example.com"
_COORD = "custom_components.pge_energy.coordinator"


@pytest.fixture
def fired(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    """Every alert the flush sends, in order."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def _record(_hass, alert_type: str, **payload: Any) -> None:
        sent.append((alert_type, payload))

    monkeypatch.setattr(alerts_mod, "async_fire_pge_alert", _record)
    return sent


@pytest.fixture
def saves():
    """The Store writes; each one is a real save of the coordinator's store object."""
    with patch(f"{_COORD}.async_save_import_state", AsyncMock(return_value=True)) as save:
        yield save


async def _usage_ok(_resolution, start, _end, _account_key):
    day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
    return UsageResponse(
        resolution=UsageResolution.HOURLY,
        intervals=_full_day_intervals(day) if day != today_local() else [],
        total_kwh=None,
        total_cost=None,
        is_tod=None,
        acct_type=None,
    )


def _coordinator() -> PGECoordinator:
    coord = _make_coordinator(auth_mode="credential")
    _retain_usage(coord)
    _bind_reauth(coord)
    coord.client.get_usage = AsyncMock(side_effect=_usage_ok)
    coord.async_refresh_lifetime_totals = AsyncMock()
    return coord


async def _poll(coord: PGECoordinator) -> dict:
    """One scheduled poll in a task of its own, past the reload-loop window."""
    clear_refresh_admission(coord.entry.entry_id)
    with (
        patch(f"{_COORD}.async_import_with_baseline", AsyncMock(return_value=ImportBaselineResult(1))),
        patch(f"{_COORD}.async_run_billing_sync", AsyncMock()),
    ):
        return await asyncio.get_running_loop().create_task(coord._async_update_data())


def _types(fired: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [alert_type for alert_type, _payload in fired]


def _no_server_text(fired: list[tuple[str, dict[str, Any]]]) -> None:
    for _alert_type, payload in fired:
        assert SERVER_TEXT not in repr(payload)


# --- each soft-fail branch counts one usage failure with its category ---------


# An arrange step sets up one failure; it returns the import attempt to stub, if any.
Arrange = Callable[[PGECoordinator], ImportAttempt | None]


def _start(exc: BaseException) -> Arrange:
    def arrange(coord: PGECoordinator) -> None:
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=exc)

    return arrange


def _usage_raises(exc: BaseException) -> Arrange:
    def arrange(coord: PGECoordinator) -> None:
        coord.client.get_usage = AsyncMock(side_effect=exc)

    return arrange


def _renewal_raises(exc: BaseException) -> Arrange:
    def arrange(coord: PGECoordinator) -> None:
        coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
        coord.auth_manager.force_renew = AsyncMock(side_effect=exc)

    return arrange


def _import_attempt(attempt: ImportAttempt) -> Arrange:
    def arrange(_coord: PGECoordinator) -> ImportAttempt:
        return attempt

    return arrange


def _lifetime_totals_raise(coord: PGECoordinator) -> None:
    coord.async_refresh_lifetime_totals = AsyncMock(side_effect=TimeoutError(SERVER_TEXT))


_SOFT_FAILS: list[tuple[str, Arrange, str, str | None]] = [
    # (id, arrange, usage category, auth category or None when no reauth)
    ("start-captcha", _start(PGECaptchaUnsupportedError(SERVER_TEXT)), "login_challenge", None),
    ("start-rate-limit", _start(PGERateLimitError(SERVER_TEXT, retry_after=60.0)), "rate_limited", None),
    (
        "start-password-rejected",
        _start(PGEPasswordRejectedError(SERVER_TEXT)),
        "password_rejected",
        "password_rejected",
    ),
    ("start-token-rejected", _start(PGETokenRejectedError(SERVER_TEXT, retry_after=57.0)), "token_rejected", None),
    ("start-auth", _start(PGEAuthenticationError(SERVER_TEXT)), "auth", "auth"),
    ("start-connection", _start(PGEConnectionError(SERVER_TEXT)), "connection", None),
    ("day-captcha", _usage_raises(PGECaptchaUnsupportedError(SERVER_TEXT)), "login_challenge", None),
    ("day-rate-limit", _usage_raises(PGERateLimitError(SERVER_TEXT)), "rate_limited", None),
    ("day-auth", _renewal_raises(PGEAuthenticationError(SERVER_TEXT)), "auth", "auth"),
    (
        "day-password-rejected",
        _renewal_raises(PGEPasswordRejectedError(SERVER_TEXT)),
        "password_rejected",
        "password_rejected",
    ),
    ("day-token-rejected", _renewal_raises(PGETokenRejectedError(SERVER_TEXT)), "token_rejected", None),
    ("day-login-connection", _renewal_raises(PGELoginConnectionError(SERVER_TEXT)), "connection", None),
    ("every-day-failed", _usage_raises(PGESchemaError(SERVER_TEXT)), "api", None),
    # A statistics error is ``import`` whatever its class (TimeoutError alone is ``connection``).
    (
        "import-error",
        _import_attempt(ImportAttempt(ImportOutcome.FATAL, error=TimeoutError(SERVER_TEXT))),
        "import",
        None,
    ),
    ("import-not-run", _import_attempt(ImportAttempt(ImportOutcome.RECORD_PENDING)), "import", None),
    ("lifetime-totals", _lifetime_totals_raise, "import", None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "category", "auth_category"),
    [case[1:] for case in _SOFT_FAILS],
    ids=[case[0] for case in _SOFT_FAILS],
)
async def test_each_soft_fail_counts_one_usage_failure_with_its_category(
    arrange, category, auth_category, fired, saves
):
    coord = _coordinator()
    attempt = arrange(coord)
    stub = patch(f"{_COORD}.async_import_locked", AsyncMock(return_value=attempt)) if attempt else nullcontext()
    with stub:
        data = await _poll(coord)

    assert data["stale"] is True
    usage = coord.import_store.alert_state.usage
    assert (usage.count, usage.reason, usage.alerted) == (1, category, False)
    assert usage.since is not None
    auth = coord.import_store.alert_state.auth
    if auth_category is None:
        assert auth == FailureStreak()
        coord.entry.async_start_reauth.assert_not_called()
        assert fired == []
    else:
        assert (auth.count, auth.reason, auth.alerted) == (1, auth_category, True)
        coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
        assert _types(fired) == ["auth_failed"]
        assert fired[0][1]["reason"] == auth_category
        assert fired[0][1]["source"] == "login"
    # The flush in the poll's ``finally`` saved the count.
    assert saves.await_count >= 1
    assert saves.await_args_list[-1].args[2] is coord.import_store
    _no_server_text(fired)


# --- streak threshold and recovery --------------------------------------------


@pytest.mark.asyncio
async def test_three_failed_polls_send_sync_failed_once_then_a_clean_poll_recovers(fired, saves):
    coord = _coordinator()
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEConnectionError(SERVER_TEXT))

    for _ in range(2):
        await _poll(coord)
    assert fired == []
    await _poll(coord)
    assert _types(fired) == ["sync_failed"]
    payload = fired[0][1]
    assert payload["reason"] == "connection"
    assert payload["failed_polls"] == 3
    assert payload["source"] == "poll"
    assert payload["entry_id"] == coord.entry.entry_id
    assert payload["account_key"] == coord.account_key
    assert coord.import_store.alert_state.usage.alerted is True
    # The event's save was critical: persisted before it was sent.
    assert saves.await_args_list[-1].kwargs["critical"] is True

    await _poll(coord)  # a fourth failure sends nothing more
    assert _types(fired) == ["sync_failed"]
    assert coord.import_store.alert_state.usage.count == 4

    coord.auth_manager.ensure_valid_token = AsyncMock(return_value="tok")
    data = await _poll(coord)
    assert data.get("stale") is not True
    assert _types(fired) == ["sync_failed", "sync_recovered"]
    assert fired[1][1]["failed_polls"] == 4
    assert coord.import_store.alert_state.usage == FailureStreak()

    await _poll(coord)  # a second clean poll sends nothing
    assert _types(fired) == ["sync_failed", "sync_recovered"]
    _no_server_text(fired)


@pytest.mark.asyncio
async def test_partial_poll_counts_as_a_success(fired, saves):
    """Some correction days failed but data flowed: not a soft-fail, the streak ends."""
    coord = _coordinator()
    coord.import_store.alert_state.usage = FailureStreak(
        count=3, since="2026-12-08T00:00:00+00:00", reason="connection", alerted=True
    )
    yesterday = today_local() - timedelta(days=1)

    async def _usage(resolution, start, end, account_key):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        if day == yesterday:
            raise PGESchemaError(SERVER_TEXT)
        return await _usage_ok(resolution, start, end, account_key)

    coord.client.get_usage = AsyncMock(side_effect=_usage)
    data = await _poll(coord)

    assert data.get("stale") is not True
    assert yesterday.isoformat() in data["failed_days"]
    assert data["intervals"]
    assert (coord._last_api_error or "").startswith("failed_days=")
    assert _types(fired) == ["sync_recovered"]
    assert coord.import_store.alert_state.usage == FailureStreak()
    _no_server_text(fired)


@pytest.mark.asyncio
async def test_clean_login_recovers_the_auth_streak(fired, saves):
    coord = _coordinator()
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEAuthenticationError(SERVER_TEXT))
    await _poll(coord)
    await _poll(coord)
    assert _types(fired) == ["auth_failed"]
    assert coord.import_store.alert_state.auth.count == 2

    coord.auth_manager.ensure_valid_token = AsyncMock(return_value="tok")
    await _poll(coord)
    assert _types(fired) == ["auth_failed", "auth_recovered"]
    assert coord.import_store.alert_state.auth == FailureStreak()
    assert coord._reauth_requested is False


# --- returns that did no network work note nothing ----------------------------


def _suppressed(coord: PGECoordinator) -> None:
    claim_refresh_admission(coord.entry.entry_id, object())


def _retired(coord: PGECoordinator) -> None:
    coord._retired = True


def _dead_backfill(coord: PGECoordinator) -> None:
    task = MagicMock()
    task.done.return_value = True
    coord._backfill_task = task
    coord._backfill_in_progress = True
    coord.force_release_backfill = AsyncMock()


@pytest.mark.asyncio
@pytest.mark.parametrize("arrange", [_suppressed, _retired, _dead_backfill], ids=["suppressed", "retired", "dead"])
async def test_early_returns_note_nothing(arrange, fired, saves):
    coord = _coordinator()
    state = coord.import_store.alert_state
    state.usage = FailureStreak(count=3, since="2026-12-08T00:00:00+00:00", reason="connection", alerted=True)
    state.auth = FailureStreak(count=1, since="2026-12-08T00:00:00+00:00", reason="auth", alerted=True)
    before = state.to_dict()
    # A login would fail; the early return must not reach it either.
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEConnectionError(SERVER_TEXT))
    clear_refresh_admission(coord.entry.entry_id)
    arrange(coord)
    with patch(f"{_COORD}.async_run_billing_sync", AsyncMock()):
        data = await asyncio.get_running_loop().create_task(coord._async_update_data())

    assert data["stale"] is True
    coord.auth_manager.ensure_valid_token.assert_not_awaited()
    assert coord.import_store.alert_state.to_dict() == before
    assert fired == []
    saves.assert_not_awaited()


# --- MFA ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["start", "renewal"])
async def test_mfa_notes_both_streaks_and_still_raises(where, fired, saves):
    coord = _coordinator()
    reauth_starts = _bind_reauth(coord)
    mfa = PGEMfaUnsupportedError(SERVER_TEXT)
    if where == "start":
        _start(mfa)(coord)
    else:
        _renewal_raises(mfa)(coord)

    with pytest.raises(ConfigEntryAuthFailed):
        await _poll(coord)

    state = coord.import_store.alert_state
    assert (state.usage.count, state.usage.reason) == (1, "mfa_unsupported")
    assert (state.auth.count, state.auth.reason, state.auth.alerted) == (1, "mfa_unsupported", True)
    # The flush ran before the exception left the poll.
    assert _types(fired) == ["auth_failed"]
    assert fired[0][1]["reason"] == "mfa_unsupported"
    assert saves.await_args_list[-1].kwargs["critical"] is True
    # Home Assistant opens the reauth flow for ConfigEntryAuthFailed; the
    # coordinator does not open a second one.
    assert reauth_starts == []
    _no_server_text(fired)


# --- the flush runs on every path and cannot change its outcome ---------------


def _outcome_ok(coord: PGECoordinator) -> type[BaseException] | None:
    return None


def _outcome_soft_fail(coord: PGECoordinator) -> type[BaseException] | None:
    _start(PGEConnectionError(SERVER_TEXT))(coord)
    return None


def _outcome_update_failed(coord: PGECoordinator) -> type[BaseException] | None:
    coord.data = None
    coord._recent_intervals = []
    coord._lifetime_energy_kwh = None
    _start(PGEConnectionError(SERVER_TEXT))(coord)
    return UpdateFailed


def _outcome_auth_raise(coord: PGECoordinator) -> type[BaseException] | None:
    coord.data = None
    coord._recent_intervals = []
    coord._lifetime_energy_kwh = None
    _start(PGEAuthenticationError(SERVER_TEXT))(coord)
    return ConfigEntryAuthFailed


def _outcome_mfa(coord: PGECoordinator) -> type[BaseException] | None:
    _start(PGEMfaUnsupportedError(SERVER_TEXT))(coord)
    return ConfigEntryAuthFailed


def _outcome_suppressed(coord: PGECoordinator) -> type[BaseException] | None:
    _suppressed(coord)
    return None


_OUTCOMES = [
    _outcome_ok,
    _outcome_soft_fail,
    _outcome_update_failed,
    _outcome_auth_raise,
    _outcome_mfa,
    _outcome_suppressed,
]
_OUTCOME_IDS = ["ok", "soft-fail", "update-failed", "auth-failed-raise", "mfa", "suppressed"]


async def _run_outcome(coord: PGECoordinator, arrange) -> tuple[type[BaseException] | None, Any]:
    clear_refresh_admission(coord.entry.entry_id)
    expected = arrange(coord)
    with (
        patch(f"{_COORD}.async_import_with_baseline", AsyncMock(return_value=ImportBaselineResult(1))),
        patch(f"{_COORD}.async_run_billing_sync", AsyncMock()),
    ):
        task = asyncio.get_running_loop().create_task(coord._async_update_data())
        if expected is None:
            return expected, await task
        with pytest.raises(expected) as info:
            await task
        return expected, info.value


@pytest.mark.asyncio
@pytest.mark.parametrize("arrange", _OUTCOMES, ids=_OUTCOME_IDS)
async def test_flush_runs_on_every_path(arrange, fired, saves):
    coord = _coordinator()
    flush = AsyncMock()
    coord.alerts.async_flush = flush
    await _run_outcome(coord, arrange)
    flush.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("arrange", _OUTCOMES, ids=_OUTCOME_IDS)
async def test_an_exception_in_the_flush_never_changes_the_poll_outcome(arrange, fired, saves):
    baseline = _coordinator()
    _expected, clean = await _run_outcome(baseline, arrange)

    coord = _coordinator()
    coord.alerts.async_flush = AsyncMock(side_effect=RuntimeError(SERVER_TEXT))
    expected, result = await _run_outcome(coord, arrange)
    if expected is None:
        assert result.get("stale") == clean.get("stale")
        assert result["failed_days"] == clean["failed_days"]
    else:
        assert type(result) is type(clean)
        assert str(result) == str(clean)


@pytest.mark.asyncio
async def test_a_failing_save_or_send_inside_the_flush_keeps_the_poll_result(fired):
    """The manager contains its own failures; the poll still returns its payload."""
    coord = _coordinator()
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEAuthenticationError(SERVER_TEXT))
    with patch(f"{_COORD}.async_save_import_state", AsyncMock(side_effect=RuntimeError("disk"))):
        data = await _poll(coord)
    assert data["stale"] is True
    assert fired == []  # never sent before its state is saved
    assert coord.alerts.pending_alert_types == ("auth_failed",)
