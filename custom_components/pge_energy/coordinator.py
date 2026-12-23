from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .alert_manager import AlertManager, alert_reason
from .api import PGEApiClient
from .api_host import resolver_from_client
from .auth import PGEAuthManager
from .backfill import async_retry_failed_ranges, older_retry_day
from .bill_pdf_sync import bill_pdf_summary_at_load
from .billing_models import (
    AccountSnapshot,
    BillingFreshness,
    EnergyTrackerEstimates,
    NetMeteringSnapshot,
    ProgramsSnapshot,
    TodSummarySnapshot,
)
from .billing_statistics import async_refresh_billing_lifetime_totals
from .billing_sync import async_run_billing_sync
from .const import (
    ALERT_REASON_API,
    ALERT_REASON_AUTH,
    ALERT_REASON_IMPORT,
    ALERT_REASON_MFA_UNSUPPORTED,
    ALERT_REASON_PASSWORD_REJECTED,
    BACKFILL_CANCEL_GRACE,
    CATCHUP_RETRY_HOURS,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_CORRECTION_WINDOW,
    CONF_DEVICE_KEY,
    CONF_INCLUDE_BILLING,
    CONF_INCLUDE_COST,
    CONF_REFRESH_CREDENTIAL,
    DEFAULT_CORRECTION_WINDOW,
    DEFAULT_INCLUDE_BILLING,
    DEFAULT_INCLUDE_COST,
    DOMAIN,
    RELOAD_REFRESH_COOLDOWN_SECONDS,
    SYNC_PHASE_CORRECTION,
    SYNC_PHASE_IDLE,
    SYNC_STATUS_BACKFILLING,
    SYNC_STATUS_COMPLETE,
    SYNC_STATUS_FAILED,
    SYNC_STATUS_REFRESHING,
)
from .day_validation import awaiting_publication, clip_hourly_to_local_day, is_invalid_closed_day, validate_hourly_day
from .exceptions import (
    PGEAuthenticationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGEGraphQLError,
    PGELoginConnectionError,
    PGEMfaUnsupportedError,
    PGEPasswordMfaRequiredError,
    PGEPasswordRejectedError,
    PGERateLimitError,
    PGESchemaError,
    PGETokenRejectedError,
)
from .import_transaction import ImportOutcome, async_import_locked
from .issues import async_update_issues
from .models import (
    DataFreshness,
    ImportCheckpoint,
    SyncProgressSnapshot,
    UsageInterval,
    UsageResolution,
    merge_tip_intervals,
    tip_intervals_from_store,
    tip_intervals_to_store,
)
from .options import get_entry_option, resolve_polling_timedelta
from .ptr_events import PtrEventCoordinator
from .statistics import (
    async_import_with_baseline,
    async_migrate_coarse_provenance,
    async_migrate_null_hours,
    async_refresh_lifetime_totals,
    async_repair_suffix_sums,
)
from .store import (
    ImportStoreData,
    async_load_import_state,
    async_save_import_state,
    import_state_backoff_remaining,
    reset_import_progress,
)
from .sync_progress import (
    apply_progress_math,
    failed_only_for_days,
    idle_snapshot,
    snapshot_from_store_fields,
    snapshot_to_store_fields,
)
from .time_util import PGE_TZ, iter_local_days, local_day_bounds, today_local
from .tod_pricing import TodPricingCoordinator

_LOGGER = logging.getLogger(__name__)

# Bound to the running backfill coroutine so orphaned tasks cannot mutate a newer job.
_backfill_run_generation: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "pge_backfill_run_generation", default=None
)


def _format_statistics_import_error(hass: HomeAssistant, exc: BaseException) -> str:
    """Map recorder/executor failures to a sync message operators can act on."""
    raw = str(exc)
    if hass.is_stopping or "cannot schedule new futures after shutdown" in raw:
        return (
            "Statistics import interrupted — Home Assistant (or the recorder) was "
            "shutting down. Wait until HA is fully up, then Refresh again."
        )
    return f"Statistics import failed: {exc}"


# Poll soft-fail messages for a transaction that did not import. The poll
# imports HOURLY rows only, and an hourly import makes no durable checkpoint
# save (fork issues 126 and 134). It also runs with no backfill run generation
# bound (fork issue 178), so DEFERRED here is neither "checkpoint not saved"
# nor a replaced backfill run (fork issue 140): it is a retired coordinator,
# an unload that began after this poll started.
_IMPORT_NOT_RUN_MESSAGES = {
    ImportOutcome.DEFERRED: "correction import deferred: the entry is unloading",
    ImportOutcome.RECOVERY_PENDING: "correction import skipped: retained recovery marker awaiting repair",
    ImportOutcome.RECORD_PENDING: (
        "Statistics import deferred: coarse-total record not built yet (recorder read failed); will retry"
    ),
}


# Per-entry monotonic deadline for the next admitted network refresh.
# Survives coordinator replacement because it is not stored on the instance.
_REFRESH_NEXT_MONOTONIC: dict[str, float] = {}
# Per-entry token of the coordinator that claimed the current window. A
# suppressed refresh is a reload loop only when an earlier coordinator holds
# the claim. The dict keeps the token alive, so an identity check cannot match
# a different coordinator the way a reused ``id()`` could.
_REFRESH_CLAIMER: dict[str, object] = {}
# Per-entry (count, token of the last coordinator counted) of reloads whose
# refresh was suppressed in a row. One reload is not a loop (fork issue 39), so
# the ERROR waits for ``RELOAD_LOOP_ERROR_THRESHOLD`` of them. Module level so
# it survives the reload; reset when a refresh is admitted.
_RELOAD_SUPPRESSIONS: dict[str, tuple[int, object]] = {}
RELOAD_LOOP_ERROR_THRESHOLD = 3


def _monotonic() -> float:
    return time.monotonic()


def refresh_admission_remaining(entry_id: str) -> float:
    """Seconds until this entry may start another network refresh."""
    deadline = _REFRESH_NEXT_MONOTONIC.get(entry_id)
    if deadline is None:
        return 0.0
    return max(0.0, deadline - _monotonic())


def claim_refresh_admission(entry_id: str, claimer: object | None = None) -> bool:
    """Admit one refresh and start the cooldown. False when the window is still open.

    ``claimer`` is the claiming coordinator's token; ``None`` records no owner.
    """
    if refresh_admission_remaining(entry_id) > 0:
        return False
    _REFRESH_NEXT_MONOTONIC[entry_id] = _monotonic() + RELOAD_REFRESH_COOLDOWN_SECONDS
    _RELOAD_SUPPRESSIONS.pop(entry_id, None)
    if claimer is None:
        _REFRESH_CLAIMER.pop(entry_id, None)
    else:
        _REFRESH_CLAIMER[entry_id] = claimer
    return True


def refresh_admission_claimed_by(entry_id: str, claimer: object) -> bool:
    """True when ``claimer`` holds this entry's current refresh window."""
    return _REFRESH_CLAIMER.get(entry_id) is claimer


def note_reload_suppression(entry_id: str, coordinator_token: object) -> int:
    """Count a refresh suppressed by an earlier coordinator's window; return the count.

    Each replacement coordinator counts once, however often it is suppressed.
    """
    count, last = _RELOAD_SUPPRESSIONS.get(entry_id, (0, None))
    if last is not coordinator_token:
        count += 1
        _RELOAD_SUPPRESSIONS[entry_id] = (count, coordinator_token)
    return count


def clear_refresh_admission(entry_id: str | None = None) -> None:
    """Drop admission state for one entry, or every entry on HA shutdown."""
    if entry_id is None:
        _REFRESH_NEXT_MONOTONIC.clear()
        _REFRESH_CLAIMER.clear()
        _RELOAD_SUPPRESSIONS.clear()
        return
    _REFRESH_NEXT_MONOTONIC.pop(entry_id, None)
    _REFRESH_CLAIMER.pop(entry_id, None)
    _RELOAD_SUPPRESSIONS.pop(entry_id, None)


def _parse_store_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _auth_binding(data: Mapping[str, Any]) -> tuple[str | None, str | None]:
    return data.get(CONF_REFRESH_CREDENTIAL), data.get(CONF_DEVICE_KEY)


class PGECoordinator(DataUpdateCoordinator[dict[str, Any]]):
    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        auth_manager: PGEAuthManager,
        client: PGEApiClient,
    ) -> None:
        self.entry = entry
        self._persisted_auth_binding = _auth_binding(entry.data)
        self.auth_manager = auth_manager
        self.client = client
        self.account_key = entry.data.get(CONF_ACCOUNT_KEY) or auth_manager.account_key
        self.account_id = entry.data[CONF_ACCOUNT_ID]
        self.import_lock = asyncio.Lock()
        self.job_lock = asyncio.Lock()
        self._backfill_task: asyncio.Task | None = None
        self._backfill_reserved = False
        self._backfill_generation = 0
        self._last_progress_monotonic: float | None = None
        self._backfill_abort_reason: str | None = None
        self._backfill_abort_clears_targets = False
        self._backfill_abort_generation: int | None = None
        self._orphaned_tasks: set[asyncio.Task] = set()
        self._catchup_retry = False
        self._last_retry_day = ""
        self.last_poll_at: datetime | None = None
        self._import_store = ImportStoreData(account_key=self.account_key)

        correction_window = int(get_entry_option(entry, CONF_CORRECTION_WINDOW, DEFAULT_CORRECTION_WINDOW))
        self.correction_window_days = correction_window
        self.include_cost = bool(get_entry_option(entry, CONF_INCLUDE_COST, DEFAULT_INCLUDE_COST))

        self._checkpoint: ImportCheckpoint = ImportCheckpoint(
            last_imported_start=None,
            last_imported_end=None,
            last_imported_timestamp=datetime.now(UTC),
            correction_window_start=None,
            failed_ranges=[],
        )

        self._newest_interval: datetime | None = None
        self._last_successful_update: datetime | None = None
        self._last_api_error: str | None = None
        self._failed_days_this_poll: list[str] = []
        self._recent_intervals: list[UsageInterval] = []
        self._lifetime_energy_kwh: float | None = None
        self._lifetime_return_kwh: float | None = None
        self._lifetime_cost_usd: float | None = None
        self._lifetime_compensation_usd: float | None = None
        self._latest_temperature_f: float | None = None
        self._backfill_in_progress = False
        self._backfill_oldest: datetime | None = None
        self._backfill_newest: datetime | None = None
        self._refresh_job_active = False
        self._sync_progress = idle_snapshot()
        # Billing / programs state (populated by billing_sync; soft-fail).
        self.account_snapshot: AccountSnapshot | None = None
        self.programs_snapshot: ProgramsSnapshot | None = None
        self.tracker_estimates: EnergyTrackerEstimates | None = None
        self.billing_freshness: BillingFreshness = BillingFreshness()
        self.lifetime_payments_usd: float | None = None
        self.lifetime_billed_usd: float | None = None
        self.bill_pdf_summary: dict[str, Any] = {}
        self.net_metering_snapshot: NetMeteringSnapshot | None = None
        # PGE's Time of Day vs Basic comparison (fork issue 214); last-good.
        self.tod_summary: TodSummarySnapshot | None = None
        # One WARNING per coordinator when PGE rejects the net metering
        # document (HTTP 400); later rejections log at DEBUG (fork issue 34).
        self.net_metering_rejection_logged = False
        # Set for the whole unload, including the gap before a replacement is registered.
        self._retired = False
        self._post_setup_task: asyncio.Task | None = None
        # One post-setup claim covers the first refresh without consuming the window twice.
        self._setup_refresh_claimed = False
        # Identifies this coordinator's claims on the reload breaker.
        self._admission_token = object()
        self._refresh_suppressed = False
        self._initial_refresh_suppressed = False
        # Debounce reauth flows so a flapping Cognito blip does not spam the UI.
        self._reauth_requested = False
        # The password-reject warning is logged once per coordinator.
        self._password_reject_reported = False
        self._password_mfa_reported = False
        # Set at poll start once a token is in hand: the first usage request
        # PGE accepts then ends the auth streak (pull request 227).
        self._auth_recovery_pending = False

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=resolve_polling_timedelta(entry),
        )

        # Time of Day pricing coordinator (transition wake-ups + rate card).
        self.tod = TodPricingCoordinator(hass, entry, self)
        # Peak Time Rebate event coordinator (manual schedule + detection).
        self.ptr = PtrEventCoordinator(hass, entry, self)
        # Operations and account-lifecycle alerts (fork issue 202); the only
        # owner of ``import_store.alert_state`` changes.
        self.alerts = AlertManager(self)
        # Keep a login cooldown in the Store so a restart inside it does not
        # try another password login.
        auth_manager.on_cognito_rate_limited = self.note_cognito_rate_limited
        # Write a password reject to the entry as soon as it is known. The
        # renewal that found it can still fail for another reason, and no
        # other write would follow before a restart.
        auth_manager.on_password_rejected = self.persist_auth_to_entry
        # The same for an MFA challenge to a background password login: a
        # restart must not send the password, and so text the phone, again.
        auth_manager.on_password_mfa_required = self.persist_auth_to_entry

    @property
    def has_retained_state(self) -> bool:
        """True when sensors can keep showing values after a failed poll."""
        return bool(
            self.data is not None
            or self._recent_intervals
            or self._lifetime_energy_kwh is not None
            or self._lifetime_cost_usd is not None
            or self.account_snapshot is not None
            or self.programs_snapshot is not None
            or self.lifetime_payments_usd is not None
            or self.lifetime_billed_usd is not None
            or self._import_store.last_imported_end
            or self._import_store.completed_local_dates
        )

    @property
    def import_store(self) -> ImportStoreData:
        return self._import_store

    @property
    def checkpoint(self) -> ImportCheckpoint:
        return self._checkpoint

    @property
    def freshness(self) -> DataFreshness:
        data_age: float | None = None
        if self._last_successful_update:
            data_age = (datetime.now(UTC) - self._last_successful_update).total_seconds()
        return DataFreshness(
            newest_interval=self._newest_interval,
            last_successful_update=self._last_successful_update,
            last_api_error=self._last_api_error,
            data_age_seconds=data_age,
        )

    @property
    def recent_intervals(self) -> list[UsageInterval]:
        return list(self._recent_intervals)

    @property
    def lifetime_energy_kwh(self) -> float | None:
        return self._lifetime_energy_kwh

    @property
    def lifetime_return_kwh(self) -> float | None:
        return self._lifetime_return_kwh

    @property
    def lifetime_cost_usd(self) -> float | None:
        return self._lifetime_cost_usd

    @property
    def lifetime_compensation_usd(self) -> float | None:
        return self._lifetime_compensation_usd

    @property
    def latest_temperature_f(self) -> float | None:
        return self._latest_temperature_f

    @property
    def backfill_in_progress(self) -> bool:
        return self._backfill_in_progress or self._backfill_reserved

    @property
    def sync_progress(self) -> SyncProgressSnapshot:
        return self._sync_progress

    @property
    def sync_job_in_progress(self) -> bool:
        """True while a manual refresh or history backfill is running."""
        return self._refresh_job_active or self.backfill_in_progress

    def correction_window_first_day(self) -> str:
        """The first Pacific date (ISO) the poll's correction window re-fetches."""
        first = datetime.now(UTC) - timedelta(days=self.correction_window_days)
        return first.astimezone(PGE_TZ).date().isoformat()

    def _split_failed_dates(self) -> tuple[list[str], list[str]]:
        """Unresolved dates in the correction window, and older gaps, each sorted."""
        if not self._import_store.failed_local_dates:
            return [], []
        cutoff = self.correction_window_first_day()
        dates = sorted(self._import_store.unresolved_dates())
        return [iso for iso in dates if iso >= cutoff], [iso for iso in dates if iso < cutoff]

    def day_failure_counts(self) -> tuple[int, int]:
        """Return current correction failures and older gaps, independent of the hourly retry depth."""
        current, historical = self._split_failed_dates()
        return len(current), len(historical)

    @property
    def failed_ranges(self) -> list[tuple[datetime, datetime]]:
        ranges: list[tuple[datetime, datetime]] = []
        for iso in sorted(self._import_store.unresolved_dates()):
            day = date.fromisoformat(iso)
            day_start, day_end = local_day_bounds(day)
            ranges.append((day_start, day_end))
        return ranges

    @property
    def retired(self) -> bool:
        return self._retired

    def bind_post_setup_task(self, task: asyncio.Task | None) -> None:
        self._post_setup_task = task

    def cancel_post_setup_task(self) -> None:
        task = self._post_setup_task
        if task is not None and not task.done():
            task.cancel()

    def retire(self) -> None:
        """Reject token and checkpoint writes from this coordinator.

        Called at the start of unload, before any await, so a task that is
        still between cancellation points cannot update the live entry.

        Alerts noted but not sent yet are taken back first: their state goes
        back to what it was before the notes, so unload's final flush does
        not write a moved baseline or an ``alerted`` flag whose event was
        never sent. The replacement coordinator sees the change again and
        sends it once (fork issue 202).
        """
        self.alerts.discard_unsent()
        self._retired = True
        self._import_store.retired = True

    def unretire(self) -> None:
        """Platform unload failed; this coordinator is still the live one."""
        self._retired = False
        self._import_store.retired = False

    def network_refresh_delay(self) -> tuple[float, bool]:
        """Seconds to wait, and whether the reload breaker is one of the reasons."""
        reload_wait = refresh_admission_remaining(self.entry.entry_id)
        storage_wait = import_state_backoff_remaining(self.entry.entry_id)
        raw_cognito = self.auth_manager.cognito_rate_limit_remaining_seconds()
        cognito_wait = raw_cognito if isinstance(raw_cognito, (int, float)) else 0.0
        return max(reload_wait, storage_wait, cognito_wait), reload_wait > 0

    def claim_network_refresh(self) -> bool:
        """True when this call may perform network work. Starts the cooldown.

        Cognito backoff is not a reason to drop the poll. The post-poll
        interval uses whichever deadline is later, so a short Cognito wait
        cannot pull a multi-hour schedule forward.
        """
        if self._retired:
            return False
        if refresh_admission_remaining(self.entry.entry_id) > 0:
            return False
        if import_state_backoff_remaining(self.entry.entry_id) > 0:
            return False
        return claim_refresh_admission(self.entry.entry_id, self._admission_token)

    def note_refresh_suppressed(self) -> float:
        """Log a suppressed refresh and return how many seconds to wait.

        A refresh suppressed because an earlier coordinator for this entry
        claimed the window means the entry was set up again. One such reload
        logs at DEBUG; the reload-loop ERROR starts at the
        ``RELOAD_LOOP_ERROR_THRESHOLD``-th in a row.
        A later poll of this same coordinator inside its own window (for
        example the refresh asked for when a short backfill ends) is only
        deferred, and logs at DEBUG.

        This does not change ``update_interval``. Post-setup schedules one
        resume from the returned delay. A suppressed poll sets
        ``_refresh_suppressed`` itself so only that poll's finally waits out
        the deadline.
        """
        delay, reload_blocked = self.network_refresh_delay()
        entry_id = str(self.entry.entry_id)
        if reload_blocked and refresh_admission_claimed_by(self.entry.entry_id, self._admission_token):
            _LOGGER.debug(
                "PGE refresh for %s deferred by the reload breaker; next refresh in %.0fs",
                entry_id[:8],
                delay,
            )
        elif reload_blocked:
            if note_reload_suppression(self.entry.entry_id, self._admission_token) >= RELOAD_LOOP_ERROR_THRESHOLD:
                _LOGGER.error(
                    "PGE reload loop detected for %s; next refresh in %.0fs",
                    entry_id[:8],
                    delay,
                )
            else:
                _LOGGER.debug(
                    "PGE refresh for %s deferred after a reload; next refresh in %.0fs",
                    entry_id[:8],
                    delay,
                )
        elif import_state_backoff_remaining(self.entry.entry_id) > 0:
            _LOGGER.warning(
                "PGE import state save still stalled for %s; next refresh in %.0fs",
                entry_id[:8],
                delay,
            )
        self._initial_refresh_suppressed = True
        # The poll sets ``_refresh_suppressed`` itself so its finally can
        # shorten that one retry. Post-setup must not, or the next admitted
        # refresh would inherit the short interval.
        return delay

    def try_reserve_backfill(self) -> bool:
        """Synchronously reserve the backfill job slot (check-and-set)."""
        if self._retired:
            return False
        # A stalled checkpoint write must not start another importer. Reload
        # admission is enforced before post-setup reaches backfill; checking
        # it here would also skip the backfill that belongs to the one
        # admitted setup.
        if import_state_backoff_remaining(self.entry.entry_id) > 0:
            return False
        if self._refresh_job_active or self._backfill_in_progress or self._backfill_reserved:
            return False
        self._backfill_reserved = True
        return True

    def release_backfill_reservation(self) -> None:
        self._backfill_reserved = False

    def note_backfill_activity(self) -> None:
        """Heartbeat used by the stall watchdog (any progress mutation)."""
        self._last_progress_monotonic = time.monotonic()

    def progress_stalled(self, timeout: timedelta) -> bool:
        """True when no progress heartbeat has fired within ``timeout``."""
        if self._last_progress_monotonic is None:
            return False
        return (time.monotonic() - self._last_progress_monotonic) > timeout.total_seconds()

    @property
    def backfill_generation(self) -> int:
        """Monotonic generation for the current backfill ownership token."""
        return self._backfill_generation

    def set_backfill_task(self, task: asyncio.Task | None, *, generation: int | None = None) -> int | None:
        """Attach or clear the backfill task.

        Setting a non-None task bumps the generation and returns it. Clearing is a
        no-op when ``generation`` is stale (orphaned task after hard release).
        """
        if task is not None:
            self._backfill_generation += 1
            self._backfill_task = task
            return self._backfill_generation
        if generation is not None and generation != self._backfill_generation:
            return None
        self._backfill_task = None
        return None

    def bind_backfill_run_generation(self, generation: int) -> contextvars.Token[int | None]:
        """Bind ``generation`` to the current task context for orphan guards."""
        return _backfill_run_generation.set(generation)

    def reset_backfill_run_generation(self, token: contextvars.Token[int | None]) -> None:
        _backfill_run_generation.reset(token)

    def _is_stale_backfill_generation(self) -> bool:
        run_gen = _backfill_run_generation.get()
        return run_gen is not None and run_gen != self._backfill_generation

    def owns_backfill_generation(self, generation: int) -> bool:
        """True while ``generation`` is still the live backfill owner.

        Callers that mutate shared state outside the coordinator (notably the
        ``import_store`` target_* fields) must check this — an orphaned task shares
        the same ``ImportStoreData`` instance as its successor.
        """
        return generation == self._backfill_generation

    def request_backfill_abort(self, reason: str, *, clear_targets: bool) -> None:
        """Cancel the backfill task without awaiting (stall watchdog)."""
        self._backfill_abort_reason = reason
        self._backfill_abort_clears_targets = clear_targets
        # Stamp the owner so an orphan's abort can never be consumed by its successor.
        self._backfill_abort_generation = self._backfill_generation
        task = self._backfill_task
        if task is not None and not task.done():
            task.cancel()

    def consume_backfill_abort(self, generation: int | None = None) -> tuple[str | None, bool]:
        """Take the pending abort reason, but only for the generation it targeted."""
        stale = generation is not None and generation != self._backfill_abort_generation
        reason = None if stale else self._backfill_abort_reason
        clear_targets = False if stale else self._backfill_abort_clears_targets
        self._clear_backfill_abort()
        return reason, clear_targets

    def _clear_backfill_abort(self) -> None:
        self._backfill_abort_reason = None
        self._backfill_abort_clears_targets = False
        self._backfill_abort_generation = None

    def _track_orphan(self, orphan: asyncio.Task | None) -> None:
        """Keep a handle on tasks we gave up on so unload can still cancel them."""
        self._orphaned_tasks = {t for t in self._orphaned_tasks if not t.done()}
        if orphan is not None and not orphan.done():
            self._orphaned_tasks.add(orphan)

    async def force_release_backfill(self, reason: str) -> None:
        """Orphan a non-responsive backfill task and unblock sync_job_in_progress."""
        orphan = self._backfill_task
        self._backfill_generation += 1
        self._backfill_task = None
        self._backfill_in_progress = False
        self._backfill_reserved = False
        # The orphan can no longer act on this abort; do not let a successor see it.
        self._clear_backfill_abort()
        if orphan is not None and not orphan.done():
            _LOGGER.error(
                "Orphaning PGE backfill task that ignored cancellation: %r",
                orphan,
            )
            self._track_orphan(orphan)
        self.fail_sync_job(reason)
        if not self.hass.is_stopping:
            await self.async_persist_sync_progress()

    async def async_cancel_backfill(self) -> None:
        task = self._backfill_task
        if task is not None and not task.done():
            task.cancel()
            done, _pending = await asyncio.wait({task}, timeout=BACKFILL_CANCEL_GRACE)
            if not done:
                _LOGGER.error("Backfill task ignored cancellation; orphaning it")
                self._backfill_generation += 1
                self._track_orphan(task)
        # Orphans from earlier hard releases keep hitting the PGE API and the
        # recorder; unload is the last chance to stop them.
        for orphan in list(self._orphaned_tasks):
            if not orphan.done():
                orphan.cancel()
        self._orphaned_tasks.clear()
        self._clear_backfill_abort()
        self._backfill_task = None
        self._backfill_in_progress = False
        self._backfill_reserved = False
        if self._sync_progress.status == SYNC_STATUS_BACKFILLING:
            self.fail_sync_job("Cancelled")
            if not self.hass.is_stopping:
                await self.async_persist_sync_progress()

    async def async_load_store(self) -> None:
        """Load import checkpoint. Do not repair here — that blocks HA bootstrap."""
        self._import_store = await async_load_import_state(self.hass, self.entry.entry_id)
        if not self._import_store.account_key:
            self._import_store.account_key = self.account_key
        self.net_metering_snapshot = NetMeteringSnapshot.from_dict(self._import_store.net_metering_snapshot)
        self.tod_summary = TodSummarySnapshot.from_dict(self._import_store.tod_summary_snapshot)
        self._hydrate_sensor_snapshots_from_store()
        # The panel's PDF button and the bill sensors' ``pdf_url`` read this;
        # without it they stay empty until the first billing sync after a start.
        self.bill_pdf_summary = bill_pdf_summary_at_load(self.entry, self._import_store)
        if self._import_store.sync_status:
            self._sync_progress = snapshot_from_store_fields(self._import_store)
        # Never restore a live-looking status with no task behind it. Resume re-enters
        # `backfilling` when it actually starts a task; an interrupted manual refresh
        # is never resumed at all, so both would otherwise show as running forever.
        if self._sync_progress.status in (SYNC_STATUS_BACKFILLING, SYNC_STATUS_REFRESHING):
            self.fail_sync_job("Interrupted by restart")
            self._apply_sync_progress_to_store()
        await self.async_refresh_lifetime_totals()
        try:
            payments, billed = await async_refresh_billing_lifetime_totals(self.hass, self.account_key)
            self.lifetime_payments_usd = payments
            self.lifetime_billed_usd = billed
        except Exception as exc:  # noqa: BLE001 - recorder may not be ready at bootstrap
            _LOGGER.debug("Billing lifetime totals unavailable at store load: %s", exc)
        # Seed coordinator.data so the first soft-fail poll has a real retained payload
        # (sensors read in-memory tip/billing fields, not data — but soft-fail copies data).
        if self.data is None and (
            self._recent_intervals
            or self.account_snapshot is not None
            or self.programs_snapshot is not None
            or self.tracker_estimates is not None
        ):
            self.data = self._retained_poll_payload()
            self.data["stale"] = False
        # Home Assistant forgets a non-persistent repair at restart: put back the
        # alert repairs the stored state still calls for (fork issue 202).
        async_update_issues(self)

    def _hydrate_sensor_snapshots_from_store(self) -> None:
        """Restore tip/billing/program fields sensors need after cold boot."""
        store = self._import_store
        tip = tip_intervals_from_store(store.tip_intervals)
        if tip:
            self._recent_intervals = tip
        account = AccountSnapshot.from_dict(store.account_snapshot)
        if account is not None:
            self.account_snapshot = account
        programs = ProgramsSnapshot.from_dict(store.programs_snapshot)
        if programs is not None:
            self.programs_snapshot = programs
        tracker = EnergyTrackerEstimates.from_dict(store.tracker_estimates)
        if tracker is not None:
            self.tracker_estimates = tracker
        newest = _parse_store_dt(store.newest_interval)
        if newest is not None:
            self._newest_interval = newest
        last_ok = _parse_store_dt(store.last_successful_update)
        if last_ok is not None:
            self._last_successful_update = last_ok
        if isinstance(store.api_host, dict):
            resolver_from_client(self.client).restore(store.api_host)
        if store.billing_last_success:
            success = _parse_store_dt(store.billing_last_success)
            self.billing_freshness = BillingFreshness(
                last_success=success,
                last_error=store.billing_last_error,
            )

    def _apply_sensor_snapshots_to_store(self) -> None:
        """Mirror in-memory tip/billing sensor fields onto the import Store."""
        store = self._import_store
        if self._recent_intervals:
            store.tip_intervals = tip_intervals_to_store(self._recent_intervals)
        if self.account_snapshot is not None:
            store.account_snapshot = self.account_snapshot.to_dict()
        if self.programs_snapshot is not None:
            store.programs_snapshot = self.programs_snapshot.to_dict()
        if self.tracker_estimates is not None:
            store.tracker_estimates = self.tracker_estimates.to_dict()
        if self._newest_interval is not None:
            store.newest_interval = self._newest_interval.isoformat()
        if self._last_successful_update is not None:
            store.last_successful_update = self._last_successful_update.isoformat()
        store.api_host = resolver_from_client(self.client).snapshot()

    async def async_persist_sensor_snapshots(self, *, critical: bool = False) -> None:
        """Persist tip/billing snapshots used to keep sensors warm across restarts."""
        if self._retired:
            return
        self._apply_sensor_snapshots_to_store()
        await self.async_save_store(critical=critical)

    async def async_save_store(self, *, critical: bool = True) -> bool | None:
        """Save this coordinator's import Store; the only way production code saves it.

        Refused (False) once unload has retired this coordinator, so a service
        call or task that still holds it cannot overwrite the live entry's
        Store. Otherwise the contract of ``async_save_import_state``: a critical
        save may raise ``TimeoutError``, and False means the save was discarded.
        """
        if self._retired:
            _LOGGER.debug("Import state save refused: coordinator for %s is unloaded", self.entry.entry_id[:8])
            return False
        return await async_save_import_state(self.hass, self.entry.entry_id, self._import_store, critical=critical)

    async def async_start_tod(self) -> None:
        """Start the TOD transition coordinator (period/rate recompute + wake-up)."""
        try:
            await self.tod.async_start()
        except Exception as exc:  # noqa: BLE001 - TOD is soft-fail, never breaks setup
            _LOGGER.warning("TOD coordinator start failed for %s: %s", self.account_key[:8], exc)

    async def async_stop_tod(self) -> None:
        await self.tod.async_stop()

    async def async_start_ptr(self) -> None:
        """Start the PTR event coordinator (window timers + detection state)."""
        try:
            await self.ptr.async_start()
        except Exception as exc:  # noqa: BLE001 - PTR is soft-fail, never breaks setup
            _LOGGER.warning("PTR event coordinator start failed for %s: %s", self.account_key[:8], exc)

    async def async_stop_ptr(self) -> None:
        await self.ptr.async_stop()

    def update_sync_progress(
        self,
        *,
        persist: bool = False,
        notify: bool = True,
        **fields: Any,
    ) -> None:
        """Mutate the sync snapshot, recompute percent/ETA, optionally persist."""
        if self._is_stale_backfill_generation():
            return
        for key, value in fields.items():
            if not hasattr(self._sync_progress, key):
                raise AttributeError(f"Unknown sync progress field: {key}")
            setattr(self._sync_progress, key, value)
        apply_progress_math(self._sync_progress, now_monotonic=time.monotonic())
        self.note_backfill_activity()
        if persist:
            self._apply_sync_progress_to_store()
        if notify:
            self.async_update_listeners()

    def _apply_sync_progress_to_store(self) -> None:
        for key, value in snapshot_to_store_fields(self._sync_progress).items():
            setattr(self._import_store, key, value)
        # Persist wall-clock ISO; keep monotonic only in the in-memory snapshot.
        if self._sync_progress.started_at is None:
            self._import_store.sync_started_at = None
        elif isinstance(self._import_store.sync_started_at, str) and self._import_store.sync_started_at:
            pass  # preserve first stamp for this job
        else:
            self._import_store.sync_started_at = datetime.now(UTC).isoformat()
        self._import_store.api_host = resolver_from_client(self.client).snapshot()

    async def async_persist_sync_progress(self) -> None:
        if self._retired or self._is_stale_backfill_generation():
            return
        self._apply_sync_progress_to_store()
        if self._sync_progress.status in (SYNC_STATUS_COMPLETE, SYNC_STATUS_FAILED):
            # Terminal states are fail-closed: a suppressed timeout here would
            # leave the previous in-progress status on disk while the job
            # reports done — the next boot could misreport the outcome.
            await self.async_save_store()
            return
        await self.async_save_store(critical=False)

    def begin_sync_job(
        self,
        *,
        status: str,
        phase: str,
        total: int,
        message: str = "",
    ) -> None:
        """Initialize snapshot for a new manual refresh or backfill job."""
        self._import_store.sync_started_at = None
        self.note_backfill_activity()
        self.update_sync_progress(
            status=status,
            phase=phase,
            done=0,
            total=max(0, int(total)),
            percent=0,
            started_at=time.monotonic(),
            eta_seconds=None,
            message=message,
            error=None,
            persist=True,
            notify=True,
        )

    def complete_sync_job(self, *, message: str = "Done") -> None:
        self._refresh_job_active = False
        self.update_sync_progress(
            status=SYNC_STATUS_COMPLETE,
            phase=SYNC_PHASE_IDLE,
            done=self._sync_progress.total,
            percent=100,
            eta_seconds=0.0,
            message=message,
            error=None,
            persist=True,
        )

    def fail_sync_job(self, error: str) -> None:
        self._refresh_job_active = False
        self.update_sync_progress(
            status=SYNC_STATUS_FAILED,
            phase=SYNC_PHASE_IDLE,
            error=error,
            message=self._sync_progress.message or "Failed",
            persist=True,
        )

    def reset_sync_job_idle(self) -> None:
        self._refresh_job_active = False
        self._sync_progress = idle_snapshot()
        self._apply_sync_progress_to_store()
        self.async_update_listeners()

    async def async_start_refresh_job(self) -> None:
        """Start a manual correction-window refresh with progress tracking."""
        if self.sync_job_in_progress:
            raise UpdateFailed("A sync job is already in progress")
        now = datetime.now(UTC)
        window_start = now - timedelta(days=self.correction_window_days)
        days = list(iter_local_days(window_start, now))
        self._refresh_job_active = True
        self.begin_sync_job(
            status=SYNC_STATUS_REFRESHING,
            phase=SYNC_PHASE_CORRECTION,
            total=len(days),
            message=f"Correction 0/{len(days)}",
        )
        await self.async_persist_sync_progress()
        # Background task so import paths waiting on the recorder never deadlock on it.
        self.hass.async_create_background_task(
            self.async_request_refresh(),
            name=f"{DOMAIN}_manual_refresh_{self.entry.entry_id[:8]}",
            eager_start=False,
        )

    async def async_refresh_lifetime_totals(self) -> None:
        """Refresh cumulative energy/cost/temperature from recorder for sensors."""
        try:
            energy, cost, temp, returned, compensation = await async_refresh_lifetime_totals(
                self.hass, self.account_key
            )
        except Exception as exc:
            _LOGGER.debug("Lifetime totals refresh skipped: %s", exc)
            return
        self._lifetime_energy_kwh = energy
        self._lifetime_cost_usd = cost
        self._latest_temperature_f = temp
        self._lifetime_return_kwh = returned
        self._lifetime_compensation_usd = compensation

    async def async_repair_dirty_if_needed(self) -> None:
        """Rebuild statistic sums after an interrupted import.

        Must run *after* config-entry setup completes. Awaiting recorder
        ``async_block_till_done`` during ``async_setup_entry`` deadlocks bootstrap
        (HA waits for the entry; the entry waits for the recorder queue).
        """
        if not self._import_store.dirty_from:
            return
        try:
            async with self.import_lock:
                # Re-read under the lock: the pre-lock check above may have
                # waited behind another importer's or repair's transaction,
                # which can replace the marker with a newer failed boundary.
                # Repairing the stale suffix and then unconditionally clearing
                # would erase that newer recovery boundary — repair and clear
                # must target exactly the marker observed under the lock.
                current = self._import_store.dirty_from
                if not current:
                    return
                dirty = datetime.fromisoformat(current)
                _LOGGER.warning("Repairing dirty_from=%s after interrupted import", current)
                await async_repair_suffix_sums(
                    self.hass,
                    self.account_key,
                    dirty,
                    account_id=self.account_id,
                )
                # Clear the marker and land the cleared state inside the same
                # import_lock transaction: releasing between repair and the
                # clear-save would let a queued importer durably save its own
                # new marker, and this caller's older snapshot could then land
                # afterward and erase it. Holding the lock keeps every waiting
                # importer behind the full repair → clear → persist sequence.
                self._import_store.dirty_from = None
                try:
                    saved = await self.async_save_store()
                except TimeoutError:
                    # Best-effort containment: slow storage must not turn a
                    # successful repair into a coordinator update failure.
                    # The parked write may still land; until then disk keeps
                    # the old boundary — restore the in-memory marker so
                    # memory matches disk and boot re-repairs harmlessly.
                    _LOGGER.warning(
                        "dirty_from clear-save timed out after repair; marker restored for boot/correction retry"
                    )
                    self._import_store.dirty_from = dirty.isoformat()
                    return
                if saved is False:
                    # Discarded: an unload retired this coordinator.
                    return
        except Exception as exc:
            _LOGGER.error("dirty_from repair failed: %s", exc)
            return

    async def async_migrate_coarse_provenance_if_needed(self) -> None:
        """Build the Store record of parked DAILY/MONTHLY totals once.

        Reads the recorder only. Days that look damaged by the old size rule are
        marked incomplete so the next history sync downloads them again.
        """
        if self._import_store.coarse_provenance_migration_done:
            return
        async with self.import_lock:
            await self.async_coarse_record_ready_locked()

    async def async_coarse_record_ready_locked(self) -> bool:
        """True when the record of parked totals is built; caller holds import_lock.

        An import that reconciles coarse totals must not run before the
        migration has succeeded: with an empty record, partial hours of a
        day that holds a DAILY total would be written on top of it, and the
        mixed day could no longer be recognized. So each import calls this
        right before it writes and defers when it returns False; a failed
        migration (recorder read) is retried here. Never raises.
        """
        if self._import_store.coarse_provenance_migration_done:
            return True
        try:
            return await async_migrate_coarse_provenance(
                self.hass,
                self.account_key,
                self._import_store,
                include_cost=self.include_cost,
                save_store=self.async_save_store,
            )
        except Exception as exc:
            _LOGGER.error("Coarse-total record migration failed: %s", exc)
            return False

    async def async_migrate_null_hours_if_needed(self) -> None:
        """Build the null-hour record of days completed before it existed, once (fork issue 170).

        Reads the recorder only. Setup runs it after the coarse-total
        migration, but it does not depend on that record.
        """
        if self._import_store.null_hours_migration_done:
            return
        async with self.import_lock:
            await self.async_null_hours_ready_locked()

    async def async_null_hours_ready_locked(self) -> bool:
        """True when the null-hour record of older days is built; caller holds import_lock.

        An import with DAILY or MONTHLY rows must not run before it: a day
        completed hourly before the record existed would take a DAILY total
        and lose its real hours. A checkpoint reset must not run before it
        either: the reset clears ``completed_local_dates``, the migration's
        only input. A failed migration (recorder read) is retried here.
        All-HOURLY imports do not call this. Never raises.
        """
        if self._import_store.null_hours_migration_done:
            return True
        try:
            return await async_migrate_null_hours(
                self.hass,
                self.account_key,
                self._import_store,
                save_store=self.async_save_store,
            )
        except Exception as exc:
            _LOGGER.error("Null-hour record migration failed: %s", exc)
            return False

    async def async_reset_checkpoint(self) -> None:
        async with self.job_lock:
            if self.backfill_in_progress:
                raise UpdateFailed("Cannot reset checkpoint while backfill is running")
            # Hold the backfill reservation for the full reset: the reserve
            # path does not take job_lock, so a new backfill could otherwise
            # start during the slow reset write. Released in finally.
            self._backfill_reserved = True
            try:
                # Reset vs import transactions: correction polling and failed-range
                # retries hold import_lock across their marker→import→clear
                # transaction. Taking it here (job_lock → import_lock ordering;
                # nothing acquires job_lock while holding import_lock) guarantees
                # this reset cannot erase a durable dirty_from mid-import.
                async with self.import_lock:
                    # Both one-time records read ``completed_local_dates``,
                    # which the reset clears: build them first, and refuse the
                    # reset while either cannot be built, because cleared days
                    # are never read again. The coarse-total migration takes a
                    # lone midnight value for a DAILY total only on a completed
                    # day; unrecorded, partial hours imported later land on top
                    # of it. The null-hour migration reads completed days only
                    # (fork issue 170); without it, the backfill after the
                    # reset would zero their hours with DAILY totals.
                    if not await self.async_coarse_record_ready_locked():
                        raise UpdateFailed(
                            "Import checkpoint not reset: the record of stored DAILY and MONTHLY totals could not "
                            "be built (recorder read failed). Try again later."
                        )
                    if not await self.async_null_hours_ready_locked():
                        raise UpdateFailed(
                            "Import checkpoint not reset: the null-hour record of days stored before this "
                            "version could not be built (recorder read failed). Try again later."
                        )
                    # In place, on the one live object (fork issue 87): only
                    # usage import progress is forgotten. The coarse record,
                    # bill PDF index, PTR state, snapshots and the rest stay,
                    # and every holder of the object sees the reset at once.
                    reset_import_progress(self._import_store)
                    self._last_retry_day = ""
                    self._catchup_retry = False
                    self._checkpoint = ImportCheckpoint(
                        last_imported_start=None,
                        last_imported_end=None,
                        last_imported_timestamp=datetime.now(UTC),
                        correction_window_start=None,
                        failed_ranges=[],
                    )
                    if not self._refresh_job_active:
                        self._sync_progress = idle_snapshot()
                    self.async_update_listeners()
                    await self.async_save_store()
            finally:
                self.release_backfill_reservation()

    def persist_auth_to_entry(self) -> None:
        if self._retired:
            return
        if self.auth_manager.auth_mode != "credential":
            return
        saved = self.entry.data
        if _auth_binding(saved) != self._persisted_auth_binding:
            # A credential flow saved a new session before unloading this coordinator.
            # Do not mix this manager's bearer or rotating credentials with it.
            return
        merged = {**saved, **self.auth_manager.persistable_auth_data()}
        if merged == saved:
            return
        # Token fields live in entry data. The update listener reloads only when
        # options change, so this write does not schedule another setup.
        self.hass.config_entries.async_update_entry(self.entry, data=merged)
        self._persisted_auth_binding = _auth_binding(merged)

    def note_cognito_rate_limited(self, until: datetime) -> None:
        """Record a login cooldown (Cognito or PGE API) in the Store; the save runs in the background.

        Called from inside the login path, so it never raises and never waits.
        """
        if self._retired:
            return
        self._import_store.cognito_rate_limit_until = until.isoformat()
        save = self._async_save_cognito_rate_limit()
        try:
            self.hass.async_create_background_task(
                save,
                name=f"{DOMAIN}_cognito_cooldown_save_{self.entry.entry_id[:8]}",
                eager_start=False,
            )
        except Exception as exc:  # noqa: BLE001 - e.g. Home Assistant shutting down
            save.close()
            _LOGGER.debug("PGE login cooldown save not scheduled: %s", exc)

    async def _async_save_cognito_rate_limit(self) -> None:
        if self._retired:
            return
        try:
            await self.async_save_store(critical=False)
        except Exception as exc:  # noqa: BLE001 - losing it costs at most one login after a restart
            _LOGGER.debug("PGE login cooldown save failed: %s", exc)

    def restore_cognito_rate_limit(self) -> None:
        """Re-apply a login cooldown saved before a restart, when it is still running."""
        until = _parse_store_dt(self._import_store.cognito_rate_limit_until)
        if until is None or until.tzinfo is None:
            self._import_store.cognito_rate_limit_until = None
            return
        if self.auth_manager.restore_cognito_rate_limit_until(until):
            _LOGGER.info("PGE login cooldown restored until %s", until.isoformat())
            return
        self._import_store.cognito_rate_limit_until = None

    async def async_get_usage_with_auth_retry(
        self,
        start: datetime,
        end: datetime,
        *,
        resolution: UsageResolution = UsageResolution.HOURLY,
    ):
        """Fetch usage with proactive renewal and one forced 401 renew+retry.

        Keeps the surrounding sync/backfill job running across mid-request
        token expiry by renewing under the auth lock and retrying once.
        """
        sent_token = await self.auth_manager.ensure_valid_token()
        self.persist_auth_to_entry()
        try:
            return await self.client.get_usage(resolution, start, end, self.account_key)
        except (PGECaptchaUnsupportedError, PGEMfaUnsupportedError):
            raise
        except PGEAuthenticationError:
            if self.auth_manager.auth_mode != "credential":
                raise
            await self.auth_manager.force_renew(rejected_token=sent_token)
            self.persist_auth_to_entry()
            return await self.client.get_usage(resolution, start, end, self.account_key)

    async def async_get_monthly_usage_with_auth_retry(
        self,
        start: datetime,
        end: datetime,
    ):
        """Monthly paged fetch with the same renew+retry semantics as hourly."""
        sent_token = await self.auth_manager.ensure_valid_token()
        self.persist_auth_to_entry()
        try:
            return await self.client.get_monthly_usage_paged(start, end, self.account_key)
        except (PGECaptchaUnsupportedError, PGEMfaUnsupportedError):
            raise
        except PGEAuthenticationError:
            if self.auth_manager.auth_mode != "credential":
                raise
            await self.auth_manager.force_renew(rejected_token=sent_token)
            self.persist_auth_to_entry()
            return await self.client.get_monthly_usage_paged(start, end, self.account_key)

    # Backward-compatible private name used by older tests/callers.
    async def _async_get_usage_with_auth_retry(self, start: datetime, end: datetime):
        return await self.async_get_usage_with_auth_retry(start, end)

    def _refresh_update_interval(self) -> None:
        """Recompute next poll delay (hour/day units realign to sync_local_time)."""
        self.update_interval = resolve_polling_timedelta(self.entry)

    def _retained_poll_payload(self) -> dict[str, Any]:
        """Coordinator payload that keeps listeners on last-known values."""
        if isinstance(self.data, dict):
            retained = dict(self.data)
            retained["intervals"] = list(self._recent_intervals)
            retained["failed_days"] = list(self._failed_days_this_poll)
            retained["stale"] = True
            return retained
        return {
            "intervals": list(self._recent_intervals),
            "total_kwh": None,
            "total_cost": None,
            "is_tod": None,
            "acct_type": None,
            "failed_days": list(self._failed_days_this_poll),
            "stale": True,
        }

    def _request_reauth(self, reason: str = ALERT_REASON_AUTH) -> None:
        """Ask HA to show Update credentials once; never wipe downloaded history.

        Every call counts for the auth alert streak, before the latch: the
        latch stays set while the password is rejected, and the streak counts
        each poll that still needs new credentials (once per poll; fork issue
        202, ``alert_manager``).
        """
        self.alerts.note_auth_failed(reason)
        if self._reauth_requested:
            return
        self._reauth_requested = True
        # Home Assistant's own path: it takes the entry's reauth lock, skips a
        # second flow while one is open, and creates the repair issue.
        self.entry.async_start_reauth(self.hass)

    async def async_note_retry_auth_error(self, exc: PGEAuthenticationError) -> None:
        """A manual retry is not a poll, but a revoked session still needs the user's attention."""
        if isinstance(exc, PGECaptchaUnsupportedError):
            self._last_api_error = self._captcha_failure_message(exc)
            return
        self._last_api_error = self._auth_failure_message(exc)
        if not isinstance(exc, PGETokenRejectedError):
            self._request_reauth(alert_reason(exc, auth_failed=True))
            await self._async_flush_alerts()

    async def _async_soft_fail_poll(
        self,
        message: str,
        *,
        tracking: bool,
        auth_failed: bool = False,
        hard_exc: BaseException | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Record a poll error without destroying already-downloaded state.

        When retained usage/billing/history exists, return the previous payload
        so entities stay available. Only raise when there is nothing to show yet
        (first setup) or MFA permanently blocks the account.

        CAPTCHA passes auth_failed=False. A device challenge stops this attempt
        but is not evidence the stored password is wrong, so it must not open
        a credential reauth flow or clear one that is already pending.

        Every call counts one failed poll for the usage alert streak (fork
        issue 202). ``reason`` is the alert category when there is no
        exception to classify, or when the exception's class would name the
        wrong one (a statistics error is ``import``); never the message text.
        """
        self.alerts.note_poll_failed(hard_exc, auth_failed=auth_failed, reason=reason)
        self._last_api_error = message
        if tracking:
            self.fail_sync_job(message)
            try:
                await self.async_persist_sync_progress()
            except TimeoutError:
                # Slow storage must not defeat the soft-fail path: contain the
                # terminal-write timeout and still return retained data. The
                # parked in-flight save keeps running and lands via the next
                # durable checkpoint write.
                _LOGGER.warning(
                    "PGE terminal sync-status save timed out during soft-fail: %s",
                    message,
                )
        if auth_failed:
            self._request_reauth(alert_reason(hard_exc, auth_failed=True))
        if self.has_retained_state:
            _LOGGER.error(
                "PGE poll failed (%s) — keeping previously downloaded data; will retry",
                message,
            )
            return self._retained_poll_payload()
        if auth_failed:
            raise ConfigEntryAuthFailed(message) from hard_exc
        raise UpdateFailed(message) from hard_exc

    @staticmethod
    def _auth_failure_message(exc: BaseException) -> str:
        """Safe cause plus class. Integration-authored messages only; no traceback."""
        reason = str(exc).strip() or type(exc).__name__
        return f"Authentication failed: {reason} [{type(exc).__name__}]"

    @staticmethod
    def _captcha_failure_message(exc: BaseException) -> str:
        reason = str(exc).strip() or type(exc).__name__
        return (
            "Automated login cannot complete this CAPTCHA/device challenge; "
            "re-entering the same password will not resolve it. "
            f"{reason} [{type(exc).__name__}]"
        )

    def _note_password_rejected(self) -> None:
        """Tell the user once that PGE refused the stored password.

        Polls keep working on the refresh credential, so nothing else would
        surface the problem until that credential expires too. The reauth
        latch stays set while the reject is remembered, so this opens one
        prompt, not one per poll.
        """
        if not self._password_reject_reported:
            self._password_reject_reported = True
            _LOGGER.warning(
                "PGE rejected the stored password for entry %s. Polls continue on the "
                "refresh credential and the password is not sent again. Enter the "
                "current password in the reauthentication prompt or in Configure > "
                "Update credentials",
                str(self.entry.entry_id)[:8],
            )
        self._request_reauth(ALERT_REASON_PASSWORD_REJECTED)

    def _note_auth_accepted(self) -> None:
        """PGE accepted a usage request of this poll: end the auth streak.

        Not while the password is rejected or PGE asks for a code: either can
        be learned after the poll started (a renewal later in the poll, or
        another entry of the login meeting the challenge), and the request
        then went out on the refresh credential, which needs no new sign-in.
        """
        self._auth_recovery_pending = False
        if self.auth_manager.password_rejected or self.auth_manager.password_mfa_required:
            return
        self._reauth_requested = False
        self.alerts.note_auth_recovered()

    def _warn_password_mfa_required(self) -> None:
        if self._password_mfa_reported:
            return
        self._password_mfa_reported = True
        if self.auth_manager.password_mfa_taken_over:
            _LOGGER.warning(
                "PGE asked another entry of the same PGE login for a verification code at a background "
                "login, so entry %s no longer sends its stored password either (no further text is sent); "
                "polls continue on the refresh credential while it works. Sign in again in the "
                "reauthentication prompt or in Configure > Update credentials, with the code PGE texts you",
                str(self.entry.entry_id)[:8],
            )
            return
        _LOGGER.warning(
            "PGE asked for a verification code when entry %s logged in with the stored password. "
            "The password is not sent by a background login again, so no further text is sent; "
            "polls continue on the refresh credential while it works. Sign in again in the "
            "reauthentication prompt or in Configure > Update credentials, with the code PGE texts you",
            str(self.entry.entry_id)[:8],
        )

    def _note_password_mfa_required(self) -> None:
        """Tell the user once that PGE turned on MFA for this account; one reauth prompt, not one per poll."""
        self._warn_password_mfa_required()
        self._request_reauth(ALERT_REASON_MFA_UNSUPPORTED)

    async def _async_soft_fail_password_mfa_required(
        self,
        exc: PGEPasswordMfaRequiredError,
        *,
        tracking: bool,
    ) -> dict[str, Any]:
        """Soft-fail a poll whose login met an MFA challenge (or has no credential left after one).

        Fail closed: no retry and no other login in this poll, because each
        password login texts the phone. The auth manager already stopped
        sending the password and wrote that to the entry; the write is
        repeated here, as for a password reject. Retained data stays.
        """
        self.persist_auth_to_entry()
        self._warn_password_mfa_required()
        return await self._async_soft_fail_poll(
            self._auth_failure_message(exc),
            tracking=tracking,
            auth_failed=True,
            hard_exc=exc,
        )

    def _note_mfa_unsupported(self, exc: PGEMfaUnsupportedError) -> None:
        """Count an MFA block for both alert streaks; the caller then raises.

        MFA never reaches ``_request_reauth`` or ``_async_soft_fail_poll``:
        ``ConfigEntryAuthFailed`` makes Home Assistant open its reauth flow.
        """
        self.alerts.note_auth_failed(ALERT_REASON_MFA_UNSUPPORTED)
        self.alerts.note_poll_failed(exc)

    async def _async_soft_fail_password_rejected(
        self,
        exc: PGEPasswordRejectedError,
        *,
        tracking: bool,
    ) -> dict[str, Any]:
        """Soft-fail a poll whose renewal had no usable credential left.

        The auth manager already stopped sending the password and wrote that
        to the entry when it learned of the reject. The write is repeated
        here because it costs nothing when the entry already says so, and a
        restart must never send the rejected password once more.
        """
        self.persist_auth_to_entry()
        return await self._async_soft_fail_poll(
            self._auth_failure_message(exc),
            tracking=tracking,
            auth_failed=True,
            hard_exc=exc,
        )

    async def _async_soft_fail_token_rejected(
        self,
        exc: PGETokenRejectedError,
        *,
        tracking: bool,
    ) -> dict[str, Any]:
        """Soft-fail a poll that the login budget stopped.

        PGE rejected a token it had just issued, or logins are paused after
        several such rejections. The login itself worked, so the stored
        password is not the problem and the user is not asked for it.
        """
        return await self._async_soft_fail_poll(
            self._auth_failure_message(exc),
            tracking=tracking,
            auth_failed=False,
            hard_exc=exc,
        )

    def _apply_post_poll_update_interval(self) -> None:
        """Prefer configured schedule, catch-up, or login cooldown — whichever is later."""
        cognito_remaining = self.auth_manager.cognito_rate_limit_remaining_seconds()
        if self._catchup_retry and not self._refresh_job_active:
            base = timedelta(hours=CATCHUP_RETRY_HOURS)
            _LOGGER.info(
                "Yesterday hourly incomplete after scheduled poll — next catch-up in %s hour(s)",
                CATCHUP_RETRY_HOURS,
            )
        else:
            self._refresh_update_interval()
            base = self.update_interval or timedelta(0)
        if cognito_remaining > 0:
            cooldown = timedelta(seconds=cognito_remaining)
            if cooldown > base:
                self.update_interval = cooldown
                base = cooldown
                # A login cooldown, set by Cognito or by the PGE API (fork
                # issues 113 and 125). The stored cooldown does not keep which
                # one, so this line names neither; the WARNING that started it
                # did (fork issue 204).
                _LOGGER.info(
                    "Deferring next PGE poll for the login cooldown (%.0fs)",
                    cognito_remaining,
                )
        elif self._catchup_retry and not self._refresh_job_active:
            self.update_interval = base
        # Reload admission and a stalled import-state write wait out their
        # deadlines too. The later of those and the schedule above wins.
        extra = max(
            refresh_admission_remaining(self.entry.entry_id),
            import_state_backoff_remaining(self.entry.entry_id),
        )
        if extra > 0 and timedelta(seconds=extra) > base:
            self.update_interval = timedelta(seconds=extra)

    async def _async_update_data(self) -> dict[str, Any]:
        # A poll is never part of a backfill run, however it was scheduled: the
        # debouncer and the interval timer copy the context of whoever armed
        # them (fork issue 178). Unbinding also keeps a refresh awaited from
        # inside a run from taking the run's own stale-generation guards.
        run_token = _backfill_run_generation.set(None)
        try:
            return await self._async_poll_usage()
        finally:
            try:
                _backfill_run_generation.reset(run_token)
                if self._refresh_suppressed:
                    # This poll was the deferred retry. Come back at the deadline
                    # instead of waiting out the full schedule. A successful poll
                    # below restores the longer interval, so this does not stick.
                    delay, _reload_blocked = self.network_refresh_delay()
                    if delay > 0:
                        self.update_interval = timedelta(seconds=delay)
                    self._refresh_suppressed = False
                else:
                    self._apply_post_poll_update_interval()
            finally:
                # Save, then send, what this poll noted for the alerts (fork
                # issue 202). In a ``finally`` so it runs for every outcome, the
                # ConfigEntryAuthFailed raise included; it cannot change the
                # poll's result or exception.
                await self._async_flush_alerts()

    async def _async_flush_alerts(self) -> None:
        """``alerts.async_flush`` for the poll's ``finally``; never raises but cancellation.

        ``async_flush`` already contains its own failures. This guard keeps a
        defect in it from replacing the poll's result or exception.
        """
        try:
            await self.alerts.async_flush()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - alerts must never change a poll's outcome
            _LOGGER.debug("PGE alert flush after poll failed: %s", type(err).__name__)

    async def _async_poll_usage(self) -> dict[str, Any]:
        if self._retired:
            return self._retained_poll_payload()
        # Recover a dead backfill before admission. Suppression must not leave
        # the stuck flag in place for the whole cooldown.
        if (
            self._backfill_task is not None
            and self._backfill_task.done()
            and (self._backfill_in_progress or self._sync_progress.status == SYNC_STATUS_BACKFILLING)
        ):
            _LOGGER.warning("PGE backfill task finished outside the normal path; releasing stuck state")
            await self.force_release_backfill("Backfill task terminated unexpectedly")
            return self._retained_poll_payload()
        if self._setup_refresh_claimed:
            self._setup_refresh_claimed = False
            self._initial_refresh_suppressed = False
        elif not self.claim_network_refresh():
            self.note_refresh_suppressed()
            self._refresh_suppressed = True
            return self._retained_poll_payload()
        else:
            self._initial_refresh_suppressed = False

        # Correction-window polls still run during history backfill. Skipping them
        # froze latest_available_interval for hours while hourly backfill walked
        # oldest days first. Fetch is lock-free; import_lock serializes recorder
        # writes with backfill chunks (never hass.async_block_till_done).
        tracking = self._refresh_job_active
        backfill_running = self._backfill_in_progress or self._backfill_reserved
        self._auth_recovery_pending = False
        try:
            # Short-lived bearer: an entry with a stored password logs in at the
            # start of each poll unless backfill already holds a live token
            # (avoid extra Cognito load). An entry that signed in with an SMS
            # code reuses its bearer until it is due (``password_mode``).
            force_login = (
                self.auth_manager.auth_mode == "credential" and self.auth_manager.password_mode and not backfill_running
            )
            await self.auth_manager.ensure_valid_token(force=force_login)
            self.persist_auth_to_entry()
            if self.auth_manager.password_rejected:
                # This token came from the refresh credential. Keep the reauth
                # latch set, or every poll would open a new prompt.
                self._note_password_rejected()
            elif self.auth_manager.password_mfa_required:
                # The same: the token came from the refresh credential, and the
                # password is not sent while PGE asks for a code.
                self._note_password_mfa_required()
            else:
                # A token in hand, from a login or kept from before, does not
                # show that PGE accepts it: a renewed token can be rejected
                # again. Only a usage request PGE accepts ends the auth streak;
                # until then a reauth prompt stays and no auth_recovered goes out.
                self._auth_recovery_pending = True
            # Renewals during correction and the final historical retry use the same failure policy as sign-in.
            return await self._async_collect_usage(tracking=tracking)
        except PGEPasswordMfaRequiredError as exc:
            return await self._async_soft_fail_password_mfa_required(exc, tracking=tracking)
        except PGEMfaUnsupportedError as exc:
            # MFA is unsupported permanently — surface reauth/setup failure.
            self._note_mfa_unsupported(exc)
            if tracking:
                self.fail_sync_job(str(exc))
                await self.async_persist_sync_progress()
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except PGECaptchaUnsupportedError as exc:
            # Challenge blocks authenticated progress. It does not prove the
            # password is wrong, so keep history and do not prompt for it.
            return await self._async_soft_fail_poll(
                self._captcha_failure_message(exc),
                tracking=tracking,
                auth_failed=False,
                hard_exc=exc,
            )
        except PGERateLimitError as exc:
            # Login rate limit (Cognito or PGE API) or its cooldown — retain sensors, no reauth.
            return await self._async_soft_fail_poll(
                f"{exc.service} rate limited: {exc}" if exc.service else f"Rate limited: {exc}",
                tracking=tracking,
                auth_failed=False,
                hard_exc=exc,
            )
        except PGEPasswordRejectedError as exc:
            return await self._async_soft_fail_password_rejected(exc, tracking=tracking)
        except PGETokenRejectedError as exc:
            return await self._async_soft_fail_token_rejected(exc, tracking=tracking)
        except PGEAuthenticationError as exc:
            return await self._async_soft_fail_poll(
                self._auth_failure_message(exc),
                tracking=tracking,
                auth_failed=True,
                hard_exc=exc,
            )
        except PGEConnectionError as exc:
            # DNS/TLS blips during Cognito/Apigee renew must not blank the panel.
            return await self._async_soft_fail_poll(
                str(exc),
                tracking=tracking,
                hard_exc=exc,
            )

    async def _async_collect_usage(self, *, tracking: bool) -> dict[str, Any]:
        now = datetime.now(UTC)
        window_start = now - timedelta(days=self.correction_window_days)
        # Always re-fetch the full correction window so backfilled days still
        # receive estimated→actual / cost corrections (DoD #7).
        days = list(iter_local_days(window_start, now))
        if tracking:
            self.update_sync_progress(
                phase=SYNC_PHASE_CORRECTION,
                total=len(days),
                done=0,
                message=f"Correction 0/{len(days)}",
            )
            await self.async_persist_sync_progress()

        all_intervals: list[UsageInterval] = []
        total_kwh = None
        total_cost = None
        is_tod = None
        acct_type = None
        failed_days: list[str] = []
        verified_days: list[str] = []
        days_finished = 0

        for day in days:
            day_start, day_end = local_day_bounds(day)
            request_end = day_end - timedelta(milliseconds=1)
            iso = day.isoformat()
            try:
                response = await self.async_get_usage_with_auth_retry(day_start, request_end)
            except PGELoginConnectionError:
                # Not a failure of this day. Stop before another request tries to log in again.
                raise
            except (PGEConnectionError, PGEGraphQLError, PGESchemaError) as exc:
                self._last_api_error = str(exc)
                failed_days.append(iso)
                self._import_store.record_failure(iso)
                await self.async_save_store(critical=False)
                days_finished += 1
                if tracking:
                    self.update_sync_progress(
                        done=days_finished,
                        message=f"Correction {days_finished}/{len(days)}",
                        error=str(exc),
                    )
                    await self.async_persist_sync_progress()
                continue

            if self._auth_recovery_pending:
                # PGE accepted a request sent with the bearer kept from the entry.
                self._note_auth_accepted()
            clipped = clip_hourly_to_local_day(day, response.intervals)
            ok_complete, reason = validate_hourly_day(day, clipped, clip_boundary=False)
            if is_invalid_closed_day(ok_complete, reason):
                # Do NOT skip import: overnight polls often see gap/empty before PGE
                # finishes publishing. Skipping left stale daily midnight lumps and
                # blocked repair because the day stayed in completed_local_dates.
                waiting = awaiting_publication(day, reason)
                if not waiting:
                    self._last_api_error = f"{iso}:{reason}"
                    failed_days.append(iso)
                self._import_store.record_failure(iso, awaiting=waiting)
                if iso in self._import_store.completed_local_dates:
                    self._import_store.completed_local_dates.remove(iso)
                if clipped:
                    all_intervals.extend(clipped)
                await self.async_save_store(critical=False)
                days_finished += 1
                if tracking:
                    self.update_sync_progress(
                        done=days_finished,
                        message=f"Correction {days_finished}/{len(days)}",
                        error=None if waiting else f"{iso}:{reason}",
                    )
                    await self.async_persist_sync_progress()
                continue

            if clipped:
                all_intervals.extend(clipped)
            if ok_complete:
                verified_days.append(iso)
            if response.total_kwh is not None:
                total_kwh = response.total_kwh
            if response.total_cost is not None:
                total_cost = response.total_cost
            if response.is_tod is not None:
                is_tod = response.is_tod
            if response.acct_type is not None:
                acct_type = response.acct_type

            days_finished += 1
            if tracking:
                self.update_sync_progress(
                    done=days_finished,
                    message=f"Correction {days_finished}/{len(days)}",
                )
                await self.async_persist_sync_progress()

        # Merge successful days into the retained tip — never replace wholesale so a
        # failed newer day keeps its last-known intervals across memory + Store.
        if all_intervals:
            self._recent_intervals = merge_tip_intervals(self._recent_intervals, all_intervals)

        if all_intervals:
            newest = max(iv.end for iv in all_intervals)
            if self._newest_interval is None or newest > self._newest_interval:
                self._newest_interval = newest

            # Persist tip before recorder import so a soft-fail still survives
            # restart. Enqueued: an hourly import makes no durable save of its own.
            self._apply_sensor_snapshots_to_store()
            await self.async_save_store(critical=False)
            attempt = await async_import_locked(
                self.hass,
                self.entry.entry_id,
                self,
                all_intervals,
                include_cost=self.include_cost,
                import_statistics=async_import_with_baseline,
                complete_days=verified_days,
            )
            if attempt.error is not None:
                # FATAL: the days stay incomplete and the next poll imports
                # them again; an hourly import set no marker to repair.
                return await self._async_soft_fail_poll(
                    _format_statistics_import_error(self.hass, attempt.error),
                    tracking=tracking,
                    hard_exc=attempt.error,
                    reason=ALERT_REASON_IMPORT,
                )
            if attempt.result is None:
                if attempt.outcome is ImportOutcome.RECOVERY_PENDING:
                    await self.async_repair_dirty_if_needed()
                # Nothing was written and no day is marked complete; the tip
                # merged above keeps the sensors current. The next poll retries.
                err = _IMPORT_NOT_RUN_MESSAGES[attempt.outcome]
                self._last_api_error = err
                return await self._async_soft_fail_poll(err, tracking=tracking, reason=ALERT_REASON_IMPORT)
            for iso in attempt.result.cost_failed_days:
                if iso not in failed_days:
                    failed_days.append(iso)
                if iso in verified_days:
                    verified_days.remove(iso)
            try:
                await self.async_refresh_lifetime_totals()
            except Exception as exc:
                err = _format_statistics_import_error(self.hass, exc)
                return await self._async_soft_fail_poll(
                    err,
                    tracking=tracking,
                    hard_exc=exc,
                    reason=ALERT_REASON_IMPORT,
                )
            self.update_checkpoint(
                min(iv.start for iv in all_intervals),
                max(iv.end for iv in all_intervals),
            )

        # Billing / programs after a usable usage result (soft-fail; never
        # breaks the usage poll). Skip when every correction day failed so an
        # outage does not waste billing GraphQL calls.
        if all_intervals or not failed_days:
            await async_run_billing_sync(self.hass, self)

        # An old gap is not a current poll failure. A rejected session or throttle still stops the poll.
        # Do not consult a historical billing error when billing is disabled.
        billing_failed = self.billing_freshness.last_error and get_entry_option(
            self.entry, CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING
        )
        if all_intervals and not failed_days and not billing_failed and not self.retired:
            retry = older_retry_day(self, days[0], days[-1], self._last_retry_day)
            if retry is not None:
                self._last_retry_day = retry
                await async_retry_failed_ranges(self.hass, self, only_day=retry)
                if retry not in self._import_store.failed_local_dates:
                    await self.async_refresh_lifetime_totals()

        self._failed_days_this_poll = list(failed_days)
        if failed_days and not all_intervals:
            return await self._async_soft_fail_poll(
                f"API error on {failed_days[0]}: {self._last_api_error}",
                tracking=tracking,
                reason=ALERT_REASON_API,
            )

        # Every path from here reaches the poll's final return. Stamp the check
        # before the job is marked done, so the panel gets one message with the
        # new status and the new poll time, and redraws its charts once.
        if not self.retired:
            self.last_poll_at = datetime.now(UTC)
        if failed_days:
            # Partial success: keep structured failures, do not claim clean poll.
            self._last_api_error = f"failed_days={','.join(failed_days)}"
            if tracking:
                self.fail_sync_job(self._last_api_error)
                await self.async_persist_sync_progress()
        else:
            self._last_api_error = None
            if self._import_store.pending_publication is None:
                self._last_successful_update = now
            if tracking:
                self.complete_sync_job(message="Refresh done")
                await self.async_persist_sync_progress()
            else:
                await self.async_clear_resolved_day_errors()

        # Keep tip/billing sensor fields warm across HA restarts / failed boot polls.
        await self.async_persist_sensor_snapshots(critical=False)

        # Scheduled catch-up: keep polling until yesterday's hourly validates.
        yesterday_iso = (today_local() - timedelta(days=1)).isoformat()
        self._catchup_retry = yesterday_iso in failed_days or (
            yesterday_iso in {d.isoformat() for d in days} and yesterday_iso not in verified_days
        )

        # The only return of a poll that ran and was not a soft-fail, a
        # partial one with failed days included: it ends the usage alert
        # streak (fork issue 202).
        self.alerts.note_poll_succeeded()
        return {
            "intervals": all_intervals,
            "total_kwh": total_kwh,
            "total_cost": total_cost,
            "is_tod": is_tod,
            "acct_type": acct_type,
            "failed_days": failed_days,
        }

    async def async_settle_retry_day_errors(self) -> None:
        """After a manual retry: report the current failures it left, as a poll does, or clear the resolved ones.

        A retry that left a day failed (a recorder failure on a day PGE now
        serves whole, say) must not leave a ``complete`` status with no error.
        A login or API error recorded meanwhile, a running job, and another
        job's own failure are kept as they are.
        """
        current, _ = self._split_failed_dates()
        if not current:
            await self.async_clear_resolved_day_errors()
            return
        if self._last_api_error and not self._last_api_error.startswith("failed_days="):
            return
        self._last_api_error = f"failed_days={','.join(current)}"
        status = self._sync_progress.status
        if status in (SYNC_STATUS_BACKFILLING, SYNC_STATUS_REFRESHING):
            return
        if status == SYNC_STATUS_FAILED and not failed_only_for_days(self._sync_progress):
            return
        self.update_sync_progress(message="Retry done")
        self.fail_sync_job(self._last_api_error)
        await self.async_persist_sync_progress()

    async def async_clear_resolved_day_errors(self) -> None:
        """A retry can repair a failed correction, but must not dismiss an unrelated job or login error."""
        current, historical = self.day_failure_counts()
        if current:
            return
        if (self._last_api_error or "").startswith("failed_days="):
            self._last_api_error = None
        if not failed_only_for_days(self._sync_progress):
            return
        if historical and not self._listed_failed_days_resolved():
            # A job that failed on dates now outside the window stays failed
            # while they are (``history_only`` on the panel).
            return
        self.complete_sync_job(message="Refresh done")
        await self.async_persist_sync_progress()

    def _listed_failed_days_resolved(self) -> bool:
        """True when the job's ``failed_days=`` error names only dates that are no longer failing.

        A poll or a manual retry that failed on a current date names it; once a
        later poll repaired it, older gaps elsewhere are no reason to keep
        that job failed. A backfill summary names no dates.
        """
        error = self._sync_progress.error or ""
        if not error.startswith("failed_days="):
            return False
        listed = {iso for iso in error.removeprefix("failed_days=").split(",") if iso}
        return bool(listed) and not listed & self._import_store.unresolved_dates()

    def update_checkpoint(
        self,
        imported_start: datetime,
        imported_end: datetime,
    ) -> None:
        self._checkpoint = ImportCheckpoint(
            last_imported_start=imported_start,
            last_imported_end=imported_end,
            last_imported_timestamp=datetime.now(UTC),
            correction_window_start=imported_start,
            failed_ranges=list(self._checkpoint.failed_ranges),
        )

    def add_failed_range(self, start: datetime, end: datetime) -> None:
        iso = start.astimezone(UTC).date().isoformat()
        self._import_store.record_failure(iso)

    def set_backfill_state(
        self,
        in_progress: bool,
        oldest: datetime | None = None,
        newest: datetime | None = None,
        *,
        generation: int | None = None,
    ) -> None:
        if generation is not None:
            if generation != self._backfill_generation:
                return
        elif self._is_stale_backfill_generation():
            return
        self._backfill_in_progress = in_progress
        if not in_progress:
            self._backfill_reserved = False
        self._backfill_oldest = oldest
        self._backfill_newest = newest


type PGEConfigEntry = ConfigEntry[PGECoordinator]


def loaded_coordinators(hass: HomeAssistant) -> dict[str, PGECoordinator]:
    """Return the coordinator of every loaded PGE entry, keyed by entry id.

    Only an entry in the LOADED state counts. An entry that is being set up,
    unloading, failed, or not loaded is left out, so a service call,
    websocket command, or bill PDF request cannot reach a retired coordinator
    or one left on ``runtime_data`` by a failed setup.
    """
    coordinators: dict[str, PGECoordinator] = {}
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        coordinator = getattr(entry, "runtime_data", None)
        if isinstance(coordinator, PGECoordinator):
            coordinators[entry.entry_id] = coordinator
    return coordinators


def loaded_coordinator(hass: HomeAssistant, entry_id: str) -> PGECoordinator | None:
    """Return the coordinator of one loaded PGE entry, or None."""
    return loaded_coordinators(hass).get(entry_id)
