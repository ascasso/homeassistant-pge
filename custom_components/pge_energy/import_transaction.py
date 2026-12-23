"""The crash-recovery transaction shared by every statistics import (fork issue 52).

The correction poll, a backfill batch and a failed-day retry each write
recorder statistics through ``async_import_locked``. Under ``import_lock`` it
imports, then settles the days in one enqueued post-import save. Callers keep
only their own reporting.

An import that carries DAILY or MONTHLY rows first sets the ``dirty_from``
recovery marker and saves it durably together with the staged coarse record
(write-ahead). If that import raises, the marker stays on disk and is repaired
after the lock is released (the repair takes the lock itself).

An all-HOURLY import sets no marker and makes no durable save before the
recorder write. Each series is one recorder commit that rewrites its own sum
suffix, so a crash leaves every series consistent, and the days stay
incomplete until the next import of them rewrites the values
(tests/recorder/test_import_crash_injection.py). A marker left on disk by a
coarse import or an older version still blocks every import until it is
repaired.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .models import UsageInterval, UsageResolution
from .statistics import CoarseRecordStage, ImportBaselineResult, record_hourly_null_hours, stage_coarse_totals
from .store import ImportStoreData, import_state_backoff_remaining
from .time_util import PGE_TZ

if TYPE_CHECKING:
    from .coordinator import PGECoordinator

_LOGGER = logging.getLogger(__name__)

PRE_IMPORT_SAVE_ATTEMPTS = 2

# The callers pass their module's ``async_import_with_baseline``, so each
# module's tests patch their own name. Saves go through the coordinator.
ImportStatistics = Callable[..., Awaitable[ImportBaselineResult]]


class ImportOutcome(StrEnum):
    """How one transaction ended. Only ``OK`` and ``FATAL`` touched the recorder."""

    OK = "ok"
    # Stale backfill run, retired coordinator, or a coarse import's marker did
    # not reach disk.
    DEFERRED = "deferred"
    # Another importer's marker is still on disk, awaiting repair.
    RECOVERY_PENDING = "recovery_pending"
    # The record of parked DAILY/MONTHLY totals is not built yet, or (for an
    # import with DAILY/MONTHLY rows) the null-hour record of older days.
    RECORD_PENDING = "record_pending"
    # The import raised: a coarse import's marker stays and the repair has
    # been attempted; the days are not settled.
    FATAL = "fatal"


@dataclass(frozen=True, slots=True)
class ImportAttempt:
    outcome: ImportOutcome
    result: ImportBaselineResult | None = None
    error: Exception | None = None


async def async_import_locked(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    intervals: list[UsageInterval],
    *,
    include_cost: bool,
    import_statistics: ImportStatistics,
    complete_days: Iterable[str] = (),
    skip_completed_days: Iterable[str] = (),
) -> ImportAttempt:
    """Import ``intervals`` inside the crash-recovery transaction.

    ``complete_days`` are marked complete after a successful import unless the
    import lists them in ``cost_failed_days``; those are marked failed. The
    null hours of each of them imported hourly are recorded either way
    (``record_hourly_null_hours``): their consumption rows landed.
    Rows of a ``skip_completed_days`` day that is complete once the lock is
    held are dropped: another importer completed it with newer data after the
    caller fetched it. With every row dropped, nothing is imported (``OK``).
    """
    attempt = await _async_transaction(
        hass,
        entry_id,
        coordinator,
        intervals,
        include_cost=include_cost,
        import_statistics=import_statistics,
        complete_days=complete_days,
        skip_completed_days=frozenset(skip_completed_days),
    )
    if attempt.outcome is ImportOutcome.FATAL:
        # Outside the lock: the repair takes import_lock itself, and any
        # importer that got the lock first hit the retained-marker gate.
        # After an hourly import no marker is set and this returns at once.
        await coordinator.async_repair_dirty_if_needed()
    return attempt


async def _async_transaction(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    intervals: list[UsageInterval],
    *,
    include_cost: bool,
    import_statistics: ImportStatistics,
    complete_days: Iterable[str],
    skip_completed_days: frozenset[str],
) -> ImportAttempt:
    complete_days = list(complete_days)
    async with coordinator.import_lock:
        # A hard-released orphaned backfill carries a revoked generation;
        # a retired coordinator belongs to an unloaded entry.
        if coordinator.retired or coordinator._is_stale_backfill_generation():
            _LOGGER.warning("Statistics import deferred: stale backfill run or unloaded entry")
            return ImportAttempt(ImportOutcome.DEFERRED)
        store = coordinator.import_store
        superseded = skip_completed_days & set(store.completed_local_dates)
        if superseded:
            intervals = [iv for iv in intervals if iv.start.astimezone(PGE_TZ).date().isoformat() not in superseded]
            complete_days = [iso for iso in complete_days if iso not in superseded]
            _LOGGER.info("Statistics import skips %s day(s) another import completed meanwhile", len(superseded))
            if not intervals:
                return ImportAttempt(ImportOutcome.OK, result=ImportBaselineResult(imported=0))
        # Replacing a retained marker would lose the earliest repair boundary.
        if store.dirty_from is not None:
            return ImportAttempt(ImportOutcome.RECOVERY_PENDING)
        # Without the record, partial hours would land on top of a stored total.
        if not store.coarse_provenance_migration_done and not await coordinator.async_coarse_record_ready_locked():
            return ImportAttempt(ImportOutcome.RECORD_PENDING)
        coarse = any(iv.resolution is not UsageResolution.HOURLY for iv in intervals)
        # Without the null-hour record of older days, a DAILY total would zero
        # the real hours of a day stored hourly with PGE null hours (fork issue
        # 170). Only a coarse import can do that, so an hourly one never waits.
        if coarse and not store.null_hours_migration_done and not await coordinator.async_null_hours_ready_locked():
            return ImportAttempt(ImportOutcome.RECORD_PENDING)
        # Write-ahead, coarse imports only: days that get a DAILY/MONTHLY
        # total go into the Store record in the same durable save as the
        # marker. An all-HOURLY import needs neither (module docstring).
        staged: CoarseRecordStage | None = None
        if coarse:
            staged = stage_coarse_totals(store, intervals, include_cost=include_cost)
            store.dirty_from = min(iv.start for iv in intervals).isoformat()
            if not await _async_save_marker(entry_id, coordinator):
                # Not on disk: drop it from memory too, so a later save cannot
                # write a marker no import stands behind.
                store.dirty_from = None
                staged.undo(store)
                _LOGGER.warning(
                    "Pre-import checkpoint not saved after %s attempt(s); deferring %s interval(s)",
                    PRE_IMPORT_SAVE_ATTEMPTS,
                    len(intervals),
                )
                return ImportAttempt(ImportOutcome.DEFERRED)
        try:
            result = await import_statistics(
                hass,
                coordinator.account_key,
                intervals,
                include_cost=include_cost,
                account_id=coordinator.account_id,
                coarse_record=store,
            )
        except Exception as exc:
            # A partial recorder write may exist: a coarse import's marker (and
            # staged record entry) stays in memory and on disk; an hourly
            # import's days stay incomplete. An entry for a day
            # that did not get its total is dropped at the next import of that
            # day, unless the stored day has a total's shape (one non-zero
            # midnight row); then it is dropped once an import carries that
            # midnight value plus another hour with energy, or a complete
            # hourly day, and until then partial hours of that day are deferred.
            return ImportAttempt(ImportOutcome.FATAL, error=exc)
        if staged is not None:
            # A MONTHLY total kept out of a month with energy left its day's
            # rows unchanged; the entry the write-ahead replaced comes back.
            staged.restore(store, kwh_days=result.coarse_kwh.kept, cost_days=result.coarse_cost.kept)
        # Before settling: a cost, return or temperature ack failure marks a
        # day failed, but its consumption rows landed (that ack is hard), and
        # the same job's DAILY tier must find the record (fork issue 170).
        # Kept in memory; the enqueued save below carries it to disk.
        record_hourly_null_hours(store, intervals, complete_days)
        _settle_days(store, complete_days, result.cost_failed_days)
        store.dirty_from = None
        store.last_imported_start = min(iv.start for iv in intervals).isoformat()
        store.last_imported_end = max(iv.end for iv in intervals).isoformat()
        # Queued while still holding the lock. Until it lands, disk keeps a
        # coarse import's marker and the next start repeats a harmless repair.
        with contextlib.suppress(TimeoutError):
            await coordinator.async_save_store(critical=False)
        return ImportAttempt(ImportOutcome.OK, result=result)


async def _async_save_marker(entry_id: str, coordinator: PGECoordinator) -> bool:
    """Inline durable save, retried once; False when the marker is not on disk."""
    for _attempt in range(PRE_IMPORT_SAVE_ATTEMPTS):
        try:
            saved = await coordinator.async_save_store()
        except TimeoutError:
            # A known-stalled write parked this payload; a retry would only
            # reopen the same window.
            if import_state_backoff_remaining(entry_id) > 0:
                return False
            continue
        # False: discarded (an unload retired the coordinator); retrying
        # cannot succeed.
        return saved is not False
    return False


def _settle_days(store: ImportStoreData, complete_days: Iterable[str], cost_failed_days: Iterable[str]) -> None:
    """Cost/return/temperature ack failures mark days failed; the rest complete."""
    failed = set(cost_failed_days)
    for iso in sorted(failed):
        store.record_failure(iso)
        if iso in store.completed_local_dates:
            store.completed_local_dates.remove(iso)
    for iso in complete_days:
        if iso in failed:
            continue
        if iso not in store.completed_local_dates:
            store.completed_local_dates.append(iso)
        if iso in store.failed_local_dates:
            store.failed_local_dates.remove(iso)
        if store.pending_publication_date == iso:
            store.pending_publication_date = None
