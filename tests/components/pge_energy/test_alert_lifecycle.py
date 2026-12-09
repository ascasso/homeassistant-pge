"""Account and program diffs behind the lifecycle alerts (fork issue 202)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

import pytest

from custom_components.pge_energy.alert_lifecycle import (
    account_values,
    diff_account,
    diff_programs,
    portal_date,
    to_cents,
)
from custom_components.pge_energy.billing_models import AccountSnapshot, BillDetails, ProgramsSnapshot
from custom_components.pge_energy.time_util import PGE_TZ

# 2026-12-09 10:00 Pacific.
NOW = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)


def _pacific_midnight(day: date) -> datetime:
    """How ``billDetails`` dates arrive: Pacific midnight as a UTC instant (``07:00Z`` / ``08:00Z``)."""
    return datetime(day.year, day.month, day.day, tzinfo=PGE_TZ).astimezone(UTC)


def _date_only(day: date) -> datetime:
    """How ``billInfo.dueDate`` (``12/18/2026``) arrives: midnight UTC."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


DEFAULT_DUE = _date_only(date(2026, 12, 22))
DEFAULT_LAST_PAYMENT = _date_only(date(2026, 11, 20))


def _snapshot(
    *,
    bill_date: date | None = date(2026, 12, 4),
    period_end: date | None = date(2026, 12, 1),
    bill_amount: float | None = 312.35,
    kwh: float | None = 1358.5,
    amount_due: float | None = 312.35,
    due_date: datetime | None = DEFAULT_DUE,
    last_payment_date: datetime | None = DEFAULT_LAST_PAYMENT,
    autopay: bool | None = True,
    with_bill: bool = True,
) -> AccountSnapshot:
    bill = (
        BillDetails(
            amount_due=bill_amount,
            kwh=kwh,
            bill_date=_pacific_midnight(bill_date) if bill_date else None,
            due_date=_pacific_midnight(date(2026, 12, 22)),
            period_start=_pacific_midnight(date(2026, 11, 1)),
            period_end=_pacific_midnight(period_end) if period_end else None,
            encrypted_bill_id="ENCRYPTED-BILL",
        )
        if with_bill
        else None
    )
    return AccountSnapshot(
        account_number="0000012345",
        amount_due=amount_due,
        due_date=due_date,
        last_payment_amount=250.0,
        last_payment_date=last_payment_date,
        autopay_enrolled=autopay,
        paperless_enrolled=True,
        bill=bill,
        encrypted_account_number="ENCRYPTED-ACCT",
        encrypted_person_id="ENCRYPTED-PERSON",
        encrypted_premise_id="ENCRYPTED-PREMISE",
        encrypted_sa_id="ENCRYPTED-SA",
    )


def _baseline(**overrides) -> dict:
    base = account_values(_snapshot())
    base.update(overrides)
    return base


def _types(diff) -> list[str]:
    return [event.alert_type for event in diff.events]


# -- dates and cents -----------------------------------------------------------


def test_portal_date_reads_each_portal_form_as_the_meant_day():
    day = date(2026, 7, 30)
    # billDetails: Pacific midnight (07:00Z in summer, 08:00Z in winter).
    assert portal_date(_pacific_midnight(day)) == day
    assert portal_date(_pacific_midnight(date(2026, 12, 22))) == date(2026, 12, 22)
    # billInfo.dueDate "07/30/2026" parses to midnight UTC; its Pacific date
    # would be the 29th.
    assert portal_date(_date_only(day)) == day
    # One minute before Pacific midnight is still the previous Pacific day.
    assert portal_date(datetime(2026, 7, 30, 6, 59, tzinfo=UTC)) == date(2026, 7, 29)
    assert portal_date(datetime(2026, 7, 30, 7, 0, tzinfo=UTC)) == day
    assert portal_date(datetime(2026, 7, 30, 12, 0)) == day  # naive: its own date
    assert portal_date(None) is None


def test_both_due_date_forms_give_one_baseline_value():
    """Switching between the two portal forms is not a due date change."""
    a = account_values(_snapshot(due_date=_date_only(date(2026, 12, 22))))
    b = account_values(_snapshot(due_date=_pacific_midnight(date(2026, 12, 22))))
    assert a["due_date"] == b["due_date"] == "2026-12-22"
    assert diff_account(a, _snapshot(due_date=_pacific_midnight(date(2026, 12, 22))), NOW).events == []


@pytest.mark.parametrize(
    ("amount", "cents"),
    [
        (312.35, 31235),
        (0.1 + 0.2, 30),
        (0.3, 30),
        (12.345, 1235),  # half away from zero on the digits shown
        (12.344999, 1234),
        (3.005, 301),
        (-3.005, -301),
        (0.0, 0),
        (None, None),
        (math.nan, None),
        (math.inf, None),
        (True, None),
    ],
)
def test_to_cents(amount, cents):
    assert to_cents(amount) == cents


# -- first snapshot ------------------------------------------------------------


def test_first_snapshot_is_the_baseline_and_sends_nothing():
    diff = diff_account(None, _snapshot(bill_date=date(2026, 12, 8)), NOW)
    assert diff.events == []
    assert diff.stale_bill_date is None
    assert diff.baseline == {
        "bill_date": "2026-12-08",
        "amount_due_cents": 31235,
        "due_date": "2026-12-22",
        "last_payment_date": "2026-11-20",
        "autopay": True,
    }


def test_first_programs_snapshot_is_the_baseline_and_sends_nothing():
    diff = diff_programs(None, ProgramsSnapshot(time_of_day_enrolled=True, smart_battery_enrolled=None))
    assert diff.events == []
    assert diff.baseline == {"time_of_day": True}


# -- new_bill ------------------------------------------------------------------


def test_new_bill_fires_for_a_newer_recent_bill_with_its_payload():
    baseline = _baseline(bill_date="2026-11-04", amount_due_cents=29999)
    snap = _snapshot(bill_date=date(2026, 12, 4), bill_amount=312.345, kwh=1358.5, amount_due=312.345)
    diff = diff_account(baseline, snap, NOW)
    assert _types(diff) == ["new_bill", "amount_due_changed"]
    new_bill = diff.events[0].payload
    assert new_bill == {
        "bill_date": "2026-12-04",
        "period_start": "2026-11-01",
        "period_end": "2026-12-01",
        "amount": 312.35,
        "kwh": 1358.5,
        "due_date": "2026-12-22",
    }
    assert diff.events[1].payload["cause"] == "new_bill"
    assert diff.events[1].payload["amount_due"] == 312.35
    assert diff.events[1].payload["previous_amount_due"] == 299.99
    assert diff.baseline["bill_date"] == "2026-12-04"
    # Identifiers never reach a payload.
    text = repr([e.payload for e in diff.events])
    for secret in ("0000012345", "ENCRYPTED"):
        assert secret not in text


def test_same_bill_again_sends_nothing():
    baseline = _baseline()
    diff = diff_account(baseline, _snapshot(), NOW)
    assert diff.events == []
    assert diff.baseline == baseline


def test_older_bill_sends_nothing_and_does_not_move_the_baseline_back():
    baseline = _baseline(bill_date="2026-12-04")
    diff = diff_account(baseline, _snapshot(bill_date=date(2026, 11, 4)), NOW)
    assert diff.events == []
    assert diff.baseline["bill_date"] == "2026-12-04"
    assert diff.stale_bill_date is None


@pytest.mark.parametrize(("age_days", "fires"), [(0, True), (7, True), (8, False), (40, False)])
def test_new_bill_maximum_age(age_days, fires):
    bill_day = NOW.astimezone(PGE_TZ).date() - timedelta(days=age_days)
    baseline = _baseline(bill_date="2026-10-01")
    diff = diff_account(baseline, _snapshot(bill_date=bill_day), NOW)
    assert ("new_bill" in _types(diff)) is fires
    # Either way the baseline moves, so the bill is never announced later.
    assert diff.baseline["bill_date"] == bill_day.isoformat()
    assert diff.stale_bill_date == (None if fires else bill_day.isoformat())


def test_maximum_age_counts_pacific_days_near_midnight():
    """At 23:30 Pacific on the 11th a bill dated the 4th is 7 days old (UTC is already the 12th)."""
    late = datetime(2026, 12, 12, 7, 30, tzinfo=UTC)  # 2026-12-11 23:30 PST
    diff = diff_account(_baseline(bill_date="2026-11-04"), _snapshot(bill_date=date(2026, 12, 4)), late)
    assert "new_bill" in _types(diff)
    early = datetime(2026, 12, 12, 8, 30, tzinfo=UTC)  # 2026-12-12 00:30 PST
    diff = diff_account(_baseline(bill_date="2026-11-04"), _snapshot(bill_date=date(2026, 12, 4)), early)
    assert "new_bill" not in _types(diff)
    assert diff.stale_bill_date == "2026-12-04"


def test_bill_key_falls_back_to_period_end():
    baseline = _baseline(bill_date="2026-11-01")
    diff = diff_account(baseline, _snapshot(bill_date=None, period_end=date(2026, 12, 2)), NOW)
    assert _types(diff)[0] == "new_bill"
    assert diff.events[0].payload["bill_date"] == "2026-12-02"


def test_missing_bill_keeps_the_known_bill_date():
    baseline = _baseline(bill_date="2026-12-04")
    diff = diff_account(baseline, _snapshot(with_bill=False), NOW)
    assert diff.events == []
    assert diff.baseline["bill_date"] == "2026-12-04"


def test_bill_date_after_none_is_stored_silently():
    baseline = _baseline(bill_date=None)
    diff = diff_account(baseline, _snapshot(bill_date=date(2026, 12, 4)), NOW)
    assert diff.events == []
    assert diff.baseline["bill_date"] == "2026-12-04"


# -- amount_due_changed --------------------------------------------------------


def test_amount_change_after_a_payment_has_cause_payment():
    baseline = _baseline(amount_due_cents=31235, last_payment_date="2026-11-20")
    snap = _snapshot(amount_due=0.0, last_payment_date=_date_only(date(2026, 12, 8)))
    diff = diff_account(baseline, snap, NOW)
    assert _types(diff) == ["amount_due_changed"]
    assert diff.events[0].payload == {
        "amount_due": 0.0,
        "previous_amount_due": 312.35,
        "due_date": "2026-12-22",
        "previous_due_date": "2026-12-22",
        "cause": "payment",
    }
    assert diff.baseline["last_payment_date"] == "2026-12-08"


def test_amount_change_with_nothing_else_has_cause_other():
    diff = diff_account(_baseline(amount_due_cents=31235), _snapshot(amount_due=300.0), NOW)
    assert _types(diff) == ["amount_due_changed"]
    assert diff.events[0].payload["cause"] == "other"


def test_amount_change_with_a_stale_new_bill_still_has_cause_new_bill():
    baseline = _baseline(bill_date="2026-09-01", amount_due_cents=10000)
    diff = diff_account(baseline, _snapshot(bill_date=date(2026, 10, 1)), NOW)
    assert _types(diff) == ["amount_due_changed"]
    assert diff.events[0].payload["cause"] == "new_bill"


def test_float_noise_below_a_cent_is_not_a_change():
    diff = diff_account(_baseline(amount_due_cents=30), _snapshot(amount_due=0.1 + 0.2), NOW)
    assert diff.events == []
    diff = diff_account(_baseline(amount_due_cents=1235), _snapshot(amount_due=12.345), NOW)
    assert diff.events == []


def test_one_cent_is_a_change():
    diff = diff_account(_baseline(amount_due_cents=31235), _snapshot(amount_due=312.36), NOW)
    assert _types(diff) == ["amount_due_changed"]
    assert diff.events[0].payload["amount_due"] == 312.36


def test_due_date_one_minute_across_pacific_midnight_is_a_change():
    baseline = _baseline(due_date="2026-12-22")
    before = _snapshot(due_date=datetime(2026, 12, 23, 7, 59, tzinfo=UTC))  # 2026-12-22 23:59 PST
    assert diff_account(baseline, before, NOW).events == []
    after = _snapshot(due_date=datetime(2026, 12, 23, 8, 0, tzinfo=UTC))  # 2026-12-23 00:00 PST
    diff = diff_account(baseline, after, NOW)
    assert _types(diff) == ["amount_due_changed"]
    assert diff.events[0].payload["due_date"] == "2026-12-23"
    assert diff.events[0].payload["previous_due_date"] == "2026-12-22"


@pytest.mark.parametrize("side", ["baseline", "snapshot"])
def test_none_on_either_side_never_fires(side):
    if side == "baseline":
        baseline = _baseline(amount_due_cents=None, due_date=None, autopay=None, bill_date=None)
        snap = _snapshot(amount_due=1.0, due_date=_date_only(date(2027, 1, 5)), autopay=False)
    else:
        baseline = _baseline(amount_due_cents=500, autopay=True)
        snap = _snapshot(amount_due=None, due_date=None, autopay=None, with_bill=False, last_payment_date=None)
    diff = diff_account(baseline, snap, NOW)
    assert diff.events == []
    if side == "snapshot":
        # A known value is never overwritten by None.
        assert diff.baseline == baseline
    else:
        assert diff.baseline["amount_due_cents"] == 100
        assert diff.baseline["autopay"] is False


def test_older_payment_date_does_not_move_the_baseline_back():
    baseline = _baseline(last_payment_date="2026-12-01")
    diff = diff_account(baseline, _snapshot(last_payment_date=_date_only(date(2026, 11, 1))), NOW)
    assert diff.baseline["last_payment_date"] == "2026-12-01"


# -- autopay and programs --------------------------------------------------------


def test_autopay_flip():
    diff = diff_account(_baseline(autopay=True), _snapshot(autopay=False), NOW)
    assert _types(diff) == ["autopay_changed"]
    assert diff.events[0].payload == {"enrolled": False, "previous": True}
    assert diff.baseline["autopay"] is False


def test_one_event_per_flipped_program():
    baseline = {"time_of_day": False, "peak_time_rebates": True, "smart_battery": True, "green_future": False}
    programs = ProgramsSnapshot(
        time_of_day_enrolled=True,
        peak_time_rebates_enrolled=False,
        smart_battery_enrolled=None,  # unknown: no event, keeps True
        green_future_enrolled=False,  # unchanged
        smart_charging_enrolled=True,  # new value after none: silent
        time_of_day_eligible=False,  # eligibility is never compared
    )
    diff = diff_programs(baseline, programs)
    assert [e.payload for e in diff.events] == [
        {"program": "peak_time_rebates", "enrolled": False, "previous": True},
        {"program": "time_of_day", "enrolled": True, "previous": False},
    ]
    assert {e.alert_type for e in diff.events} == {"program_enrollment_changed"}
    assert diff.baseline == {
        "time_of_day": True,
        "peak_time_rebates": False,
        "smart_battery": True,
        "green_future": False,
        "smart_charging": True,
    }


def test_unchanged_programs_send_nothing():
    baseline = {"time_of_day": True}
    diff = diff_programs(baseline, ProgramsSnapshot(time_of_day_enrolled=True))
    assert diff.events == []
    assert diff.baseline == baseline
