"""Tiered history backfill: hourly → daily → monthly."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .const import (
    BACKFILL_TIER_TIMEOUT,
    COARSE_TIER_DAILY,
    CONF_BACKFILL_CONCURRENCY,
    CONF_HOURLY_BACKFILL_DAYS,
    CONF_INCLUDE_COST,
    DEFAULT_BACKFILL_CONCURRENCY,
    DEFAULT_HISTORY_FLOOR,
    DEFAULT_HOURLY_BACKFILL_DAYS,
    DEFAULT_INCLUDE_COST,
    MAX_BACKFILL_CONCURRENCY,
    MIN_DAILY_REQUEST_DAYS,
    SYNC_PHASE_DAILY,
    SYNC_PHASE_HOURLY,
    SYNC_PHASE_MONTHLY,
    SYNC_STATUS_BACKFILLING,
)
from .day_validation import awaiting_publication, clip_hourly_to_local_day, is_invalid_closed_day, validate_hourly_day
from .exceptions import PGEAuthenticationError, PGELoginConnectionError, PGERateLimitError
from .import_transaction import ImportOutcome, async_import_locked
from .models import UsageInterval, UsageResolution
from .options import (
    compute_hourly_date_range,
    days_covered_by_interval,
    get_entry_option,
    iter_month_windows,
    resolve_history_bounds,
)
from .statistics import async_import_with_baseline
from .store import ImportStoreData
from .time_util import PGE_TZ, is_fall_back_day, iter_local_days, local_day_bounds, today_local
from .usage_direction import explicit_gap_intervals, importable_energy_intervals

if TYPE_CHECKING:
    from .coordinator import PGECoordinator

_LOGGER = logging.getLogger(__name__)

BACKFILL_DELAY_BETWEEN_CHUNKS = 0.5

# Fetched days collected before one import transaction (fork issue 52). Each
# transaction rewrites every stored row from its oldest hour on, so a newest-
# first walk that imported each fetch batch rewrote the stored tail once per
# batch. A crash or cancel loses at most this many fetched days; they stay
# incomplete and are fetched again.
HOURLY_CHUNK_DAYS = 30
# Daily tier: month windows fetched per import transaction.
DAILY_CHUNK_MONTHS = 12

# Errors that end the whole backfill job. Every later day or tier would hit
# the same rejection and ask for another login (or another Cognito attempt),
# so continuing turns one failure into hundreds of logins. Includes MFA,
# CAPTCHA and token-rejected subclasses, and GraphQL HTTP 429 as well as the
# Cognito throttle. A login that fails with a connection error (Cognito 403 or
# 5xx, Apigee 403, no host left) stops too (fork issue 130); a connection
# error of one day's own request does not.
BACKFILL_STOP_ERRORS: tuple[type[Exception], ...] = (
    PGEAuthenticationError,
    PGERateLimitError,
    PGELoginConnectionError,
)


def _include_cost(coordinator: PGECoordinator) -> bool:
    return bool(get_entry_option(coordinator.entry, CONF_INCLUDE_COST, DEFAULT_INCLUDE_COST))


def _concurrency(coordinator: PGECoordinator) -> int:
    return min(
        MAX_BACKFILL_CONCURRENCY,
        max(
            1,
            int(
                get_entry_option(
                    coordinator.entry,
                    CONF_BACKFILL_CONCURRENCY,
                    DEFAULT_BACKFILL_CONCURRENCY,
                )
            ),
        ),
    )


def _force_login_at_job_start(coordinator: PGECoordinator) -> bool:
    """A password entry logs in at a job or tier start; an SMS entry keeps its bearer until due."""
    auth = coordinator.auth_manager
    return auth.auth_mode == "credential" and auth.password_mode


def _hourly_days(coordinator: PGECoordinator) -> int:
    return int(
        get_entry_option(
            coordinator.entry,
            CONF_HOURLY_BACKFILL_DAYS,
            DEFAULT_HOURLY_BACKFILL_DAYS,
        )
    )


def fall_back_days_to_reopen(store: ImportStoreData, hourly_range: tuple[date, date] | None) -> list[str]:
    """Completed fall-back days inside the hourly window that hold a DAILY total.

    Before fork issue 19 the hourly parser put both 01:00 rows of the 25-hour
    fall-back day on one instant (or PGE sent only one), the day failed hourly
    validation and the DAILY tier parked one total on its midnight row. Only
    ``"daily"`` days are listed: a MONTHLY total is a billing period and is not
    replaced by one hourly day. ``coarse_kwh_dates`` is left as it is, because
    the reconcile needs it to recognize the parked total.
    """
    if hourly_range is None:
        return []
    first, last = hourly_range
    out: list[str] = []
    for iso in store.completed_local_dates:
        if store.coarse_kwh_dates.get(iso) != COARSE_TIER_DAILY:
            continue
        try:
            day = date.fromisoformat(iso)
        except ValueError:
            continue
        if first <= day <= last and is_fall_back_day(day):
            out.append(iso)
    return sorted(out)


async def async_reopen_fall_back_days(coordinator: PGECoordinator) -> None:
    """At each start, mark fall-back days that still hold a DAILY total incomplete.

    The next history sync then downloads them hourly, and the reconcile
    replaces the parked total and retires its record entry
    (``statistics._reconcile_coarse_fine_rows``), so a day stops matching once
    its hourly import has landed. There is no flag: when a download fails and
    the DAILY tier parks the total again, the next start reopens the day again.
    The window is the one the automatic history sync uses: the history bounds
    of the entry's options and the newest ``hourly_backfill_days`` of them.

    Runs only after the coarse-total record exists. Saves only when it
    reopened a day. Never raises.
    """
    if coordinator.retired or not coordinator.import_store.coarse_provenance_migration_done:
        return
    try:
        start_day, end_day = resolve_history_bounds(coordinator.entry)
        hourly_range = compute_hourly_date_range(start_day, end_day, _hourly_days(coordinator))
        async with coordinator.import_lock:
            store = coordinator.import_store
            if coordinator.retired:
                return
            reopen = fall_back_days_to_reopen(store, hourly_range)
            if not reopen:
                return
            drop = set(reopen)
            store.completed_local_dates = [iso for iso in store.completed_local_dates if iso not in drop]
            _LOGGER.info(
                "PGE history for %s: fall-back day(s) %s hold a daily total; "
                "marked incomplete so the next history sync downloads them hourly",
                coordinator.account_key[:8],
                ", ".join(reopen),
            )
            try:
                await coordinator.async_save_store(critical=False)
            except TimeoutError:
                # The change is in memory and the queued write lands it, as
                # for the other one-time migrations.
                _LOGGER.debug("Fall-back day reopen save still pending for %s", coordinator.account_key[:8])
    except Exception as exc:  # noqa: BLE001 - start-up clean-up; never breaks setup
        _LOGGER.warning("Fall-back day reopen failed for %s: %s", coordinator.account_key[:8], exc)


def _iter_days(start: date, end: date) -> list[date]:
    days: list[date] = []
    current = start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)
    return days


def _normalize_daily_interval(iv: UsageInterval) -> UsageInterval:
    day = iv.start.astimezone(PGE_TZ).date()
    start, end = local_day_bounds(day)
    return replace(iv, start=start, end=end, resolution=UsageResolution.DAILY)


def _normalize_monthly_interval(iv: UsageInterval) -> UsageInterval:
    """Place a billing-period total on the period's local-month start for stats.

    PGE MONTHLY rows are billing cycles (e.g. 2021-07-08→2021-08-06), not
    calendar months. Completion coverage must use the raw ``iv.start``/``iv.end``
    via ``days_covered_by_interval``; this helper only chooses the statistic
    timestamp.
    """
    local = iv.start.astimezone(PGE_TZ)
    month_start = date(local.year, local.month, 1)
    next_month = date(local.year + 1, 1, 1) if local.month == 12 else date(local.year, local.month + 1, 1)
    start, _ = local_day_bounds(month_start)
    end, _ = local_day_bounds(next_month)
    return replace(iv, start=start, end=end, resolution=UsageResolution.MONTHLY)


def _merge_by_month_start(intervals: list[UsageInterval]) -> list[UsageInterval]:
    """Collapse month-start-normalized periods, summing collisions.

    Two billing cycles can start in the same calendar month (short cycle after a
    rate/meter change), so ``_normalize_monthly_interval`` can map both onto the
    same statistic timestamp. Sum them instead of dropping one — the days of both
    cycles get marked complete either way.
    """
    merged: dict[datetime, UsageInterval] = {}
    for iv in sorted(intervals, key=lambda i: i.start):
        prior = merged.get(iv.start)
        if prior is None:
            merged[iv.start] = iv
            continue
        amounts = [a for a in (prior.amount, iv.amount) if a is not None]
        kwh_parts = [k for k in (prior.kwh, iv.kwh) if k is not None]
        merged[iv.start] = replace(
            prior,
            kwh=sum(kwh_parts) if kwh_parts else None,
            amount=sum(amounts) if amounts else None,
        )
    return list(merged.values())


def _calendar_month_has_completed(store: ImportStoreData, month_start: date) -> bool:
    """True when any Pacific day in that calendar month is already completed.

    Monthly stats land on month-start. If finer hourly/daily data already owns
    any day in that month, importing the billing-period total would inflate the
    month-start day (e.g. 648 kWh lump + hourly ≈ 677 kWh on the scatter).
    """
    if month_start.month == 12:
        next_month = date(month_start.year + 1, 1, 1)
    else:
        next_month = date(month_start.year, month_start.month + 1, 1)
    completed = set(store.completed_local_dates)
    day = month_start
    while day < next_month:
        if day.isoformat() in completed:
            return True
        day += timedelta(days=1)
    return False


def _mark_completed(store: ImportStoreData, days: list[date] | list[str]) -> int:
    """Mark days complete; return how many were newly added."""
    newly = 0
    for day in days:
        iso = day if isinstance(day, str) else day.isoformat()
        if iso not in store.completed_local_dates:
            store.completed_local_dates.append(iso)
            newly += 1
        if iso in store.failed_local_dates:
            store.failed_local_dates.remove(iso)
    return newly


async def _async_save_checkpoint(coordinator: PGECoordinator) -> None:
    """Progress and tier saves: enqueued through the debounced writer.

    Losing one in a crash only means its days are fetched and imported again
    (recorder overwrite semantics).
    """
    with contextlib.suppress(TimeoutError):
        await coordinator.async_save_store(critical=False)


async def _async_note_completed(
    coordinator: PGECoordinator,
    store: ImportStoreData,
    days: list[date] | list[str],
    *,
    phase: str,
) -> None:
    newly = _mark_completed(store, days)
    if newly <= 0:
        return
    new_done = coordinator.sync_progress.done + newly
    total = coordinator.sync_progress.total
    coordinator.update_sync_progress(
        done=new_done,
        phase=phase,
        message=f"{phase.capitalize()} {new_done}/{total}",
    )
    await coordinator.async_persist_sync_progress()


async def _async_note_failed(coordinator: PGECoordinator, iso: str, error: str) -> None:
    coordinator.import_store.record_failure(iso)
    coordinator.update_sync_progress(error=error)
    await coordinator.async_persist_sync_progress()


# Batch outcomes. FAILED covers recorder import errors/conflicts where callers
# may still close days (monthly's deliberate conflict policy); DEFERRED means
# nothing was imported (durable checkpoint unavailable) and NO day may be
# closed — history must stay incomplete for a later retry.
BATCH_OK = "ok"
BATCH_FAILED = "failed"
BATCH_DEFERRED = "deferred"
# Import raised: callers must STOP scheduling further imports. A coarse batch
# retains the recovery marker on disk, and the next batch would otherwise
# replace that earliest repair boundary; after an hourly batch the recorder
# write failed and the later tiers would hit the same failure.
BATCH_FATAL = "fatal"


async def _async_import_batch(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    intervals: list[UsageInterval],
    *,
    complete_days: Iterable[str] = (),
    skip_completed_days: Iterable[str] = (),
) -> str:
    if not intervals:
        return BATCH_OK
    attempt = await async_import_locked(
        hass,
        entry_id,
        coordinator,
        intervals,
        include_cost=_include_cost(coordinator),
        import_statistics=async_import_with_baseline,
        complete_days=complete_days,
        skip_completed_days=skip_completed_days,
    )
    if attempt.error is not None:
        _LOGGER.warning("Backfill import failed: %s", attempt.error)
        return BATCH_FATAL
    if attempt.result is None:
        _LOGGER.warning(
            "Backfill batch deferred (%s); leaving %s interval(s) for retry", attempt.outcome, len(intervals)
        )
        return BATCH_DEFERRED
    try:
        await coordinator.async_refresh_lifetime_totals()
    except Exception as exc:
        _LOGGER.warning("Backfill import failed: %s", exc)
        return BATCH_FAILED
    return BATCH_OK if not attempt.result.cost_failed_days else BATCH_FAILED


@dataclass
class _Chunk:
    """Fetched days of one tier awaiting one import transaction.

    ``complete`` days already count toward ``sync_progress.done``, so the bar
    and the stall watchdog move while the chunk collects; ``unwind`` takes them
    back when the chunk is dropped unimported (cancel, stall abort, timeout).
    They stay listed while the chunk's import runs, so a cancel that lands
    while it waits for ``import_lock`` (or a coarse chunk's marker save) still
    takes them back.
    """

    resolution: UsageResolution
    intervals: list[UsageInterval] = field(default_factory=list)
    days: list[str] = field(default_factory=list)
    complete: list[str] = field(default_factory=list)
    windows: int = 0

    def add(self, intervals: list[UsageInterval], days: Iterable[str], complete: Iterable[str]) -> None:
        # Tiers never share a chunk: a coarse total and hourly rows of the same
        # days must not meet in one reconciliation.
        if any(iv.resolution is not self.resolution for iv in intervals):
            raise ValueError(f"{self.resolution} backfill chunk received rows of another resolution")
        self.intervals.extend(intervals)
        self.days.extend(days)
        self.complete.extend(complete)
        self.windows += 1

    def unwind(self, coordinator: PGECoordinator) -> None:
        # A day an import completed (this chunk's, or another importer's
        # meanwhile) keeps its count.
        completed = set(coordinator.import_store.completed_local_dates)
        pending = [iso for iso in self.complete if iso not in completed]
        if pending:
            _note_progress(coordinator, -len(pending))
        self.complete.clear()


def _note_progress(coordinator: PGECoordinator, delta: int, *, phase: str | None = None) -> None:
    """Move ``done`` by ``delta`` fetched days (also the stall-watchdog heartbeat)."""
    progress = coordinator.sync_progress
    done = max(0, progress.done + delta)
    phase = phase or progress.phase
    coordinator.update_sync_progress(done=done, phase=phase, message=f"{phase.capitalize()} {done}/{progress.total}")


async def _async_flush_chunk(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    chunk: _Chunk,
) -> str:
    """Import a chunk as one transaction and settle its days; empties the chunk."""
    if not chunk.intervals:
        chunk.unwind(coordinator)
        return BATCH_OK
    intervals, days, complete = chunk.intervals, chunk.days, list(chunk.complete)
    chunk.intervals, chunk.days, chunk.windows = [], [], 0
    # ``chunk.complete`` stays filled until the import settles: a cancel while
    # the import waits reaches the tier's unwind with these days still listed.
    # Held for minutes: a poll or retry may complete one of these days with
    # newer data meanwhile; the transaction drops it under import_lock. Its
    # fetch already counted once in progress, and it stays counted.
    result = await _async_import_batch(
        hass, entry_id, coordinator, intervals, complete_days=complete, skip_completed_days=days
    )
    chunk.complete.clear()
    # The transaction settled the days of an import that ran: cost ack
    # failures are failed, the rest complete.
    store = coordinator.import_store
    if result == BATCH_OK:
        _mark_completed(store, complete)
    unsettled = [iso for iso in complete if iso not in store.completed_local_dates]
    if unsettled:
        _note_progress(coordinator, -len(unsettled))
    if result == BATCH_DEFERRED:
        # Nothing was imported: incomplete, not failed, and fetched again.
        _LOGGER.warning(
            "%s statistics deferred (reason logged above); leaving %s day(s) incomplete for retry",
            chunk.resolution.value.capitalize(),
            len(days),
        )
    elif result != BATCH_OK:
        for iso in days:
            if iso not in store.completed_local_dates:
                await _async_note_failed(coordinator, iso, f"{chunk.resolution.value.capitalize()} import failed")
    await coordinator.async_persist_sync_progress()
    await _async_save_checkpoint(coordinator)
    return result


async def async_fetch_hourly_day(
    coordinator: PGECoordinator,
    day: date,
) -> tuple[date, list[UsageInterval] | None]:
    """Fetch one local day; distinguish transport failure (None) from an empty answer.

    Authentication, rate-limit and login errors propagate
    (``BACKFILL_STOP_ERRORS``): callers stop instead of moving on to the next
    day.
    """
    day_start, day_end = local_day_bounds(day)
    request_end = day_end - timedelta(milliseconds=1)
    try:
        response = await coordinator.async_get_usage_with_auth_retry(
            day_start,
            request_end,
            resolution=UsageResolution.HOURLY,
        )
    except BACKFILL_STOP_ERRORS:
        raise
    except Exception as exc:
        _LOGGER.warning("Hourly backfill fetch failed for %s: %s", day, exc)
        return day, None
    return day, list(response.intervals)


def older_retry_day(coordinator: PGECoordinator, first: date, today: date, after: str) -> str | None:
    """Pick one outstanding date before the correction window, within the user's hourly history."""
    failed = coordinator.import_store.failed_local_dates
    if not failed or coordinator.backfill_in_progress:
        return None
    start, end = resolve_history_bounds(coordinator.entry, today=today)
    bounds = compute_hourly_date_range(start, end, _hourly_days(coordinator))
    if bounds is None or bounds[0] >= first:
        return None
    oldest, cutoff = bounds[0].isoformat(), first.isoformat()
    # Take the next date after the cursor, wrapping so a permanent gap cannot starve other dates.
    return min(
        (iso for iso in failed if oldest <= iso < cutoff),
        key=lambda iso: (iso <= after, iso),
        default=None,
    )


async def async_retry_failed_ranges(
    hass: HomeAssistant,
    coordinator: PGECoordinator,
    *,
    only_day: str | None = None,
) -> None:
    """Retry the manual queue or the one historical date selected by a poll."""
    store = coordinator.import_store
    failed = [only_day] if only_day else list(store.failed_local_dates)
    include_cost = _include_cost(coordinator)
    for iso in failed:
        if coordinator.retired:
            return
        day = date.fromisoformat(iso)
        try:
            _, intervals = await async_fetch_hourly_day(coordinator, day)
        except BACKFILL_STOP_ERRORS as exc:
            if only_day is not None:
                # The enclosing poll must handle reauth and cooldowns, not report a successful poll.
                raise
            _LOGGER.warning("Retry of failed days stopped at %s: %s", iso, type(exc).__name__)
            if isinstance(exc, PGEAuthenticationError) and not coordinator.retired:
                await coordinator.async_note_retry_auth_error(exc)
            return
        if coordinator.retired:
            return
        if only_day and (iso not in store.failed_local_dates or coordinator.backfill_in_progress):
            return
        clipped = clip_hourly_to_local_day(day, intervals or [])
        ok_complete, reason = validate_hourly_day(day, clipped, clip_boundary=False)
        if intervals is None or is_invalid_closed_day(ok_complete, reason):
            if (
                intervals is not None
                and iso in store.completed_local_dates
                and iso in store.failed_local_dates
                and iso < coordinator.correction_window_first_day()
            ):
                # A day imported whole whose later correction fetch failed. PGE
                # now answers with less than the stored day, so there is nothing
                # to repair: the day keeps its earlier data and leaves the retry
                # list. A backfill skips a completed day, so nothing else would
                # ever clear this record. A day inside the correction window is
                # left to the poll, which treats such an answer as a current
                # failure and takes the day off the completed list.
                store.failed_local_dates.remove(iso)
                if store.pending_publication_date == iso:
                    store.pending_publication_date = None
                _LOGGER.debug("Retry day %s kept its earlier complete import (%s)", iso, reason)
                continue
            if iso in store.failed_local_dates:
                waiting = intervals is not None and awaiting_publication(day, reason)
                store.record_failure(iso, awaiting=waiting)
            _LOGGER.debug("Retry day %s still incomplete (%s)", iso, reason)
            continue
        if not clipped:
            continue
        attempt = await async_import_locked(
            hass,
            coordinator.entry.entry_id,
            coordinator,
            clipped,
            include_cost=include_cost,
            import_statistics=async_import_with_baseline,
            complete_days=[iso] if ok_complete else (),
        )
        if attempt.outcome is ImportOutcome.OK:
            continue
        # Every other outcome stops: the day stays failed for a later retry.
        # PGE served the day, so it is no longer waiting for publication: clear
        # the marker, or a recorder failure on yesterday would count as no
        # failure at all and the service would report the sync complete.
        if iso in store.failed_local_dates:
            store.record_failure(iso)
        if attempt.outcome is ImportOutcome.RECOVERY_PENDING:
            await coordinator.async_repair_dirty_if_needed()
        elif attempt.outcome is ImportOutcome.FATAL:
            _LOGGER.warning("Retry import failed for %s: %s; the day stays failed", iso, attempt.error)
        else:
            _LOGGER.warning("Retry of failed days deferred at %s (%s); will retry", iso, attempt.outcome)
        return


async def _async_backfill_hourly(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    start: date,
    end: date,
) -> bool:
    """Run the hourly tier; True when a fatal batch must stop all tiers."""
    store = coordinator.import_store
    completed = set(store.completed_local_dates)
    pending = [d for d in _iter_days(start, end) if d.isoformat() not in completed]
    pending.reverse()  # newest closed days first so the tip cannot stall behind a 365-day walk
    if not pending:
        return False

    concurrency = _concurrency(coordinator)
    sem = asyncio.Semaphore(concurrency)

    async def _bounded(day: date) -> tuple[date, list[UsageInterval] | None]:
        async with sem:
            return await async_fetch_hourly_day(coordinator, day)

    coordinator.update_sync_progress(phase=SYNC_PHASE_HOURLY)
    chunk = _Chunk(UsageResolution.HOURLY)
    try:
        for idx in range(0, len(pending), concurrency):
            batch = pending[idx : idx + concurrency]
            # return_exceptions: wait for every fetch of the batch to finish before
            # stopping, so no fetch keeps running (and renewing) after the job ended.
            outcomes = await asyncio.gather(*[_bounded(d) for d in batch], return_exceptions=True)
            stop_exc = next((o for o in outcomes if isinstance(o, BACKFILL_STOP_ERRORS)), None)
            if stop_exc is not None:
                # The collected days import without the network; this batch's
                # days stay incomplete for the next job.
                await _async_flush_chunk(hass, entry_id, coordinator, chunk)
                raise stop_exc
            other_exc = next((o for o in outcomes if isinstance(o, BaseException)), None)
            if other_exc is not None:
                raise other_exc
            fetched = [o for o in outcomes if not isinstance(o, BaseException)]
            results = {day: intervals for day, intervals in fetched}

            collected = 0
            for day in sorted(batch):
                intervals = results.get(day)
                iso = day.isoformat()
                if intervals is None:
                    await _async_note_failed(coordinator, iso, f"Hourly fetch failed for {iso}")
                    continue

                clipped = clip_hourly_to_local_day(day, intervals)
                ok_complete, reason = validate_hourly_day(day, clipped, clip_boundary=False)
                if is_invalid_closed_day(ok_complete, reason):
                    if awaiting_publication(day, reason):
                        store.record_failure(iso, awaiting=True)
                        continue
                    _LOGGER.warning(
                        "Hourly backfill day %s invalid (%s) — will try daily/monthly",
                        iso,
                        reason,
                    )
                    await _async_note_failed(coordinator, iso, f"{iso}:{reason}")
                    continue

                gap_rows = explicit_gap_intervals(clipped)
                if gap_rows:
                    _LOGGER.warning(
                        "Hourly backfill day %s %s — %s explicit null interval(s); "
                        "importing %s energy sample(s) and not retrying coarse tiers",
                        iso,
                        reason,
                        len(gap_rows),
                        len(importable_energy_intervals(clipped)),
                    )
                # Keep unavailable rows so temperature overlay can still import °F;
                # statistics skips null-kWh for energy/cost series.
                if clipped:
                    chunk.add(clipped, [iso], [iso] if ok_complete else [])
                    collected += int(ok_complete)

            _note_progress(coordinator, collected, phase=SYNC_PHASE_HOURLY)
            await coordinator.async_persist_sync_progress()
            if (
                len(chunk.days) >= HOURLY_CHUNK_DAYS
                and await _async_flush_chunk(hass, entry_id, coordinator, chunk) == BATCH_FATAL
            ):
                # The recorder write failed: stop scheduling further imports.
                _LOGGER.error("Hourly statistics stopping after fatal batch failure")
                return True
            await asyncio.sleep(BACKFILL_DELAY_BETWEEN_CHUNKS)
        if await _async_flush_chunk(hass, entry_id, coordinator, chunk) == BATCH_FATAL:
            _LOGGER.error("Hourly statistics stopping after fatal batch failure")
            return True
    except BaseException:
        # Cancel, stall abort, tier timeout or hard release: a cancelled task
        # must exit promptly and its generation may be revoked, so the
        # collected days are not imported. They stay incomplete.
        chunk.unwind(coordinator)
        raise
    return False


def _daily_request_window(
    need_start: date,
    need_end: date,
    *,
    floor: date = DEFAULT_HISTORY_FLOOR,
) -> tuple[datetime, datetime]:
    span = (need_end - need_start).days + 1
    req_start = need_start
    if span < MIN_DAILY_REQUEST_DAYS:
        padded = need_end - timedelta(days=MIN_DAILY_REQUEST_DAYS - 1)
        req_start = max(padded, floor)
    start_dt, _ = local_day_bounds(req_start)
    _, end_excl = local_day_bounds(need_end)
    return start_dt, end_excl - timedelta(milliseconds=1)


@dataclass
class _DailyTierReport:
    """What the daily tier tells the job besides a fatal stop.

    ``deferred``: a batch imported nothing (``BATCH_DEFERRED``, for example
    while the null-hour record of older days cannot be built), so its days
    stay incomplete for the next run.
    """

    deferred: bool = False


async def _async_backfill_daily(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    start: date,
    end: date,
    *,
    blocked_days: frozenset[date] = frozenset(),
    report: _DailyTierReport | None = None,
) -> bool:
    """Run the daily tier; True when a fatal batch must stop all tiers.

    A deferred batch is noted in ``report``, so the job can keep the
    monthly tier off those days.
    """
    store = coordinator.import_store
    coordinator.update_sync_progress(phase=SYNC_PHASE_DAILY)
    chunk = _Chunk(UsageResolution.DAILY)

    async def _flush() -> str:
        result = await _async_flush_chunk(hass, entry_id, coordinator, chunk)
        if result == BATCH_DEFERRED and report is not None:
            report.deferred = True
        return result

    try:
        for month_start, month_end in iter_month_windows(start, end):
            completed = set(store.completed_local_dates)
            month_incomplete = [
                d
                for d in _iter_days(month_start, month_end)
                if d.isoformat() not in completed and d not in blocked_days
            ]
            if not month_incomplete:
                continue
            need_start, need_end = month_incomplete[0], month_incomplete[-1]
            req_start, req_end = _daily_request_window(need_start, need_end)
            try:
                response = await coordinator.async_get_usage_with_auth_retry(
                    req_start,
                    req_end,
                    resolution=UsageResolution.DAILY,
                )
            except BACKFILL_STOP_ERRORS:
                await _async_flush_chunk(hass, entry_id, coordinator, chunk)
                raise
            except Exception as exc:
                _LOGGER.warning("Daily backfill fetch failed for %s..%s: %s", need_start, need_end, exc)
                for day in month_incomplete:
                    await _async_note_failed(coordinator, day.isoformat(), f"Daily fetch failed: {exc}")
                await _async_save_checkpoint(coordinator)
                continue

            needed = {d.isoformat() for d in month_incomplete}
            normalized: list[UsageInterval] = []
            covered: list[str] = []
            for iv in response.intervals:
                daily = _normalize_daily_interval(iv)
                day_iso = daily.start.astimezone(PGE_TZ).date().isoformat()
                if day_iso not in needed:
                    continue
                normalized.append(daily)
                covered.append(day_iso)

            if normalized:
                covered = sorted(set(covered))
                chunk.add(normalized, sorted(needed), covered)
                _note_progress(coordinator, len(covered), phase=SYNC_PHASE_DAILY)
                await coordinator.async_persist_sync_progress()
            else:
                for day in month_incomplete:
                    await _async_note_failed(coordinator, day.isoformat(), "Daily response empty")
                await _async_save_checkpoint(coordinator)
            if chunk.windows >= DAILY_CHUNK_MONTHS and await _flush() == BATCH_FATAL:
                # Marker retained for boot repair; stop further daily imports.
                _LOGGER.error("Daily statistics stopping after fatal batch failure")
                return True
            await asyncio.sleep(BACKFILL_DELAY_BETWEEN_CHUNKS)
        if await _flush() == BATCH_FATAL:
            _LOGGER.error("Daily statistics stopping after fatal batch failure")
            return True
    except BaseException:
        # Same as hourly: a cancelled tier does not import what it collected.
        chunk.unwind(coordinator)
        raise
    return False


async def _async_backfill_monthly(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    start: date,
    end: date,
    *,
    blocked_days: frozenset[date] = frozenset(),
) -> bool:
    """Fill remaining days from MONTHLY billing periods (paged from yesterday).

    Important: PGE returns ~12 periods relative to the requested *end*. Asking
    only through the last incomplete day drops the open billing cycle that still
    covers those days (live example: end=2021-07-31 omits the 2021-07-08 period).
    Always page from yesterday back to ``start`` so covering periods are present.

    Days before the oldest returned period have no PGE history — mark them
    complete as before-service rather than failing the job forever. Returns
    True when a fatal batch must stop all subsequent tiers.
    """
    store = coordinator.import_store
    coordinator.update_sync_progress(phase=SYNC_PHASE_MONTHLY)
    completed = set(store.completed_local_dates)
    incomplete = [d for d in _iter_days(start, end) if d.isoformat() not in completed and d not in blocked_days]
    if not incomplete:
        return False

    # Page from yesterday (or the range end, whichever is later) so the billing
    # period that covers the newest incomplete day is included.
    yesterday = today_local() - timedelta(days=1)
    fetch_end_day = max(incomplete[-1], yesterday)
    req_start, _ = local_day_bounds(incomplete[0])
    _, end_excl = local_day_bounds(fetch_end_day)
    req_end = end_excl - timedelta(milliseconds=1)

    try:
        # Fresh login at tier start for a password entry; 401 mid-page renews via auth-retry helper.
        await coordinator.auth_manager.ensure_valid_token(force=_force_login_at_job_start(coordinator))
        coordinator.persist_auth_to_entry()
        response = await coordinator.async_get_monthly_usage_with_auth_retry(req_start, req_end)
    except BACKFILL_STOP_ERRORS:
        raise
    except Exception as exc:
        _LOGGER.warning("Monthly backfill fetch failed for %s..%s: %s", incomplete[0], fetch_end_day, exc)
        for day in incomplete:
            await _async_note_failed(coordinator, day.isoformat(), f"Monthly fetch failed: {exc}")
        await _async_save_checkpoint(coordinator)
        return False

    if not response.intervals:
        for day in incomplete:
            await _async_note_failed(coordinator, day.isoformat(), "Monthly response empty")
        await _async_save_checkpoint(coordinator)
        return False

    needed_days = set(incomplete)
    oldest_period_start = min(iv.start for iv in response.intervals).astimezone(PGE_TZ).date()

    # No PGE history exists before the oldest billing period — close those days.
    before_service = [d for d in incomplete if d < oldest_period_start]
    if before_service:
        _LOGGER.info(
            "Marking %s day(s) before oldest monthly period %s as complete (no PGE history)",
            len(before_service),
            oldest_period_start.isoformat(),
        )
        await _async_note_completed(coordinator, store, before_service, phase=SYNC_PHASE_MONTHLY)
        needed_days -= set(before_service)

    to_import: list[UsageInterval] = []
    covered_days: list[date] = []
    skipped_for_finer = 0
    for iv in response.intervals:
        # Coverage must use raw billing bounds, not calendar-month normalization.
        covered = [d for d in days_covered_by_interval(iv.start, iv.end) if d in needed_days]
        if not covered:
            continue
        covered_days.extend(covered)
        normalized = _normalize_monthly_interval(iv)
        month_start_day = normalized.start.astimezone(PGE_TZ).date()
        # Never park a full billing-period total on a month that already has
        # hourly/daily rows — correction windows re-fetch recent days and the
        # lump + finer hours double-count (Weather vs usage outlier).
        if _calendar_month_has_completed(store, month_start_day):
            skipped_for_finer += 1
            continue
        to_import.append(normalized)

    if skipped_for_finer:
        _LOGGER.info(
            "Skipping monthly statistics for %s period(s) whose calendar month "
            "already has finer completed days; still closing covered gap days",
            skipped_for_finer,
        )

    if to_import:
        merged = _merge_by_month_start(to_import)
        result = await _async_import_batch(hass, entry_id, coordinator, merged)
        if result == BATCH_DEFERRED:
            # The durable checkpoint never landed, so nothing was imported.
            # Closing covered days here would permanently skip unimported
            # history — leave them incomplete for a later retry instead.
            _LOGGER.warning(
                "Monthly statistics deferred (reason logged above); leaving %s covered day(s) incomplete for retry",
                len(set(covered_days)),
            )
            await _async_save_checkpoint(coordinator)
            return False
        if result == BATCH_FATAL:
            # Marker retained on disk for boot repair: stop the monthly tier so
            # later work cannot replace the earliest repair boundary.
            _LOGGER.error("Monthly statistics stopping after fatal batch failure")
            return True
        if result != BATCH_OK:
            # Finer hourly/daily rows often already occupy the month-start hour;
            # a recorder mismatch must not leave the history checkpoint stuck.
            # Escalated to error: this also swallows genuine import failures, and
            # the closed days are never retried by a later backfill pass.
            _LOGGER.error(
                "Monthly statistics import failed for %s period(s); closing %s covered day(s) "
                "without statistics to avoid a stuck checkpoint",
                len(merged),
                len(set(covered_days)),
            )
    if covered_days:
        await _async_note_completed(coordinator, store, covered_days, phase=SYNC_PHASE_MONTHLY)
    elif needed_days:
        # The response had periods, just none covering these days (mid-service gap).
        for day in sorted(needed_days):
            await _async_note_failed(coordinator, day.isoformat(), "No monthly period covers this day")
    await _async_save_checkpoint(coordinator)
    return False


def _backfill_error_reason(exc: Exception) -> str:
    """Name the kind of error that ended a backfill, then its own text.

    Used for the sync status at job start and when the job stops mid-run, so
    both name a failed login the same way (fork issue 141). A login that could
    not reach the service is not an authentication failure, and neither is an
    error of none of these classes.
    """
    if isinstance(exc, PGERateLimitError):
        return f"rate limited ({exc})"
    if isinstance(exc, PGELoginConnectionError):
        return f"login failed ({exc})"
    if isinstance(exc, PGEAuthenticationError):
        return f"authentication failed ({exc})"
    return f"unexpected error ({type(exc).__name__}: {exc})"


async def _async_stop_backfill(
    coordinator: PGECoordinator,
    days: list[date],
    exc: Exception,
) -> None:
    """End the job after an authentication, rate-limit or login error.

    Days not yet completed stay incomplete and are not marked failed: they
    did not fail on their own, and the next backfill (resume at setup, auto
    backfill, or a manual start) fetches every incomplete day again. The
    targets stay set so a resume after the next setup continues the range.
    """
    store = coordinator.import_store
    remaining = sum(1 for d in days if d.isoformat() not in store.completed_local_dates)
    message = f"Backfill stopped: {_backfill_error_reason(exc)}; {remaining} day(s) left for the next sync"
    _LOGGER.error("PGE %s", message)
    coordinator.fail_sync_job(message)
    await coordinator.async_persist_sync_progress()


async def async_backfill_range(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    start: datetime,
    end: datetime,
) -> None:
    """Backfill [start, end] using hourly → daily → monthly tiers."""
    days = [d for d in iter_local_days(start, end) if d != today_local()]
    if not days:
        if coordinator.sync_progress.status == SYNC_STATUS_BACKFILLING:
            coordinator.complete_sync_job(message="Backfill done")
            await coordinator.async_persist_sync_progress()
        return

    store = coordinator.import_store
    incomplete = [d for d in days if d.isoformat() not in store.completed_local_dates]
    if coordinator.sync_progress.status != SYNC_STATUS_BACKFILLING:
        coordinator.begin_sync_job(
            status=SYNC_STATUS_BACKFILLING,
            phase=SYNC_PHASE_HOURLY,
            total=len(incomplete),
            message=f"Hourly 0/{len(incomplete)}",
        )
        await coordinator.async_persist_sync_progress()
    elif coordinator.sync_progress.total <= 0:
        coordinator.update_sync_progress(total=len(incomplete), done=0)

    # Short-lived bearer: login once at job start; per-request helpers renew on 401.
    try:
        await coordinator.auth_manager.ensure_valid_token(force=_force_login_at_job_start(coordinator))
        coordinator.persist_auth_to_entry()
    except Exception as exc:
        message = f"Backfill could not start: {_backfill_error_reason(exc)}"
        _LOGGER.warning("PGE %s", message)
        coordinator.fail_sync_job(message)
        await coordinator.async_persist_sync_progress()
        return

    if not incomplete:
        coordinator.complete_sync_job(message="Backfill done")
        await coordinator.async_persist_sync_progress()
        store.target_start = None
        store.target_end = None
        await coordinator.async_save_store()
        return

    range_start, range_end = days[0], days[-1]
    hourly_days = _hourly_days(coordinator)
    hourly_range = compute_hourly_date_range(range_start, range_end, hourly_days)

    # A fatal batch stops the later tiers: a coarse batch retains the recovery
    # marker for repair, which a newer batch would replace; after a fatal
    # hourly batch the recorder write failed.
    # Subsequent tiers are skipped while the marker is retained — this covers
    # fatal batches AND interrupted/cancelled transactions alike.
    fatal_stop = False
    if hourly_range is not None:
        _LOGGER.info(
            "Backfill hourly tier %s..%s (max %s days)",
            hourly_range[0],
            hourly_range[1],
            hourly_days,
        )
        try:
            # Timeout only fires if the tier is at a cancellable await; hard release
            # covers non-cancellable hangs. The hourly tier sets no dirty_from.
            fatal_stop = bool(
                await asyncio.wait_for(
                    _async_backfill_hourly(hass, entry_id, coordinator, hourly_range[0], hourly_range[1]),
                    timeout=BACKFILL_TIER_TIMEOUT.total_seconds(),
                )
            )
        except TimeoutError:
            _LOGGER.error("Hourly tier exceeded %s — continuing to daily", BACKFILL_TIER_TIMEOUT)
        except BACKFILL_STOP_ERRORS as exc:
            await _async_stop_backfill(coordinator, days, exc)
            return

    # A closed day inside the hourly window that hourly could not validate stays on
    # the hourly tier: PGE is still publishing it. Completing it with a coarse
    # total would mark a day whose fine hours are still arriving.
    blocked_days: frozenset[date] = frozenset()
    if hourly_range is not None:
        frontier = today_local() - timedelta(days=1)
        frontier_iso = frontier.isoformat()
        if hourly_range[0] <= frontier <= hourly_range[1] and frontier_iso not in store.completed_local_dates:
            blocked_days = frozenset({frontier})
            _LOGGER.info(
                "Keeping hourly frontier %s incomplete; coarse tiers skip it until hourly validates",
                frontier_iso,
            )

    marker_retained = fatal_stop or coordinator.import_store.dirty_from is not None
    remaining = [] if marker_retained else [d for d in days if d.isoformat() not in store.completed_local_dates]
    daily_report = _DailyTierReport()
    if remaining:
        _LOGGER.info("Backfill daily tier for %s incomplete day(s)", len(remaining))
        try:
            # Capture the daily tier's fatal outcome (same as hourly): if a
            # daily batch hit BATCH_FATAL and the immediate repair cleared
            # dirty_from, marker_retained below would otherwise turn false
            # and let the monthly tier start over that lost boundary.
            fatal_stop = bool(
                await asyncio.wait_for(
                    _async_backfill_daily(
                        hass,
                        entry_id,
                        coordinator,
                        remaining[0],
                        remaining[-1],
                        blocked_days=blocked_days,
                        report=daily_report,
                    ),
                    timeout=BACKFILL_TIER_TIMEOUT.total_seconds(),
                )
            )
        except TimeoutError:
            _LOGGER.error("Daily tier exceeded %s — continuing to monthly", BACKFILL_TIER_TIMEOUT)
        except BACKFILL_STOP_ERRORS as exc:
            await _async_stop_backfill(coordinator, days, exc)
            return

    marker_retained = fatal_stop or coordinator.import_store.dirty_from is not None
    remaining = [] if marker_retained else [d for d in days if d.isoformat() not in store.completed_local_dates]
    if remaining and daily_report.deferred:
        # A deferred DAILY batch imported nothing and left its days
        # incomplete. The monthly tier would close them without statistics
        # when it skips a period for finer days in the same month. Skip it
        # this run; the targets stay set and the next run retries the days.
        _LOGGER.warning(
            "Backfill monthly tier skipped: a daily import was deferred; %s day(s) stay incomplete for the next run",
            len(remaining),
        )
        remaining = []
    if remaining:
        _LOGGER.info("Backfill monthly tier for %s incomplete day(s)", len(remaining))
        try:
            await asyncio.wait_for(
                _async_backfill_monthly(
                    hass,
                    entry_id,
                    coordinator,
                    remaining[0],
                    remaining[-1],
                    blocked_days=blocked_days,
                ),
                timeout=BACKFILL_TIER_TIMEOUT.total_seconds(),
            )
        except TimeoutError:
            _LOGGER.error("Monthly tier exceeded %s — leaving remaining days incomplete", BACKFILL_TIER_TIMEOUT)
        except BACKFILL_STOP_ERRORS as exc:
            await _async_stop_backfill(coordinator, days, exc)
            return

    remaining = [d for d in days if d.isoformat() not in store.completed_local_dates]
    # Drop the failure records of days this job fetched and completed. A day
    # that was already complete when the job started was skipped, so it keeps
    # its record: a later correction fetch of it failed, and the retry (poll or
    # `retry_failed_ranges`) still has to check it again. Days outside this
    # job's range keep their record too.
    in_job = {d.isoformat() for d in days}
    fetched = {d.isoformat() for d in incomplete}
    completed = set(store.completed_local_dates)
    store.failed_local_dates = [iso for iso in store.failed_local_dates if iso not in fetched or iso not in completed]
    await coordinator.async_save_store()

    if not remaining or (len(remaining) == 1 and remaining[0].isoformat() == store.pending_publication):
        # The correction poll owns the unfinished tail. Do not mark it complete or resume the whole history job.
        store.target_start = None
        store.target_end = None
        await coordinator.async_save_store()
        coordinator.complete_sync_job(message="History checked" if remaining else "Backfill done")
        await coordinator.async_persist_sync_progress()
    else:
        failed_in_job = store.unresolved_dates() & in_job
        incomplete_count = len(remaining) - int(store.pending_publication in in_job)
        message = f"Incomplete days={incomplete_count} failed={len(failed_in_job)}"
        if daily_report.deferred:
            message += "; daily import deferred"
        coordinator.fail_sync_job(message)
        await coordinator.async_persist_sync_progress()
