"""Operations and account-lifecycle alerts (fork issue 202).

``AlertManager`` (one per coordinator, ``coordinator.alerts``) is the only
code that changes ``import_store.alert_state``. Code paths report what they
observed through the synchronous ``note_*`` methods; each one updates the
state and queues the events to send with no ``await`` in between, so two
overlapping callers (a poll's billing sync and the one at the end of a
backfill) cannot both send the same event: the second finds the state
already moved. Only ``async_flush`` awaits. It saves the Store first, then
fires (persist before fire: at most once, never twice). Flushes are
serialised by one lock in the manager (take the batch, save, fire), so a
batch put back after a failed save goes out together with later notes.

Unsent events never reach the disk without being sent. The manager keeps a
copy of the state as it was before the first note that queued an event
still unsent; ``discard_unsent`` (called by ``PGECoordinator.retire``, before
unload's final Store write) puts that copy back and drops the events, so
the replacement coordinator observes the change again and sends it once. A
Store save between a note and its flush would still write the moved state,
so a code path that saves the Store after a note that can queue an event
flushes first (see ``note_account_snapshot`` and ``note_programs``).

Contract for the call sites. Each ``note_*`` returns at once on a retired
coordinator and never raises (failures are logged at DEBUG). Line numbers
are ``develop`` at 2580f94.

Usage poll (``PGECoordinator._async_poll_usage``, slice B):

- ``note_poll_failed(exc, *, auth_failed=False, reason=None)``: once per
  failed poll. Call it in ``_async_soft_fail_poll`` (every soft-fail return
  goes through it) with ``hard_exc`` and ``auth_failed``, and in the two MFA
  branches (``PGEMfaUnsupportedError``, before the ``ConfigEntryAuthFailed``
  raise). Two soft-fails pass no exception and must pass a ``reason``: the
  import that did not run (``_IMPORT_NOT_RUN_MESSAGES``, coordinator.py
  around line 1627) passes ``reason=ALERT_REASON_IMPORT``, and the poll whose
  every correction day failed (``API error on ...``, around line 1657)
  passes ``reason=ALERT_REASON_API``. The statistics error paths pass their
  exception and ``reason=ALERT_REASON_IMPORT``. Otherwise the category is
  ``alert_reason(exc, auth_failed)``. Adds one to the usage streak; sends
  ``sync_failed`` at ``SYNC_FAILURE_ALERT_POLLS`` failures in a row, once
  per streak. A CAPTCHA counts with the category ``login_challenge``, which
  ``login_challenge_active`` reads; there is no separate note for it.
- ``note_poll_succeeded()``: only at the final ``return {...}`` of a poll
  that ran (coordinator.py around line 1683), a partial poll with failed
  days included. Not at the early returns that did no network work (retired
  coordinator, dead backfill released, refresh suppressed) and not at a
  soft-fail return. Ends the usage streak; sends ``sync_recovered`` only when
  ``sync_failed`` was sent for it.
- ``note_auth_failed(reason)``: in ``_request_reauth``, before its
  ``_reauth_requested`` latch, and in the two MFA branches. ``reason`` is
  ``password_rejected``, ``auth`` or ``mfa_unsupported`` (``alert_reason``
  maps an exception; any other value counts as ``auth``). Sends
  ``auth_failed`` at once, once per streak. The count is per poll: the
  manager counts at most one call per asyncio task, and every poll runs in a
  task of its own (Home Assistant's interval and debounced refreshes each
  create one), so the two calls one poll can make (``_note_password_rejected``
  at poll start, then the password-rejected soft-fail in the day loop) count
  once. Two polls awaited one after the other in one task count once.
- ``note_auth_recovered()``: where the poll clears ``_reauth_requested``
  (``_note_auth_accepted``) after a login that needed no refresh fallback.
  When the poll got its bearer without a login (an SMS entry reuses one until
  it is due, so nothing at poll start proves it works), only after the first
  usage request PGE accepted (``_auth_recovery_pending``; pull request 227:
  a bearer kept after a rejected refresh credential sent a false
  ``auth_recovered``). Ends the auth streak; sends ``auth_recovered`` only
  when ``auth_failed`` was sent for it.
- ``async_flush()``: in a ``finally`` of ``_async_update_data``, so it runs
  for every poll outcome, the ``ConfigEntryAuthFailed`` raise included.

Billing sync (``billing_sync.async_run_billing_sync``, slice C):

- ``note_account_snapshot(snapshot)``: right after
  ``coordinator.account_snapshot = snapshot`` from a live fetch (never a
  snapshot rehydrated from the Store), followed at once by
  ``await coordinator.alerts.async_flush()``: the sync saves the Store
  several times before its ``finally`` (the ledger checkpoints and the bill
  PDF index), and a restart after such a save would keep the moved baseline
  with the event unsent. Can send ``new_bill``, ``amount_due_changed`` and
  ``autopay_changed``.
- ``note_programs(programs)``: right after ``coordinator.programs_snapshot =
  programs``, followed at once by ``await coordinator.alerts.async_flush()``,
  for the same reason. Sends ``program_enrollment_changed`` once per program
  whose flip two syncs in a row confirmed.
- ``note_billing_succeeded()``: after the success block's
  ``await coordinator.async_save_store()`` (billing_sync.py line 192), so a
  ``TimeoutError`` from that save, which lands in the ``except``, does not
  note a success and a failure for one run. Ends the billing streak;
  ``billing_sync_recovered`` only after an alert.
- ``note_billing_failed(exc)``: in the ``except`` of the sync. Never pass or
  copy ``billing_last_error``. Sends ``billing_sync_failed`` at
  ``BILLING_FAILURE_ALERT_SYNCS`` failures in a row.
- ``drop_lifecycle_baseline()``: at the early return when billing import is
  off, and once after ``async_load_store`` when billing import is off (with
  every correction day failing, the poll never reaches the billing sync, so
  the early return alone could leave an old baseline). Drops both baselines,
  the program candidates and the billing streak with no event, so turning
  billing back on starts from a new baseline instead of sending months of
  changes at once. Idempotent.
- ``async_flush()``: also in a ``finally`` of the sync (its run at the end of
  a backfill job is not inside a poll). A flush with nothing to do does
  nothing.

Any other code path that notes something that can queue an event and then
saves the Store before its ``finally`` flushes right after the note.

Unload (done here, in ``PGECoordinator.retire``): ``discard_unsent()``.

Read-only helpers for entities and repairs (slices D and E): ``state``,
``sync_problem_reasons``, ``sync_problem``, ``reauth_required``,
``sync_stalled_active``, ``login_challenge_active``, ``diagnostics`` (and
the module functions of the same names, which take an ``AlertState``).

Payloads carry ``entry_id``, ``account_key``, ``source`` and type-specific
fields: fixed reason categories, dates, amounts and flags. Never the login
email, account number, tokens, encrypted ids or server message text, and
none of those is logged here either.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import weakref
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
    BASELINE_BILL_PERIOD_END,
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
        "baseline_bill_period_end": account.get(BASELINE_BILL_PERIOD_END) if account is not None else None,
        "baseline_due_date": account.get(BASELINE_DUE_DATE) if account is not None else None,
        "baseline_last_payment_date": account.get(BASELINE_LAST_PAYMENT_DATE) if account is not None else None,
        "baseline_autopay": account.get(BASELINE_AUTOPAY) if account is not None else None,
        "programs_baseline_set": state.programs_baseline is not None,
        "programs_known": len(state.programs_baseline or {}),
        "program_flips_unconfirmed": len(state.program_candidates),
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
        # A copy of the state from before the first note whose events are in
        # ``_pending``; ``discard_unsent`` puts it back. None when nothing is
        # pending.
        self._snapshot: AlertState | None = None
        # The same copy for the batch the flush is saving right now, so a
        # discard during the save covers it too. Flushes are serialised, so
        # that batch is always older than anything in ``_pending``.
        self._inflight: AlertState | None = None
        # One flush at a time: take the batch, save, fire, all under the lock.
        self._flush_lock = asyncio.Lock()
        # Counts ``discard_unsent`` calls; a flush that sees it change while
        # it waits for the lock or for its save sends nothing.
        self._discards = 0
        # The task (poll) whose auth failure was counted last, held weakly so
        # a finished task's identity can never match a new one.
        self._auth_task: weakref.ref[asyncio.Task[Any]] | None = None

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
        """Run a note unless the coordinator is retired; never raise into the caller.

        When nothing is pending yet, keep a copy of the state from before the
        note, and hold on to it when the note queued an event.
        """
        try:
            if self._coordinator.retired:
                return
            before = copy.deepcopy(self.state) if self._snapshot is None else None
            body()
            if before is not None and self._pending and self._snapshot is None:
                self._snapshot = before
        except Exception as err:  # noqa: BLE001 - alerts must never break a poll or billing sync
            _LOGGER.debug("PGE alert %s failed: %s", name, type(err).__name__)

    def _first_auth_note_in_this_task(self) -> bool:
        """True unless an auth failure was already counted in the running task (poll)."""
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is None:
            return True
        if self._auth_task is not None and self._auth_task() is task:
            return False
        self._auth_task = weakref.ref(task)
        return True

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
            if self._first_auth_note_in_this_task():
                self._extend_streak(streak, category, now)
            else:
                # Same poll: the count stays, the latest reason is kept.
                if streak.since is None:
                    streak.since = now.isoformat()
                streak.reason = category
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
            if diff.ignored_bill_date is not None:
                _LOGGER.debug(
                    "PGE bill dated %s for %s is after today; ignored until that date",
                    diff.ignored_bill_date,
                    self._coordinator.entry.entry_id[:8],
                )
            if diff.stale_bill_date is not None:
                _LOGGER.info(
                    "PGE bill dated %s for %s was first seen more than its maximum age after its date; "
                    "recorded without a new_bill alert",
                    diff.stale_bill_date,
                    self._coordinator.entry.entry_id[:8],
                )

        self._guard("note_account_snapshot", body)

    def note_programs(self, programs: ProgramsSnapshot) -> None:
        """A live programs snapshot: one event per program whose flip two syncs confirmed."""

        def body() -> None:
            now = self._clock()
            state = self.state
            diff = diff_programs(state.programs_baseline, programs, state.program_candidates)
            events = self._lifecycle_events(diff.events)
            if diff.baseline != state.programs_baseline:
                state.programs_baseline = diff.baseline
                self._changed = True
            if diff.candidates != state.program_candidates:
                state.program_candidates = diff.candidates
                self._changed = True
            self._queue(events, now)

        self._guard("note_programs", body)

    def drop_lifecycle_baseline(self) -> None:
        """Billing import is off: forget both baselines and the billing streak, silently."""

        def body() -> None:
            state = self.state
            if (
                state.account_baseline is None
                and state.programs_baseline is None
                and not state.program_candidates
                and state.billing.is_default
            ):
                return
            state.account_baseline = None
            state.programs_baseline = None
            state.program_candidates = {}
            state.billing = FailureStreak()
            self._changed = True

        self._guard("drop_lifecycle_baseline", body)

    # -- unload ----------------------------------------------------------------

    def discard_unsent(self) -> None:
        """Take back every alert not sent yet; called by ``PGECoordinator.retire``.

        While events are queued or being saved, the state goes back to the
        copy taken before the first of their notes, and the events are
        dropped. Unload's final flush then writes the state as it was before
        those notes, and the replacement coordinator observes the change
        again and sends it once. Synchronous; never raises.
        """
        try:
            # The batch in flight is older than the queued one (flushes are
            # serialised), so its copy predates every unsent note.
            oldest = self._inflight if self._inflight is not None else self._snapshot
            if oldest is not None:
                self._coordinator.import_store.alert_state = copy.deepcopy(oldest)
                _LOGGER.debug(
                    "PGE alerts not sent before unload of %s were taken back",
                    self._coordinator.entry.entry_id[:8],
                )
        except Exception as err:  # noqa: BLE001 - unload must go on
            _LOGGER.debug("PGE alert discard failed: %s", type(err).__name__)
        finally:
            self._pending.clear()
            self._inflight = None
            self._snapshot = None
            self._changed = False
            self._discards += 1

    # -- flush -----------------------------------------------------------------

    async def async_flush(self) -> None:
        """Save the state, then send the queued events. Never raises (except cancellation).

        1. Nothing queued and nothing changed: return.
        2. Save through ``coordinator.async_save_store``: critical when an
           event is queued, enqueued (``critical=False``) when only a count
           or baseline changed.
        3. A save that returns False (coordinator retired) drops the events:
           the replacement coordinator owns the Store. So does a
           ``discard_unsent`` during the save. A ``TimeoutError`` still sends
           them, because the write stays queued and lands later. Any other
           exception, or a cancellation, keeps them (and the state change)
           for the next flush, at most ``_MAX_PENDING`` events, so an event
           is never sent before its state is saved.
        4. Fire each event in its own ``try``; then update repairs and tell
           the entities.

        Flushes are serialised by one lock held from taking the batch to the
        last fire, so a batch put back after a failed save always goes out
        with the notes queued after it, under the copy from before the
        oldest of them. A ``discard_unsent`` while a flush waits for the lock
        or for its save makes that flush send nothing. Nothing else takes the
        lock, and the save under it is bounded (a critical save raises
        ``TimeoutError`` after ``IMPORT_STATE_SAVE_TIMEOUT``; an enqueued one
        returns at once), so a waiting flush always ends.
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
            # ``retire`` already took everything back; this covers a
            # coordinator retired some other way.
            if self._pending or self._inflight is not None:
                self.discard_unsent()
            self._changed = False
            return
        if not self._pending and not self._changed:
            return
        async with self._flush_lock:
            # A discard while this flush waited cleared everything it would
            # have sent; a retired coordinator sends nothing.
            if coordinator.retired or (not self._pending and not self._changed):
                return
            await self._async_flush_locked(self._discards)

    async def _async_flush_locked(self, discards: int) -> None:
        coordinator = self._coordinator
        events, self._pending = self._pending, []
        changed, self._changed = self._changed, False
        snapshot, self._snapshot = self._snapshot, None
        self._inflight = snapshot
        try:
            try:
                saved = await coordinator.async_save_store(critical=bool(events))
            except TimeoutError:
                saved = True
            except asyncio.CancelledError:
                self._requeue(events, changed, snapshot, discards)
                raise
            except Exception as err:  # noqa: BLE001 - kept for the next flush
                _LOGGER.debug("PGE alert state save failed: %s", type(err).__name__)
                self._requeue(events, changed, snapshot, discards)
                return
        finally:
            if self._discards == discards:
                self._inflight = None
        if saved is False or self._discards != discards:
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

    def _requeue(
        self,
        events: list[tuple[str, dict[str, Any]]],
        changed: bool,
        snapshot: AlertState | None,
        discards: int,
    ) -> None:
        """Keep an unsaved batch for the next flush, in front of any queued since.

        Flushes are serialised, so everything queued meanwhile is newer and
        this batch's copy of the state, from before its first note, is the
        oldest: it replaces the copy a later note took. The newest
        ``_MAX_PENDING`` events are kept. Nothing is kept after a
        ``discard_unsent`` during the save, which already put the oldest
        copy back.
        """
        if self._discards != discards:
            return
        self._pending[:0] = events
        if len(self._pending) > _MAX_PENDING:
            del self._pending[: len(self._pending) - _MAX_PENDING]
        if snapshot is not None:
            self._snapshot = snapshot
        self._changed = self._changed or changed
