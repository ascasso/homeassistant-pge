"""Stored alert state: failure streaks and lifecycle baselines (fork issue 202).

``ImportStoreData.alert_state`` holds one ``AlertState``. Only
``alert_manager.AlertManager`` changes it; entities, repairs and diagnostics
read it. This module has no alert logic, so ``store.py`` can import it.

Loading never fails: ``from_dict`` turns a missing, wrongly typed or
malformed member into its default and drops unknown keys, so a Store written
by an older version (no ``alert_state`` key) or by a newer one loads cleanly.
A checkpoint reset keeps the field (it is not usage import progress).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

from .const import ALERT_PROGRAMS, ALERT_REASONS

# Keys of ``AlertState.account_baseline``. Dates are Pacific ``YYYY-MM-DD``
# (``alert_lifecycle.portal_date``); the amount is whole cents so a float
# rounding difference never reads as a change. The bill is kept as two
# members, its ``bill_date`` and its ``period_end``, so a bill is compared
# like with like when PGE sends one of them on one sync and both on the next.
BASELINE_BILL_DATE = "bill_date"
BASELINE_BILL_PERIOD_END = "bill_period_end"
BASELINE_AMOUNT_DUE_CENTS = "amount_due_cents"
BASELINE_DUE_DATE = "due_date"
BASELINE_LAST_PAYMENT_DATE = "last_payment_date"
BASELINE_AUTOPAY = "autopay"
ACCOUNT_BASELINE_KEYS: tuple[str, ...] = (
    BASELINE_BILL_DATE,
    BASELINE_BILL_PERIOD_END,
    BASELINE_AMOUNT_DUE_CENTS,
    BASELINE_DUE_DATE,
    BASELINE_LAST_PAYMENT_DATE,
    BASELINE_AUTOPAY,
)
_BASELINE_DATE_KEYS = frozenset(
    {BASELINE_BILL_DATE, BASELINE_BILL_PERIOD_END, BASELINE_DUE_DATE, BASELINE_LAST_PAYMENT_DATE}
)


def _load_count(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _load_bool(raw: Any) -> bool:
    return raw if isinstance(raw, bool) else False


def _load_reason(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and raw in ALERT_REASONS else None


def load_utc_iso(raw: Any) -> str | None:
    """An aware ISO timestamp string, or None for anything else."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return raw


def load_iso_date(raw: Any) -> str | None:
    """A date as ``YYYY-MM-DD``, or None for anything else.

    Any form ``date.fromisoformat`` reads (an ISO week date such as
    ``2026-W49-3``, or ``20261202``) is stored normalised, because the
    baselines compare dates as text.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _load_cents(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


@dataclass
class FailureStreak:
    """One run of consecutive failures (usage polls, billing syncs or logins)."""

    # Consecutive failed polls, syncs or logins.
    count: int = 0
    # UTC ISO of the first failure of the streak.
    since: str | None = None
    # Category (``const.ALERT_REASONS``) of the latest failure.
    reason: str | None = None
    # The ``*_failed`` alert was sent for this streak.
    alerted: bool = False

    @property
    def is_default(self) -> bool:
        return self.count == 0 and self.since is None and self.reason is None and not self.alerted

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> FailureStreak:
        if not isinstance(data, dict):
            return cls()
        return cls(
            count=_load_count(data.get("count")),
            since=load_utc_iso(data.get("since")),
            reason=_load_reason(data.get("reason")),
            alerted=_load_bool(data.get("alerted")),
        )


def load_account_baseline(raw: Any) -> dict[str, Any] | None:
    """Every key of ``ACCOUNT_BASELINE_KEYS``, each its type or None; None when not a dict."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ACCOUNT_BASELINE_KEYS:
        value = raw.get(key)
        if key in _BASELINE_DATE_KEYS:
            out[key] = load_iso_date(value)
        elif key == BASELINE_AMOUNT_DUE_CENTS:
            out[key] = _load_cents(value)
        else:
            out[key] = value if isinstance(value, bool) else None
    return out


def load_programs_baseline(raw: Any) -> dict[str, bool] | None:
    """Known program names with a bool; None when not a dict."""
    if not isinstance(raw, dict):
        return None
    return {name: value for name, value in raw.items() if name in ALERT_PROGRAMS and isinstance(value, bool)}


def load_program_candidates(raw: Any) -> dict[str, bool]:
    """Known program names with a bool; empty when not a dict."""
    return load_programs_baseline(raw) or {}


@dataclass
class AlertState:
    """Alert dedupe flags, failure streaks and lifecycle baselines."""

    usage: FailureStreak = field(default_factory=FailureStreak)
    billing: FailureStreak = field(default_factory=FailureStreak)
    # ``count`` is consecutive auth failures (the reauth sensor's attribute).
    auth: FailureStreak = field(default_factory=FailureStreak)
    # None means no baseline yet: the next live snapshot becomes the baseline
    # and sends nothing, so installing or upgrading never announces the bill
    # already on the account.
    account_baseline: dict[str, Any] | None = None
    programs_baseline: dict[str, bool] | None = None
    # Program -> an enrollment value that differs from the baseline, seen on
    # the latest billing sync. A flip is sent only when the next sync shows
    # it again: ``*_enrolled`` comes from the list request and is corrected
    # only when the best-effort detail request succeeds, so one sync can show
    # a flip that is not real.
    program_candidates: dict[str, bool] = field(default_factory=dict)
    last_alert_type: str | None = None
    last_alert_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> AlertState:
        if not isinstance(data, dict):
            return cls()
        last_type = data.get("last_alert_type")
        return cls(
            usage=FailureStreak.from_dict(data.get("usage")),
            billing=FailureStreak.from_dict(data.get("billing")),
            auth=FailureStreak.from_dict(data.get("auth")),
            account_baseline=load_account_baseline(data.get("account_baseline")),
            programs_baseline=load_programs_baseline(data.get("programs_baseline")),
            program_candidates=load_program_candidates(data.get("program_candidates")),
            last_alert_type=last_type if isinstance(last_type, str) and last_type else None,
            last_alert_at=load_utc_iso(data.get("last_alert_at")),
        )
