"""Orchestrate the billing / programs sync (soft-fail alongside usage).

Runs after a successful usage import on every poll and during Manual sync. It
never re-raises: any failure is recorded as ``billing_last_error`` so a billing
hiccup can never fail the usage poll.

Alerts (fork issue 202): the sync reports to ``coordinator.alerts`` only what
it fetched live in this run (never a snapshot rehydrated from the Store),
flushes right after the account and programs notes because the run saves the
Store again before it ends, and flushes once more in a ``finally`` for its run
at the end of a backfill job, which is not inside a poll. Every alert call
goes through ``_note_alert`` or ``_async_flush_alerts``, so nothing the alert
code raises can reach the sync's ``except`` (``billing_last_error``) or the
poll.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import aiohttp_client

from .bill_pdf_sync import async_sync_bill_pdfs, index_bill_from_ledger_event, index_bill_from_snapshot
from .billing_api import PGEBillingApiClient, ends_billing_sync
from .billing_models import (
    BillingFreshness,
    EnergyTrackerEstimates,
    LedgerEvent,
    NetMeteringSnapshot,
)
from .billing_statements import (
    PreviousStatementScan,
    mark_previous_statement_known,
    record_statement_from_snapshot,
    record_statements_from_ledger,
)
from .billing_statistics import (
    _floor_hour,
    async_import_billing_snapshot,
    async_import_ledger_events,
    async_import_programs_metrics,
    async_refresh_billing_lifetime_totals,
)
from .const import (
    CONF_INCLUDE_BILLING,
    DEFAULT_INCLUDE_BILLING,
    SYNC_PHASE_BILLING_HISTORY,
    SYNC_PHASE_BILLING_SNAPSHOT,
    SYNC_PHASE_PROGRAMS,
)
from .exceptions import (
    PGEAuthorizationError,
    PGEConnectionError,
    PGEDocumentRejectedError,
    PGEGraphQLError,
    PGERateLimitError,
    PGESchemaError,
)
from .options import get_entry_option
from .statistics import async_wait_recorder_queue

if TYPE_CHECKING:
    from .coordinator import PGECoordinator
    from .store import ImportStoreData

_LOGGER = logging.getLogger(__name__)


def _note_alert(name: str, note: Callable[[], None]) -> None:
    """Run one ``coordinator.alerts`` note; nothing it raises reaches the sync.

    The notes never raise by contract. This guard keeps an alert failure out
    of the sync's ``except`` (which would record it as ``billing_last_error``)
    even if that ever changes.
    """
    try:
        note()
    except Exception as err:  # noqa: BLE001 - alerts must never change the billing outcome
        _LOGGER.debug("PGE alert %s failed in the billing sync: %s", name, type(err).__name__)


async def _async_flush_alerts(coordinator: PGECoordinator) -> None:
    """Save and send the queued alerts; only a cancellation leaves this."""
    try:
        await coordinator.alerts.async_flush()
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - alerts must never change the billing outcome
        _LOGGER.debug("PGE alert flush failed in the billing sync: %s", type(err).__name__)


def _set_phase(coordinator: PGECoordinator, phase: str, message: str) -> None:
    """Update the live sync snapshot phase/message when a job is tracked."""
    if not coordinator.sync_job_in_progress:
        return
    coordinator.update_sync_progress(phase=phase, message=message)


async def async_run_billing_sync(
    hass: HomeAssistant,
    coordinator: PGECoordinator,
    *,
    page_limit: int = 15,
    max_pages: int = 50,
) -> None:
    """Fetch account snapshot, ledger history, and programs; dual-publish stats."""
    entry = coordinator.entry
    if not bool(get_entry_option(entry, CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING)):
        # Billing import is off: forget the lifecycle baselines, so turning it
        # back on starts from a new baseline instead of months of changes.
        _note_alert("drop_lifecycle_baseline", lambda: coordinator.alerts.drop_lifecycle_baseline())
        await _async_flush_alerts(coordinator)
        return

    account_key = coordinator.account_key
    account_id = coordinator.account_id
    auth = coordinator.auth_manager
    store = coordinator.import_store

    try:
        await auth.ensure_valid_token()
        session = aiohttp_client.async_get_clientsession(hass)
        client = PGEBillingApiClient(session, auth)

        # 1) Account snapshot + encrypted identity persistence -------------
        _set_phase(coordinator, SYNC_PHASE_BILLING_SNAPSHOT, "Billing snapshot")
        snapshot = await client.get_account_detail(account_id)
        auth.update_identity(
            encrypted_person_id=snapshot.encrypted_person_id,
            encrypted_account_number=snapshot.encrypted_account_number,
            encrypted_premise_id=snapshot.encrypted_premise_id,
            encrypted_sa_id=snapshot.encrypted_sa_id,
        )
        coordinator.persist_auth_to_entry()
        coordinator.account_snapshot = snapshot
        # Live snapshot only. Flush before anything below saves the Store, so
        # a moved baseline never reaches the disk with its alert unsent.
        _note_alert("note_account_snapshot", lambda: coordinator.alerts.note_account_snapshot(snapshot))
        await _async_flush_alerts(coordinator)
        index_bill_from_snapshot(store, snapshot)
        # Statement dates for the panel's Last cycle preset (fork issue 189).
        record_statement_from_snapshot(store, snapshot)

        now = datetime.now(UTC)
        await async_import_billing_snapshot(hass, account_key, account_id, snapshot, now)

        # 2) Paged payment / bill ledger ----------------------------------
        encrypted_account_number = auth.encrypted_account_number
        encrypted_person_id = auth.encrypted_person_id
        if encrypted_account_number and encrypted_person_id:
            await _async_page_ledger(
                hass,
                coordinator,
                client,
                account_number=account_id,
                encrypted_account_number=encrypted_account_number,
                encrypted_person_id=encrypted_person_id,
                page_limit=page_limit,
                max_pages=max_pages,
                current_bill_start=snapshot.bill.period_start if snapshot.bill is not None else None,
            )
        else:
            _LOGGER.debug("Skipping ledger paging — encrypted account/person id missing")

        # 3) Open-cycle estimates (portal Current Use) ---------------------
        if encrypted_account_number and encrypted_person_id:
            coordinator.tracker_estimates = await _async_fetch_tracker_estimates(
                client,
                encrypted_account_number=encrypted_account_number,
                encrypted_person_id=encrypted_person_id,
                previous=coordinator.tracker_estimates,
            )
        else:
            _LOGGER.debug("Skipping open-cycle estimates — encrypted account/person id missing")

        # 4) Programs ------------------------------------------------------
        encrypted_premise_id = auth.encrypted_premise_id
        encrypted_sa_id = auth.encrypted_sa_id
        if encrypted_account_number and encrypted_premise_id and encrypted_sa_id:
            _set_phase(coordinator, SYNC_PHASE_PROGRAMS, "Programs")
            programs = await client.get_programs(
                encrypted_account_number,
                encrypted_premise_id,
                encrypted_sa_id,
            )
            coordinator.programs_snapshot = programs
            # Live snapshot only; flushed before PTR detection saves the Store.
            _note_alert("note_programs", lambda: coordinator.alerts.note_programs(programs))
            await _async_flush_alerts(coordinator)
            await async_import_programs_metrics(hass, account_key, account_id, programs, datetime.now(UTC))
            await _async_check_ptr_detection(coordinator, programs)
        else:
            _LOGGER.debug("Skipping programs — encrypted premise/SA id missing")

        # 5) PGE's Time of Day vs Basic comparison (fork issue 214). Its own
        # step and best-effort: ``None`` (a failed request, or an answer
        # without this account) keeps the last-good snapshot; a null summary
        # PGE answered replaces it ("no comparison yet"). A failed login ends
        # the sync inside ``get_tod_summary``.
        if encrypted_person_id:
            tod_summary = await client.get_tod_summary(account_id, encrypted_person_id)
            if tod_summary is not None:
                coordinator.tod_summary = tod_summary
                store.tod_summary_snapshot = tod_summary.to_dict()
        else:
            _LOGGER.debug("Skipping Time of Day summary — encrypted person id missing")

        # 6) Net metering (gated on solar return history or net-metering program row)
        if encrypted_account_number and encrypted_premise_id:
            net_metering = await _async_fetch_net_metering(
                client,
                coordinator,
                encrypted_account_number=encrypted_account_number,
                encrypted_premise_id=encrypted_premise_id,
            )
            if net_metering is not None:
                coordinator.net_metering_snapshot = net_metering
                store.net_metering_snapshot = net_metering.to_dict()

        # No rate compare call: PGE rejected ``getRateCompare`` and its portal
        # no longer has such a query (fork issue 34). Step 5 is its successor.

        # 7) Lifetime totals + freshness ----------------------------------
        payments, billed = await async_refresh_billing_lifetime_totals(hass, account_key)
        coordinator.lifetime_payments_usd = payments
        coordinator.lifetime_billed_usd = billed

        # 8) Optional bill PDF download ------------------------------------
        await async_sync_bill_pdfs(hass, coordinator)

        success = datetime.now(UTC)
        coordinator.billing_freshness = BillingFreshness(last_success=success, last_error=None)
        store.billing_last_success = success.isoformat()
        store.billing_last_error = None
        # Persist account/programs/tracker so cold-boot soft-fail keeps sensors warm.
        _persist_warm_snapshots(coordinator, store)
        await coordinator.async_save_store()
        # After the save: a TimeoutError from it lands in the ``except``, which
        # notes the failure, so one run never notes a success and a failure.
        _note_alert("note_billing_succeeded", lambda: coordinator.alerts.note_billing_succeeded())
    except Exception as exc:  # noqa: BLE001 - billing is soft-fail by design
        message = str(exc)
        _LOGGER.warning("Billing sync soft-failed for %s: %s", account_key[:8], message)
        store.billing_last_error = message
        coordinator.billing_freshness = BillingFreshness(
            last_success=coordinator.billing_freshness.last_success,
            last_error=message,
        )
        # Keep any snapshots fetched before the failure so a restart plus failed
        # poll cannot drop account/programs/tracker sensors back to unknown.
        _persist_warm_snapshots(coordinator, store)
        try:
            await coordinator.async_save_store()
        except Exception:  # pragma: no cover - store failure is non-fatal
            _LOGGER.debug("Failed to persist billing_last_error", exc_info=True)
        # After this save, so no Store write sits between the note and the
        # flush below. The exception class gives the category; the message
        # (``billing_last_error``) never goes into an alert.
        failure = exc
        _note_alert("note_billing_failed", lambda: coordinator.alerts.note_billing_failed(failure))
    finally:
        # Sends what this run queued; its run at the end of a backfill job is
        # not inside a poll, whose own ``finally`` would flush.
        await _async_flush_alerts(coordinator)


async def _async_check_ptr_detection(coordinator: PGECoordinator, programs: Any) -> None:
    """Check for new PTR event dates from GraphQL and update detection state."""
    detail = programs.attributes.get("peak_time_rebate")
    if not isinstance(detail, dict):
        return
    events = detail.get("peak_time_events")
    if not isinstance(events, list):
        return
    await coordinator.ptr.async_check_detection(events)


def _persist_warm_snapshots(coordinator: PGECoordinator, store: ImportStoreData) -> None:
    """Copy last-good account/programs/tracker snapshots into the import Store."""
    if coordinator.account_snapshot is not None:
        store.account_snapshot = coordinator.account_snapshot.to_dict()
    if coordinator.programs_snapshot is not None:
        store.programs_snapshot = coordinator.programs_snapshot.to_dict()
    if coordinator.tracker_estimates is not None:
        store.tracker_estimates = coordinator.tracker_estimates.to_dict()


def _snapshot_has_values(snapshot: NetMeteringSnapshot) -> bool:
    """True when a fetched snapshot carries at least one non-null field.

    GraphQL commonly returns requested keys with ``null`` values; such a payload
    must not replace the retained last-good snapshot.
    """
    return any(value is not None for value in snapshot.attributes.values())


async def _async_fetch_tracker_estimates(
    client: PGEBillingApiClient,
    *,
    encrypted_account_number: str,
    encrypted_person_id: str,
    previous: EnergyTrackerEstimates | None,
) -> EnergyTrackerEstimates | None:
    """Fetch Current Use estimates, keeping the last good value on failure.

    These estimates are cosmetic next to usage/ledger data, so a failure here
    must not abort the rest of the billing sync. A failed login does
    (``ends_billing_sync``).
    """
    try:
        return await client.get_energy_tracker_estimates(
            encrypted_account_number,
            encrypted_person_id,
        )
    except (
        PGEGraphQLError,
        PGESchemaError,
        PGEConnectionError,
        PGERateLimitError,
        PGEAuthorizationError,
    ) as exc:
        if ends_billing_sync(client, exc):
            raise
        _LOGGER.debug("Open-cycle estimates unavailable: %s", exc)
        return previous


async def _async_fetch_net_metering(
    client: PGEBillingApiClient,
    coordinator: PGECoordinator,
    *,
    encrypted_account_number: str,
    encrypted_premise_id: str,
) -> NetMeteringSnapshot | None:
    """Gated net-metering fetch: only runs when solar export evidence exists.

    Any failure keeps the last-good snapshot, except one that ends the
    billing sync (``ends_billing_sync``).
    """
    has_return = coordinator.lifetime_return_kwh is not None and coordinator.lifetime_return_kwh > 0
    has_nm_program = False
    if coordinator.programs_snapshot is not None:
        for prog in coordinator.programs_snapshot.energy_shifting + coordinator.programs_snapshot.renewables:
            name = prog.program_name.lower().replace("-", "_").replace(" ", "_")
            if "net_meter" in name or "netmeter" in name:
                has_nm_program = True
                break
    if not has_return and not has_nm_program:
        return coordinator.net_metering_snapshot
    try:
        # GraphQL still uses encryptedAccountId; value is the encrypted account number.
        snapshot = await client.get_net_metering_details(encrypted_account_number, encrypted_premise_id)
    except PGEDocumentRejectedError as exc:
        if ends_billing_sync(client, exc):
            raise
        # The same document fails on every sync, so say so once at WARNING
        # instead of leaving it a silent DEBUG line (fork issue 34). The
        # WARNING carries no server text: a variable error can echo the
        # encrypted account and premise ids, which SECURITY.md keeps out of
        # logs above DEBUG.
        if not coordinator.net_metering_rejection_logged:
            coordinator.net_metering_rejection_logged = True
            _LOGGER.warning(
                "PGE rejected the net metering details request (HTTP 400); keeping the last-good values. "
                "Details and further rejections are logged at debug level"
            )
        _LOGGER.debug("Net metering details rejected by PGE: %s", exc)
        return coordinator.net_metering_snapshot
    except (
        PGEGraphQLError,
        PGESchemaError,
        PGEConnectionError,
        PGERateLimitError,
        PGEAuthorizationError,
    ) as exc:
        if ends_billing_sync(client, exc):
            raise
        _LOGGER.debug("Net metering details unavailable: %s", exc)
        return coordinator.net_metering_snapshot
    except Exception as exc:  # noqa: BLE001
        if ends_billing_sync(client, exc):
            raise
        _LOGGER.debug("Net metering fetch failed: %s", exc)
        return coordinator.net_metering_snapshot
    # PGE accepted the document, even with a null answer: a later rejection
    # is news again and warns again.
    coordinator.net_metering_rejection_logged = False
    if not snapshot.attributes or not _snapshot_has_values(snapshot):
        # A null/absent getNetMeteringDetails payload parses to an empty or
        # all-null snapshot; keep the last-good diagnostic data instead.
        return coordinator.net_metering_snapshot
    return snapshot


# Runs in a row that may end on an empty ledger page before the walk accepts it as the end.
_EMPTY_PAGE_RUN_LIMIT = 3


async def _async_page_ledger(
    hass: HomeAssistant,
    coordinator: PGECoordinator,
    client: PGEBillingApiClient,
    *,
    account_number: str,
    encrypted_account_number: str,
    encrypted_person_id: str,
    page_limit: int,
    max_pages: int,
    current_bill_start: datetime | None = None,
) -> None:
    """Import ledger rows a whole UTC hour at a time, checkpointing after each import.

    The feed is newest first and ``_async_import_sum_series`` replaces the
    total of each hour it writes, so the events of one hour must reach the
    recorder in one import. Requests ask for ``page_limit`` rows; the offset
    then moves by the number of rows the server actually sent (``row_count``),
    never by the requested or a computed count, because PGE's page cap is
    unknown (fork issue 70).

    Per response, ``batch`` is the pending rows plus this response's events:

    - End of the feed: import the whole batch.
    - Every row parsed: the rows of ``batch[-1]``'s hour may continue on the
      next page. Import everything before them and move the offset to the
      first of them, so they are fetched again with the rest of their hour.
      If the whole batch is that one hour, keep it pending instead.
    - A row did not parse: offsets no longer map to events, so keep the whole
      batch pending and move past this response.

    Every request counts toward ``max_pages``. Pending rows are never imported
    or checkpointed past when the budget runs out; the saved offset still
    points at the first of them. A response that is not the end of the feed,
    imports nothing and would not move the offset ends the run. A completed history only
    refreshes the newest page, minus its last hour when it may continue.

    An empty response before ``offset`` reaches ``total`` is not the end of the
    feed (fork issue 73): the run stops there, imports nothing more, keeps the
    saved offset and leaves the history incomplete, so the next sync retries.
    Runs that end that way are counted in the import Store
    (``billing_history_empty_runs``); on the ``_EMPTY_PAGE_RUN_LIMIT``th in a
    row the walk treats the page as the end, so a ``total`` PGE overstates
    cannot keep the history open forever. A run that imports rows or reaches
    the end resets the count. An empty response to a completed history's
    refresh changes nothing.

    Statement dates (fork issue 189): the ``BILL`` rows of every response are
    recorded top row first, with one set of settled starts for the whole walk
    that begins with ``current_bill_start`` (the snapshot's current bill, which
    the caller recorded first), so the snapshot and the row nearest the top of
    the history win their start. A walk that began at offset 0 feeds every
    response to a ``PreviousStatementScan`` and marks the predecessor of
    ``current_bill_start`` known when the scan decides True: the first
    ``BILL``-typed row below the current statement's own rows has valid dates,
    or the feed ends (not by the empty-page rule) on a response that reported
    its total.
    """
    store = coordinator.import_store
    account_key = coordinator.account_key
    account_id = coordinator.account_id

    already_complete = store.billing_history_complete
    offset = 0 if already_complete else max(0, store.billing_history_offset)
    requests = 0
    pending: list[LedgerEvent] = []
    # Statement starts settled in this walk: the snapshot's bill wins its start.
    settled_starts: set[datetime] = {current_bill_start} if current_bill_start is not None else set()
    # Only a walk from the top can tell whether the list holds the predecessor.
    scan = PreviousStatementScan(current_bill_start) if offset == 0 and current_bill_start is not None else None

    while requests < max_pages:
        page = await client.fetch_payment_history_page(
            encrypted_account_number,
            encrypted_person_id,
            account_number=account_number,
            limit=page_limit,
            offset=offset,
        )
        requests += 1
        events, total, row_count = page.events, page.total, page.row_count
        store.billing_history_total = total
        # Only the dates are recorded, so a row's hour batching does not matter
        # here (fork issue 189). The sync's save writes them.
        record_statements_from_ledger(store, events, settled_starts)
        if scan is not None and scan.result is None and scan.feed(events, unparsed_rows=row_count - len(events)):
            mark_previous_statement_known(store, scan.current_start)
        _set_phase(
            coordinator,
            SYNC_PHASE_BILLING_HISTORY,
            f"Billing history {min(offset + row_count, total)}/{total}",
        )
        batch = pending + events
        gave_up = False
        if row_count == 0 and offset < total:
            if already_complete:
                break
            empty_runs = store.billing_history_empty_runs + 1
            if empty_runs < _EMPTY_PAGE_RUN_LIMIT:
                # Not the end: keep the saved offset, leave pending rows unimported.
                store.billing_history_empty_runs = empty_runs
                _LOGGER.debug(
                    "Billing history page at offset %s of %s was empty (run %s of %s); retrying next sync",
                    offset,
                    total,
                    empty_runs,
                    _EMPTY_PAGE_RUN_LIMIT,
                )
                await coordinator.async_save_store()
                return
            _LOGGER.warning(
                "Billing history stayed empty at offset %s of %s over %s syncs; treating it as the end",
                offset,
                total,
                _EMPTY_PAGE_RUN_LIMIT,
            )
            gave_up = True
        reached_end = gave_up or offset + row_count >= total
        # The whole feed from the top was read: PGE lists no earlier statement,
        # if PGE said how long the feed is (fork issue 189).
        if (
            scan is not None
            and scan.result is None
            and reached_end
            and not gave_up
            and scan.end_reached(total_reported=page.total_reported)
        ):
            mark_previous_statement_known(store, scan.current_start)
        if reached_end:
            cut = len(batch)
            next_offset = offset + row_count
        else:
            cut = 0
            if len(events) == row_count:
                # The rows of the last hour on this page may continue on the next.
                boundary_hour = _floor_hour(batch[-1].date)
                cut = len(batch)
                while cut > 0 and _floor_hour(batch[cut - 1].date) == boundary_hour:
                    cut -= 1
                # Only rows of this response map to server offsets. Pending rows
                # left by a fully parsed page are all one hour, so a boundary
                # inside them means cut == 0; one inside rows left by an
                # unparsed page cannot be fetched again, so keep them pending.
                if cut < len(pending):
                    cut = 0
            if cut == 0:
                # One hour so far, or a row did not parse: fetch more first.
                pending = batch
                offset += row_count
                continue
            # Fetch the boundary hour's rows again with the rest of their hour.
            next_offset = offset + row_count - (len(batch) - cut)

        to_import = batch[:cut]
        pending = []
        if to_import:
            await async_import_ledger_events(hass, account_key, account_id, to_import)
            # The importer queues writes; the next page reads the running totals.
            if not await async_wait_recorder_queue(hass):
                # Not committed in time: stop before the checkpoint, so the next
                # sync fetches these rows again from the saved offset instead of
                # building totals that may miss them (fork issue 106).
                _LOGGER.debug("Billing history stopped at offset %s: the recorder has not committed the import", offset)
                return
            for event in to_import:
                index_bill_from_ledger_event(store, event)

        # Importing pending rows is progress even when the offset stays (the
        # next page starts a new hour); only a response that did neither ends
        # the run, so a server that never advances cannot loop.
        stalled = not reached_end and next_offset <= offset and not to_import
        offset = max(offset, next_offset)
        if not already_complete:
            if to_import or reached_end:
                store.billing_history_empty_runs = 0
            store.billing_history_offset = min(offset, total)
            store.billing_history_complete = reached_end
            await coordinator.async_save_store()

        if reached_end or already_complete:
            break
        if stalled:
            _LOGGER.debug("Billing history offset did not advance at %s; resuming next sync", offset)
            break
