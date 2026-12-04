"""Download and retain bill PDFs after structured billing."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .bill_pdf import (
    BillPdfHostsUnavailableError,
    async_bill_pdf_exists,
    async_download_bill_pdf,
    async_gc_bill_pdf_files,
    async_write_bill_pdf,
    bill_pdf_authenticated_url,
)
from .bill_pdf_models import BillPdfDownloadStatus, BillPdfForm
from .bill_pdf_store import (
    bill_pdf_retry_due,
    eligible_bill_pdf_entries,
    newest_bill_with_file,
    record_bill_pdf_download_failure,
    remove_bill_pdf_file_metadata,
    retained_bill_pdf_relpaths,
    set_bill_pdf_file,
    upsert_bill_pdf_identity,
)
from .billing_models import AccountSnapshot, LedgerEvent, LedgerEventType
from .const import (
    CONF_BILL_PDF_FORM,
    CONF_BILL_PDF_RETENTION,
    CONF_BILL_PDF_ROLLING_COUNT,
    CONF_DOWNLOAD_BILL_PDFS,
    CONF_INCLUDE_BILLING,
    DEFAULT_BILL_PDF_FORM,
    DEFAULT_BILL_PDF_RETENTION,
    DEFAULT_BILL_PDF_ROLLING_COUNT,
    DEFAULT_DOWNLOAD_BILL_PDFS,
    DEFAULT_INCLUDE_BILLING,
    SYNC_PHASE_DOWNLOADING_PDFS,
)
from .exceptions import PGEAuthenticationError, PGEAuthorizationError, PGELoginConnectionError, PGERateLimitError
from .options import get_entry_option
from .store import ImportStoreData

if TYPE_CHECKING:
    from .coordinator import PGECoordinator

_LOGGER = logging.getLogger(__name__)


def index_bill_from_snapshot(store: ImportStoreData, snapshot: AccountSnapshot | None) -> None:
    """Upsert current bill identity from structured snapshot."""
    if snapshot is None or snapshot.bill is None:
        return
    bill = snapshot.bill
    if not bill.encrypted_bill_id or bill.bill_date is None:
        return
    upsert_bill_pdf_identity(
        store,
        bill_date=bill.bill_date.date().isoformat(),
        encrypted_bill_id=bill.encrypted_bill_id,
    )


def index_bill_from_ledger_event(store: ImportStoreData, event: LedgerEvent) -> None:
    """Upsert BILL ledger rows; ignore PAYMENT events."""
    if event.event_type != LedgerEventType.BILL:
        return
    if not event.encrypted_bill_id:
        return
    upsert_bill_pdf_identity(
        store,
        bill_date=event.date.date().isoformat(),
        encrypted_bill_id=event.encrypted_bill_id,
    )


def bill_pdf_downloads_enabled(entry: ConfigEntry) -> bool:
    """Bill PDFs are downloaded only with billing import and ``download_bill_pdfs`` both on."""
    return bool(get_entry_option(entry, CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING)) and bool(
        get_entry_option(entry, CONF_DOWNLOAD_BILL_PDFS, DEFAULT_DOWNLOAD_BILL_PDFS)
    )


def _configured_form(entry: ConfigEntry) -> BillPdfForm:
    return BillPdfForm(str(get_entry_option(entry, CONF_BILL_PDF_FORM, DEFAULT_BILL_PDF_FORM)))


async def async_sync_bill_pdfs(
    hass: HomeAssistant,
    coordinator: PGECoordinator,
    *,
    extra_bill_dates: set[str] | None = None,
    force_bill_dates: set[str] | None = None,
) -> dict[str, Any]:
    """Download missing bill PDFs, then drop files the retention no longer keeps.

    For each bill in the download set (the newest N bills in the index, plus
    ``extra_bill_dates``): a file already on disk is kept without being read;
    a bill with no file is downloaded unless its retry wait after a failed
    download is still running. ``force_bill_dates`` downloads again either way.
    """
    entry = coordinator.entry
    store = coordinator.import_store
    if not bill_pdf_downloads_enabled(entry):
        return {"skipped": True}

    account_key = coordinator.account_key
    auth = coordinator.auth_manager
    retention_value = str(get_entry_option(entry, CONF_BILL_PDF_RETENTION, DEFAULT_BILL_PDF_RETENTION))
    rolling_count = int(get_entry_option(entry, CONF_BILL_PDF_ROLLING_COUNT, DEFAULT_BILL_PDF_ROLLING_COUNT))
    configured_form = _configured_form(entry)
    form = configured_form.value

    eligible = eligible_bill_pdf_entries(
        store,
        retention=retention_value,
        rolling_count=rolling_count,
        extra_bill_dates=extra_bill_dates,
    )
    total = len(eligible)
    stats = {"total": total, "downloaded": 0, "kept": 0, "waiting": 0, "failed": 0, "removed": 0}
    last_failure: str | None = None
    now = datetime.now(UTC)

    for index, bill_entry in enumerate(eligible, start=1):
        bill_date = bill_entry.bill_date
        force = force_bill_dates is not None and bill_date in force_bill_dates
        existing_file = bill_entry.files.get(form)
        if existing_file is not None:
            if not force and await async_bill_pdf_exists(hass, account_key, existing_file.relpath):
                stats["kept"] += 1
                continue
            if not force:
                # The file is gone from disk: forget it and download it again.
                remove_bill_pdf_file_metadata(bill_entry, form)
        if not force and not bill_pdf_retry_due(bill_entry.attempts_by_form.get(form), now):
            stats["waiting"] += 1
            continue

        _set_phase(coordinator, SYNC_PHASE_DOWNLOADING_PDFS, f"PDFs {index}/{total} — downloading statement")
        try:
            pdf_bytes = await async_download_bill_pdf(hass, auth, bill_entry.encrypted_bill_id, configured_form)
        except (
            PGEAuthenticationError,
            PGERateLimitError,
            PGEAuthorizationError,
            PGELoginConnectionError,
            BillPdfHostsUnavailableError,
        ) as exc:
            # Not this bill's fault: no retry wait for it, and no further
            # bill would get through this sync either. A 403 is a firewall or
            # gateway refusal: requests differ only in the encrypted bill id,
            # so the next bill would meet it too (fork issue 125). A failed
            # login or no host left is an outage (fork issue 130).
            _LOGGER.debug("Bill PDF downloads stopped for this sync: %s", exc.__class__.__name__)
            if isinstance(exc, PGERateLimitError):
                last_failure = "rate_limited"
            elif isinstance(exc, PGEAuthorizationError):
                last_failure = "forbidden"
            elif isinstance(exc, (PGELoginConnectionError, BillPdfHostsUnavailableError)):
                last_failure = "unavailable"
            else:
                last_failure = "auth_failed"
            stats["failed"] += 1
            break
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Bill PDF download failed for %s: %s", bill_date, exc.__class__.__name__)
            last_failure = BillPdfDownloadStatus.DOWNLOAD_FAILED.value
            record_bill_pdf_download_failure(bill_entry, form, last_failure, now=now)
            stats["failed"] += 1
            continue

        if pdf_bytes is None:
            last_failure = BillPdfDownloadStatus.NOT_FOUND.value
            record_bill_pdf_download_failure(bill_entry, form, last_failure, now=now)
            stats["failed"] += 1
            continue

        try:
            file_record = await async_write_bill_pdf(hass, account_key, bill_date, configured_form, pdf_bytes)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Bill PDF write failed for %s: %s", bill_date, exc.__class__.__name__)
            last_failure = BillPdfDownloadStatus.WRITE_FAILED.value
            record_bill_pdf_download_failure(bill_entry, form, last_failure, now=now)
            stats["failed"] += 1
            continue
        set_bill_pdf_file(bill_entry, file_record)
        stats["downloaded"] += 1

    # Keep the newest N bills that have a file, counted after the downloads
    # above, so a new bill whose PDF is not there yet never costs the previous
    # file. A file deleted here also leaves the index.
    keep = retained_bill_pdf_relpaths(
        store,
        retention=retention_value,
        configured_form=configured_form,
        rolling_count=rolling_count,
        extra_bill_dates=extra_bill_dates,
    )
    try:
        await async_gc_bill_pdf_files(hass, account_key, keep)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Bill PDF file cleanup failed", exc_info=True)
    else:
        for bill_entry in store.bill_pdf_index.values():
            for file_form, record in list(bill_entry.files.items()):
                if record.relpath not in keep:
                    remove_bill_pdf_file_metadata(bill_entry, file_form)
                    stats["removed"] += 1

    store.bill_pdf_last_success = now.isoformat()
    if last_failure is not None:
        store.bill_pdf_last_error = last_failure
    elif stats["waiting"] == 0:
        store.bill_pdf_last_error = None
    await coordinator.async_save_store()

    coordinator.bill_pdf_summary = build_bill_pdf_summary(store, form, entry_id=entry.entry_id)
    return stats


def build_bill_pdf_summary(store: ImportStoreData, configured_form: str, *, entry_id: str) -> dict[str, Any]:
    """Coordinator and websocket payload for the newest bill with a file in ``configured_form``.

    ``{bill_date, form, path, url}``, or ``{}`` when no such file is retained.
    ``path`` is relative to the Home Assistant config directory. ``url`` is the
    authenticated API path of this entry's file (admin login required); it is
    never a ``/local/`` link.
    """
    latest = newest_bill_with_file(store, configured_form)
    if latest is None:
        return {}
    file_record = latest.files[configured_form]
    summary: dict[str, Any] = {
        "bill_date": latest.bill_date,
        "form": configured_form,
        "path": file_record.relpath,
    }
    try:
        summary["url"] = bill_pdf_authenticated_url(entry_id, file_record.relpath)
    except ValueError:
        _LOGGER.debug("Bill PDF index holds an unexpected file path; no link published")
    return summary


def bill_pdf_summary_at_load(entry: ConfigEntry, store: ImportStoreData) -> dict[str, Any]:
    """Rebuild the summary from the Store at load, so the PDF opens before the first billing sync."""
    if not bill_pdf_downloads_enabled(entry):
        return {}
    return build_bill_pdf_summary(store, _configured_form(entry).value, entry_id=entry.entry_id)


def _set_phase(coordinator: PGECoordinator, phase: str, message: str) -> None:
    if not coordinator.sync_job_in_progress:
        return
    coordinator.update_sync_progress(phase=phase, message=message)
