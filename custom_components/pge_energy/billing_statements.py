"""Statement periods kept for the panel's cycle presets (fork issue 189).

The panel's Last cycle preset is the statement before the current one. The
current statement's dates are on the bill sensors; the earlier ones come from
the ``BILL`` rows of the payment history, which carry each statement's
``billingPeriodStartDate`` and ``billingPeriodEndDate``. The billing sync
records those dates (and the current statement's) in the import Store field
``billing_statements``, so they survive a restart with PGE unreachable, and the
websocket account payload hands them to the panel. Only the two dates are
kept: no amount, no bill id, nothing that names the account.

One rule decides which row is kept for one start: the account snapshot's
current bill wins over any ledger row, and among ledger rows of one walk the
row nearest the top of the payment history (newest first) wins.

The panel also needs to know whether the list can be missing statements
between the current one and the latest earlier one it holds. The import Store
field ``billing_statements_known_for`` is the current statement's start (ISO)
for which a ledger walk that began at the top of the payment history (offset 0)
reached either a ``BILL`` row of an earlier statement or the end of the
history. While it equals the current start, every statement from the current
one back to its predecessor has been recorded, or PGE lists none before it
(``previous_statement_known``). The list itself is never pruned by this; the
panel decides what to do with it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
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
    """Add or replace the period of one start; True when the stored list changed.

    A period needs both dates, time-zone aware, with the start before the end.
    Periods are keyed by their start: this record replaces a stored period with
    the same start. Callers decide precedence by what they record and when
    (see the module docstring). A zero-dollar statement counts like any other:
    only the dates are looked at.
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
    """Record the current statement of an account snapshot (it replaces a row with the same start)."""
    if snapshot is None or snapshot.bill is None:
        return False
    return record_statement_period(store, snapshot.bill.period_start, snapshot.bill.period_end)


def record_statements_from_ledger(
    store: ImportStoreData,
    events: Iterable[LedgerEvent],
    recorded: set[datetime] | None = None,
) -> bool:
    """Record the ``BILL`` rows of one payment-history page, top row first.

    ``recorded`` holds the starts already settled by this sync: the snapshot's
    current bill and the rows of earlier (newer) pages of the same walk. A row
    whose start is in it is skipped, so the snapshot wins over any ledger row
    and, among ledger rows, the row nearest the top of the history wins. Pass
    the same set for every page of one walk; each recorded start is added.
    Without one, the rows are compared only with each other.
    """
    if recorded is None:
        recorded = set()
    changed = False
    for event in events:
        start, end = event.period_start, event.period_end
        if event.event_type != LedgerEventType.BILL or start is None or end is None or start in recorded:
            continue
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            continue
        changed = record_statement_period(store, start, end) or changed
        recorded.add(start)
    return changed


# A stored start this close to the current one is the same date written in
# another time zone (UTC midnight against Pacific midnight), not an earlier one.
_SAME_DATE_SLACK = timedelta(hours=12)


def is_earlier_statement(start: datetime, end: datetime, current_start: datetime) -> bool:
    """True when ``start``..``end`` is a statement before the one starting at ``current_start``.

    A period that starts within ``_SAME_DATE_SLACK`` of the current start, or
    that lies mostly at or after it (a re-issued or shifted version of the
    current statement), is not an earlier statement. The panel applies the
    same mostly-inside rule on Pacific days (``lastCycleWindow`` in ``data.js``).
    """
    if start > current_start - _SAME_DATE_SLACK:
        return False
    inside = max(timedelta(0), end - current_start)
    return inside * 2 <= end - start


def page_reaches_previous(events: Iterable[LedgerEvent], current_start: datetime) -> bool:
    """True when a page holds a ``BILL`` row of a statement before ``current_start``."""
    for event in events:
        start, end = event.period_start, event.period_end
        if event.event_type != LedgerEventType.BILL or start is None or end is None:
            continue
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            continue
        if is_earlier_statement(start, end, current_start):
            return True
    return False


def mark_previous_statement_known(store: ImportStoreData, current_start: datetime) -> None:
    """Note that the list holds every statement back to the predecessor of ``current_start``."""
    store.billing_statements_known_for = current_start.isoformat()


def previous_statement_known(store: ImportStoreData, snapshot: AccountSnapshot | None) -> bool:
    """True when the stored list holds the current statement's predecessor, or PGE lists none.

    False with no current statement, before the first walk from the top of
    the payment history reached an earlier statement or the end (an older
    Store, a walk still resuming deep in the history, billing just turned
    on), and after a new current statement until such a walk ran again.
    """
    bill = snapshot.bill if snapshot is not None else None
    if bill is None or bill.period_start is None:
        return False
    return store.billing_statements_known_for == bill.period_start.isoformat()


def statement_periods_payload(store: ImportStoreData) -> list[dict[str, Any]]:
    """The stored periods for the panel, newest first (``[{"start", "end"}]``, ISO 8601)."""
    return [dict(entry) for entry in load_statement_periods(store.billing_statements)]
