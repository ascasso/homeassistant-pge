from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .alert_state import AlertState
from .bill_pdf_models import BillPdfIndexEntry
from .billing_statements import load_statement_periods
from .const import (
    COARSE_TIER_DAILY,
    COARSE_TIER_MONTHLY,
    DOMAIN,
    IMPORT_STATE_SAVE_DEBOUNCE_SECONDS,
    IMPORT_STATE_SAVE_TIMEOUT,
)
from .time_util import today_local

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 2
STORAGE_KEY = f"{DOMAIN}.import_state"

# One Store per entry.
_STORES: dict[str, ImportStateStore] = {}

# Per-entry write coordination.
_SAVE_STATES: dict[str, _SaveState] = {}

# A bound save of one coordinator's Store (``PGECoordinator.async_save_store``).
# Modules other than the coordinator receive this instead of saving a Store
# object themselves.
SaveStore = Callable[..., Awaitable[bool | None]]


@dataclass
class _SaveState:
    """Per-entry write coordination.

    Every disk write is a task that holds ``lock`` for the whole
    ``Store.async_save``, so writes never overlap and land in order. A caller
    waits for that task behind ``asyncio.shield``: a timeout leaves the write
    running and holding the lock, and the next write waits behind it.
    """

    # The store object to persist. A write serializes it when it starts,
    # never earlier, so each write carries the newest state.
    data: ImportStoreData | None = None
    # A retired object that unload's final flush may still write once.
    retiring: ImportStoreData | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The write task holding ``lock``, and one that has not taken it yet.
    # Every save in the meantime shares the waiting one.
    running: asyncio.Task | None = None
    queued: asyncio.Task | None = None
    # A write that outlived a caller's timeout, and until when callers fail
    # at once instead of opening another timeout window behind it.
    stalled: asyncio.Task | None = None
    stalled_until: float | None = None
    # Debounce timer of background saves.
    timer: asyncio.Task | None = None
    # Digest of the payload on disk (sans ``last_commit``); None when unknown.
    last_written_hash: str | None = None
    # Set by ``discard_store_cache`` while a write is still running; any later
    # save or load claims the state back.
    draining: bool = False


class ImportStateStore(Store):
    """HA Store with v1 → v2 migration for bill PDF index fields."""

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict[str, Any],
    ) -> dict[str, Any]:
        if old_major_version < STORAGE_VERSION:
            migrated = dict(old_data)
            migrated.setdefault("bill_pdf_index", {})
            migrated.setdefault("bill_pdf_last_success", None)
            migrated.setdefault("bill_pdf_last_error", None)
            migrated["schema_version"] = STORAGE_VERSION
            return migrated
        return old_data


def _load_coarse_dates(raw: Any) -> dict[str, str]:
    """Keep only well-formed record entries; an unknown tier is not a total."""
    if not isinstance(raw, dict):
        return {}
    return {str(day): str(tier) for day, tier in raw.items() if str(tier) in (COARSE_TIER_DAILY, COARSE_TIER_MONTHLY)}


def _load_null_hours(raw: Any) -> dict[str, list[str]]:
    """Keep only well-formed entries; a missing or malformed field loads empty."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for day, starts in raw.items():
        if not isinstance(starts, list):
            continue
        kept = sorted({str(start) for start in starts if isinstance(start, str)})
        if kept:
            out[str(day)] = kept
    return out


@dataclass
class ImportStoreData:
    """Versioned per-entry import/backfill state."""

    schema_version: int = STORAGE_VERSION
    account_key: str = ""
    target_start: str | None = None
    target_end: str | None = None
    completed_local_dates: list[str] = field(default_factory=list)
    failed_local_dates: list[str] = field(default_factory=list)
    pending_publication_date: str | None = None
    dirty_from: str | None = None
    last_commit: str | None = None
    last_imported_start: str | None = None
    last_imported_end: str | None = None
    # Last-known manual sync / backfill progress (optional; for sensors across reloads).
    sync_status: str | None = None
    sync_phase: str | None = None
    sync_done: int | None = None
    sync_total: int | None = None
    sync_percent: int | None = None
    # Wall-clock ISO when the job started (monotonic values are process-local).
    sync_started_at: str | float | None = None
    sync_eta_seconds: float | None = None
    sync_message: str | None = None
    sync_error: str | None = None
    # Billing / payment ledger import checkpoint (optional; survives reloads).
    billing_history_offset: int = 0
    billing_history_total: int | None = None
    billing_history_complete: bool = False
    # Consecutive ledger runs that ended on an empty page before the reported
    # total (fork issue 73); bounds the retries when PGE overstates the total.
    billing_history_empty_runs: int = 0
    billing_last_success: str | None = None
    billing_failed_pages: list[str] = field(default_factory=list)
    billing_last_error: str | None = None
    # One-time clear of entity statistics for monetary mean sensors that no
    # longer carry a state_class (stops STATE_CLASS_REMOVED_ISSUE repairs).
    billing_mirror_cleanup_done: bool = False
    # One-time clear of bill avg temperature entity statistics (stops recorder
    # "Blocked attempt to insert duplicated statistic rows" after the series
    # became external-only).
    bill_avg_temp_mirror_cleanup_done: bool = False
    # One-time split of signed fine-grained consumption/cost into
    # return/compensation series for net-metered accounts.
    signed_usage_split_migration_done: bool = False
    # Pacific local dates (ISO) whose local-midnight row holds a DAILY or
    # MONTHLY total ("daily" / "monthly"), one map per series because a DAILY
    # row can carry kWh without an amount. Totals share the hourly series with
    # real hourly values, and this record is how they are told apart. Written
    # ahead of the import that parks a total, cleared when a complete hourly
    # day replaces it. It describes the recorder rows, not import progress.
    coarse_kwh_dates: dict[str, str] = field(default_factory=dict)
    coarse_cost_dates: dict[str, str] = field(default_factory=dict)
    # One-time build of the two maps above from the stored rows.
    coarse_provenance_migration_done: bool = False
    # Pacific local date (ISO) -> sorted UTC ISO starts of the hours PGE
    # returned with a null kWh when the day was last imported as a complete
    # HOURLY day (fork issue 170). Those hours have no recorder row, and this
    # is how a stored day missing only them still counts as complete hourly
    # detail, so a later DAILY total is rejected. Only days with null hours
    # are listed; the next complete hourly import of a day replaces its entry.
    # Like the coarse record it describes the recorder rows, not progress.
    hourly_null_hours: dict[str, list[str]] = field(default_factory=dict)
    # One-time build of ``hourly_null_hours`` from the stored rows of days a
    # version before the field completed hourly (fork issue 170). Kept by a
    # checkpoint reset, like the record itself. True on a new object: a Store
    # this version creates (no file yet) has no completed day, and every day
    # it completes later goes through the record, so there is nothing to
    # migrate. A saved Store without the key (an older version's) loads False.
    null_hours_migration_done: bool = True
    # Bill PDF index (bill identities, retained files, failed download attempts).
    bill_pdf_index: dict[str, BillPdfIndexEntry] = field(default_factory=dict)
    bill_pdf_last_success: str | None = None
    bill_pdf_last_error: str | None = None
    # One-time removal of the bill PDF parser's 17 entities and 18 external
    # statistics after 0.13 dropped the parser (fork issue 51).
    bill_pdf_parse_cleanup_done: bool = False
    # Last-good net-metering statement fields (diagnostic strings until UAT).
    net_metering_snapshot: dict[str, Any] | None = None
    # ``rate_compare_snapshot`` was removed with the ``getRateCompare`` call
    # (fork issue 34); an older Store's key is ignored and dropped on the next save.
    # Last-good PGE Time of Day vs Basic comparison (``getAccountDetails``
    # ``timeOfDayInfo``, fork issue 214), ``TodSummarySnapshot.to_dict()``. A
    # null summary PGE answered is stored as such; a failed request keeps it.
    tod_summary_snapshot: dict[str, Any] | None = None
    # Last-good tip/billing sensor snapshots so cold-boot soft-fail does not
    # leave entities at ``unknown`` when history/checkpoints alone exist.
    account_snapshot: dict[str, Any] | None = None
    programs_snapshot: dict[str, Any] | None = None
    tracker_estimates: dict[str, Any] | None = None
    # Start and end (UTC ISO) of the newest statements, newest start first,
    # from the account snapshot's bill and the payment history's BILL rows
    # (fork issue 189). The panel's Last cycle preset is the statement before
    # the current one. Kept by a checkpoint reset: it is billing data, not
    # usage import progress. Missing on older stores until the next billing sync.
    billing_statements: list[dict[str, str]] = field(default_factory=list)
    # Start (ISO, as the snapshot's bill has it) of the current statement for
    # which a payment-history walk from the top was decided True by
    # ``billing_statements.PreviousStatementScan``: the first BILL-typed row
    # below that statement's own rows had valid dates (the list holds the
    # statement directly before it), or the walk reached the end of a history
    # whose total PGE reported (PGE lists none). Fork issue 189,
    # ``billing_statements.previous_statement_known``. Kept by a checkpoint
    # reset like the list. None on older stores until such a walk runs.
    billing_statements_known_for: str | None = None
    tip_intervals: list[dict[str, Any]] = field(default_factory=list)
    last_successful_update: str | None = None
    newest_interval: str | None = None
    # Sticky API host and cooldown clocks. No tokens. Missing on older stores.
    api_host: dict[str, Any] | None = None
    # End of a Cognito login cooldown (UTC ISO), so a restart inside it does
    # not try another password login. Missing on older stores.
    cognito_rate_limit_until: str | None = None
    # Peak Time Rebate manual schedule + detection state (additive, no schema bump).
    ptr_scheduled_event: dict[str, Any] | None = None
    ptr_seen_event_dates: list[str] = field(default_factory=list)
    ptr_detected_event: dict[str, Any] | None = None
    # Distinguishes "detection has never run" from "ran when history was empty".
    ptr_detection_initialized: bool = False
    # Alert dedupe flags, failure streaks and lifecycle baselines (fork issue
    # 202; only ``alert_manager.AlertManager`` changes it). Kept by a
    # checkpoint reset: it is not usage import progress, and a reset must not
    # send ``new_bill`` again or reopen a streak. Missing on older stores,
    # which load the default (no baseline, no streak); no schema bump.
    alert_state: AlertState = field(default_factory=AlertState)

    # Not a field: never saved, and False on every loaded object. The one
    # coordinator that owns this object sets it on unload (``retire``) and
    # clears it when the unload fails. The store discards every save of a
    # retired object, including a write queued before the unload (debounce
    # timer, a save behind a stalled write) or waiting for the per-entry lock.
    # Unload's own final flush is the one exception (``retiring=``).
    retired = False

    def record_failure(self, iso: str, *, awaiting: bool = False) -> None:
        """Keep a pending day retryable, but never hide a subsequent fetch or recorder failure."""
        if iso not in self.failed_local_dates:
            self.failed_local_dates.append(iso)
        if awaiting:
            self.pending_publication_date = iso
        elif self.pending_publication_date == iso:
            self.pending_publication_date = None

    @property
    def pending_publication(self) -> str | None:
        """A completed day or a day that aged past yesterday is no longer waiting."""
        iso = self.pending_publication_date
        if iso and iso in self.failed_local_dates and iso == (today_local() - timedelta(days=1)).isoformat():
            return iso
        return None

    def unresolved_dates(self) -> set[str]:
        pending = self.pending_publication
        return {iso for iso in self.failed_local_dates if isinstance(iso, str) and iso != pending}

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["bill_pdf_index"] = {k: v.to_dict() for k, v in self.bill_pdf_index.items()}
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ImportStoreData:
        if not data:
            return cls()
        started_raw = data.get("sync_started_at")
        tip_raw = data.get("tip_intervals")
        return cls(
            schema_version=int(data.get("schema_version", STORAGE_VERSION)),
            account_key=str(data.get("account_key", "")),
            target_start=data.get("target_start"),
            target_end=data.get("target_end"),
            completed_local_dates=list(data.get("completed_local_dates") or []),
            failed_local_dates=list(data.get("failed_local_dates") or []),
            pending_publication_date=data.get("pending_publication_date"),
            dirty_from=data.get("dirty_from"),
            last_commit=data.get("last_commit"),
            last_imported_start=data.get("last_imported_start"),
            last_imported_end=data.get("last_imported_end"),
            sync_status=data.get("sync_status"),
            sync_phase=data.get("sync_phase"),
            sync_done=int(data["sync_done"]) if data.get("sync_done") is not None else None,
            sync_total=int(data["sync_total"]) if data.get("sync_total") is not None else None,
            sync_percent=(int(data["sync_percent"]) if data.get("sync_percent") is not None else None),
            sync_started_at=started_raw,
            sync_eta_seconds=(float(data["sync_eta_seconds"]) if data.get("sync_eta_seconds") is not None else None),
            sync_message=data.get("sync_message"),
            sync_error=data.get("sync_error"),
            billing_history_offset=int(data.get("billing_history_offset", 0) or 0),
            billing_history_total=(
                int(data["billing_history_total"]) if data.get("billing_history_total") is not None else None
            ),
            billing_history_complete=bool(data.get("billing_history_complete", False)),
            billing_history_empty_runs=int(data.get("billing_history_empty_runs", 0) or 0),
            billing_last_success=data.get("billing_last_success"),
            billing_failed_pages=list(data.get("billing_failed_pages") or []),
            billing_last_error=data.get("billing_last_error"),
            billing_mirror_cleanup_done=bool(data.get("billing_mirror_cleanup_done", False)),
            bill_avg_temp_mirror_cleanup_done=bool(data.get("bill_avg_temp_mirror_cleanup_done", False)),
            signed_usage_split_migration_done=bool(data.get("signed_usage_split_migration_done", False)),
            coarse_kwh_dates=_load_coarse_dates(data.get("coarse_kwh_dates")),
            coarse_cost_dates=_load_coarse_dates(data.get("coarse_cost_dates")),
            coarse_provenance_migration_done=bool(data.get("coarse_provenance_migration_done", False)),
            hourly_null_hours=_load_null_hours(data.get("hourly_null_hours")),
            null_hours_migration_done=bool(data.get("null_hours_migration_done", False)),
            bill_pdf_index=_load_bill_pdf_index(data),
            bill_pdf_last_success=data.get("bill_pdf_last_success"),
            bill_pdf_last_error=data.get("bill_pdf_last_error"),
            bill_pdf_parse_cleanup_done=bool(data.get("bill_pdf_parse_cleanup_done", False)),
            net_metering_snapshot=_load_dict_snapshot(data, "net_metering_snapshot"),
            tod_summary_snapshot=_load_dict_snapshot(data, "tod_summary_snapshot"),
            account_snapshot=_load_dict_snapshot(data, "account_snapshot"),
            programs_snapshot=_load_dict_snapshot(data, "programs_snapshot"),
            tracker_estimates=_load_dict_snapshot(data, "tracker_estimates"),
            billing_statements=load_statement_periods(data.get("billing_statements")),
            billing_statements_known_for=(
                data["billing_statements_known_for"]
                if isinstance(data.get("billing_statements_known_for"), str)
                else None
            ),
            tip_intervals=list(tip_raw) if isinstance(tip_raw, list) else [],
            last_successful_update=data.get("last_successful_update"),
            newest_interval=data.get("newest_interval"),
            api_host=_load_dict_snapshot(data, "api_host"),
            cognito_rate_limit_until=(
                data.get("cognito_rate_limit_until") if isinstance(data.get("cognito_rate_limit_until"), str) else None
            ),
            ptr_scheduled_event=_load_dict_snapshot(data, "ptr_scheduled_event"),
            ptr_seen_event_dates=list(data.get("ptr_seen_event_dates") or []),
            ptr_detected_event=_load_dict_snapshot(data, "ptr_detected_event"),
            ptr_detection_initialized=_load_ptr_detection_initialized(data),
            alert_state=AlertState.from_dict(data.get("alert_state")),
        )


def _load_bill_pdf_index(data: dict[str, Any]) -> dict[str, BillPdfIndexEntry]:
    raw = data.get("bill_pdf_index") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): BillPdfIndexEntry.from_dict(v) for k, v in raw.items()}


def _load_ptr_detection_initialized(data: dict[str, Any]) -> bool:
    """Older stores omit the flag. A non-empty seen list means detection already ran."""
    raw = data.get("ptr_detection_initialized")
    if raw is None:
        return bool(data.get("ptr_seen_event_dates"))
    return bool(raw)


def _load_dict_snapshot(data: dict[str, Any], key: str) -> dict[str, Any] | None:
    raw = data.get(key)
    if not raw or not isinstance(raw, dict):
        return None
    return dict(raw)


# Usage import progress: what ``reset_import_checkpoint`` clears (fork issue
# 87). Every other field survives a reset: the coarse record and the null-hour
# record (both describe recorder rows, fork issue 170) with their migration
# flags, bill PDF index,
# Peak Time Rebate state, alert state, one-time clean-up flags, auth cooldown,
# API host, last-good snapshots and billing paging do not describe usage
# progress.
IMPORT_PROGRESS_FIELDS: tuple[str, ...] = (
    "target_start",
    "target_end",
    "completed_local_dates",
    "failed_local_dates",
    "pending_publication_date",
    "dirty_from",
    "last_commit",
    "last_imported_start",
    "last_imported_end",
    "sync_status",
    "sync_phase",
    "sync_done",
    "sync_total",
    "sync_percent",
    "sync_started_at",
    "sync_eta_seconds",
    "sync_message",
    "sync_error",
)


def reset_import_progress(data: ImportStoreData) -> None:
    """Return the import-progress fields of ``data`` to their defaults, in place."""
    fresh = ImportStoreData()
    for name in IMPORT_PROGRESS_FIELDS:
        setattr(data, name, getattr(fresh, name))


def _store_for_entry(hass: HomeAssistant, entry_id: str) -> ImportStateStore:
    store = _STORES.get(entry_id)
    if store is None or store.hass is not hass:
        store = ImportStateStore(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry_id}")
        _STORES[entry_id] = store
    return store


def _save_state(entry_id: str) -> _SaveState:
    state = _SAVE_STATES.get(entry_id)
    if state is None:
        state = _SaveState()
        _SAVE_STATES[entry_id] = state
    # Any load or save of the entry claims it back from drain-only status.
    state.draining = False
    return state


def _pending_write(state: _SaveState) -> asyncio.Task | None:
    """The newest write task that has not finished; every older one is done first."""
    for task in (state.queued, state.running):
        if task is not None and not task.done():
            return task
    return None


def discard_store_cache(entry_id: str) -> None:
    """Drop the cached Store on unload so removed entries do not pin a hass ref.

    A write still running keeps the per-entry coordination registered until
    it finishes, so a prompt reload orders its writes and its load behind it.
    """
    _STORES.pop(entry_id, None)
    state = _SAVE_STATES.get(entry_id)
    if state is None:
        return
    if state.timer is not None and not state.timer.done():
        state.timer.cancel()
    pending = _pending_write(state)
    if pending is None:
        _SAVE_STATES.pop(entry_id, None)
        return
    state.draining = True

    def _release(_task: asyncio.Task) -> None:
        # A reload that saved or loaded meanwhile claimed the state.
        if state.draining and _SAVE_STATES.get(entry_id) is state and _pending_write(state) is None:
            _SAVE_STATES.pop(entry_id, None)

    pending.add_done_callback(_release)


async def async_remove_import_state(hass: HomeAssistant, entry_id: str) -> bool:
    """Delete the entry's import-state file when the entry is removed.

    Runs after unload, so the coordinator is retired and no new save can land.
    A write still running finishes first: the file is deleted under the same
    per-entry lock, so that write cannot bring the file back. A write still
    queued finds nothing to write. True when the file is gone; False when a
    stalled write held the lock past one timeout window or the delete failed,
    and the file stays.
    """
    state = _SAVE_STATES.get(entry_id)
    if state is not None:
        if state.timer is not None and not state.timer.done():
            state.timer.cancel()
        state.data = None
        state.retiring = None
        try:
            await asyncio.wait_for(state.lock.acquire(), timeout=IMPORT_STATE_SAVE_TIMEOUT)
        except TimeoutError:
            _LOGGER.warning("PGE import state write still in flight; left the file of removed entry %s", entry_id[:8])
            return False
    try:
        await _store_for_entry(hass, entry_id).async_remove()
    except Exception as exc:  # noqa: BLE001 - removal of the entry must still succeed
        _LOGGER.warning("Could not delete the import state of removed entry %s: %s", entry_id[:8], exc)
        return False
    finally:
        _STORES.pop(entry_id, None)
        if state is not None:
            state.lock.release()
            if _SAVE_STATES.get(entry_id) is state and _pending_write(state) is None:
                _SAVE_STATES.pop(entry_id, None)
    return True


def import_state_backoff_remaining(entry_id: str) -> float:
    """Seconds automatic poll/backfill should wait before touching a stalled write."""
    state = _SAVE_STATES.get(entry_id)
    if state is None:
        return 0.0
    return _stall_remaining(state)


def _stall_remaining(state: _SaveState) -> float:
    stalled = state.stalled
    if stalled is None or stalled.done() or state.stalled_until is None:
        return 0.0
    return max(0.0, state.stalled_until - time.monotonic())


def _mark_stalled(state: _SaveState, waited: asyncio.Task | None) -> None:
    """The write holding the lock outlived a caller's window."""
    stuck = state.running or waited
    if stuck is not None and not stuck.done():
        state.stalled = stuck
        state.stalled_until = time.monotonic() + IMPORT_STATE_SAVE_TIMEOUT


def _payload_digest(payload: dict[str, Any]) -> str:
    # ``last_commit`` is excluded so an unchanged payload dedupes even though a
    # prior write stamped it onto the shared dataclass.
    payload = {k: v for k, v in payload.items() if k != "last_commit"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _log_write_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (err := task.exception()) is not None:
        _LOGGER.warning("PGE import state save failed: %s", type(err).__name__)


def _request_write(hass: HomeAssistant, entry_id: str, state: _SaveState) -> asyncio.Task:
    """The write that will persist ``state.data``: the waiting one, or a new one."""
    if state.queued is not None and not state.queued.done():
        return state.queued
    # A plain task, not a Home Assistant background task: cancelling it would
    # release the lock while the executor is still writing.
    task = asyncio.get_running_loop().create_task(_async_write(hass, entry_id, state))
    task.add_done_callback(_log_write_failure)
    state.queued = task
    return task


async def _async_write(hass: HomeAssistant, entry_id: str, state: _SaveState) -> bool:
    """Write ``state.data`` as it is now. True: written or unchanged; False: retired."""
    async with state.lock:
        me = asyncio.current_task()
        if state.queued is me:
            state.queued = None
        state.running = me
        try:
            data = state.data
            if data is None:
                return True
            if data.retired:
                if data is not state.retiring:
                    _LOGGER.info("Discarding import state save from a retired coordinator for %s", entry_id[:8])
                    return False
                state.retiring = None
            payload = data.to_dict()
            digest = _payload_digest(payload)
            if digest == state.last_written_hash:
                return True
            now_iso = datetime.now(UTC).isoformat()
            data.last_commit = now_iso
            payload["last_commit"] = now_iso
            state.last_written_hash = None
            await _store_for_entry(hass, entry_id).async_save(payload)
            state.last_written_hash = digest
            return True
        finally:
            state.running = None


async def _async_wait_write(hass: HomeAssistant, entry_id: str, state: _SaveState) -> bool:
    """Request a write of ``state.data`` and wait for it, at most one timeout window.

    Raises ``TimeoutError`` at once while a known stall lasts, or after the
    window. Either way the write stays queued and lands what the object holds
    once the stalled write finishes.
    """
    task = _request_write(hass, entry_id, state)
    if _stall_remaining(state) > 0:
        _LOGGER.warning("PGE import state save still in flight for %s; deferring newer write", entry_id[:8])
        raise TimeoutError("PGE import state save still in flight")
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=IMPORT_STATE_SAVE_TIMEOUT)
    except TimeoutError:
        _mark_stalled(state, task)
        _LOGGER.warning("PGE import state save timed out for %s", entry_id[:8])
        raise


async def _async_debounced_save(hass: HomeAssistant, entry_id: str, state: _SaveState) -> None:
    """Sleep out the debounce window, then queue one write of the newest state."""
    await asyncio.sleep(IMPORT_STATE_SAVE_DEBOUNCE_SECONDS)
    if state.data is not None and not state.data.retired:
        _request_write(hass, entry_id, state)


async def async_flush_import_state(
    hass: HomeAssistant,
    entry_id: str,
    *,
    data: ImportStoreData | None = None,
    retiring: ImportStoreData | None = None,
) -> bool:
    """Persist the entry's store object now, cancelling a pending debounce.

    True when the state is on disk (written, or unchanged), False when the
    object belongs to a retired coordinator. Raises ``TimeoutError`` as
    ``_async_wait_write`` does.
    ``retiring`` is for unload only. Unload retires its coordinator's store
    object before its first await, which rejects every later save of that
    object. Unload's own final flush names the object here so the pending
    coalesced save still lands. It applies only when the cached flush target
    is that same object; saves from the retired coordinator's late tasks stay
    rejected.
    """
    if data is not None and data.retired:
        _LOGGER.info("Discarding import state save from a retired coordinator for %s", entry_id[:8])
        return False
    state = _save_state(entry_id)
    if data is not None:
        state.data = data
    target = state.data
    if target is None:
        return True
    if target.retired:
        if retiring is None or target is not retiring:
            return False
        state.retiring = target
    if state.timer is not None and not state.timer.done():
        state.timer.cancel()
    return await _async_wait_write(hass, entry_id, state)


async def async_load_import_state(hass: HomeAssistant, entry_id: str) -> ImportStoreData:
    """Read the entry's store, after any write still running; same timeout rules."""
    state = _save_state(entry_id)
    if _stall_remaining(state) > 0:
        _LOGGER.warning("PGE import state save still in flight during reload for %s", entry_id[:8])
        raise TimeoutError("PGE import state save still in flight")
    try:
        await asyncio.wait_for(state.lock.acquire(), timeout=IMPORT_STATE_SAVE_TIMEOUT)
    except TimeoutError:
        _mark_stalled(state, None)
        _LOGGER.warning("PGE import state save still in flight during reload for %s", entry_id[:8])
        raise
    try:
        raw = await _store_for_entry(hass, entry_id).async_load()
        result = ImportStoreData.from_dict(raw)
        # The new run's object is the next write target, not a previous run's.
        state.data = result
        state.retiring = None
        return result
    finally:
        state.lock.release()


async def async_save_import_state(
    hass: HomeAssistant,
    entry_id: str,
    data: ImportStoreData,
    *,
    critical: bool = True,
) -> bool | None:
    """Persist import state.

    ``critical=True`` (default) is ``async_flush_import_state(data=data)``:
    it waits for the write and raises ``TimeoutError`` so checkpoint-bearing
    callers fail closed. ``critical=False`` returns None at once and
    coalesces into one write after the debounce window; it never waits
    behind a slow disk, so it is safe under ``import_lock``.

    Returns False when the save was discarded (``data`` belongs to a retired
    coordinator); callers that gate recorder mutations on durable checkpoints
    must treat False like a timeout. Both kinds write the object's state as it
    is when the write starts, which includes everything set before the call.
    """
    if critical:
        return await async_flush_import_state(hass, entry_id, data=data)
    if data.retired:
        _LOGGER.debug("Dropping import state save from a retired coordinator (%s)", entry_id[:8])
        return None
    state = _save_state(entry_id)
    state.data = data
    if state.timer is None or state.timer.done():
        state.timer = hass.async_create_background_task(
            _async_debounced_save(hass, entry_id, state),
            name=f"{DOMAIN}_import_state_save_{entry_id[:8]}",
        )
    return None
