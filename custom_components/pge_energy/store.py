from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import weakref
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .bill_pdf_models import BillPdfIndexEntry
from .const import (
    COARSE_TIER_DAILY,
    COARSE_TIER_MONTHLY,
    DOMAIN,
    IMPORT_STATE_SAVE_DEBOUNCE_SECONDS,
    IMPORT_STATE_SAVE_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 2
STORAGE_KEY = f"{DOMAIN}.import_state"

# One Store per entry so Store._write_lock serializes concurrent saves.
_STORES: dict[str, ImportStateStore] = {}

# Per-entry debounced-write coordination (dirty flag + pending writer task).
_SAVE_STATES: dict[str, _SaveState] = {}


@dataclass
class _SaveState:
    """Per-entry coordination for coalesced, deduplicated import-state writes."""

    # Latest shared ``ImportStoreData`` instance to persist; callers mutate the
    # same object, so the debounced writer serializes whatever is newest.
    data: ImportStoreData | None = None
    dirty: bool = False
    writing: bool = False
    task: asyncio.Task | None = None
    # Store write currently executing executor-side. ``asyncio.wait_for`` cannot
    # cancel the underlying filesystem operation once submitted, so a timed-out
    # save is kept alive behind ``asyncio.shield`` here and every later write
    # awaits it before writing newer payload.
    inflight: asyncio.Task | None = None
    # Digest of the last successfully-written payload (sans ``last_commit``).
    last_written_hash: str | None = None
    # Serializes the reconcile → dedupe → write sequence per entry so concurrent
    # critical callers cannot race each other's parked in-flight tasks.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # True between ``discard_store_cache`` and drain; cleared when a new save
    # claims the state so the drain callback only releases an unclaimed one.
    draining: bool = False
    # Monotonic instant before which a still-running timed-out write is known
    # stalled. Callers defer instead of opening another full timeout window.
    stalled_until: float | None = None
    # Store object of a critical save that arrived during that stall. One
    # follower writes it, serialized at write time, after the parked
    # filesystem operation completes.
    deferred_obj: ImportStoreData | None = None
    follow_task: asyncio.Task | None = None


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


@dataclass
class ImportStoreData:
    """Versioned per-entry import/backfill state."""

    schema_version: int = STORAGE_VERSION
    account_key: str = ""
    target_start: str | None = None
    target_end: str | None = None
    completed_local_dates: list[str] = field(default_factory=list)
    failed_local_dates: list[str] = field(default_factory=list)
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
    # Bill PDF index (bill identities, retained files, failed download attempts).
    bill_pdf_index: dict[str, BillPdfIndexEntry] = field(default_factory=dict)
    bill_pdf_last_success: str | None = None
    bill_pdf_last_error: str | None = None
    # One-time removal of the bill PDF parser's 17 entities and 18 external
    # statistics after 0.13 dropped the parser (fork issue 51).
    bill_pdf_parse_cleanup_done: bool = False
    # Last-good net-metering statement fields (diagnostic strings until UAT).
    net_metering_snapshot: dict[str, Any] | None = None
    # Last-good TOD vs Basic rate-compare aggregates (diagnostic).
    rate_compare_snapshot: dict[str, Any] | None = None
    # Last-good tip/billing sensor snapshots so cold-boot soft-fail does not
    # leave entities at ``unknown`` when history/checkpoints alone exist.
    account_snapshot: dict[str, Any] | None = None
    programs_snapshot: dict[str, Any] | None = None
    tracker_estimates: dict[str, Any] | None = None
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
            bill_pdf_index=_load_bill_pdf_index(data),
            bill_pdf_last_success=data.get("bill_pdf_last_success"),
            bill_pdf_last_error=data.get("bill_pdf_last_error"),
            bill_pdf_parse_cleanup_done=bool(data.get("bill_pdf_parse_cleanup_done", False)),
            net_metering_snapshot=_load_dict_snapshot(data, "net_metering_snapshot"),
            rate_compare_snapshot=_load_dict_snapshot(data, "rate_compare_snapshot"),
            account_snapshot=_load_dict_snapshot(data, "account_snapshot"),
            programs_snapshot=_load_dict_snapshot(data, "programs_snapshot"),
            tracker_estimates=_load_dict_snapshot(data, "tracker_estimates"),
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
# 87). Every other field survives a reset: the coarse record, bill PDF index,
# Peak Time Rebate state, one-time clean-up flags, auth cooldown, API host,
# last-good snapshots and billing paging do not describe usage progress.
IMPORT_PROGRESS_FIELDS: tuple[str, ...] = (
    "target_start",
    "target_end",
    "completed_local_dates",
    "failed_local_dates",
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


def discard_store_cache(entry_id: str) -> None:
    """Drop the cached Store on unload so removed entries do not pin a hass ref.

    A timed-out save keeps running executor-side behind its shield, so the
    per-entry coordination stays registered until that write drains. A prompt
    config-entry reload then orders new writes behind it (via ``_save_state``)
    instead of overlapping them on a fresh Store instance.
    """
    # Drop the Store immediately: only coordination must survive the unload.
    _STORES.pop(entry_id, None)
    state = _SAVE_STATES.get(entry_id)
    if state is not None:
        if state.task is not None and not state.task.done():
            state.task.cancel()
        inflight = state.inflight
        if inflight is not None:
            if not inflight.done():
                state.draining = True

                def _release(task: asyncio.Task) -> None:
                    if not task.cancelled():
                        task.exception()  # consume to avoid unretrieved warnings
                    # The follower may still hold the newer critical snapshot.
                    # Dropping coordination here lets that snapshot disappear
                    # and the next save overlap the parked write.
                    _release_drained_state(entry_id, state)

                inflight.add_done_callback(_release)
                return  # coordination stays alive until the parked write drains
            if not inflight.cancelled():
                inflight.exception()  # consume a completed task's result before dropping it
    _SAVE_STATES.pop(entry_id, None)


def _release_drained_state(entry_id: str, state: _SaveState) -> None:
    """Drop unload coordination once the parked write and its follower are done.

    A prompt reload claims the state (``draining`` becomes false) and must keep
    it. A follower that has not landed ``deferred_obj`` must keep it too.
    """
    if not state.draining or _SAVE_STATES.get(entry_id) is not state:
        return
    if state.deferred_obj is not None:
        return
    follow = state.follow_task
    if follow is not None and not follow.done() and follow is not asyncio.current_task():
        return
    inflight = state.inflight
    if inflight is not None and not inflight.done():
        return
    _SAVE_STATES.pop(entry_id, None)


def _save_state(entry_id: str) -> _SaveState:
    state = _SAVE_STATES.get(entry_id)
    if state is None:
        state = _SaveState()
        _SAVE_STATES[entry_id] = state
    # Any load/save touching the entry claims it back from drain-only status.
    state.draining = False
    return state


# Every store object retired by an unloaded coordinator of the entry, for as
# long as it is alive. Survives ``discard_store_cache`` so a
# cancellation-delayed writer cannot persist after the Store cache is gone.
# Every generation is kept, not only the newest: a service call still running
# across two reloads holds the store from two generations back, and its save
# must not overwrite the live one. Held as weak references, not as ``id()``:
# an id is reused once the object is freed, and a later live store object that
# got the same id would have every save discarded. Dead references are pruned
# on each retire and restore.
_RETIRED_OBJECTS: dict[str, list[weakref.ReferenceType[ImportStoreData]]] = {}


def _live_retired(
    entry_id: str, *, without: ImportStoreData | None = None
) -> list[weakref.ReferenceType[ImportStoreData]]:
    return [ref for ref in _RETIRED_OBJECTS.get(entry_id, ()) if (obj := ref()) is not None and obj is not without]


def invalidate_import_state_object(entry_id: str, obj: ImportStoreData) -> None:
    """Reject further saves of ``obj`` until ``restore_import_state_object``."""
    _RETIRED_OBJECTS[entry_id] = [*_live_retired(entry_id, without=obj), weakref.ref(obj)]


def restore_import_state_object(entry_id: str, obj: ImportStoreData) -> None:
    """Undo a retire when platform unload failed and this object is still live."""
    refs = _live_retired(entry_id, without=obj)
    if refs:
        _RETIRED_OBJECTS[entry_id] = refs
    else:
        _RETIRED_OBJECTS.pop(entry_id, None)


def clear_retired_import_object(entry_id: str) -> None:
    _RETIRED_OBJECTS.pop(entry_id, None)


def _retired_object(entry_id: str, data: ImportStoreData) -> bool:
    return data is not None and any(ref() is data for ref in _RETIRED_OBJECTS.get(entry_id, ()))


def _stall_remaining(state: _SaveState) -> float:
    """Seconds until a known-stalled inflight write may be reconciled again."""
    inflight = state.inflight
    if inflight is None or inflight.done() or state.stalled_until is None:
        return 0.0
    return max(0.0, state.stalled_until - time.monotonic())


def import_state_backoff_remaining(entry_id: str) -> float:
    """Seconds automatic poll/backfill should wait before touching a stalled write."""
    state = _SAVE_STATES.get(entry_id)
    if state is None:
        return 0.0
    return _stall_remaining(state)


def _known_stalled(state: _SaveState) -> bool:
    return _stall_remaining(state) > 0.0


def _mark_stalled(state: _SaveState) -> None:
    state.stalled_until = time.monotonic() + IMPORT_STATE_SAVE_TIMEOUT


def _queue_deferred_write(
    hass: HomeAssistant,
    entry_id: str,
    state: _SaveState,
    data: ImportStoreData,
    *,
    critical: bool,
    inflight: asyncio.Task | None,
) -> None:
    """Remember one critical save and arm a single follower. Does not claim durability."""
    if not critical:
        return
    state.deferred_obj = data
    _ensure_deferred_follow(hass, entry_id, state, inflight)


def _ensure_deferred_follow(
    hass: HomeAssistant,
    entry_id: str,
    state: _SaveState,
    inflight: asyncio.Task | None,
) -> None:
    """One follower per entry waits out the parked write, then lands the save."""
    current = state.follow_task
    if current is not None and not current.done():
        return
    task = hass.async_create_background_task(
        _run_deferred_follow(hass, entry_id, inflight),
        name=f"{DOMAIN}_import_state_follow_{entry_id[:8]}",
    )
    state.follow_task = task

    def _retrieve(done: asyncio.Task) -> None:
        if done.cancelled():
            return
        done.exception()

    task.add_done_callback(_retrieve)


async def _run_deferred_follow(
    hass: HomeAssistant,
    entry_id: str,
    inflight: asyncio.Task | None,
) -> None:
    """Land the deferred critical save after the parked write, without overlapping it."""
    try:
        await _run_deferred_follow_body(hass, entry_id, inflight)
    finally:
        state = _SAVE_STATES.get(entry_id)
        if state is not None:
            _release_drained_state(entry_id, state)


async def _run_deferred_follow_body(
    hass: HomeAssistant,
    entry_id: str,
    inflight: asyncio.Task | None,
) -> None:
    while True:
        if inflight is not None and not inflight.done():
            with contextlib.suppress(Exception):
                await asyncio.shield(inflight)
        state = _SAVE_STATES.get(entry_id)
        if state is None:
            return
        async with state.lock:
            if inflight is not None and state.inflight is inflight and inflight.done():
                if not inflight.cancelled():
                    inflight.exception()
                state.inflight = None
                state.stalled_until = None
                state.last_written_hash = None
            obj = state.deferred_obj
            state.deferred_obj = None
            if obj is None:
                return
            try:
                await _write_payload_locked(hass, entry_id, obj, critical=True, state=state)
                return
            except TimeoutError:
                inflight = state.inflight
                if state.deferred_obj is None:
                    state.deferred_obj = obj
        remaining = _stall_remaining(state)
        await asyncio.sleep(remaining if remaining > 0 else 0)


def _payload_digest(payload: dict[str, Any]) -> str:
    # ``last_commit`` is excluded so an unchanged payload dedupes even though a
    # prior write stamped it onto the shared dataclass.
    payload = {k: v for k, v in payload.items() if k != "last_commit"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


async def _write_payload(
    hass: HomeAssistant,
    entry_id: str,
    data: ImportStoreData,
    *,
    critical: bool,
    identity_obj: ImportStoreData | None = None,
    identity_exempt: bool = False,
) -> bool | None:
    """Serialize + dedupe + timed disk write; raises TimeoutError only when critical.

    Returns False when the save was discarded (its object belongs to a retired
    coordinator); True/None otherwise.

    The whole reconcile → dedupe → write sequence holds the per-entry lock so
    concurrent callers cannot race each other's parked in-flight tasks (each
    waiter reconciles what the previous one parked instead of overlapping it).
    Every save serializes the one live object when it writes, never earlier,
    so each write carries the newest state and a later write can never land
    older content than an earlier one (fork issue 87: a checkpoint reset is
    just a newer state of the same object).
    """
    state = _save_state(entry_id)
    async with state.lock:
        return await _write_payload_locked(
            hass,
            entry_id,
            data,
            critical=critical,
            state=state,
            identity_obj=identity_obj,
            identity_exempt=identity_exempt,
        )


async def _write_payload_locked(
    hass: HomeAssistant,
    entry_id: str,
    data: ImportStoreData,
    *,
    critical: bool,
    state: _SaveState | None = None,
    identity_exempt: bool = False,
    identity_obj: ImportStoreData | None = None,
) -> bool | None:
    """Write core; the caller must already hold ``state.lock``.

    Returns True (written or dedupe-skipped), False (discarded: retired
    coordinator), or None (deferred behind a parked write, or the
    non-critical write itself timed out without bookkeeping) — mirroring
    ``_write_payload``.
    """
    if state is None:
        state = _save_state(entry_id)
    # Check retirement UNDER the lock: an unload may retire the object while
    # the save waits. Unload's own flush passes identity_exempt=True. Flush
    # callers pass the ORIGINATING object as ``identity_obj`` so a retired
    # coordinator's save cannot ride in behind the cached ``state.data``.
    identity_target = identity_obj if identity_obj is not None else data
    if not identity_exempt and _retired_object(entry_id, identity_target):
        _LOGGER.info(
            "Discarding import state save from a retired coordinator for %s",
            entry_id[:8],
        )
        return False
    store = _store_for_entry(hass, entry_id)

    # Reconcile any parked write before touching the file. An earlier save
    # that timed out is still running executor-side behind its shield — and
    # one that already completed between saves still bypassed its
    # bookkeeping. Never start a newer write until the parked operation is
    # reconciled, or an older filesystem write could land last and resurrect
    # stale checkpoint state / a phantom recovery marker.
    prior = state.inflight
    if prior is not None:
        if not prior.done() and _known_stalled(state):
            # The parked write already used its timeout window. Do not open another.
            _queue_deferred_write(hass, entry_id, state, data, critical=critical, inflight=prior)
            _LOGGER.warning(
                "PGE import state save still in flight for %s; deferring newer write",
                entry_id[:8],
            )
            if critical:
                raise TimeoutError("PGE import state save still in flight")
            return None
        try:
            # Await unconditionally: a completed task returns or raises
            # immediately (retrieving its exception), a pending one stays
            # bounded by the same window. This is the one reconcile allowed
            # after the previous backoff, not a fresh window per caller.
            await asyncio.wait_for(asyncio.shield(prior), timeout=IMPORT_STATE_SAVE_TIMEOUT)
        except TimeoutError:
            if not prior.done():
                _mark_stalled(state)
                _queue_deferred_write(hass, entry_id, state, data, critical=critical, inflight=prior)
            _LOGGER.warning(
                "PGE import state save still in flight for %s; deferring newer write",
                entry_id[:8],
            )
            if critical:
                raise
            return
        except Exception:  # noqa: BLE001 - a failed prior write must not block newer one
            _LOGGER.debug("Prior import state save failed for %s; superseding", entry_id[:8])
        finally:
            # Its outcome bypassed normal bookkeeping (a completed timed-out
            # write may have landed content newer than last_written_hash),
            # so dedupe must force one superseding write instead of skipping.
            state.last_written_hash = None
            # Release the slot only once the prior write actually finished;
            # a deferred (still-running) write stays parked for later writers.
            if prior.done() and state.inflight is prior:
                state.inflight = None
                state.stalled_until = None

    # Serialize now, after any parked write: whatever the shared object holds
    # at this point is the newest state to persist.
    payload = data.to_dict()
    digest = _payload_digest(payload)
    if digest == state.last_written_hash:
        return True  # unchanged since the last successful write — skip disk entirely
    now_iso = datetime.now(UTC).isoformat()
    data.last_commit = now_iso
    payload["last_commit"] = now_iso
    save_task = asyncio.create_task(store.async_save(payload))
    state.inflight = save_task
    try:
        # Shield: on timeout the executor-backed filesystem write keeps
        # running. The task stays parked in ``state.inflight`` so every
        # later write orders behind it instead of overlapping on disk.
        await asyncio.wait_for(asyncio.shield(save_task), timeout=IMPORT_STATE_SAVE_TIMEOUT)
    except TimeoutError:
        if not save_task.done():
            _mark_stalled(state)
        _LOGGER.warning("PGE import state save timed out for %s", entry_id[:8])
        if critical:
            raise
        return  # non-critical: leave the task parked for later writers to await
    if state.inflight is save_task:
        state.inflight = None
    state.last_written_hash = digest
    return True


async def _async_debounced_save(hass: HomeAssistant, entry_id: str) -> None:
    """Single writer per entry: sleep out the debounce window, write latest state."""
    state = _save_state(entry_id)
    await asyncio.sleep(IMPORT_STATE_SAVE_DEBOUNCE_SECONDS)
    while state.dirty:
        state.dirty = False
        data = state.data
        if data is None:
            return
        # Sync up to here (no awaits), so flush never observes a half-set writing flag.
        state.writing = True
        try:
            result = await _write_payload(hass, entry_id, data, critical=False)
        finally:
            state.writing = False
        if result is False:
            # Discarded (retired coordinator): nothing to persist.
            state.dirty = False
            return
        if result is not True:
            # Deferred behind a parked timed-out write, or the write itself
            # timed out: keep dirty and sleep out the stall backoff. Retrying
            # immediately would spin, because a known-stalled write returns
            # without waiting.
            state.dirty = True
            remaining = _stall_remaining(state)
            await asyncio.sleep(remaining if remaining > 0 else 0)


async def async_flush_import_state(
    hass: HomeAssistant,
    entry_id: str,
    *,
    data: ImportStoreData | None = None,
    retiring: ImportStoreData | None = None,
) -> bool | None:
    """Persist any pending/coalesced import state to disk immediately.

    Cancels a still-sleeping debounced writer; waits out one that is mid-write,
    then performs an inline durable write (deduped when nothing changed) of
    the state the object holds when the write starts.
    ``retiring`` is for unload only. Unload retires its coordinator's store
    object before its first await, which rejects every later save of that
    object. Unload's own final flush names the object here so the pending
    coalesced save still lands. It applies only when the cached flush target
    is that same object; saves from the retired coordinator's late tasks stay
    rejected.
    """
    state = _save_state(entry_id)
    if data is not None and not _retired_object(entry_id, data):
        # A retired coordinator's object must not become the next flush target.
        state.data = data
    task = state.task
    writer_cancelled = False
    if task is not None and not task.done():
        # Cancel the WRITER task unconditionally — even mid-write. After a
        # non-critical timeout the debounced writer keeps retrying its loop,
        # so awaiting a writing task here would hang unload/critical flushes
        # indefinitely instead of respecting the save window. Cancellation
        # leaves the shielded executor write parked in ``state.inflight``:
        # this flush's inline write then orders behind it with the same
        # bounded wait instead of overlapping on disk.
        task.cancel()
        writer_cancelled = True
        try:
            await task
        except asyncio.CancelledError:
            # Awaiting a child propagates caller cancellation by cancelling the
            # child too, so ``task.cancelled()`` alone cannot tell the two apart.
            # ``cancelling()`` counts requests against THIS task: re-raise for
            # watchdog/shutdown cancellation, suppress only our writer-cancel.
            if not writer_cancelled or asyncio.current_task().cancelling():
                raise
        except Exception:  # noqa: BLE001 - writer already logged its own failure
            pass
    if state.task is task:
        # Only clear when the captured task is still the installed one: a
        # non-critical save that raced this wait may have replaced it, and
        # orphaning that task (or clearing its dirty flag) would lose the
        # newest state entirely.
        state.task = None
        state.dirty = False
    target = state.data
    if target is None:
        if data is None:
            return True
        # Critical caller with no cached coordination target (post-clear):
        # persist its payload instead of silently skipping the write.
        target = data
    return await _write_payload(
        hass,
        entry_id,
        target,
        critical=True,
        identity_obj=data,
        identity_exempt=retiring is not None and target is retiring,
    )


async def async_load_import_state(hass: HomeAssistant, entry_id: str) -> ImportStoreData:
    # Claim via _save_state (not a bare registry get): the drain callback only
    # releases unclaimed states, so a parked write finishing mid-load cannot
    # drop this coordination while the read below is in flight. Loads with no
    # prior coordination register one and take the same per-entry lock,
    # closing the state-less race as well.
    state = _save_state(entry_id)
    store = _store_for_entry(hass, entry_id)
    async with state.lock:
        # Serialize reconciliation and the read with writers: while this lock
        # is held, no queued save can start a replacement write, so the file
        # hydrated here cannot be stale relative to in-memory state (a reload
        # that later saves would otherwise overwrite newer persisted state).
        prior = state.inflight
        if prior is not None and not prior.done() and _known_stalled(state):
            _LOGGER.warning(
                "PGE import state save still in flight during reload for %s",
                entry_id[:8],
            )
            raise TimeoutError("PGE import state save still in flight")
        if prior is not None:
            try:
                # Unconditional: retrieves a completed task's exception too.
                await asyncio.wait_for(asyncio.shield(prior), timeout=IMPORT_STATE_SAVE_TIMEOUT)
            except TimeoutError:
                if not prior.done():
                    _mark_stalled(state)
                _LOGGER.warning(
                    "PGE import state save still in flight during reload for %s",
                    entry_id[:8],
                )
                raise
            except Exception:  # noqa: BLE001 - a failed parked write left the last good file intact
                _LOGGER.debug("Prior import state save failed before reload for %s", entry_id[:8])
        raw = await store.async_load()
        result = ImportStoreData.from_dict(raw)
        # The new run's object is the next flush target, not a previous run's.
        state.data = result
        state.dirty = False
        return result


async def async_save_import_state(
    hass: HomeAssistant,
    entry_id: str,
    data: ImportStoreData,
    *,
    critical: bool = True,
) -> bool | None:
    """Persist import state with a wall-clock save timeout.

    ``critical=True`` (default) writes inline and re-raises on timeout so
    checkpoint-bearing callers fail closed. ``critical=False`` marks the entry
    dirty and coalesces into one debounced background write — bursts within the
    window collapse into a single disk write of the final shared state.

    Returns False when the save was discarded (``data`` belongs to a retired
    coordinator); callers that gate recorder mutations on durable checkpoints
    must treat False like a timeout. Both kinds write the object's state as it
    is when the write starts, which includes everything set before the call.
    """
    state = _save_state(entry_id)
    if not critical:
        # Lightweight registration: this path MUST NOT wait behind slow disk
        # writes (the write lock spans the full Store.async_save wait, so
        # taking it here would stall progress saves — including ones made
        # while holding import_lock — for up to the 60s window).
        if _retired_object(entry_id, data):
            _LOGGER.debug("Dropping import state save from a retired coordinator (%s)", entry_id[:8])
            return None
        state.data = data
        if state.task is None or state.task.done():
            state.dirty = True
            state.task = hass.async_create_background_task(
                _async_debounced_save(hass, entry_id),
                name=f"{DOMAIN}_import_state_save_{entry_id[:8]}",
            )
        else:
            state.dirty = True
        return None
    return await async_flush_import_state(hass, entry_id, data=data)
