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
was decided True by :class:`PreviousStatementScan`: going down from the top,
the first ``BILL``-typed row that is not a version of the current statement
had valid dates (so the list holds the statement directly before the current
one), or the walk read to the end of a history whose total PGE reported with no
such row (PGE lists none). While it equals the current start,
``previous_statement_known`` is True. The list itself is never pruned by this;
the panel decides what to do with it.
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


class PreviousStatementScan:
    """Whether a walk from the top of the payment history reached the current statement's predecessor.

    Feed it every response of one walk that began at offset 0, in order. Going
    down from the top, ``BILL`` rows that are the current statement (not
    earlier by :func:`is_earlier_statement`: its own row, a re-issued or
    shifted version, the same date in another time zone, or a later period)
    are passed over. The first other ``BILL``-typed row decides: with valid
    dates (both aware, start before end) it is the predecessor, so ``result``
    becomes True; without them (an adjustment, which PGE also types as a bill,
    or a statement whose dates did not parse) ``result`` becomes False, and
    nothing below it can change that. A response holding a row that did not
    parse at all decides False while undecided, whatever else it holds,
    because that row could be the predecessor and its place among the parsed
    rows is lost. The real end of the
    history with nothing decided means PGE lists no earlier statement, but only
    when PGE reported the total (``end_reached``). ``result`` stays None while
    undecided. A response read again (the ledger walk re-reads the last hour of
    a page) changes nothing: its rows were passed over the first time.
    """

    def __init__(self, current_start: datetime) -> None:
        self.current_start = current_start
        self.result: bool | None = None

    def feed(self, events: Iterable[LedgerEvent], *, unparsed_rows: int = 0) -> bool | None:
        """Read one response, top row first; return ``result``."""
        if self.result is not None:
            return self.result
        if unparsed_rows > 0:
            # Where that row sat among the parsed ones is lost.
            self.result = False
            return self.result
        for event in events:
            if event.event_type != LedgerEventType.BILL:
                continue
            start, end = event.period_start, event.period_end
            if start is None or end is None or start.tzinfo is None or end.tzinfo is None or end <= start:
                self.result = False
                return self.result
            if is_earlier_statement(start, end, self.current_start):
                self.result = True
                return self.result
        return self.result

    def end_reached(self, *, total_reported: bool) -> bool | None:
        """The walk read the last row of the history; return ``result``."""
        if self.result is None and total_reported:
            self.result = True
        return self.result


def mark_previous_statement_known(store: ImportStoreData, current_start: datetime) -> None:
    """Note that the list holds the predecessor of ``current_start``, or that PGE lists none."""
    store.billing_statements_known_for = current_start.isoformat()


def previous_statement_known(store: ImportStoreData, snapshot: AccountSnapshot | None) -> bool:
    """True when the stored list holds the statement directly before the current one, or PGE lists none.

    That is: a walk from the top of the payment history, made while the
    snapshot's current statement was current, decided True
    (:class:`PreviousStatementScan`). False with no current statement, before
    such a walk (an older Store, a walk still resuming deep in the history,
    billing just turned on), while no walk for this current statement was
    decided True (a ``BILL``-typed row without valid dates, or a row that did
    not parse, before any earlier statement; or an end of the history without
    a reported total), and after a new current statement until such a walk
    decided True again. The mark is only ever set: a walk decided False after
    one decided True for the same current statement does not clear it, because
    the list still holds the statement the earlier walk found.
    """
    bill = snapshot.bill if snapshot is not None else None
    if bill is None or bill.period_start is None:
        return False
    return store.billing_statements_known_for == bill.period_start.isoformat()


def statement_periods_payload(store: ImportStoreData) -> list[dict[str, Any]]:
    """The stored periods for the panel, newest first (``[{"start", "end"}]``, ISO 8601)."""
    return [dict(entry) for entry in load_statement_periods(store.billing_statements)]
