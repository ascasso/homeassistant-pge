"""Operations and account-lifecycle alerts (fork issue 202).

``AlertManager`` (one per coordinator, ``coordinator.alerts``) is the only
code that changes ``import_store.alert_state``. Code paths report what they
observed through the synchronous ``note_*`` methods; each one updates the
state and queues the events to send with no ``await`` in between, so two
overlapping callers (a poll's billing sync and the one at the end of a
backfill) cannot both send the same event: the second finds the state
already moved. Only ``async_flush`` awaits. It saves the Store first, then
fires (persist before fire: at most once, never twice).

Contract for the call sites (each ``note_*`` returns at once on a retired
coordinator and never raises; failures are logged at DEBUG):

- ``note_poll_failed(exc, *, auth_failed=False, reason=None)``: every usage
  poll that soft-fails (``PGECoordinator._async_soft_fail_poll``) and the two
  MFA branches of the poll, once per poll. Adds one to the usage streak with
  the category ``alert_reason(exc, auth_failed)``, or ``reason`` when it is
  one of ``const.ALERT_REASONS`` (for a failure with no exception, such as a
  statistics import that did not run: pass ``ALERT_REASON_IMPORT``). Sends
  ``sync_failed`` at ``SYNC_FAILURE_ALERT_POLLS`` failures in a row, once per
  streak. A CAPTCHA (``PGECaptchaUnsupportedError``) counts here with the
  category ``login_challenge``, which is what ``login_challenge_active``
  reads; there is no separate note for it.
- ``note_poll_succeeded()``: every poll that returns normally, a partial poll
  with failed days included. Ends the usage streak; sends ``sync_recovered``
  only when ``sync_failed`` was sent for it.
- ``note_auth_failed(reason)``: each time the coordinator asks Home Assistant
  for reauthentication (``_request_reauth``, before its latch so the count
  grows on every call) and in the two MFA branches. ``reason`` is
  ``password_rejected``, ``auth`` or ``mfa_unsupported`` (``alert_reason``
  maps an exception). Sends ``auth_failed`` at once, once per streak.
- ``note_auth_recovered()``: after a login that needed no refresh fallback
  (where the poll clears ``_reauth_requested``). Ends the auth streak; sends
  ``auth_recovered`` only when ``auth_failed`` was sent for it.
- ``note_billing_failed(exc)``: the ``except`` of ``async_run_billing_sync``.
  Sends ``billing_sync_failed`` at ``BILLING_FAILURE_ALERT_SYNCS`` in a row.
- ``note_billing_succeeded()``: the success block of the billing sync. Ends
  the billing streak; ``billing_sync_recovered`` only after an alert.
- ``note_account_snapshot(snapshot)``: right after the billing sync sets
  ``coordinator.account_snapshot`` from a live fetch (never a snapshot
  rehydrated from the Store). Diffs it against the account baseline
  (``alert_lifecycle.diff_account``): ``new_bill``, ``amount_due_changed``,
  ``autopay_changed``.
- ``note_programs(programs)``: right after the billing sync sets
  ``coordinator.programs_snapshot`` from a live fetch.
  ``program_enrollment_changed`` once per flipped program.
- ``drop_lifecycle_baseline()``: when billing import is off (the early
  return of ``async_run_billing_sync``). Drops both baselines and ends the
  billing streak without an event, so turning billing back on starts from a
  new baseline instead of sending months of changes at once.
- ``async_flush()``: after the notes of one run, in a ``finally``: in
  ``PGECoordinator._async_update_data`` (every poll outcome, the
  ``ConfigEntryAuthFailed`` raise included) and in ``async_run_billing_sync``
  (its run at the end of a backfill is not inside a poll). A flush with
  nothing to do does nothing.

Read-only helpers for entities and repairs: ``state``, ``sync_problem_reasons``,
``reauth_required``, ``sync_stalled_active``, ``login_challenge_active``,
``diagnostics`` (and the module functions of the same names, which take an
``AlertState``).

Payloads carry ``entry_id``, ``account_key``, ``source`` and type-specific
fields: fixed reason categories, dates, amounts and flags. Never the login
email, account number, tokens, encrypted ids or server message text, and
none of those is logged here either.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed

from . import alerts, issues
from .alert_lifecycle import LifecycleEvent, diff_account, diff_programs
from .alert_state import (
    BASELINE_AUTOPAY,
    BASELINE_BILL_DATE,
    BASELINE_DUE_DATE,
    BASELINE_LAST_PAYMENT_DATE,
    AlertState,
    FailureStreak,
)
from .billing_models import AccountSnapshot, ProgramsSnapshot
from .const import (
    ALERT_AUTH_FAILED,
    ALERT_AUTH_REASONS,
    ALERT_AUTH_RECOVERED,
    ALERT_BILLING_SYNC_FAILED,
    ALERT_BILLING_SYNC_RECOVERED,
    ALERT_REASON_API,
    ALERT_REASON_AUTH,
    ALERT_REASON_CONNECTION,
    ALERT_REASON_LOGIN_CHALLENGE,
    ALERT_REASON_MFA_UNSUPPORTED,
    ALERT_REASON_OTHER,
    ALERT_REASON_PASSWORD_REJECTED,
    ALERT_REASON_RATE_LIMITED,
    ALERT_REASON_TOKEN_REJECTED,
    ALERT_REASONS,
    ALERT_SOURCE_BILLING,
    ALERT_SOURCE_LOGIN,
    ALERT_SOURCE_POLL,
    ALERT_SYNC_FAILED,
    ALERT_SYNC_RECOVERED,
    BILLING_FAILURE_ALERT_SYNCS,
    SYNC_FAILURE_ALERT_POLLS,
    SYNC_STALLED_REPAIR_HOURS,
)
from .exceptions import (
    PGEAuthenticationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGEError,
    PGEMfaUnsupportedError,
    PGEPasswordRejectedError,
    PGERateLimitError,
    PGETokenRejectedError,
)

if TYPE_CHECKING:
    from .coordinator import PGECoordinator

_LOGGER = logging.getLogger(__name__)

# ``sync_problem_reasons`` values (the Sync problem binary sensor's ``reasons``).
SYNC_PROBLEM_AUTH = "auth"
SYNC_PROBLEM_USAGE = "usage_sync"
SYNC_PROBLEM_BILLING = "billing_sync"

# Events kept for the next flush when a save raised; the oldest go first.
_MAX_PENDING = 32


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def alert_reason(exc: BaseException | None, auth_failed: bool = False) -> str:
    """The fixed failure category for ``exc`` (``const.ALERT_REASONS``); never its text.

    ``auth_failed`` is the poll's flag: a failure that opened reauthentication
    with no more specific class is ``auth``. ``PGEAuthorizationError`` (an
    HTTP 403) is ``api``: no reauth prompt covers it.
    """
    if isinstance(exc, PGEPasswordRejectedError):
        return ALERT_REASON_PASSWORD_REJECTED
    if isinstance(exc, PGEMfaUnsupportedError):
        return ALERT_REASON_MFA_UNSUPPORTED
    if isinstance(exc, PGECaptchaUnsupportedError):
        return ALERT_REASON_LOGIN_CHALLENGE
    if isinstance(exc, PGETokenRejectedError):
        return ALERT_REASON_TOKEN_REJECTED
    if isinstance(exc, PGERateLimitError):
        return ALERT_REASON_RATE_LIMITED
    if isinstance(exc, (PGEAuthenticationError, ConfigEntryAuthFailed)) or auth_failed:
        return ALERT_REASON_AUTH
    if isinstance(exc, (PGEConnectionError, aiohttp.ClientError, TimeoutError)):
        return ALERT_REASON_CONNECTION
    if isinstance(exc, PGEError):
        return ALERT_REASON_API
    return ALERT_REASON_OTHER


def sync_problem_reasons(state: AlertState) -> list[str]:
    """Which alerted streaks are open: ``auth``, ``usage_sync``, ``billing_sync``."""
    reasons: list[str] = []
    if state.auth.alerted:
        reasons.append(SYNC_PROBLEM_AUTH)
    if state.usage.alerted:
        reasons.append(SYNC_PROBLEM_USAGE)
    if state.billing.alerted:
        reasons.append(SYNC_PROBLEM_BILLING)
    return reasons


def sync_stalled_active(state: AlertState, now: datetime) -> bool:
    """The ``sync_stalled`` repair condition.

    ``sync_failed`` was sent, the streak began at least
    ``SYNC_STALLED_REPAIR_HOURS`` ago, and its latest reason has no repair of
    its own: not one Home Assistant's reauth repair covers, and not a CAPTCHA,
    which has the ``login_challenge`` repair (one repair per cause).
    """
    usage = state.usage
    if not usage.alerted or usage.reason in ALERT_AUTH_REASONS or usage.reason == ALERT_REASON_LOGIN_CHALLENGE:
        return False
    since = _parse_since(usage.since)
    if since is None:
        return False
    return now - since >= timedelta(hours=SYNC_STALLED_REPAIR_HOURS)


def login_challenge_active(state: AlertState) -> bool:
    """The ``login_challenge`` repair condition: the latest failed poll met a CAPTCHA.

    It ends with the usage streak (a poll that returns normally) or when a
    later failure has another reason.
    """
    return state.usage.count > 0 and state.usage.reason == ALERT_REASON_LOGIN_CHALLENGE


def _streak_diagnostics(streak: FailureStreak) -> dict[str, Any]:
    return {"count": streak.count, "since": streak.since, "reason": streak.reason, "alerted": streak.alerted}


def alert_diagnostics(state: AlertState, now: datetime | None = None) -> dict[str, Any]:
    """Counts, flags, reasons and dates for Download diagnostics; no amounts."""
    at = now or _utcnow()
    account = state.account_baseline
    return {
        "usage": _streak_diagnostics(state.usage),
        "billing": _streak_diagnostics(state.billing),
        "auth": _streak_diagnostics(state.auth),
        "sync_problem_reasons": sync_problem_reasons(state),
        "sync_stalled": sync_stalled_active(state, at),
        "login_challenge": login_challenge_active(state),
        "account_baseline_set": account is not None,
        "baseline_bill_date": account.get(BASELINE_BILL_DATE) if account is not None else None,
        "baseline_due_date": account.get(BASELINE_DUE_DATE) if account is not None else None,
        "baseline_last_payment_date": account.get(BASELINE_LAST_PAYMENT_DATE) if account is not None else None,
        "baseline_autopay": account.get(BASELINE_AUTOPAY) if account is not None else None,
        "programs_baseline_set": state.programs_baseline is not None,
        "programs_known": len(state.programs_baseline or {}),
        "last_alert_type": state.last_alert_type,
        "last_alert_at": state.last_alert_at,
    }


class AlertManager:
    """Owner of ``alert_state`` changes for one coordinator (module docstring)."""

    def __init__(self, coordinator: PGECoordinator, *, clock: Callable[[], datetime] | None = None) -> None:
        self._coordinator = coordinator
        self._clock = clock or _utcnow
        # (alert_type, payload) built by the notes, sent by the next flush.
        self._pending: list[tuple[str, dict[str, Any]]] = []
        # The state changed since the last flush (save, repairs, listeners).
        self._changed = False

    # -- read-only helpers ---------------------------------------------------

    @property
    def state(self) -> AlertState:
        """The live state; the Store object is replaced at load, so never cache it."""
        return self._coordinator.import_store.alert_state

    @property
    def pending_alert_types(self) -> tuple[str, ...]:
        return tuple(alert_type for alert_type, _payload in self._pending)

    def sync_problem_reasons(self) -> list[str]:
        return sync_problem_reasons(self.state)

    @property
    def sync_problem(self) -> bool:
        return bool(sync_problem_reasons(self.state))

    @property
    def reauth_required(self) -> bool:
        return self.state.auth.alerted

    def sync_stalled_active(self, now: datetime | None = None) -> bool:
        return sync_stalled_active(self.state, now or self._clock())

    def login_challenge_active(self) -> bool:
        return login_challenge_active(self.state)

    def diagnostics(self) -> dict[str, Any]:
        return alert_diagnostics(self.state, self._clock())

    # -- internals -------------------------------------------------------------

    def _guard(self, name: str, body: Callable[[], None]) -> None:
        """Run a note unless the coordinator is retired; never raise into the caller."""
        try:
            if self._coordinator.retired:
                return
            body()
        except Exception as err:  # noqa: BLE001 - alerts must never break a poll or billing sync
            _LOGGER.debug("PGE alert %s failed: %s", name, type(err).__name__)

    def _event(self, alert_type: str, source: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        coordinator = self._coordinator
        return (
            alert_type,
            {
                "entry_id": coordinator.entry.entry_id,
                "account_key": coordinator.account_key,
                "source": source,
                **payload,
            },
        )

    def _queue(self, events: list[tuple[str, dict[str, Any]]], now: datetime) -> None:
        """Queue built events and stamp the last alert; nothing here can raise."""
        if not events:
            return
        self._pending.extend(events)
        state = self.state
        state.last_alert_type = events[-1][0]
        state.last_alert_at = now.isoformat()
        self._changed = True

    @staticmethod
    def _extend_streak(streak: FailureStreak, reason: str, now: datetime) -> None:
        streak.count += 1
        if streak.since is None:
            streak.since = now.isoformat()
        streak.reason = reason

    # -- usage polls -----------------------------------------------------------

    def note_poll_failed(
        self,
        exc: BaseException | None = None,
        *,
        auth_failed: bool = False,
        reason: str | None = None,
    ) -> None:
        """A usage poll soft-failed (or raised for MFA). See the module docstring."""

        def body() -> None:
            now = self._clock()
            category = reason if reason in ALERT_REASONS else alert_reason(exc, auth_failed)
            streak = self.state.usage
            events: list[tuple[str, dict[str, Any]]] = []
            if not streak.alerted and streak.count + 1 >= SYNC_FAILURE_ALERT_POLLS:
                last = self._coordinator.freshness.last_successful_update
                events.append(
                    self._event(
                        ALERT_SYNC_FAILED,
                        ALERT_SOURCE_POLL,
                        {
                            "reason": category,
                            "failed_polls": streak.count + 1,
                            "since": streak.since or now.isoformat(),
                            "last_success": _iso(last),
                        },
                    )
                )
            self._extend_streak(streak, category, now)
            self._changed = True
            if events:
                streak.alerted = True
                self._queue(events, now)

        self._guard("note_poll_failed", body)

    def note_poll_succeeded(self) -> None:
        """A usage poll returned normally (partial included). Ends the usage streak."""

        def body() -> None:
            state = self.state
            streak = state.usage
            if streak.is_default:
                return
            now = self._clock()
            events: list[tuple[str, dict[str, Any]]] = []
            if streak.alerted:
                events.append(
                    self._event(
                        ALERT_SYNC_RECOVERED,
                        ALERT_SOURCE_POLL,
                        {"since": streak.since, "failed_polls": streak.count},
                    )
                )
            state.usage = FailureStreak()
            self._changed = True
            self._queue(events, now)

        self._guard("note_poll_succeeded", body)

    # -- authentication --------------------------------------------------------

    def note_auth_failed(self, reason: str = ALERT_REASON_AUTH) -> None:
        """The coordinator asked for reauthentication (or MFA blocked the login)."""

        def body() -> None:
            now = self._clock()
            category = reason if reason in ALERT_AUTH_REASONS else ALERT_REASON_AUTH
            streak = self.state.auth
            events: list[tuple[str, dict[str, Any]]] = []
            if not streak.alerted:
                events.append(
                    self._event(
                        ALERT_AUTH_FAILED,
                        ALERT_SOURCE_LOGIN,
                        {"reason": category, "since": streak.since or now.isoformat()},
                    )
                )
            self._extend_streak(streak, category, now)
            self._changed = True
            if events:
                streak.alerted = True
                self._queue(events, now)

        self._guard("note_auth_failed", body)

    def note_auth_recovered(self) -> None:
        """A login needed no refresh fallback. Ends the auth streak."""

        def body() -> None:
            state = self.state
            streak = state.auth
            if streak.is_default:
                return
            now = self._clock()
            events: list[tuple[str, dict[str, Any]]] = []
            if streak.alerted:
                events.append(self._event(ALERT_AUTH_RECOVERED, ALERT_SOURCE_LOGIN, {"since": streak.since}))
            state.auth = FailureStreak()
            self._changed = True
            self._queue(events, now)

        self._guard("note_auth_recovered", body)

    # -- billing sync ----------------------------------------------------------

    def note_billing_failed(self, exc: BaseException | None = None) -> None:
        """A billing sync failed (its ``except``). Never copies ``billing_last_error``."""

        def body() -> None:
            now = self._clock()
            category = alert_reason(exc)
            streak = self.state.billing
            events: list[tuple[str, dict[str, Any]]] = []
            if not streak.alerted and streak.count + 1 >= BILLING_FAILURE_ALERT_SYNCS:
                last = self._coordinator.billing_freshness.last_success
                events.append(
                    self._event(
                        ALERT_BILLING_SYNC_FAILED,
                        ALERT_SOURCE_BILLING,
                        {
                            "reason": category,
                            "failed_syncs": streak.count + 1,
                            "since": streak.since or now.isoformat(),
                            "last_success": _iso(last),
                        },
                    )
                )
            self._extend_streak(streak, category, now)
            self._changed = True
            if events:
                streak.alerted = True
                self._queue(events, now)

        self._guard("note_billing_failed", body)

    def note_billing_succeeded(self) -> None:
        """A billing sync succeeded. Ends the billing streak."""

        def body() -> None:
            state = self.state
            streak = state.billing
            if streak.is_default:
                return
            now = self._clock()
            events: list[tuple[str, dict[str, Any]]] = []
            if streak.alerted:
                events.append(
                    self._event(
                        ALERT_BILLING_SYNC_RECOVERED,
                        ALERT_SOURCE_BILLING,
                        {"since": streak.since, "failed_syncs": streak.count},
                    )
                )
            state.billing = FailureStreak()
            self._changed = True
            self._queue(events, now)

        self._guard("note_billing_succeeded", body)

    # -- account lifecycle -----------------------------------------------------

    def _lifecycle_events(self, events: list[LifecycleEvent]) -> list[tuple[str, dict[str, Any]]]:
        return [self._event(event.alert_type, ALERT_SOURCE_BILLING, event.payload) for event in events]

    def note_account_snapshot(self, snapshot: AccountSnapshot) -> None:
        """A live account snapshot: bill, amount due and autopay against the baseline."""

        def body() -> None:
            now = self._clock()
            state = self.state
            diff = diff_account(state.account_baseline, snapshot, now)
            events = self._lifecycle_events(diff.events)
            if diff.baseline != state.account_baseline:
                state.account_baseline = diff.baseline
                self._changed = True
            self._queue(events, now)
            if diff.stale_bill_date is not None:
                _LOGGER.info(
                    "PGE bill dated %s for %s was first seen more than its maximum age after its date; "
                    "recorded without a new_bill alert",
                    diff.stale_bill_date,
                    self._coordinator.entry.entry_id[:8],
                )

        self._guard("note_account_snapshot", body)

    def note_programs(self, programs: ProgramsSnapshot) -> None:
        """A live programs snapshot: one event per program whose enrollment flipped."""

        def body() -> None:
            now = self._clock()
            state = self.state
            diff = diff_programs(state.programs_baseline, programs)
            events = self._lifecycle_events(diff.events)
            if diff.baseline != state.programs_baseline:
                state.programs_baseline = diff.baseline
                self._changed = True
            self._queue(events, now)

        self._guard("note_programs", body)

    def drop_lifecycle_baseline(self) -> None:
        """Billing import is off: forget both baselines and the billing streak, silently."""

        def body() -> None:
            state = self.state
            if state.account_baseline is None and state.programs_baseline is None and state.billing.is_default:
                return
            state.account_baseline = None
            state.programs_baseline = None
            state.billing = FailureStreak()
            self._changed = True

        self._guard("drop_lifecycle_baseline", body)

    # -- flush -----------------------------------------------------------------

    async def async_flush(self) -> None:
        """Save the state, then send the queued events. Never raises (except cancellation).

        1. Nothing queued and nothing changed: return.
        2. Save through ``coordinator.async_save_store``: critical when an
           event is queued, enqueued (``critical=False``) when only a count
           or baseline changed.
        3. A save that returns False (coordinator retired) drops the events:
           the replacement coordinator owns the Store. A ``TimeoutError``
           still sends them, because the write stays queued and lands later.
           Any other exception keeps them for the next flush (at most
           ``_MAX_PENDING``), so an event is never sent before its state is
           saved.
        4. Fire each event in its own ``try``; then update repairs and tell
           the entities.
        """
        try:
            await self._async_flush()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - alerts must never break a poll or billing sync
            _LOGGER.debug("PGE alert flush failed: %s", type(err).__name__)

    async def _async_flush(self) -> None:
        coordinator = self._coordinator
        if coordinator.retired:
            self._pending.clear()
            self._changed = False
            return
        if not self._pending and not self._changed:
            return
        events, self._pending = self._pending, []
        changed, self._changed = self._changed, False
        try:
            saved = await coordinator.async_save_store(critical=bool(events))
        except TimeoutError:
            saved = True
        except asyncio.CancelledError:
            self._requeue(events, changed)
            raise
        except Exception as err:  # noqa: BLE001 - kept for the next flush
            _LOGGER.debug("PGE alert state save failed: %s", type(err).__name__)
            self._requeue(events, changed)
            return
        if saved is False:
            if events:
                _LOGGER.debug("PGE alerts dropped: coordinator for %s is unloaded", coordinator.entry.entry_id[:8])
            return
        hass = coordinator.hass
        for alert_type, payload in events:
            try:
                alerts.async_fire_pge_alert(hass, alert_type, **payload)
            except Exception as err:  # noqa: BLE001 - one failed send must not stop the others
                _LOGGER.debug("PGE alert %s could not be sent: %s", alert_type, type(err).__name__)
            else:
                _LOGGER.debug("PGE alert %s sent for %s", alert_type, coordinator.entry.entry_id[:8])
        if not changed:
            return
        try:
            issues.async_update_issues(coordinator)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("PGE alert repairs update failed: %s", type(err).__name__)
        try:
            coordinator.async_update_listeners()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("PGE alert listener update failed: %s", type(err).__name__)

    def _requeue(self, events: list[tuple[str, dict[str, Any]]], changed: bool) -> None:
        """Put unsent events back in front of any queued since, keeping the newest."""
        self._pending[:0] = events
        if len(self._pending) > _MAX_PENDING:
            del self._pending[: len(self._pending) - _MAX_PENDING]
        self._changed = self._changed or changed
