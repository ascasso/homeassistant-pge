"""Statement periods kept for the panel's cycle presets (fork issue 189).

The panel's Last cycle preset is the statement before the current one. The
current statement's dates are on the bill sensors; the earlier ones come from
the ``BILL`` rows of the payment history, which carry each statement's
``billingPeriodStartDate`` and ``billingPeriodEndDate``. The billing sync
records those dates (and the current statement's) in the import Store field
``billing_statements``, so they survive a restart with PGE unreachable, and the
websocket account payload hands them to the panel. Only the two dates are
kept: no amount, no bill id, nothing that names the account.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .billing_models import AccountSnapshot, LedgerEvent, LedgerEventType

if TYPE_CHECKING:
    from .store import ImportStoreData

# Newest statements kept: a year of monthly statements plus the current one.
STATEMENT_HISTORY_LIMIT = 13


def parse_statement_period(raw: object) -> tuple[datetime, datetime] | None:
    """Return ``(start, end)`` of a stored ``{"start", "end"}`` entry, or None when invalid."""
    if not isinstance(raw, dict):
        return None
    start_raw, end_raw = raw.get("start"), raw.get("end")
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        return None
    try:
        start = datetime.fromisoformat(start_raw)
        end = datetime.fromisoformat(end_raw)
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        return None
    return start, end


def load_statement_periods(raw: object) -> list[dict[str, str]]:
    """Valid stored entries, newest start first, at most ``STATEMENT_HISTORY_LIMIT``."""
    if not isinstance(raw, list):
        return []
    by_start: dict[datetime, dict[str, str]] = {}
    for item in raw:
        period = parse_statement_period(item)
        if period is None:
            continue
        start, end = period
        by_start.setdefault(start, {"start": start.isoformat(), "end": end.isoformat()})
    newest_first = sorted(by_start.items(), key=lambda kv: kv[0], reverse=True)
    return [entry for _start, entry in newest_first[:STATEMENT_HISTORY_LIMIT]]


def record_statement_period(store: ImportStoreData, start: datetime | None, end: datetime | None) -> bool:
    """Add or update one statement period; True when the stored list changed.

    A period needs both dates, time-zone aware, with the start before the end.
    Periods are keyed by their start: a later record with the same start (a
    corrected statement) replaces the end. A zero-dollar statement counts like
    any other: only the dates are looked at.
    """
    if start is None or end is None or start.tzinfo is None or end.tzinfo is None or end <= start:
        return False
    # The loader keeps the first entry of each start, so the new one wins.
    updated = load_statement_periods([{"start": start.isoformat(), "end": end.isoformat()}, *store.billing_statements])
    if updated == store.billing_statements:
        return False
    store.billing_statements = updated
    return True


def record_statement_from_snapshot(store: ImportStoreData, snapshot: AccountSnapshot | None) -> bool:
    """Record the current statement of an account snapshot."""
    if snapshot is None or snapshot.bill is None:
        return False
    return record_statement_period(store, snapshot.bill.period_start, snapshot.bill.period_end)


def record_statements_from_ledger(store: ImportStoreData, events: Iterable[LedgerEvent]) -> bool:
    """Record the periods of the ``BILL`` rows of a payment-history page."""
    changed = False
    for event in events:
        if event.event_type != LedgerEventType.BILL:
            continue
        changed = record_statement_period(store, event.period_start, event.period_end) or changed
    return changed


def statement_periods_payload(store: ImportStoreData) -> list[dict[str, Any]]:
    """The stored periods for the panel, newest first (``[{"start", "end"}]``, ISO 8601)."""
    return [dict(entry) for entry in load_statement_periods(store.billing_statements)]
