"""Bill PDF index helpers: identities, retained files, download retry wait, retention."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .bill_pdf_models import (
    BillPdfDownloadAttempt,
    BillPdfFileRecord,
    BillPdfForm,
    BillPdfIndexEntry,
    BillPdfRetention,
)

if TYPE_CHECKING:
    from .store import ImportStoreData

# After a failed download of one bill and form, wait 12 hours, then twice as
# long after each further failure, up to a week. There is no final stop: PGE
# may publish a statement PDF late.
BILL_PDF_RETRY_BASE = timedelta(hours=12)
BILL_PDF_RETRY_MAX = timedelta(days=7)


def upsert_bill_pdf_identity(
    store: ImportStoreData,
    *,
    bill_date: str,
    encrypted_bill_id: str,
) -> BillPdfIndexEntry:
    """Insert or update a bill identity keyed by ``bill_date``.

    A new ``encrypted_bill_id`` for a known date forgets its failed download
    attempts, so the new id is tried on the next sync.
    """
    entry = store.bill_pdf_index.get(bill_date)
    if entry is None:
        entry = BillPdfIndexEntry(bill_date=bill_date, encrypted_bill_id=encrypted_bill_id)
        store.bill_pdf_index[bill_date] = entry
    elif entry.encrypted_bill_id != encrypted_bill_id:
        entry.encrypted_bill_id = encrypted_bill_id
        entry.attempts_by_form.clear()
    return entry


def set_bill_pdf_file(entry: BillPdfIndexEntry, file_record: BillPdfFileRecord) -> None:
    """Record a written file; a success forgets the failed attempts of that form."""
    entry.files[file_record.form] = file_record
    entry.attempts_by_form.pop(file_record.form, None)


def remove_bill_pdf_file_metadata(entry: BillPdfIndexEntry, form: str) -> None:
    entry.files.pop(form, None)


def record_bill_pdf_download_failure(
    entry: BillPdfIndexEntry,
    form: str,
    status: str,
    *,
    now: datetime,
) -> BillPdfDownloadAttempt:
    """Count one more failed download of ``form`` and start its retry wait."""
    previous = entry.attempts_by_form.get(form)
    attempt = BillPdfDownloadAttempt(
        status=status,
        attempted_at=now.isoformat(),
        count=(previous.count + 1) if previous is not None else 1,
    )
    entry.attempts_by_form[form] = attempt
    return attempt


def bill_pdf_retry_wait(count: int) -> timedelta:
    """``min(12 h * 2^(count - 1), 7 days)`` after ``count`` failures in a row."""
    if count <= 1:
        return BILL_PDF_RETRY_BASE
    # Past 2^4 the cap applies anyway; bounding the exponent avoids a huge int.
    return min(BILL_PDF_RETRY_BASE * (2 ** min(count - 1, 8)), BILL_PDF_RETRY_MAX)


def bill_pdf_retry_due(attempt: BillPdfDownloadAttempt | None, now: datetime) -> bool:
    """True when no failure is recorded or its retry wait has passed."""
    if attempt is None:
        return True
    try:
        attempted_at = datetime.fromisoformat(attempt.attempted_at)
    except ValueError:
        return True
    if attempted_at.tzinfo is None:
        return True
    return now >= attempted_at + bill_pdf_retry_wait(attempt.count)


def _retention_limit(retention: BillPdfRetention | str, rolling_count: int) -> int | None:
    """How many newest bills a retention keeps; ``None`` keeps every bill."""
    value = retention.value if isinstance(retention, BillPdfRetention) else str(retention)
    if value == BillPdfRetention.ALL_IMPORTED.value:
        return None
    if value == BillPdfRetention.ROLLING_N.value:
        return max(1, rolling_count)
    return 1


def eligible_bill_pdf_entries(
    store: ImportStoreData,
    *,
    retention: BillPdfRetention | str,
    rolling_count: int = 12,
    extra_bill_dates: set[str] | None = None,
) -> list[BillPdfIndexEntry]:
    """Bills to download: the newest N bills in the index plus ``extra_bill_dates``, newest first."""
    entries = sorted(store.bill_pdf_index.values(), key=lambda e: e.bill_date, reverse=True)
    if not entries:
        return []
    limit = _retention_limit(retention, rolling_count)
    selected = list(entries) if limit is None else entries[:limit]
    if extra_bill_dates:
        for entry in entries:
            if entry.bill_date in extra_bill_dates and entry not in selected:
                selected.append(entry)
        selected.sort(key=lambda e: e.bill_date, reverse=True)
    return selected


def retained_bill_pdf_relpaths(
    store: ImportStoreData,
    *,
    retention: BillPdfRetention | str,
    configured_form: BillPdfForm | str,
    rolling_count: int = 12,
    extra_bill_dates: set[str] | None = None,
) -> set[str]:
    """Files to keep: the newest N bills that have a file in ``configured_form``.

    Computed after a sync's downloads, so a bill whose PDF is not ready yet (or
    failed to download) does not push the previous file out under ``latest``.
    Bills named in ``extra_bill_dates`` (a ``download_bill_pdf`` call) keep
    their file as well until the next sync.
    """
    form = configured_form.value if isinstance(configured_form, BillPdfForm) else str(configured_form)
    with_file = sorted(
        (e for e in store.bill_pdf_index.values() if form in e.files),
        key=lambda e: e.bill_date,
        reverse=True,
    )
    limit = _retention_limit(retention, rolling_count)
    kept = with_file if limit is None else with_file[:limit]
    relpaths = {e.files[form].relpath for e in kept}
    if extra_bill_dates:
        relpaths.update(e.files[form].relpath for e in with_file if e.bill_date in extra_bill_dates)
    return relpaths


def newest_bill_with_file(store: ImportStoreData, configured_form: str) -> BillPdfIndexEntry | None:
    """The newest bill that has a retained file in ``configured_form``."""
    candidates = [e for e in store.bill_pdf_index.values() if configured_form in e.files]
    if not candidates:
        return None
    return max(candidates, key=lambda e: e.bill_date)
