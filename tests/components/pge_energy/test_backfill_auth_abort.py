"""A backfill ends at the first authentication or rate-limit error (fork issue 46)."""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pge_energy import auth as auth_module
from custom_components.pge_energy import backfill
from custom_components.pge_energy.auth import PGEAuthManager
from custom_components.pge_energy.backfill import (
    _async_backfill_hourly,
    async_backfill_range,
    async_fetch_hourly_day,
)
from custom_components.pge_energy.const import (
    SYNC_STATUS_BACKFILLING,
    SYNC_STATUS_FAILED,
    TOKEN_FRESH_WINDOW_SECONDS,
    TOKEN_RENEWAL_MAX_UNACCEPTED,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.exceptions import (
    RATE_LIMIT_COGNITO,
    PGEAuthenticationError,
    PGEConnectionError,
    PGELoginConnectionError,
    PGEMfaUnsupportedError,
    PGERateLimitError,
)
from custom_components.pge_energy.models import UsageResolution, UsageResponse
from custom_components.pge_energy.portal_auth import PortalAuthResult
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import PGE_TZ, local_day_bounds, today_local
from tests.loaded_entries import add_loaded_entry

LOGIN = "custom_components.pge_energy.portal_auth.async_login_or_refresh"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _make_coordinator(*, concurrency: int = 4) -> PGECoordinator:
    hass = MagicMock()
    hass.is_stopping = False
    hass.async_create_background_task = MagicMock(
        side_effect=lambda coro, name="", eager_start=False: asyncio.create_task(coro)
    )
    hass.config_entries.async_update_entry = MagicMock()
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.options = {"backfill_concurrency": concurrency}
    entry.data = {
        "account_id": "acct",
        "account_key": "keykeykeykeykeyk",
        "correction_window": 2,
    }
    auth = PGEAuthManager(
        "stored-token",
        "enc",
        "acct",
        account_key="keykeykeykeykeyk",
        email="user@example.com",
        password="secret",
        auth_mode="credential",
        hass=hass,
    )
    client = MagicMock()
    coord = PGECoordinator(hass, entry, auth, client)
    coord._import_store = ImportStoreData(account_key="keykeykeykeykeyk")
    coord.async_update_listeners = MagicMock()
    coord.async_request_refresh = AsyncMock()
    add_loaded_entry(hass, coord)
    return coord


def _login_mock() -> AsyncMock:
    counter = itertools.count(1)

    async def _login(**_kwargs):
        return PortalAuthResult(
            access_token=f"t{next(counter)}",
            encrypted_person_id="enc",
            account_ids=["acct"],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            refresh_credential=None,
        )

    return AsyncMock(side_effect=_login)


def _year_range() -> tuple[datetime, datetime]:
    end_day = today_local() - timedelta(days=1)
    start_day = end_day - timedelta(days=364)
    start, _ = local_day_bounds(start_day)
    _, end = local_day_bounds(end_day)
    return start, end - timedelta(milliseconds=1)


async def _run_year_backfill(coord: PGECoordinator, login: AsyncMock) -> None:
    start, end = _year_range()
    with (
        patch(LOGIN, login),
        patch.object(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0),
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()),
        patch.object(backfill, "_async_import_batch", AsyncMock(return_value=backfill.BATCH_OK)),
    ):
        await async_backfill_range(coord.hass, coord.entry.entry_id, coord, start, end)
        # Let a scheduled cooldown save run while the save is still patched.
        await asyncio.sleep(0)


def _assert_stopped(coord: PGECoordinator) -> None:
    progress = coord.sync_progress
    assert progress.status == SYNC_STATUS_FAILED
    assert progress.status != SYNC_STATUS_BACKFILLING
    assert progress.error and progress.error.startswith("Backfill stopped:")
    assert "365 day(s) left" in progress.error
    store = coord.import_store
    assert store.completed_local_dates == []
    # Not failed on their own: the next backfill fetches them again.
    assert store.failed_local_dates == []
    assert store.target_start is None or isinstance(store.target_start, str)


@pytest.mark.asyncio
async def test_persistent_401_bounds_logins_for_a_year_of_days():
    coord = _make_coordinator(concurrency=4)
    coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    coord.client.get_monthly_usage_paged = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    login = _login_mock()

    await _run_year_backfill(coord, login)

    # The stored token has unknown expiry, so startup obtains a new one.
    # Its immediate 401 is not answered with another login.
    assert login.await_count == 1
    # One batch of four days was in flight; nothing after it.
    assert coord.client.get_usage.await_count <= 4
    coord.client.get_monthly_usage_paged.assert_not_awaited()
    _assert_stopped(coord)


@pytest.mark.asyncio
async def test_persistent_401_with_slow_requests_bounds_logins(monkeypatch):
    """Requests slower than the fresh window still cost a bounded number of logins."""
    clock = _Clock()
    monkeypatch.setattr(auth_module, "_monotonic", clock)
    coord = _make_coordinator(concurrency=4)

    async def slow_401(*_args, **_kwargs):
        clock.now += TOKEN_FRESH_WINDOW_SECONDS + 1
        raise PGEAuthenticationError("Token expired or invalid")

    coord.client.get_usage = AsyncMock(side_effect=slow_401)
    coord.client.get_monthly_usage_paged = AsyncMock(side_effect=slow_401)
    login = _login_mock()

    await _run_year_backfill(coord, login)

    # Job start, then at most the renewal budget; the batch in flight shares
    # renewals and no later batch starts.
    assert login.await_count <= 1 + TOKEN_RENEWAL_MAX_UNACCEPTED
    assert coord.client.get_usage.await_count <= 8
    _assert_stopped(coord)


@pytest.mark.asyncio
async def test_graphql_rate_limit_stops_backfill():
    coord = _make_coordinator(concurrency=2)
    coord.client.get_usage = AsyncMock(side_effect=PGERateLimitError("Rate limited, retry after 60s"))
    coord.client.get_monthly_usage_paged = AsyncMock()
    login = _login_mock()

    await _run_year_backfill(coord, login)

    assert login.await_count == 1
    assert coord.client.get_usage.await_count <= 2
    coord.client.get_monthly_usage_paged.assert_not_awaited()
    _assert_stopped(coord)
    assert "rate limited" in coord.sync_progress.error


@pytest.mark.asyncio
async def test_cognito_throttle_on_renewal_stops_backfill(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(auth_module, "_monotonic", clock)
    coord = _make_coordinator(concurrency=1)

    async def slow_401(*_args, **_kwargs):
        clock.now += TOKEN_FRESH_WINDOW_SECONDS + 1
        raise PGEAuthenticationError("Token expired or invalid")

    coord.client.get_usage = AsyncMock(side_effect=slow_401)
    inner = _login_mock()
    calls = 0

    async def login_then_throttle(**kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise PGERateLimitError("Too many requests", retry_after=60)
        return await inner(**kwargs)

    login = AsyncMock(side_effect=login_then_throttle)
    await _run_year_backfill(coord, login)

    assert login.await_count == 2
    assert coord.client.get_usage.await_count == 1
    _assert_stopped(coord)
    # The cooldown is recorded for a restart.
    assert coord.import_store.cognito_rate_limit_until is not None


@pytest.mark.asyncio
async def test_mfa_error_during_backfill_stops_job():
    coord = _make_coordinator(concurrency=2)
    coord.client.get_usage = AsyncMock(side_effect=PGEMfaUnsupportedError("MFA required"))
    login = _login_mock()

    await _run_year_backfill(coord, login)

    assert coord.client.get_usage.await_count <= 2
    _assert_stopped(coord)


@pytest.mark.asyncio
async def test_connection_error_for_one_day_does_not_stop_hourly_tier():
    coord = _make_coordinator(concurrency=1)
    end = today_local() - timedelta(days=1)
    start = end - timedelta(days=4)
    bad_day = end - timedelta(days=2)
    requested: list[date] = []

    async def usage(_resolution, day_start, _end, _key):
        day = day_start.astimezone(PGE_TZ).date()
        requested.append(day)
        if day == bad_day:
            raise PGEConnectionError("HTTP 502")
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=[],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.client.get_usage = AsyncMock(side_effect=usage)
    coord.auth_manager.update_token("valid", datetime.now(UTC) + timedelta(hours=1))
    with (
        patch(LOGIN, _login_mock()) as login,
        patch.object(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0),
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()),
    ):
        fatal = await _async_backfill_hourly(coord.hass, coord.entry.entry_id, coord, start, end)

    assert fatal is False
    assert sorted(requested) == [start + timedelta(days=i) for i in range(5)]
    login.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_hourly_day_propagates_auth_and_rate_limit():
    coord = _make_coordinator()
    for exc in (
        PGEAuthenticationError("401"),
        PGERateLimitError("429"),
    ):
        coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=exc)
        with pytest.raises(type(exc)):
            await async_fetch_hourly_day(coord, today_local() - timedelta(days=1))
    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=PGEConnectionError("down"))
    day, intervals = await async_fetch_hourly_day(coord, today_local() - timedelta(days=1))
    assert intervals is None


@pytest.mark.asyncio
async def test_hourly_batch_waits_for_in_flight_fetches_before_stopping():
    coord = _make_coordinator(concurrency=2)
    end = today_local() - timedelta(days=1)
    start = end - timedelta(days=5)
    finished: list[date] = []

    async def fetch(_coord, day):
        if day == end:
            raise PGEAuthenticationError("401")
        await asyncio.sleep(0.01)
        finished.append(day)
        return day, []

    with (
        patch.object(backfill, "async_fetch_hourly_day", fetch),
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()),
        pytest.raises(PGEAuthenticationError),
    ):
        await _async_backfill_hourly(coord.hass, coord.entry.entry_id, coord, start, end)

    # The other day of the first batch finished; no later batch started.
    assert finished == [end - timedelta(days=1)]


@pytest.mark.asyncio
async def test_retry_failed_ranges_stops_at_first_auth_error(monkeypatch):
    coord = _make_coordinator()
    days = [(today_local() - timedelta(days=d)).isoformat() for d in range(2, 12)]
    coord.import_store.failed_local_dates = list(days)
    fetch = AsyncMock(side_effect=PGEAuthenticationError("401"))
    monkeypatch.setattr(backfill, "async_fetch_hourly_day", fetch)
    monkeypatch.setattr("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock())

    await backfill.async_retry_failed_ranges(MagicMock(), coord)

    assert fetch.await_count == 1
    assert coord.import_store.failed_local_dates == days
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert coord.import_store.alert_state.auth.count == 1
    assert coord.import_store.alert_state.usage.count == 0


@pytest.mark.asyncio
async def test_retry_failed_ranges_stops_at_rate_limit(monkeypatch):
    coord = _make_coordinator()
    days = [(today_local() - timedelta(days=d)).isoformat() for d in range(2, 6)]
    coord.import_store.failed_local_dates = list(days)
    fetch = AsyncMock(side_effect=PGERateLimitError("429"))
    monkeypatch.setattr(backfill, "async_fetch_hourly_day", fetch)

    await backfill.async_retry_failed_ranges(MagicMock(), coord)

    assert fetch.await_count == 1


# -- Job start (fork issue 141) ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            PGELoginConnectionError("PGE Cognito login failed (HTTP 503)"),
            "Backfill could not start: login failed (PGE Cognito login failed (HTTP 503))",
        ),
        (
            PGERateLimitError("PGE Cognito rate-limited the login", retry_after=60, service=RATE_LIMIT_COGNITO),
            "Backfill could not start: rate limited (PGE Cognito rate-limited the login)",
        ),
        (
            PGEAuthenticationError("PGE login not authorized"),
            "Backfill could not start: authentication failed (PGE login not authorized)",
        ),
        (
            RuntimeError("boom"),
            "Backfill could not start: unexpected error (RuntimeError: boom)",
        ),
    ],
    ids=["login-connection", "rate-limit", "authentication", "unexpected"],
)
async def test_job_start_login_failure_names_its_kind(caplog, error, expected):
    coord = _make_coordinator()
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=error)
    coord.client.get_usage = AsyncMock()
    coord.client.get_monthly_usage_paged = AsyncMock()
    login = _login_mock()
    batch = AsyncMock(return_value=backfill.BATCH_OK)
    start, end = _year_range()

    with (
        patch(LOGIN, login),
        patch.object(backfill, "_async_import_batch", batch),
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()),
    ):
        await async_backfill_range(coord.hass, coord.entry.entry_id, coord, start, end)

    progress = coord.sync_progress
    assert progress.status == SYNC_STATUS_FAILED
    assert progress.error == expected
    if not isinstance(error, PGEAuthenticationError):
        assert "Authentication failed" not in progress.error
        assert "authentication failed" not in progress.error
    assert f"PGE {expected}" in caplog.text
    # The job ended before any fetch or import.
    coord.auth_manager.ensure_valid_token.assert_awaited_once()
    coord.client.get_usage.assert_not_awaited()
    coord.client.get_monthly_usage_paged.assert_not_awaited()
    batch.assert_not_awaited()
    login.assert_not_awaited()
    assert coord.import_store.completed_local_dates == []
    assert coord.import_store.failed_local_dates == []
