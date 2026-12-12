"""Service handlers called through a real Home Assistant (fork issues 5, 13, 14, 15, 16).

The handlers are closures registered by ``_async_setup_services``, so the tests
register them on a real ``hass`` and call them with
``hass.services.async_call(..., blocking=True)``. The coordinator is a small
double: a real one needs the PGE network client and the Store.

Run:
  .venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized

import custom_components.pge_energy as pge
from custom_components.pge_energy.alert_manager import AlertManager
from custom_components.pge_energy.const import DOMAIN
from custom_components.pge_energy.coordinator import PGECoordinator, loaded_coordinators
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import PGE_TZ, iter_local_days, parse_pacific_bound
from tests.loaded_entries import add_config_entry

ENTRY_A = "01ENTRYAAAAAAAAAAAAAAAAAAA"
ENTRY_B = "01ENTRYBBBBBBBBBBBBBBBBBBB"
ENTRY_STALE = "01ENTRYSTALESTALESTALESTAL"
UNKNOWN = "01NOSUCHENTRYAAAAAAAAAAAA"

# Every service with data that passes its schema. The entry id names no entry,
# so a call that gets past the access check ends in the handler's own
# "unknown entry" path and never touches a coordinator.
SERVICE_CALLS: dict[str, dict] = {
    "refresh": {"entry_id": UNKNOWN},
    "backfill": {"entry_id": UNKNOWN, "start_date": "2026-11-01", "end_date": "2026-11-25"},
    "retry_failed_ranges": {"entry_id": UNKNOWN},
    "reset_import_checkpoint": {"entry_id": UNKNOWN},
    "download_bill_pdf": {"entry_id": UNKNOWN, "bill_date": "2026-07-13"},
    "set_ptr_event": {
        "entry_id": UNKNOWN,
        "start_date": "2026-08-19T17:00:00-07:00",
        "end_date": "2026-08-19T21:00:00-07:00",
    },
    "clear_ptr_event": {"entry_id": UNKNOWN},
    "acknowledge_ptr_event": {"entry_id": UNKNOWN},
}


class FakeCoordinator(PGECoordinator):
    """Real reservation and job-state logic; no network, no Store, no recorder."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        # No super().__init__: it needs a config entry, an auth manager and an API client.
        self.hass = hass
        self.entry = SimpleNamespace(entry_id=entry_id)
        self.account_key = f"key{entry_id[-8:]}"
        self.account_id = f"acct{entry_id[-4:]}"
        self._import_store = ImportStoreData(account_key=self.account_key)
        self._retired = False
        # ``retire`` takes back unsent alerts first (fork issue 202).
        self.alerts = AlertManager(self)
        self._refresh_job_active = False
        self._backfill_in_progress = False
        self._backfill_reserved = False
        self._backfill_task = None
        self._backfill_generation = 0
        self.refresh_jobs = 0
        self.begun: list[dict] = []
        self.failed: list[str] = []
        self.async_reset_checkpoint = AsyncMock()
        self.async_persist_sync_progress = AsyncMock()

    def note_backfill_activity(self) -> None:
        pass

    def begin_sync_job(self, **kwargs) -> None:
        self.begun.append(kwargs)

    def fail_sync_job(self, error: str) -> None:
        self.failed.append(error)

    async def async_start_refresh_job(self) -> None:
        self.refresh_jobs += 1


@pytest.fixture
def started(monkeypatch) -> list[tuple[datetime, datetime]]:
    """Replace the backfill job with a recorder of the range it was handed."""
    ranges: list[tuple[datetime, datetime]] = []

    async def fake_job(hass, entry_id, coordinator, start, end):
        ranges.append((start, end))

    monkeypatch.setattr(pge, "_async_backfill_with_watchdog", fake_job)
    monkeypatch.setattr(pge, "async_notify_sync_started", AsyncMock())
    return ranges


@pytest.fixture
def services(hass: HomeAssistant) -> None:
    pge._async_setup_services(hass)


async def _settle() -> None:
    """Let the background backfill task, started unscheduled, run once."""
    for _ in range(3):
        await asyncio.sleep(0)


async def _call(hass: HomeAssistant, service: str, data: dict, user_id: str | None = None):
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, context=Context(user_id=user_id))


# --- fork issue 5: admin only ------------------------------------------------


@pytest.mark.parametrize("service", sorted(SERVICE_CALLS))
async def test_non_admin_user_is_unauthorized(hass: HomeAssistant, hass_read_only_user, services, service: str) -> None:
    with pytest.raises(Unauthorized):
        await _call(hass, service, SERVICE_CALLS[service], hass_read_only_user.id)


@pytest.mark.parametrize("as_admin", [True, False], ids=["admin", "no_user"])
@pytest.mark.parametrize("service", sorted(SERVICE_CALLS))
async def test_admin_and_system_calls_are_accepted(
    hass: HomeAssistant, hass_admin_user, services, service: str, as_admin: bool
) -> None:
    # An automation or script run by Home Assistant itself carries no user.
    user_id = hass_admin_user.id if as_admin else None
    try:
        await _call(hass, service, SERVICE_CALLS[service], user_id)
    except Unauthorized:
        raise
    except HomeAssistantError:
        pass  # the handler ran and reported the unknown entry


async def test_registered_services_are_exactly_the_listed_ones(hass: HomeAssistant, services) -> None:
    # Fork issue 51 removed reparse_bill_pdfs with the bill PDF parser, and
    # fork issue 50 removed refresh_tariffs with the tariff updater.
    assert set(hass.services.async_services_for_domain(DOMAIN)) == set(SERVICE_CALLS)
    assert len(SERVICE_CALLS) == 8


async def test_download_bill_pdf_no_longer_takes_a_form(hass: HomeAssistant, services) -> None:
    # The field never did anything (the configured form is used); fork issue 51 removed it.
    with pytest.raises(vol.Invalid):
        await _call(hass, "download_bill_pdf", {"entry_id": UNKNOWN, "bill_date": "2026-07-13", "form": "detailed"})


async def test_non_admin_call_changes_nothing(hass: HomeAssistant, hass_read_only_user, services) -> None:
    coordinator = FakeCoordinator(hass, ENTRY_A)
    add_config_entry(hass, ENTRY_A, coordinator)
    with pytest.raises(Unauthorized):
        await _call(hass, "reset_import_checkpoint", {"entry_id": ENTRY_A}, hass_read_only_user.id)
    coordinator.async_reset_checkpoint.assert_not_awaited()
    await _call(hass, "reset_import_checkpoint", {"entry_id": ENTRY_A})
    coordinator.async_reset_checkpoint.assert_awaited_once()


# --- fork issues 13 and 14: refresh ------------------------------------------


@pytest.fixture
def two_accounts(hass: HomeAssistant, services, started) -> tuple[FakeCoordinator, FakeCoordinator]:
    a, b = FakeCoordinator(hass, ENTRY_A), FakeCoordinator(hass, ENTRY_B)
    add_config_entry(hass, ENTRY_A, a)
    # An entry that is not loaded (here a set-up waiting to retry, which keeps
    # the coordinator it stored) sits between the accounts: no service may
    # reach it.
    add_config_entry(hass, ENTRY_STALE, FakeCoordinator(hass, ENTRY_STALE), state=ConfigEntryState.SETUP_RETRY)
    add_config_entry(hass, ENTRY_B, b)
    return a, b


async def test_refresh_without_entry_id_refreshes_every_account(hass: HomeAssistant, two_accounts) -> None:
    a, b = two_accounts
    await _call(hass, "refresh", {})
    assert (a.refresh_jobs, b.refresh_jobs) == (1, 1)
    assert hass.config_entries.async_get_entry(ENTRY_STALE).runtime_data.refresh_jobs == 0


async def test_refresh_skips_a_busy_account_and_does_the_rest(hass: HomeAssistant, two_accounts) -> None:
    a, b = two_accounts
    a._refresh_job_active = True
    await _call(hass, "refresh", {})
    assert (a.refresh_jobs, b.refresh_jobs) == (0, 1)


async def test_refresh_with_a_non_entry_key_is_an_unknown_entry(hass: HomeAssistant, two_accounts) -> None:
    a, b = two_accounts
    await _call(hass, "refresh", {"entry_id": "cognito_rate_limit_until"})
    assert (a.refresh_jobs, b.refresh_jobs) == (0, 0)
    assert pge._coordinator_for_entry(hass, "cognito_rate_limit_until") is None
    assert pge._coordinator_for_entry(hass, ENTRY_A) is a


@pytest.mark.parametrize(
    "data",
    [{"entry_id": ["a"]}, {"entry_id": {"a": 1}}, {"entry_id": None}, {"unknown": "x"}],
    ids=["list", "mapping", "none", "unknown_key"],
)
async def test_refresh_schema_rejects_bad_data(hass: HomeAssistant, two_accounts, data: dict) -> None:
    a, b = two_accounts
    with pytest.raises(vol.Invalid):
        await _call(hass, "refresh", data)
    assert (a.refresh_jobs, b.refresh_jobs) == (0, 0)


async def test_refresh_with_one_entry_id_refreshes_only_that_one(hass: HomeAssistant, two_accounts) -> None:
    a, b = two_accounts
    await _call(hass, "refresh", {"entry_id": ENTRY_B})
    assert (a.refresh_jobs, b.refresh_jobs) == (0, 1)
    await _call(hass, "refresh", {"entry_id": ENTRY_STALE})
    assert hass.config_entries.async_get_entry(ENTRY_STALE).runtime_data.refresh_jobs == 0


async def test_each_entry_resolves_to_its_own_coordinator(hass: HomeAssistant, two_accounts) -> None:
    a, b = two_accounts
    assert pge._coordinator_for_entry(hass, ENTRY_A) is a
    assert pge._coordinator_for_entry(hass, ENTRY_B) is b
    assert pge._coordinator_for_entry(hass, ENTRY_STALE) is None
    assert loaded_coordinators(hass) == {ENTRY_A: a, ENTRY_B: b}

    await _call(hass, "reset_import_checkpoint", {"entry_id": ENTRY_B})
    a.async_reset_checkpoint.assert_not_awaited()
    b.async_reset_checkpoint.assert_awaited_once()
    await _call(hass, "reset_import_checkpoint", {"entry_id": ENTRY_A})
    a.async_reset_checkpoint.assert_awaited_once()
    b.async_reset_checkpoint.assert_awaited_once()


# --- entry lifecycle (fork issue 12): unload hides the coordinator ------------


async def test_service_call_during_unload_does_not_reach_the_retired_coordinator(
    hass: HomeAssistant, services, started
) -> None:
    coordinator = FakeCoordinator(hass, ENTRY_A)
    coordinator._post_setup_task = None
    coordinator.async_stop_tod = AsyncMock()
    coordinator.async_stop_ptr = AsyncMock()
    coordinator.async_cancel_backfill = AsyncMock()
    entry = add_config_entry(hass, ENTRY_A, coordinator)
    seen: dict[str, bool] = {}

    async def unload_platforms(_entry, _platforms) -> bool:
        # Runs inside async_unload_entry, after the coordinator was retired and
        # while the entry still holds it in runtime_data.
        seen["retired"] = coordinator.retired
        seen["runtime_data"] = entry.runtime_data is coordinator
        await _call(hass, "refresh", {"entry_id": ENTRY_A})
        await _call(hass, "refresh", {})
        await _call(hass, "backfill", {"entry_id": ENTRY_A, "start_date": "2026-11-01", "end_date": "2026-11-25"})
        await _call(hass, "reset_import_checkpoint", {"entry_id": ENTRY_A})
        with pytest.raises(HomeAssistantError, match="Config entry not found"):
            await _call(hass, "clear_ptr_event", {"entry_id": ENTRY_A})
        seen["called"] = True
        return True

    # Home Assistant marks the entry before it calls the integration's unload.
    entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
    with (
        patch.object(hass.config_entries, "async_unload_platforms", unload_platforms),
        patch.object(pge, "async_flush_import_state", AsyncMock()),
    ):
        assert await pge.async_unload_entry(hass, entry) is True
    await _settle()

    assert seen == {"retired": True, "runtime_data": True, "called": True}
    assert coordinator.refresh_jobs == 0
    assert started == []
    assert not coordinator._backfill_reserved
    coordinator.async_reset_checkpoint.assert_not_awaited()
    assert pge._coordinator_for_entry(hass, ENTRY_A) is None


async def test_unload_keeps_services_while_another_entry_is_loaded(hass: HomeAssistant, two_accounts) -> None:
    a, b = two_accounts
    a._post_setup_task = None
    a.async_stop_tod = AsyncMock()
    a.async_stop_ptr = AsyncMock()
    a.async_cancel_backfill = AsyncMock()
    entry = hass.config_entries.async_get_entry(ENTRY_A)
    entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
    with (
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)),
        patch.object(pge, "async_flush_import_state", AsyncMock()),
    ):
        assert await pge.async_unload_entry(hass, entry) is True

    assert hass.services.has_service(DOMAIN, "refresh")
    await _call(hass, "refresh", {})
    assert (a.refresh_jobs, b.refresh_jobs) == (0, 1)


# --- fork issue 15: backfill input and the reservation -----------------------

BAD_BACKFILL_DATES = [
    ("2026-13-01", "2026-11-25"),
    ("2026-02-30", "2026-11-25"),
    ("2026-11-01", "not a date"),
    ("tomorrow", "2026-11-25"),
    ("", "2026-11-25"),
    ("2026-11-01", ""),
    ("2026-11-25", "2026-11-01"),
    ("2026-11-01T12:00:00", "2026-11-01T12:00:00"),
    ("2026-11-01T12:00:00Z", "2026-11-01T11:00:00Z"),
    ("2026-11-01", "9999-12-31"),
    (["2026-11-01"], "2026-11-25"),
    ({"a": 1}, "2026-11-25"),
]


@pytest.fixture
def one_account(hass: HomeAssistant, services, started) -> FakeCoordinator:
    coordinator = FakeCoordinator(hass, ENTRY_A)
    add_config_entry(hass, ENTRY_A, coordinator)
    return coordinator


@pytest.mark.parametrize(("start", "end"), BAD_BACKFILL_DATES)
async def test_backfill_rejects_bad_dates_and_keeps_the_slot_free(
    hass: HomeAssistant, one_account: FakeCoordinator, started, start, end
) -> None:
    with pytest.raises(vol.Invalid):
        await _call(hass, "backfill", {"entry_id": ENTRY_A, "start_date": start, "end_date": end})
    assert not one_account._backfill_reserved
    assert not one_account.sync_job_in_progress
    assert started == []
    # A valid call right after starts normally.
    await _call(hass, "backfill", {"entry_id": ENTRY_A, "start_date": "2026-11-01", "end_date": "2026-11-25"})
    await _settle()
    assert len(started) == 1
    assert one_account._backfill_reserved


async def test_backfill_second_call_while_running_does_not_start_another(
    hass: HomeAssistant, one_account: FakeCoordinator, started
) -> None:
    data = {"entry_id": ENTRY_A, "start_date": "2026-11-01", "end_date": "2026-11-25"}
    await _call(hass, "backfill", data)
    await _call(hass, "backfill", data)
    await _settle()
    assert len(started) == 1


async def test_backfill_releases_the_slot_when_starting_the_job_fails(
    hass: HomeAssistant, one_account: FakeCoordinator, started
) -> None:
    one_account.begin_sync_job = MagicMock(side_effect=RuntimeError("boom"))
    data = {"entry_id": ENTRY_A, "start_date": "2026-11-01", "end_date": "2026-11-25"}
    with pytest.raises(RuntimeError):
        await _call(hass, "backfill", data)
    assert not one_account._backfill_reserved
    assert started == []


async def test_backfill_marks_the_announced_job_failed_when_the_task_cannot_start(
    hass: HomeAssistant, one_account: FakeCoordinator, started
) -> None:
    one_account.async_persist_sync_progress = AsyncMock(side_effect=OSError("disk"))
    data = {"entry_id": ENTRY_A, "start_date": "2026-11-01", "end_date": "2026-11-25"}
    with pytest.raises(OSError):
        await _call(hass, "backfill", data)
    assert not one_account._backfill_reserved
    assert len(one_account.failed) == 1
    assert started == []


async def test_manual_history_backfill_releases_the_slot_on_failure(
    hass: HomeAssistant, one_account: FakeCoordinator, started
) -> None:
    with (
        patch.object(pge, "resolve_history_bounds", return_value=(date(2026, 11, 1), date(2026, 11, 25))),
        patch.object(pge, "history_window_datetimes", side_effect=ValueError("bad bounds")),
        pytest.raises(ValueError),
    ):
        await pge.async_start_history_backfill(hass, ENTRY_A)
    assert not one_account._backfill_reserved
    assert not one_account.sync_job_in_progress


async def test_manual_history_backfill_starts_and_reserves(
    hass: HomeAssistant, one_account: FakeCoordinator, started
) -> None:
    with patch.object(pge, "resolve_history_bounds", return_value=(date(2026, 11, 1), date(2026, 11, 25))):
        assert await pge.async_start_history_backfill(hass, ENTRY_A) is None
    await _settle()
    assert len(started) == 1
    assert one_account._backfill_reserved


async def test_auto_backfill_releases_the_slot_on_failure(
    hass: HomeAssistant, one_account: FakeCoordinator, started
) -> None:
    entry = SimpleNamespace(entry_id=ENTRY_A)
    with (
        patch.object(pge, "get_entry_option", return_value=True),
        patch.object(pge, "resolve_history_bounds", return_value=(date(2026, 11, 1), date(2026, 11, 25))),
        patch.object(pge, "history_incomplete", return_value=True),
        patch.object(pge, "history_window_datetimes", side_effect=ValueError("bad bounds")),
        pytest.raises(ValueError),
    ):
        await pge._async_maybe_start_auto_backfill(hass, entry, one_account)
    assert not one_account._backfill_reserved


# --- fork issue 16: a date without a zone is Pacific -------------------------


@pytest.fixture(params=["UTC", "America/Los_Angeles", "Asia/Tokyo"])
def process_tz(request) -> str:
    """Run with the given time zone as the zone of the Python process."""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    time.tzset()
    yield request.param
    if previous is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = previous
    time.tzset()


def _days(first: str, last: str) -> list[date]:
    start = date.fromisoformat(first)
    return [start + timedelta(days=n) for n in range((date.fromisoformat(last) - start).days + 1)]


NOV_1_TO_25 = _days("2026-11-01", "2026-11-25")


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-11-01", "2026-11-25"),
        ("2026-11-01T00:00:00", "2026-11-25T23:00:00"),
        ("2026-11-01T00:00:00-07:00", "2026-11-25T23:00:00-08:00"),
        ("2026-11-01T07:00:00Z", "2026-11-26T07:00:00Z"),
        ("2026-11-01", "2026-11-26T07:59:00Z"),
    ],
    ids=["dates", "naive_datetimes", "offsets", "utc", "mixed"],
)
async def test_backfill_range_is_pacific_whatever_the_process_zone(
    hass: HomeAssistant, one_account: FakeCoordinator, started, process_tz: str, start: str, end: str
) -> None:
    await _call(hass, "backfill", {"entry_id": ENTRY_A, "start_date": start, "end_date": end})
    await _settle()
    ((got_start, got_end),) = started
    # Days the job walks.
    assert iter_local_days(got_start, got_end) == NOV_1_TO_25
    # What the job stores as its target, and what a restart reads back.
    stored_start, stored_end = got_start.isoformat(), got_end.isoformat()
    assert iter_local_days(parse_pacific_bound(stored_start), parse_pacific_bound(stored_end)) == NOV_1_TO_25
    assert got_start == datetime(2026, 11, 1, tzinfo=PGE_TZ)


async def test_a_date_only_end_includes_the_whole_last_day(
    hass: HomeAssistant, one_account: FakeCoordinator, started, process_tz: str
) -> None:
    await _call(hass, "backfill", {"entry_id": ENTRY_A, "start_date": "2026-11-25", "end_date": "2026-11-25"})
    await _settle()
    ((got_start, got_end),) = started
    assert iter_local_days(got_start, got_end) == [date(2026, 11, 25)]
    assert got_end.astimezone(PGE_TZ) == datetime(2026, 11, 25, 23, 59, 59, 999000, tzinfo=PGE_TZ)


async def test_a_saved_range_without_a_zone_resumes_as_pacific(
    hass: HomeAssistant, one_account: FakeCoordinator, started, process_tz: str
) -> None:
    # Written by a version that kept the naive value the service parsed.
    one_account._import_store.target_start = "2026-11-01T00:00:00"
    one_account._import_store.target_end = "2026-11-25T00:00:00"
    await pge._async_resume_backfill(hass, ENTRY_A, one_account)
    ((got_start, got_end),) = started
    assert iter_local_days(got_start, got_end) == NOV_1_TO_25


async def test_an_unreadable_saved_range_frees_the_slot(
    hass: HomeAssistant, one_account: FakeCoordinator, started
) -> None:
    one_account.try_reserve_backfill()
    one_account._import_store.target_start = "garbage"
    one_account._import_store.target_end = "2026-11-25T00:00:00"
    await pge._async_resume_backfill(hass, ENTRY_A, one_account)
    assert not one_account._backfill_reserved
    assert one_account._import_store.target_start is None
    assert started == []


def test_parse_pacific_bound(process_tz: str) -> None:
    la = ZoneInfo("America/Los_Angeles")
    assert parse_pacific_bound("2026-11-25").astimezone(la) == datetime(2026, 11, 25, tzinfo=la)
    assert parse_pacific_bound("2026-11-25", end_of_day=True).astimezone(la) == datetime(
        2026, 11, 25, 23, 59, 59, 999000, tzinfo=la
    )
    assert parse_pacific_bound("2026-11-25T10:30:00").astimezone(la) == datetime(2026, 11, 25, 10, 30, tzinfo=la)
    assert parse_pacific_bound("2026-11-25T10:30:00Z").astimezone(la) == datetime(2026, 11, 25, 2, 30, tzinfo=la)
    assert parse_pacific_bound("  2026-11-25 ").tzinfo is not None
    for bad in ("2026-13-01", "nope", "", "9999-12-31"):
        with pytest.raises(ValueError):
            parse_pacific_bound(bad, end_of_day=True)
