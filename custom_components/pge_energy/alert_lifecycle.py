"""Account-lifecycle diffs for alerts (fork issue 202). Pure functions, no I/O.

``diff_account`` compares a live ``AccountSnapshot`` with the stored account
baseline and ``diff_programs`` a live ``ProgramsSnapshot`` with the programs
baseline. Each returns the new baseline and the events to send; the caller
(``AlertManager``) stores the one and queues the other in the same
synchronous block.

Rules:

- No baseline yet (``None``): the snapshot becomes the baseline and nothing
  fires. Installing or upgrading never announces what is already there.
- ``None`` on either side never fires, and a ``None`` in the snapshot never
  overwrites a known value (PGE drops fields at times). A value that appears
  where the baseline had ``None`` is stored with no event.
- ``new_bill``: the bill key is the Pacific date of ``bill.bill_date``, else
  of ``bill.period_end``. It fires only for a key newer than the baseline's
  and at most ``NEW_BILL_MAX_AGE_DAYS`` old. A newer key that is older than
  that moves the baseline with no event (``stale_bill_date`` tells the
  caller to log one INFO line). An equal or older key changes nothing.
- ``amount_due_changed``: the amount due in whole cents or the Pacific due
  date differs, both sides known. ``cause`` is ``new_bill`` when the bill key
  moved forward in the same snapshot, ``payment`` when the last payment date
  moved forward, else ``other``.
- ``autopay_changed`` and ``program_enrollment_changed`` (one per program):
  the flag flipped, both sides known. Eligibility and paperless are not
  compared.

Payloads carry dates, amounts, kWh and flags only: no account number,
encrypted id or server text.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from .alert_state import (
    ACCOUNT_BASELINE_KEYS,
    BASELINE_AMOUNT_DUE_CENTS,
    BASELINE_AUTOPAY,
    BASELINE_BILL_DATE,
    BASELINE_DUE_DATE,
    BASELINE_LAST_PAYMENT_DATE,
)
from .billing_models import AccountSnapshot, ProgramsSnapshot
from .const import (
    ALERT_AMOUNT_DUE_CHANGED,
    ALERT_AUTOPAY_CHANGED,
    ALERT_CAUSE_NEW_BILL,
    ALERT_CAUSE_OTHER,
    ALERT_CAUSE_PAYMENT,
    ALERT_NEW_BILL,
    ALERT_PROGRAM_ENROLLMENT_CHANGED,
    ALERT_PROGRAMS,
    NEW_BILL_MAX_AGE_DAYS,
)
from .time_util import PGE_TZ

_MIDNIGHT = time(0)


@dataclass(frozen=True)
class LifecycleEvent:
    """One alert to send: its type and its type-specific payload."""

    alert_type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class AccountDiff:
    baseline: dict[str, Any]
    events: list[LifecycleEvent] = field(default_factory=list)
    # A newer bill older than the maximum age: recorded with no event.
    stale_bill_date: str | None = None


@dataclass(frozen=True)
class ProgramsDiff:
    baseline: dict[str, bool]
    events: list[LifecycleEvent] = field(default_factory=list)


def portal_date(value: datetime | None) -> date | None:
    """The calendar date a portal date field means.

    ``billing_api._parse_date`` reads a date-only string (``billInfo.dueDate``
    is ``07/30/2026``) as midnight UTC, whose Pacific date is the day before.
    So an instant at exactly midnight UTC is taken as that UTC date; any other
    aware instant (``billDetails`` dates are Pacific midnight, ``07:00Z``) is
    taken as its Pacific date, and a naive value as its own wall-clock date.
    PGE sends no real instant at midnight UTC for a date field.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.date()
    utc = value.astimezone(UTC)
    if utc.time() == _MIDNIGHT:
        return utc.date()
    return value.astimezone(PGE_TZ).date()


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def to_cents(amount: float | None) -> int | None:
    """Whole cents, half away from zero on the decimal digits shown (12.345 -> 1235)."""
    if amount is None or isinstance(amount, bool):
        return None
    try:
        number = float(amount)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    try:
        return int((Decimal(str(number)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None


def _dollars(cents: int | None) -> float | None:
    return cents / 100 if cents is not None else None


def bill_key(snapshot: AccountSnapshot) -> date | None:
    """Pacific date of the bill: ``bill_date``, else ``period_end``."""
    bill = snapshot.bill
    if bill is None:
        return None
    return portal_date(bill.bill_date) or portal_date(bill.period_end)


def account_values(snapshot: AccountSnapshot) -> dict[str, Any]:
    """The snapshot's baseline values (``None`` where PGE left a field out)."""
    key = bill_key(snapshot)
    return {
        BASELINE_BILL_DATE: _iso(key),
        BASELINE_AMOUNT_DUE_CENTS: to_cents(snapshot.amount_due),
        BASELINE_DUE_DATE: _iso(portal_date(snapshot.due_date)),
        BASELINE_LAST_PAYMENT_DATE: _iso(portal_date(snapshot.last_payment_date)),
        BASELINE_AUTOPAY: snapshot.autopay_enrolled if isinstance(snapshot.autopay_enrolled, bool) else None,
    }


def _newer(new: str | None, old: str | None) -> bool:
    """True when both are known and ``new`` is a later date (ISO dates sort as text)."""
    return new is not None and old is not None and new > old


def _changed(new: Any, old: Any) -> bool:
    return new is not None and old is not None and new != old


def _new_bill_payload(snapshot: AccountSnapshot, key: str) -> dict[str, Any]:
    bill = snapshot.bill
    due = portal_date(bill.due_date) if bill is not None else None
    if due is None:
        due = portal_date(snapshot.due_date)
    return {
        "bill_date": key,
        "period_start": _iso(portal_date(bill.period_start)) if bill is not None else None,
        "period_end": _iso(portal_date(bill.period_end)) if bill is not None else None,
        "amount": _dollars(to_cents(bill.amount_due)) if bill is not None else None,
        "kwh": bill.kwh if bill is not None else None,
        "due_date": _iso(due),
    }


def diff_account(baseline: dict[str, Any] | None, snapshot: AccountSnapshot, now: datetime) -> AccountDiff:
    """Compare a live account snapshot with the stored baseline (module docstring rules)."""
    values = account_values(snapshot)
    if baseline is None:
        return AccountDiff(baseline=values)
    old = {key: baseline.get(key) for key in ACCOUNT_BASELINE_KEYS}
    # A known value is never replaced by None.
    merged = {key: values[key] if values[key] is not None else old[key] for key in ACCOUNT_BASELINE_KEYS}
    events: list[LifecycleEvent] = []
    stale: str | None = None

    new_key = values[BASELINE_BILL_DATE]
    old_key = old[BASELINE_BILL_DATE]
    bill_moved = _newer(new_key, old_key)
    if new_key is not None and old_key is not None and not bill_moved:
        # Equal or older: never fires, never moves the baseline back.
        merged[BASELINE_BILL_DATE] = old_key
    if bill_moved and new_key is not None:
        today = now.astimezone(PGE_TZ).date()
        age_days = (today - date.fromisoformat(new_key)).days
        if age_days <= NEW_BILL_MAX_AGE_DAYS:
            events.append(LifecycleEvent(ALERT_NEW_BILL, _new_bill_payload(snapshot, new_key)))
        else:
            stale = new_key

    amount_changed = _changed(values[BASELINE_AMOUNT_DUE_CENTS], old[BASELINE_AMOUNT_DUE_CENTS])
    due_changed = _changed(values[BASELINE_DUE_DATE], old[BASELINE_DUE_DATE])
    if amount_changed or due_changed:
        if bill_moved:
            cause = ALERT_CAUSE_NEW_BILL
        elif _newer(values[BASELINE_LAST_PAYMENT_DATE], old[BASELINE_LAST_PAYMENT_DATE]):
            cause = ALERT_CAUSE_PAYMENT
        else:
            cause = ALERT_CAUSE_OTHER
        events.append(
            LifecycleEvent(
                ALERT_AMOUNT_DUE_CHANGED,
                {
                    "amount_due": _dollars(merged[BASELINE_AMOUNT_DUE_CENTS]),
                    "previous_amount_due": _dollars(old[BASELINE_AMOUNT_DUE_CENTS]),
                    "due_date": merged[BASELINE_DUE_DATE],
                    "previous_due_date": old[BASELINE_DUE_DATE],
                    "cause": cause,
                },
            )
        )
    if (
        old[BASELINE_LAST_PAYMENT_DATE] is not None
        and values[BASELINE_LAST_PAYMENT_DATE] is not None
        and not _newer(values[BASELINE_LAST_PAYMENT_DATE], old[BASELINE_LAST_PAYMENT_DATE])
    ):
        # An older payment date (a reordered history) does not move the
        # baseline back, so it cannot make a later one look new again.
        merged[BASELINE_LAST_PAYMENT_DATE] = old[BASELINE_LAST_PAYMENT_DATE]

    if _changed(values[BASELINE_AUTOPAY], old[BASELINE_AUTOPAY]):
        events.append(
            LifecycleEvent(
                ALERT_AUTOPAY_CHANGED,
                {"enrolled": values[BASELINE_AUTOPAY], "previous": old[BASELINE_AUTOPAY]},
            )
        )
    return AccountDiff(baseline=merged, events=events, stale_bill_date=stale)


def program_values(programs: ProgramsSnapshot) -> dict[str, bool]:
    """Known enrollment flags of ``ALERT_PROGRAMS`` (a program PGE left out is absent)."""
    out: dict[str, bool] = {}
    for name in ALERT_PROGRAMS:
        value = getattr(programs, f"{name}_enrolled", None)
        if isinstance(value, bool):
            out[name] = value
    return out


def diff_programs(baseline: dict[str, bool] | None, programs: ProgramsSnapshot) -> ProgramsDiff:
    """Compare live program enrollment with the stored baseline, one event per flip."""
    values = program_values(programs)
    if baseline is None:
        return ProgramsDiff(baseline=values)
    merged = dict(baseline)
    events: list[LifecycleEvent] = []
    for name in ALERT_PROGRAMS:
        if name not in values:
            continue
        new = values[name]
        previous = baseline.get(name)
        merged[name] = new
        if previous is not None and previous != new:
            events.append(
                LifecycleEvent(
                    ALERT_PROGRAM_ENROLLMENT_CHANGED,
                    {"program": name, "enrolled": new, "previous": previous},
                )
            )
    return ProgramsDiff(baseline=merged, events=events)
