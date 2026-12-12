"""AlertManager: streaks, lifecycle baselines, persist before fire (fork issue 202)."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.pge_energy import issues as issues_mod
from custom_components.pge_energy import store as store_mod
from custom_components.pge_energy.alert_manager import (
    AlertManager,
    alert_reason,
    login_challenge_active,
    sync_stalled_active,
)
from custom_components.pge_energy.alert_state import AlertState, FailureStreak
from custom_components.pge_energy.alerts import ALERT_DOMAIN_EVENT
from custom_components.pge_energy.billing_models import (
    AccountSnapshot,
    BillDetails,
    BillingFreshness,
    ProgramsSnapshot,
)
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGEAuthorizationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGEError,
    PGEGraphQLError,
    PGELoginConnectionError,
    PGEMfaUnsupportedError,
    PGEPasswordRejectedError,
    PGERateLimitError,
    PGERedirectError,
    PGESchemaError,
    PGETokenRejectedError,
)
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import PGE_TZ

NOW = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)
LAST_POLL_OK = datetime(2026, 12, 8, 8, 0, tzinfo=UTC)
LAST_BILLING_OK = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
ACCOUNT_NUMBER = "0000012345"
SERVER_TEXT = "Server said: account 0000012345 is locked for jane@example.com"


class _Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeCoordinator:
    """What AlertManager reads from PGECoordinator, with a recording save."""

    def __init__(self, store: ImportStoreData | None = None) -> None:
        # A spec'd mock has only attributes a real instance has (AGENTS.md, fork issue 61).
        self.hass = MagicMock(spec=HomeAssistant)
        self.hass.bus = MagicMock()
        self.log: list[tuple] = []
        self.hass.bus.async_fire.side_effect = lambda event, data: self.log.append(("fire", event, dict(data)))
        self.entry = SimpleNamespace(entry_id="entry-abcdef123456")
        self.account_key = "opaque-key"
        self.retired = False
        self.import_store = store if store is not None else ImportStoreData(account_key="opaque-key")
        self.freshness = SimpleNamespace(last_successful_update=LAST_POLL_OK)
        self.billing_freshness = BillingFreshness(last_success=LAST_BILLING_OK)
        self.save_result: bool | None = True
        self.save_exc: BaseException | None = None
        self.async_update_listeners = MagicMock(side_effect=lambda: self.log.append(("listeners",)))

    async def async_save_store(self, *, critical: bool = True) -> bool | None:
        self.log.append(("save", critical, copy.deepcopy(self.import_store.alert_state.to_dict())))
        if self.save_exc is not None:
            raise self.save_exc
        if self.save_result is False:
            return False
        return self.save_result if critical else None

    @property
    def fired(self) -> list[tuple[str, dict]]:
        return [(entry[2]["alert_type"], entry[2]) for entry in self.log if entry[0] == "fire"]

    @property
    def saves(self) -> list[tuple[bool, dict]]:
        return [(entry[1], entry[2]) for entry in self.log if entry[0] == "save"]


def _manager(store: ImportStoreData | None = None, clock: _Clock | None = None):
    coordinator = FakeCoordinator(store)
    return coordinator, AlertManager(coordinator, clock=clock or _Clock())


def _pacific_midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=PGE_TZ).astimezone(UTC)


def _snapshot(
    *,
    bill_date: date = date(2026, 11, 4),
    amount_due: float | None = 299.99,
    autopay: bool | None = True,
    last_payment: date = date(2026, 11, 20),
) -> AccountSnapshot:
    return AccountSnapshot(
        account_number=ACCOUNT_NUMBER,
        amount_due=amount_due,
        due_date=datetime(2026, 12, 22, tzinfo=UTC),  # "12/22/2026" as the portal sends it
        last_payment_amount=250.0,
        last_payment_date=datetime(last_payment.year, last_payment.month, last_payment.day, tzinfo=UTC),
        autopay_enrolled=autopay,
        paperless_enrolled=True,
        bill=BillDetails(
            amount_due=amount_due,
            kwh=1358.5,
            bill_date=_pacific_midnight(bill_date),
            period_start=_pacific_midnight(bill_date - timedelta(days=33)),
            period_end=_pacific_midnight(bill_date - timedelta(days=3)),
            encrypted_bill_id="ENCRYPTED-BILL",
        ),
        encrypted_account_number="ENCRYPTED-ACCT",
        encrypted_person_id="ENCRYPTED-PERSON",
        encrypted_premise_id="ENCRYPTED-PREMISE",
        encrypted_sa_id="ENCRYPTED-SA",
    )


def _restart(coordinator: FakeCoordinator, clock: _Clock):
    """Write the Store as JSON, load it into a new coordinator and manager."""
    raw = json.loads(json.dumps(coordinator.import_store.to_dict()))
    return _manager(ImportStoreData.from_dict(raw), clock)


def _retire(coordinator: FakeCoordinator, alerts: AlertManager) -> None:
    """What ``PGECoordinator.retire`` does (the real one is tested in test_coordinator.py)."""
    alerts.discard_unsent()
    coordinator.retired = True
    coordinator.import_store.retired = True


async def _in_new_task(fn, *args) -> None:
    """Run a note in a task of its own, as each poll runs."""

    async def _run() -> None:
        fn(*args)

    await asyncio.create_task(_run())


def _assert_no_identifiers(payload: dict) -> None:
    text = json.dumps(payload)
    for secret in (ACCOUNT_NUMBER, "ENCRYPTED", "jane@example.com", "Server said", "locked"):
        assert secret not in text, secret


# -- alert_reason ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "auth_failed", "expected"),
    [
        (PGEPasswordRejectedError("x"), True, "password_rejected"),
        (PGEMfaUnsupportedError("x"), True, "mfa_unsupported"),
        (PGECaptchaUnsupportedError("x"), False, "login_challenge"),
        (PGETokenRejectedError("x"), False, "token_rejected"),
        (PGERateLimitError("x", service="Cognito"), False, "rate_limited"),
        (PGEAuthenticationError("x"), True, "auth"),
        (ConfigEntryAuthFailed("x"), False, "auth"),
        (None, True, "auth"),
        (PGEConnectionError("x"), False, "connection"),
        (PGELoginConnectionError("x"), False, "connection"),
        (PGERedirectError("x"), False, "connection"),
        (aiohttp.ClientError("x"), False, "connection"),
        (TimeoutError(), False, "connection"),
        (PGEGraphQLError("x"), False, "api"),
        (PGESchemaError("x"), False, "api"),
        (PGEAuthorizationError("x"), False, "api"),
        (PGEError("x"), False, "api"),
        (ValueError("x"), False, "other"),
        (None, False, "other"),
    ],
)
def test_alert_reason_maps_classes_to_fixed_categories(exc, auth_failed, expected):
    assert alert_reason(exc, auth_failed) == expected


# -- usage streak --------------------------------------------------------------------


async def test_sync_failed_at_the_third_failed_poll_then_recovered_once():
    clock = _Clock()
    coordinator, alerts = _manager(clock=clock)
    first_failure = clock.now
    for poll in range(1, 3):
        alerts.note_poll_failed(PGEConnectionError(SERVER_TEXT))
        await alerts.async_flush()
        clock.now += timedelta(hours=4)
        assert coordinator.fired == []
        assert alerts.state.usage.count == poll
    # Count-only changes are enqueued saves, not synchronous writes.
    assert [critical for critical, _ in coordinator.saves] == [False, False]

    alerts.note_poll_failed(PGEConnectionError(SERVER_TEXT))
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["sync_failed"]
    payload = coordinator.fired[0][1]
    assert payload == {
        "alert_type": "sync_failed",
        "entry_id": "entry-abcdef123456",
        "account_key": "opaque-key",
        "source": "poll",
        "reason": "connection",
        "failed_polls": 3,
        "since": first_failure.isoformat(),
        "last_success": LAST_POLL_OK.isoformat(),
    }
    _assert_no_identifiers(payload)
    assert coordinator.saves[-1][0] is True  # an event makes the save critical

    alerts.note_poll_failed(PGEGraphQLError(SERVER_TEXT))
    await alerts.async_flush()
    assert len(coordinator.fired) == 1
    assert alerts.state.usage.count == 4
    assert alerts.state.usage.reason == "api"

    alerts.note_poll_succeeded()
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["sync_failed", "sync_recovered"]
    recovered = coordinator.fired[1][1]
    assert recovered["since"] == first_failure.isoformat()
    assert recovered["failed_polls"] == 4
    assert alerts.state.usage == FailureStreak()

    alerts.note_poll_succeeded()
    await alerts.async_flush()
    assert len(coordinator.fired) == 2


async def test_recovery_without_an_alert_sends_nothing():
    coordinator, alerts = _manager()
    alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_poll_succeeded()
    await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.state.usage == FailureStreak()
    assert coordinator.saves[-1][0] is False


async def test_explicit_reason_wins_over_the_exception():
    _coordinator, alerts = _manager()
    alerts.note_poll_failed(None, reason="import")
    assert alerts.state.usage.reason == "import"
    alerts.note_poll_failed(None, reason="not-a-category")
    assert alerts.state.usage.reason == "other"


async def test_two_notes_with_no_await_between_send_one_event():
    """Overlapping callers: the second note finds the streak already alerted."""
    coordinator, alerts = _manager()
    alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_poll_failed(PGEConnectionError("x"))
    await asyncio.gather(alerts.async_flush(), alerts.async_flush())
    assert [t for t, _ in coordinator.fired] == ["sync_failed"]


async def test_state_is_saved_before_the_event_fires():
    coordinator, alerts = _manager()
    for _ in range(3):
        alerts.note_poll_failed(PGEConnectionError("x"))
    await alerts.async_flush()
    kinds = [entry[0] for entry in coordinator.log]
    assert kinds == ["save", "fire", "listeners"]
    _critical, saved_state = coordinator.saves[0]
    assert saved_state["usage"]["alerted"] is True
    assert saved_state["last_alert_type"] == "sync_failed"


async def test_flush_with_nothing_to_do_does_nothing():
    coordinator, alerts = _manager()
    await alerts.async_flush()
    alerts.note_poll_succeeded()  # already clean
    alerts.note_auth_recovered()
    alerts.note_billing_succeeded()
    await alerts.async_flush()
    assert coordinator.log == []


# -- auth ------------------------------------------------------------------------------


async def test_auth_failed_fires_at_once_and_once_per_streak():
    clock = _Clock()
    coordinator, alerts = _manager(clock=clock)
    alerts.note_auth_failed("password_rejected")
    await alerts.async_flush()
    await _in_new_task(alerts.note_auth_failed, "password_rejected")
    await _in_new_task(alerts.note_auth_failed, "password_rejected")
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["auth_failed"]
    payload = coordinator.fired[0][1]
    assert payload["source"] == "login"
    assert payload["reason"] == "password_rejected"
    assert payload["since"] == NOW.isoformat()
    assert alerts.state.auth.count == 3
    assert alerts.reauth_required
    # A password reject whose poll succeeds on the refresh credential is not a
    # usage failure: the usage streak is untouched.
    alerts.note_poll_succeeded()
    assert alerts.state.usage == FailureStreak()
    assert alerts.reauth_required

    clock.now += timedelta(hours=8)
    alerts.note_auth_recovered()
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["auth_failed", "auth_recovered"]
    assert coordinator.fired[1][1]["since"] == NOW.isoformat()
    assert alerts.state.auth == FailureStreak()
    assert not alerts.reauth_required

    alerts.note_auth_failed("mfa_unsupported")
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired][-1] == "auth_failed"
    assert coordinator.fired[-1][1]["reason"] == "mfa_unsupported"


async def test_auth_count_is_per_poll():
    """One poll can ask for reauth twice (poll start, then the day loop): it counts once."""
    _coordinator, alerts = _manager()

    async def _poll(calls: int) -> None:
        for _ in range(calls):
            alerts.note_auth_failed("password_rejected")

    await asyncio.create_task(_poll(2))
    assert alerts.state.auth.count == 1
    await asyncio.create_task(_poll(2))
    assert alerts.state.auth.count == 2
    await asyncio.create_task(_poll(1))
    assert alerts.state.auth.count == 3


async def test_auth_reason_follows_the_latest_call_in_one_poll():
    _coordinator, alerts = _manager()
    alerts.note_auth_failed("auth")
    alerts.note_auth_failed("password_rejected")
    assert alerts.state.auth.count == 1
    assert alerts.state.auth.reason == "password_rejected"


async def test_unknown_auth_reason_is_auth():
    _coordinator, alerts = _manager()
    alerts.note_auth_failed("login_challenge")
    assert alerts.state.auth.reason == "auth"


# -- billing streak --------------------------------------------------------------------


async def test_billing_sync_failed_at_the_third_failure_without_server_text():
    coordinator, alerts = _manager()
    for _ in range(3):
        alerts.note_billing_failed(PGEGraphQLError(SERVER_TEXT))
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["billing_sync_failed"]
    payload = coordinator.fired[0][1]
    assert payload["source"] == "billing"
    assert payload["reason"] == "api"
    assert payload["failed_syncs"] == 3
    assert payload["last_success"] == LAST_BILLING_OK.isoformat()
    _assert_no_identifiers(payload)
    assert "Server said" not in json.dumps(alerts.state.to_dict())

    alerts.note_billing_succeeded()
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["billing_sync_failed", "billing_sync_recovered"]
    assert coordinator.fired[1][1]["failed_syncs"] == 3


async def test_billing_success_before_the_threshold_sends_nothing():
    coordinator, alerts = _manager()
    alerts.note_billing_failed(PGEConnectionError("x"))
    alerts.note_billing_failed(PGEConnectionError("x"))
    alerts.note_billing_succeeded()
    alerts.note_billing_failed(PGEConnectionError("x"))
    await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.state.billing.count == 1


# -- lifecycle ---------------------------------------------------------------------------


async def test_first_snapshot_after_a_new_install_is_the_baseline():
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 8)))
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=True))
    await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.state.account_baseline is not None
    assert alerts.state.account_baseline["bill_date"] == "2026-12-08"
    assert alerts.state.programs_baseline == {"time_of_day": True}
    assert coordinator.saves[-1][0] is False


async def test_first_snapshot_after_an_upgrade_is_the_baseline():
    """An older Store has the account snapshot but no alert state: still no event."""
    older = ImportStoreData(account_key="opaque-key", account_snapshot=_snapshot().to_dict()).to_dict()
    del older["alert_state"]
    coordinator, alerts = _manager(ImportStoreData.from_dict(json.loads(json.dumps(older))))
    assert alerts.state.account_baseline is None
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 8), amount_due=312.35, autopay=False))
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=False))
    await alerts.async_flush()
    assert coordinator.fired == []


async def test_new_bill_once_with_a_twelve_plus_kwh_bill():
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 11, 4), amount_due=0.0))
    await alerts.async_flush()
    new = _snapshot(bill_date=date(2026, 12, 4), amount_due=312.345)
    # Overlapping billing syncs: both see the same snapshot.
    alerts.note_account_snapshot(new)
    alerts.note_account_snapshot(new)
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["new_bill", "amount_due_changed"]
    bill = coordinator.fired[0][1]
    assert bill["bill_date"] == "2026-12-04"
    assert bill["amount"] == 312.35
    assert bill["kwh"] == 1358.5
    assert bill["due_date"] == "2026-12-22"
    assert coordinator.fired[1][1]["cause"] == "new_bill"
    assert coordinator.fired[1][1]["previous_amount_due"] == 0.0
    for _type, payload in coordinator.fired:
        _assert_no_identifiers(payload)
    assert alerts.state.last_alert_type == "amount_due_changed"

    alerts.note_account_snapshot(new)
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 11, 4), amount_due=312.345))
    await alerts.async_flush()
    assert len(coordinator.fired) == 2


async def test_old_bill_moves_the_baseline_with_one_info_line(caplog):
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 9, 4)))
    caplog.set_level(logging.INFO, logger="custom_components.pge_energy.alert_manager")
    stale = _snapshot(bill_date=date(2026, 10, 4))
    alerts.note_account_snapshot(stale)
    alerts.note_account_snapshot(stale)
    await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.state.account_baseline is not None
    assert alerts.state.account_baseline["bill_date"] == "2026-10-04"
    info = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info) == 1
    assert "2026-10-04" in info[0].getMessage()
    assert ACCOUNT_NUMBER not in caplog.text


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ({"bill_date": date(2026, 12, 4)}, "new_bill"),
        ({"last_payment": date(2026, 12, 8)}, "payment"),
        ({}, "other"),
    ],
)
async def test_amount_due_changed_cause(change, cause):
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot(amount_due=299.99))
    alerts.note_account_snapshot(_snapshot(amount_due=3.01, **change))
    await alerts.async_flush()
    changed = [payload for t, payload in coordinator.fired if t == "amount_due_changed"]
    assert len(changed) == 1
    assert changed[0]["cause"] == cause
    assert changed[0]["amount_due"] == 3.01
    assert changed[0]["previous_amount_due"] == 299.99


async def test_none_values_never_fire_through_the_manager():
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot(amount_due=None, autopay=None))
    alerts.note_account_snapshot(_snapshot(amount_due=10.0, autopay=False))
    alerts.note_account_snapshot(_snapshot(amount_due=None, autopay=None))
    await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.state.account_baseline is not None
    assert alerts.state.account_baseline["amount_due_cents"] == 1000
    assert alerts.state.account_baseline["autopay"] is False


async def test_autopay_and_program_flips():
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot(autopay=True))
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=False, peak_time_rebates_enrolled=True))
    await alerts.async_flush()
    alerts.note_account_snapshot(_snapshot(autopay=False))
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=True, peak_time_rebates_enrolled=False))
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=True, peak_time_rebates_enrolled=False))
    await alerts.async_flush()
    fired = [(t, p.get("program"), p.get("enrolled")) for t, p in coordinator.fired]
    assert fired == [
        ("autopay_changed", None, False),
        ("program_enrollment_changed", "peak_time_rebates", False),
        ("program_enrollment_changed", "time_of_day", True),
    ]


async def test_billing_off_drops_the_baselines_and_the_billing_streak():
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot())
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=True))
    for _ in range(3):
        alerts.note_billing_failed(PGEConnectionError("x"))
    await alerts.async_flush()
    fired_before = len(coordinator.fired)
    alerts.drop_lifecycle_baseline()
    await alerts.async_flush()
    assert len(coordinator.fired) == fired_before  # no recovery event
    assert alerts.state.account_baseline is None
    assert alerts.state.programs_baseline is None
    assert alerts.state.billing == FailureStreak()
    saves = len(coordinator.saves)
    alerts.drop_lifecycle_baseline()
    await alerts.async_flush()
    assert len(coordinator.saves) == saves  # nothing changed, nothing saved
    # Billing back on: the next snapshot is a new baseline, so a changed bill
    # sends nothing.
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 8), amount_due=1.0))
    await alerts.async_flush()
    assert len(coordinator.fired) == fired_before


# -- restart -----------------------------------------------------------------------------


async def test_restart_sends_nothing_again_but_a_recovery_is_sent():
    clock = _Clock()
    coordinator, alerts = _manager(clock=clock)
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 11, 4)))
    await alerts.async_flush()
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 4)))
    for _ in range(3):
        alerts.note_poll_failed(PGEConnectionError("x"))
        alerts.note_billing_failed(PGEConnectionError("x"))
    alerts.note_auth_failed("auth")
    await alerts.async_flush()
    assert {t for t, _ in coordinator.fired} == {"new_bill", "sync_failed", "billing_sync_failed", "auth_failed"}

    clock.now += timedelta(hours=1)
    coordinator2, alerts2 = _restart(coordinator, clock)
    alerts2.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 4)))
    alerts2.note_poll_failed(PGEConnectionError("x"))
    alerts2.note_billing_failed(PGEConnectionError("x"))
    alerts2.note_auth_failed("auth")
    await alerts2.async_flush()
    assert coordinator2.fired == []
    assert alerts2.state.usage.count == 4

    alerts2.note_auth_recovered()
    alerts2.note_poll_succeeded()
    alerts2.note_billing_succeeded()
    await alerts2.async_flush()
    assert [t for t, _ in coordinator2.fired] == ["auth_recovered", "sync_recovered", "billing_sync_recovered"]


# -- retired, save failures, contained errors ---------------------------------------------


async def test_program_flip_is_sent_on_the_second_sync_also_across_a_restart():
    clock = _Clock()
    coordinator, alerts = _manager(clock=clock)
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=True))
    await alerts.async_flush()
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=False))
    await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.state.program_candidates == {"time_of_day": False}
    assert coordinator.saves[-1][0] is False  # a candidate alone is an enqueued save

    coordinator2, alerts2 = _restart(coordinator, clock)
    alerts2.note_programs(ProgramsSnapshot(time_of_day_enrolled=False))
    await alerts2.async_flush()
    assert [(t, p["program"], p["enrolled"], p["previous"]) for t, p in coordinator2.fired] == [
        ("program_enrollment_changed", "time_of_day", False, True)
    ]
    alerts2.note_programs(ProgramsSnapshot(time_of_day_enrolled=False))
    await alerts2.async_flush()
    assert len(coordinator2.fired) == 1


async def test_program_blip_sends_nothing():
    coordinator, alerts = _manager()
    for value in (True, False, True, False, True):
        alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=value))
        await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.state.program_candidates == {}


async def test_billing_off_drops_program_candidates():
    _coordinator, alerts = _manager()
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=True))
    alerts.note_programs(ProgramsSnapshot(time_of_day_enrolled=False))
    assert alerts.state.program_candidates
    alerts.drop_lifecycle_baseline()
    assert alerts.state.program_candidates == {}
    assert alerts.state.programs_baseline is None


async def test_retired_coordinator_never_queues_or_fires():
    coordinator, alerts = _manager()
    coordinator.retired = True
    for _ in range(3):
        alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_auth_failed("auth")
    alerts.note_account_snapshot(_snapshot())
    await alerts.async_flush()
    assert coordinator.log == []
    assert alerts.state == AlertState()


async def test_retire_between_note_and_flush_takes_the_notes_back():
    coordinator, alerts = _manager()
    alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_poll_failed(PGEConnectionError("x"))
    before = copy.deepcopy(alerts.state)
    alerts.note_poll_failed(PGEConnectionError("x"))  # queues sync_failed
    alerts.note_auth_failed("auth")
    assert alerts.pending_alert_types == ("sync_failed", "auth_failed")
    _retire(coordinator, alerts)
    await alerts.async_flush()
    assert coordinator.log == []
    assert alerts.pending_alert_types == ()
    # The state unload writes is the state before the first unsent note.
    assert coordinator.import_store.alert_state == before
    assert coordinator.import_store.alert_state.usage.count == 2
    assert not coordinator.import_store.alert_state.usage.alerted
    assert not coordinator.import_store.alert_state.auth.alerted


async def test_retired_without_discard_is_taken_back_by_the_flush():
    coordinator, alerts = _manager()
    before = copy.deepcopy(alerts.state)
    alerts.note_auth_failed("auth")
    coordinator.retired = True
    await alerts.async_flush()
    assert coordinator.log == []
    assert coordinator.import_store.alert_state == before


async def test_discard_with_nothing_unsent_keeps_the_state():
    coordinator, alerts = _manager()
    alerts.note_auth_failed("auth")
    await alerts.async_flush()
    alerts.note_poll_failed(PGEConnectionError("x"))  # count only, no event
    after = copy.deepcopy(alerts.state)
    _retire(coordinator, alerts)
    assert coordinator.import_store.alert_state == after


async def test_notes_before_retire_are_never_written_by_unload_and_sent_once_after():
    """A real unload write (``retiring=``) after retire writes the state before the unsent notes.

    Review finding F1: the notes moved the baseline and set ``alerted``, retire
    dropped the events, and unload's final flush wrote the moved state, so the
    replacement never sent ``new_bill`` or ``sync_failed``.
    """
    disk: list[dict] = []

    class _Disk:
        async def async_save(self, payload):
            disk.append(payload)

    entry_id = "entry-review-f1"
    coordinator, alerts = _manager()
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 11, 4)))
    await alerts.async_flush()
    for _ in range(3):
        alerts.note_poll_failed(PGEConnectionError("x"))
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 4)))
    assert set(alerts.pending_alert_types) == {"sync_failed", "new_bill"}
    # Unload: retire (synchronous), the poll's own finally flush, then the
    # final write of the retired store object.
    _retire(coordinator, alerts)
    await alerts.async_flush()
    assert coordinator.fired == []
    try:
        with patch.object(store_mod, "_store_for_entry", return_value=_Disk()):
            store_mod._save_state(entry_id).data = coordinator.import_store
            ok = await store_mod.async_flush_import_state(coordinator.hass, entry_id, retiring=coordinator.import_store)
    finally:
        store_mod._SAVE_STATES.pop(entry_id, None)
        store_mod._STORES.pop(entry_id, None)
    assert ok is True
    written = ImportStoreData.from_dict(json.loads(json.dumps(disk[-1])))
    assert written.alert_state.usage.count == 2
    assert written.alert_state.usage.alerted is False
    assert written.alert_state.account_baseline is not None
    assert written.alert_state.account_baseline["bill_date"] == "2026-11-04"

    # The replacement observes the same things again and sends each once.
    coordinator2, alerts2 = _manager(written)
    alerts2.note_poll_failed(PGEConnectionError("x"))
    alerts2.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 4)))
    await alerts2.async_flush()
    alerts2.note_poll_failed(PGEConnectionError("x"))
    alerts2.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 4)))
    await alerts2.async_flush()
    assert sorted(t for t, _ in coordinator2.fired) == ["new_bill", "sync_failed"]


async def test_retire_during_the_save_sends_nothing_and_takes_the_notes_back():
    """The event's own save is in flight when unload retires the coordinator."""
    coordinator, alerts = _manager()
    release = asyncio.Event()
    started = asyncio.Event()
    real_save = coordinator.async_save_store

    async def _slow_save(*, critical: bool = True):
        started.set()
        await release.wait()
        return await real_save(critical=critical)

    coordinator.async_save_store = _slow_save
    before = copy.deepcopy(alerts.state)
    alerts.note_auth_failed("auth")
    flush = asyncio.create_task(alerts.async_flush())
    await started.wait()
    # A note during the save starts a new batch.
    alerts.note_account_snapshot(_snapshot())
    _retire(coordinator, alerts)
    assert coordinator.import_store.alert_state == before
    coordinator.retired = False  # the save itself still reports success
    release.set()
    await flush
    assert coordinator.fired == []


async def test_retire_prefers_the_in_flight_copy_over_a_newer_queued_one():
    """A note during the save queues its own event and copy; retire restores the older one.

    The newer copy already holds E1's change (``auth.alerted``), so restoring
    it would keep that change on disk while E1 itself is dropped, and the
    replacement coordinator would never send ``auth_failed``.
    """
    coordinator, alerts = _manager()
    gate = _GatedSaves(coordinator)
    before = copy.deepcopy(alerts.state)
    alerts.note_auth_failed("auth")  # E1, copy taken before it
    flush = asyncio.create_task(alerts.async_flush())
    save = await gate.wait_for(1)
    alerts.note_auth_recovered()  # E2, queued with a copy that includes E1
    assert alerts.pending_alert_types == ("auth_recovered",)
    _retire(coordinator, alerts)
    assert coordinator.import_store.alert_state == before
    coordinator.retired = False  # the save itself still reports success
    save.set_result(None)
    await asyncio.wait_for(flush, timeout=2)
    assert coordinator.fired == []


async def test_a_batch_fired_during_a_later_save_is_not_taken_back():
    """After a fire, discard only takes back what came after it."""
    coordinator, alerts = _manager()
    alerts.note_auth_failed("auth")
    await alerts.async_flush()
    for _ in range(3):
        alerts.note_poll_failed(PGEConnectionError("x"))
    _retire(coordinator, alerts)
    state = coordinator.import_store.alert_state
    assert state.auth.alerted is True  # sent: kept
    # Back to just before the note that queued sync_failed.
    assert state.usage.count == 2
    assert state.usage.alerted is False


async def test_save_error_then_retire_takes_back_to_the_oldest_unsent_note():
    coordinator, alerts = _manager()
    before = copy.deepcopy(alerts.state)
    coordinator.save_exc = OSError("disk full")
    alerts.note_auth_failed("auth")
    await alerts.async_flush()  # kept for the next flush
    alerts.note_account_snapshot(_snapshot())
    alerts.note_account_snapshot(_snapshot(bill_date=date(2026, 12, 4)))
    _retire(coordinator, alerts)
    assert coordinator.import_store.alert_state == before


async def test_save_returning_false_sends_nothing():
    coordinator, alerts = _manager()
    coordinator.save_result = False
    alerts.note_auth_failed("auth")
    await alerts.async_flush()
    assert coordinator.fired == []
    coordinator.async_update_listeners.assert_not_called()
    assert alerts.pending_alert_types == ()


async def test_save_timeout_still_fires():
    coordinator, alerts = _manager()
    coordinator.save_exc = TimeoutError()
    alerts.note_auth_failed("auth")
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["auth_failed"]


async def test_cancelled_save_keeps_the_events_for_the_next_flush():
    coordinator, alerts = _manager()
    coordinator.save_exc = asyncio.CancelledError()
    alerts.note_auth_failed("auth")
    with pytest.raises(asyncio.CancelledError):
        await alerts.async_flush()
    assert alerts.pending_alert_types == ("auth_failed",)
    coordinator.save_exc = None
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["auth_failed"]


async def test_events_kept_after_save_errors_are_capped_newest_first():
    coordinator, alerts = _manager()
    coordinator.save_exc = OSError("disk full")
    for _ in range(20):
        await _in_new_task(alerts.note_auth_failed, "auth")
        alerts.note_auth_recovered()
        await alerts.async_flush()
    assert len(alerts.pending_alert_types) == 32
    coordinator.save_exc = None
    await alerts.async_flush()
    assert len(coordinator.fired) == 32
    # The 8 oldest of the 40 were dropped; the newest is the last recovery.
    assert coordinator.fired[0][0] == "auth_failed"
    assert coordinator.fired[-1][0] == "auth_recovered"


async def test_count_only_change_is_saved_again_after_a_save_error():
    coordinator, alerts = _manager()
    coordinator.save_exc = OSError("disk full")
    alerts.note_poll_failed(PGEConnectionError("x"))
    await alerts.async_flush()
    assert len(coordinator.saves) == 1
    coordinator.save_exc = None
    await alerts.async_flush()  # nothing new noted: the failed change is retried
    assert len(coordinator.saves) == 2
    critical, saved_state = coordinator.saves[-1]
    assert critical is False
    assert saved_state["usage"]["count"] == 1


async def test_save_error_keeps_the_events_for_the_next_flush():
    coordinator, alerts = _manager()
    coordinator.save_exc = OSError("disk full")
    alerts.note_auth_failed("auth")
    await alerts.async_flush()
    assert coordinator.fired == []
    assert alerts.pending_alert_types == ("auth_failed",)
    coordinator.save_exc = None
    alerts.note_auth_recovered()
    await alerts.async_flush()
    assert [t for t, _ in coordinator.fired] == ["auth_failed", "auth_recovered"]


async def test_a_raising_bus_fire_is_contained():
    coordinator, alerts = _manager()
    calls: list[str] = []

    def _fire(_event, data):
        calls.append(data["alert_type"])
        if len(calls) == 1:
            raise RuntimeError("bus down")

    coordinator.hass.bus.async_fire.side_effect = _fire
    alerts.note_auth_failed("auth")
    for _ in range(3):
        alerts.note_poll_failed(PGEConnectionError("x"))
    await alerts.async_flush()  # does not raise
    assert calls == ["auth_failed", "sync_failed"]
    coordinator.async_update_listeners.assert_called_once()


async def test_fire_goes_to_the_pge_energy_alert_bus_event():
    coordinator, alerts = _manager()
    alerts.note_auth_failed("auth")
    await alerts.async_flush()
    coordinator.hass.bus.async_fire.assert_called_once()
    assert coordinator.hass.bus.async_fire.call_args.args[0] == ALERT_DOMAIN_EVENT == "pge_energy_alert"


async def test_a_raising_note_body_is_contained():
    coordinator, alerts = _manager()
    broken: Any = object()  # no ``bill``: the diff raises AttributeError
    alerts.note_account_snapshot(broken)
    await alerts.async_flush()
    assert coordinator.log == []


async def test_repairs_and_listeners_follow_a_state_change_only():
    coordinator, alerts = _manager()
    with patch.object(issues_mod, "async_update_issues") as update_issues:
        alerts.note_poll_failed(PGEConnectionError("x"))
        await alerts.async_flush()
        update_issues.assert_called_once_with(coordinator)
        await alerts.async_flush()
        update_issues.assert_called_once()
        update_issues.side_effect = RuntimeError("boom")
        alerts.note_poll_failed(PGEConnectionError("x"))
        await alerts.async_flush()  # contained
    assert coordinator.async_update_listeners.call_count == 2


# -- repair conditions -----------------------------------------------------------------------


def _alerted_usage(reason: str, hours_ago: float) -> AlertState:
    since = (NOW - timedelta(hours=hours_ago)).isoformat()
    return AlertState(usage=FailureStreak(count=20, since=since, reason=reason, alerted=True))


@pytest.mark.parametrize(
    ("reason", "hours_ago", "active"),
    [
        ("connection", 72, True),
        ("connection", 71.9, False),
        ("api", 100, True),
        # A CAPTCHA has its own login_challenge repair: one repair per cause.
        ("login_challenge", 100, False),
        ("auth", 100, False),
        ("password_rejected", 100, False),
        ("mfa_unsupported", 100, False),
    ],
)
def test_sync_stalled_condition(reason, hours_ago, active):
    assert sync_stalled_active(_alerted_usage(reason, hours_ago), NOW) is active


def test_sync_stalled_needs_the_alert():
    state = _alerted_usage("connection", 100)
    state.usage.alerted = False
    assert not sync_stalled_active(state, NOW)


async def test_login_challenge_condition_follows_the_usage_streak():
    _coordinator, alerts = _manager()
    assert not alerts.login_challenge_active()
    alerts.note_poll_failed(PGECaptchaUnsupportedError("challenge"))
    assert alerts.login_challenge_active()
    assert login_challenge_active(alerts.state)
    alerts.note_poll_failed(PGEConnectionError("x"))
    assert not alerts.login_challenge_active()
    alerts.note_poll_failed(PGECaptchaUnsupportedError("challenge"))
    alerts.note_poll_succeeded()
    assert not alerts.login_challenge_active()


async def test_sync_problem_reasons_and_diagnostics():
    _coordinator, alerts = _manager()
    assert alerts.sync_problem_reasons() == []
    assert not alerts.sync_problem
    alerts.note_auth_failed("auth")
    for _ in range(3):
        alerts.note_billing_failed(PGEConnectionError("x"))
    assert alerts.sync_problem_reasons() == ["auth", "billing_sync"]
    assert alerts.sync_problem
    alerts.note_account_snapshot(_snapshot(amount_due=312.35))
    diag = alerts.diagnostics()
    assert diag["auth"]["alerted"] is True
    assert diag["billing"]["count"] == 3
    assert diag["account_baseline_set"] is True
    assert diag["baseline_bill_date"] == "2026-11-04"
    assert "312" not in json.dumps(diag)


# -- serialised flushes (second review, N1 and N2) -------------------------------------------


class _GatedSaves:
    """Each save waits on its own future, which the test resolves."""

    def __init__(self, coordinator: FakeCoordinator) -> None:
        self.coordinator = coordinator
        self.real_save = coordinator.async_save_store
        self.futures: list[asyncio.Future] = []
        self.started = asyncio.Event()
        coordinator.async_save_store = self.save

    async def save(self, *, critical: bool = True):
        future = asyncio.get_running_loop().create_future()
        self.futures.append(future)
        self.started.set()
        await future  # raises what the test set
        return await self.real_save(critical=critical)

    async def wait_for(self, count: int) -> asyncio.Future:
        """The ``count``-th save; fails (instead of hanging) when it never starts."""
        while len(self.futures) < count:
            self.started.clear()
            await asyncio.wait_for(self.started.wait(), timeout=2)
        return self.futures[count - 1]


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_flushes_are_serialised_and_a_requeued_batch_goes_out_with_later_notes():
    coordinator, alerts = _manager()
    gate = _GatedSaves(coordinator)
    alerts.note_auth_failed("auth")  # E1
    first = asyncio.create_task(alerts.async_flush())
    save1 = await gate.wait_for(1)
    for _ in range(3):
        await _in_new_task(alerts.note_poll_failed, PGEConnectionError("x"))  # E2 at the third
    second = asyncio.create_task(alerts.async_flush())
    await _settle()
    assert len(gate.futures) == 1  # the second flush waits for the first
    save1.set_exception(OSError("disk full"))
    await asyncio.wait_for(first, timeout=2)
    save2 = await gate.wait_for(2)
    assert alerts.pending_alert_types == ()  # the second flush took both
    save2.set_result(None)
    await asyncio.wait_for(second, timeout=2)
    assert [t for t, _ in coordinator.fired] == ["auth_failed", "sync_failed"]


async def test_retire_after_a_failed_save_restores_the_oldest_copy_and_resends_each_once():
    """N1: the copy put back must predate E1, not E2, or E1 is lost (or E2 sent twice)."""
    clock = _Clock()
    coordinator, alerts = _manager(clock=clock)
    before_e1 = copy.deepcopy(alerts.state)
    gate = _GatedSaves(coordinator)
    alerts.note_auth_failed("auth")  # E1
    first = asyncio.create_task(alerts.async_flush())
    save1 = await gate.wait_for(1)
    for _ in range(3):
        await _in_new_task(alerts.note_poll_failed, PGEConnectionError("x"))  # E2
    second = asyncio.create_task(alerts.async_flush())
    await _settle()
    save1.set_exception(OSError("disk full"))
    await asyncio.wait_for(first, timeout=2)
    save2 = await gate.wait_for(2)
    _retire(coordinator, alerts)  # unload while the second save runs
    save2.set_result(None)
    await asyncio.wait_for(second, timeout=2)
    assert coordinator.fired == []
    assert coordinator.import_store.alert_state == before_e1

    coordinator2, alerts2 = _restart(coordinator, clock)
    for _ in range(4):
        await _in_new_task(alerts2.note_auth_failed, "auth")
        await _in_new_task(alerts2.note_poll_failed, PGEConnectionError("x"))
        await alerts2.async_flush()
    assert sorted(t for t, _ in coordinator2.fired) == ["auth_failed", "sync_failed"]


@pytest.mark.parametrize("failure", [OSError("disk full"), asyncio.CancelledError()])
async def test_retire_during_a_failing_save_keeps_nothing(failure):
    """N2: after a discard, a save that raises or is cancelled requeues and sends nothing."""
    coordinator, alerts = _manager()
    before = copy.deepcopy(alerts.state)
    gate = _GatedSaves(coordinator)
    alerts.note_auth_failed("auth")
    flush = asyncio.create_task(alerts.async_flush())
    save = await gate.wait_for(1)
    _retire(coordinator, alerts)
    save.set_exception(failure)
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(flush, timeout=2)
    else:
        await asyncio.wait_for(flush, timeout=2)
    assert alerts.pending_alert_types == ()
    assert coordinator.import_store.alert_state == before
    # Even if the unload then failed and the coordinator lived on, nothing is sent.
    coordinator.retired = False
    coordinator.import_store.retired = False
    coordinator.async_save_store = gate.real_save
    await alerts.async_flush()
    assert coordinator.fired == []
    assert coordinator.import_store.alert_state == before


async def test_discard_while_a_flush_waits_for_the_lock_sends_nothing():
    coordinator, alerts = _manager()
    gate = _GatedSaves(coordinator)
    alerts.note_poll_failed(PGEConnectionError("x"))  # count only
    first = asyncio.create_task(alerts.async_flush())
    save1 = await gate.wait_for(1)
    alerts.note_auth_failed("auth")
    waiting = asyncio.create_task(alerts.async_flush())
    await _settle()
    _retire(coordinator, alerts)
    coordinator.retired = False  # only the discard counter tells the waiting flush
    save1.set_result(None)
    await asyncio.wait_for(first, timeout=2)
    await asyncio.wait_for(waiting, timeout=2)
    assert coordinator.fired == []
    assert len(gate.futures) == 1
