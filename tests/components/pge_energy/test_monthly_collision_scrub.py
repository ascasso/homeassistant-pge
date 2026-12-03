"""Coarse DAILY/MONTHLY totals and hourly rows must never count the same energy twice.

A stored midnight row is a parked total only when the Store record lists its
date AND it is the only non-zero row of that day. Size never decides (issue 45).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from custom_components.pge_energy.const import COARSE_TIER_DAILY, COARSE_TIER_MONTHLY
from custom_components.pge_energy.statistics import (
    CoarseReconcile,
    _coarse_days_from_stored_shapes,
    _reconcile_coarse_fine_rows,
)
from custom_components.pge_energy.time_util import local_day_bounds

DAY = date(2026, 11, 20)
ISO = DAY.isoformat()


def _slots(day: date) -> list[datetime]:
    """Every hour of a Pacific local day, computed independently of the code under test."""
    start, end = local_day_bounds(day)
    out = []
    current = start
    while current < end:
        out.append(current)
        current += timedelta(hours=1)
    return out


def _stored(values: dict[datetime, float]) -> dict[datetime, dict[str, float]]:
    return {start: {"state": value} for start, value in values.items()}


def _complete_day(day: date, *, midnight: float, other: float = 1.0) -> dict[datetime, float]:
    slots = _slots(day)
    values = dict.fromkeys(slots, other)
    values[slots[0]] = midnight
    return values


@pytest.mark.parametrize("midnight", [12.0, 15.0, 60.0])
def test_issue_45_complete_day_with_large_midnight_hour_survives_reimport(midnight):
    """The issue's repro: a complete hourly day imported again changes nothing."""
    values = _complete_day(DAY, midnight=midnight)
    overlay = dict(values)

    outcome = _reconcile_coarse_fine_rows(_stored(values), overlay, coarse_starts={}, record={})

    assert overlay == values
    assert outcome == CoarseReconcile()
    assert sum(overlay.values()) == pytest.approx(midnight + 23.0)


def test_issue_45_cost_series_with_large_midnight_hour_survives_reimport():
    values = _complete_day(DAY, midnight=3.50, other=0.25)
    overlay = dict(values)

    outcome = _reconcile_coarse_fine_rows(_stored(values), overlay, coarse_starts={}, record={})

    assert overlay == values
    assert outcome == CoarseReconcile()


@pytest.mark.parametrize("total", [30.0, 5.0])
def test_daily_total_keeps_the_day_until_a_complete_hourly_day_replaces_it(total):
    """A 5 kWh total double-counted under the old 12 kWh size rule; now it is recorded."""
    slots = _slots(DAY)
    midnight = slots[0]
    record: dict[str, str] = {}

    # 1. DAILY total parked on an empty stored day.
    overlay = {midnight: total}
    outcome = _reconcile_coarse_fine_rows({}, overlay, coarse_starts={midnight: COARSE_TIER_DAILY}, record=record)
    assert overlay == {midnight: total}
    assert outcome.recorded == ((ISO, COARSE_TIER_DAILY),)
    outcome.apply_to(record)
    assert record == {ISO: COARSE_TIER_DAILY}

    # 2. Partial hours (including midnight) defer to the total.
    stored = {midnight: total}
    overlay = dict.fromkeys(slots[:6], 1.0)
    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts={}, record=record)
    assert midnight not in overlay
    assert overlay == dict.fromkeys(slots[1:6], 0.0)
    assert outcome.dropped == ()
    outcome.apply_to(record)
    stored.update(overlay)
    assert sum(stored.values()) == pytest.approx(total)

    # 3. The complete hourly day replaces the total and retires the record entry.
    overlay = dict.fromkeys(slots, 1.0)
    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts={}, record=record)
    assert overlay == dict.fromkeys(slots, 1.0)
    assert outcome.retired == (ISO,)
    outcome.apply_to(record)
    assert record == {}


def test_partial_hours_without_midnight_defer_to_a_recorded_daily_total():
    slots = _slots(DAY)
    overlay = dict.fromkeys(slots[3:8], 2.0)
    outcome = _reconcile_coarse_fine_rows(
        _stored({slots[0]: 28.0}), overlay, coarse_starts={}, record={ISO: COARSE_TIER_DAILY}
    )
    assert overlay == dict.fromkeys(slots[3:8], 0.0)
    assert outcome.adjusted == 5
    assert outcome.dropped == ()


def test_tip_day_with_only_a_large_midnight_hour_is_hourly_without_a_record():
    """PGE published hour 0 only; a 13 kWh hour must not be read as a total."""
    slots = _slots(DAY)
    stored = {slots[0]: 13.0}
    overlay = {slots[0]: 13.0, **dict.fromkeys(slots[1:5], 2.0)}
    expected = dict(overlay)

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts={}, record={})

    assert overlay == expected
    assert outcome == CoarseReconcile()


def test_stale_record_entry_on_a_complete_hourly_day_changes_nothing():
    """The record alone never zeroes: the stored rows must show a total too."""
    slots = _slots(DAY)
    stored = _complete_day(DAY, midnight=15.0)
    overlay = dict.fromkeys(slots[:4], 1.5)
    expected = dict(overlay)
    record = {ISO: COARSE_TIER_DAILY}

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts={}, record=record)

    assert overlay == expected
    assert outcome.stale == (ISO,)
    outcome.apply_to(record)
    assert record == {}


def test_incoming_daily_total_over_a_complete_stored_hourly_day_is_rejected():
    slots = _slots(DAY)
    stored = dict.fromkeys(slots, 1.0)
    overlay = {slots[0]: 30.0}
    record = {ISO: COARSE_TIER_DAILY}  # staged ahead of the import

    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record=record
    )

    assert overlay == {}
    assert outcome.rejected == (ISO,)
    assert outcome.recorded == ()
    outcome.apply_to(record)
    assert record == {}


def test_incoming_daily_total_over_a_partial_stored_day_zeroes_the_partial_hours():
    slots = _slots(DAY)
    stored = dict.fromkeys(slots[:6], 1.0)
    overlay = {slots[0]: 30.0}

    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={}
    )

    assert overlay == {slots[0]: 30.0, **dict.fromkeys(slots[1:6], 0.0)}
    assert outcome.recorded == ((ISO, COARSE_TIER_DAILY),)


def test_large_stored_midnight_beside_full_hours_is_kept_against_a_daily_total():
    """24 stored hours with a big midnight look exactly like real hourly detail."""
    slots = _slots(DAY)
    stored = _complete_day(DAY, midnight=175.0)
    overlay = {slots[0]: 175.0}
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={ISO: COARSE_TIER_DAILY}
    )
    assert overlay == {}
    assert outcome.rejected == (ISO,)


@pytest.mark.parametrize(
    ("day", "hours"),
    [(date(2026, 3, 8), 23), (date(2026, 7, 15), 24), (date(2026, 11, 1), 25)],
)
def test_complete_day_follows_the_local_day_length(day, hours):
    slots = _slots(day)
    assert len(slots) == hours
    iso = day.isoformat()
    record = {iso: COARSE_TIER_DAILY}
    stored = _stored({slots[0]: 30.0})

    full = dict.fromkeys(slots, 1.0)
    outcome = _reconcile_coarse_fine_rows(stored, full, coarse_starts={}, record=record)
    assert full == dict.fromkeys(slots, 1.0)
    assert outcome.retired == (iso,)

    # One hour short is still partial, so the total keeps the day.
    short = dict.fromkeys(slots[:-1], 1.0)
    outcome = _reconcile_coarse_fine_rows(stored, short, coarse_starts={}, record=record)
    assert slots[0] not in short
    assert set(short.values()) == {0.0}
    assert outcome.dropped == ()


def test_a_daily_total_is_never_made_complete_by_its_own_row():
    """A stored day of total + 23 zeroed hours is a total, not a complete hourly day."""
    slots = _slots(DAY)
    stored = {slots[0]: 28.0, **dict.fromkeys(slots[1:], 0.0)}
    overlay = {slots[0]: 31.0}
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={ISO: COARSE_TIER_DAILY}
    )
    assert overlay == {slots[0]: 31.0}
    assert outcome.recorded == ((ISO, COARSE_TIER_DAILY),)


def test_zero_daily_total_is_written_without_touching_hours_and_not_recorded():
    """A net-metered day can total zero: it carries no energy to defer to."""
    slots = _slots(DAY)
    stored = dict.fromkeys(slots[1:4], 1.0)
    overlay = {slots[0]: 0.0}
    record = {ISO: COARSE_TIER_DAILY}
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record=record
    )
    assert overlay == {slots[0]: 0.0}
    assert outcome.recorded == ()
    assert outcome.retired == (ISO,)


MONTH_DAY = date(2026, 9, 1)
MONTH_ISO = MONTH_DAY.isoformat()


def test_incoming_monthly_total_on_an_empty_first_is_recorded():
    slots = _slots(MONTH_DAY)
    overlay = {slots[0]: 648.0}
    outcome = _reconcile_coarse_fine_rows({}, overlay, coarse_starts={slots[0]: COARSE_TIER_MONTHLY}, record={})
    assert overlay == {slots[0]: 648.0}
    assert outcome.recorded == ((MONTH_ISO, COARSE_TIER_MONTHLY),)


def test_incoming_monthly_total_is_rejected_when_finer_rows_carry_energy():
    """Written there it could never be recognized again; finer rows own the day."""
    slots = _slots(MONTH_DAY)
    stored = {slots[3]: 1.0}
    overlay = {slots[0]: 648.0}
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={slots[0]: COARSE_TIER_MONTHLY}, record={}
    )
    assert overlay == {}
    assert outcome.rejected == (MONTH_ISO,)


def test_incoming_monthly_total_replaces_a_stored_daily_total():
    slots = _slots(MONTH_DAY)
    stored = {slots[0]: 20.0}
    overlay = {slots[0]: 648.0}
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored),
        overlay,
        coarse_starts={slots[0]: COARSE_TIER_MONTHLY},
        record={MONTH_ISO: COARSE_TIER_MONTHLY},
    )
    assert overlay == {slots[0]: 648.0}
    assert outcome.recorded == ((MONTH_ISO, COARSE_TIER_MONTHLY),)


def test_recorded_monthly_total_retires_when_partial_hours_share_its_day():
    slots = _slots(MONTH_DAY)
    stored = {slots[0]: 648.0}
    overlay = dict.fromkeys(slots[1:4], 0.31)
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={}, record={MONTH_ISO: COARSE_TIER_MONTHLY}
    )
    assert overlay == {slots[0]: 0.0, **dict.fromkeys(slots[1:4], 0.31)}
    assert outcome.retired == (MONTH_ISO,)


def test_unrecorded_large_first_of_month_row_is_left_alone():
    """Without the record a 648 kWh row is not touched: no guess by size."""
    slots = _slots(MONTH_DAY)
    stored = {slots[0]: 648.0}
    overlay = dict.fromkeys(slots[1:4], 0.31)
    expected = dict(overlay)
    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts={}, record={})
    assert overlay == expected
    assert outcome == CoarseReconcile()


def test_batch_with_a_total_and_complete_hours_for_one_day_keeps_the_hours():
    """Backfill never mixes tiers for one day today; the rule still has to be safe."""
    slots = _slots(DAY)
    # Complete hours plus a coarse start in the same batch. The coarse start
    # cannot share the midnight key with an hourly row, so it sits off the hour.
    full = dict.fromkeys(slots, 1.0)
    coarse_start = slots[0] + timedelta(minutes=30)
    full[coarse_start] = 30.0
    outcome = _reconcile_coarse_fine_rows({}, full, coarse_starts={coarse_start: COARSE_TIER_DAILY}, record={})
    assert full == dict.fromkeys(slots, 1.0)
    assert outcome.rejected == (ISO,)

    # Partial hours in the same batch as a total defer to it.
    overlay = {**dict.fromkeys(slots[1:], 1.0), slots[0]: 30.0}
    outcome = _reconcile_coarse_fine_rows({}, overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={})
    assert overlay == {slots[0]: 30.0, **dict.fromkeys(slots[1:], 0.0)}
    assert outcome.recorded == ((ISO, COARSE_TIER_DAILY),)


def test_rejected_monthly_total_keeps_the_record_of_a_stored_daily_total():
    """Partial hours defer to the stored DAILY total; its record entry must survive."""
    slots = _slots(MONTH_DAY)
    overlay = {slots[0]: 648.0, **dict.fromkeys(slots[1:4], 1.0)}
    outcome = _reconcile_coarse_fine_rows(
        _stored({slots[0]: 20.0}),
        overlay,
        coarse_starts={slots[0]: COARSE_TIER_MONTHLY},
        record={MONTH_ISO: COARSE_TIER_DAILY},
    )
    assert overlay == dict.fromkeys(slots[1:4], 0.0)
    assert outcome.dropped == ()
    record = {MONTH_ISO: COARSE_TIER_DAILY}
    outcome.apply_to(record)
    assert record == {MONTH_ISO: COARSE_TIER_DAILY}


def test_other_days_in_the_stored_range_are_not_touched():
    slots = _slots(DAY)
    other = _slots(DAY - timedelta(days=1))
    stored = {other[0]: 30.0, other[1]: 0.0, slots[0]: 25.0}
    overlay = dict.fromkeys(slots[1:3], 1.0)
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored),
        overlay,
        coarse_starts={},
        record={ISO: COARSE_TIER_DAILY, (DAY - timedelta(days=1)).isoformat(): COARSE_TIER_DAILY},
    )
    assert overlay == dict.fromkeys(slots[1:3], 0.0)
    assert outcome.dropped == ()


# --- Rebuilding the record from stored shapes (one-time migration) ---------------------

TODAY = date(2026, 12, 3)


def test_shape_scan_records_totals_and_marks_damaged_days_for_download():
    damaged = date(2026, 11, 10)  # bug shape: midnight plus 23 zeroed hours
    single_completed = date(2026, 11, 11)  # DAILY total alone on a completed day
    single_open = date(2026, 11, 12)  # PGE still publishing: hour 0 only
    hourly = date(2026, 11, 13)  # real complete hourly day, big midnight
    today_rows = TODAY  # not closed yet

    stored: dict[datetime, float] = {}
    stored.update(_complete_day(damaged, midnight=20.0, other=0.0))
    stored[_slots(single_completed)[0]] = 25.0
    stored[_slots(single_open)[0]] = 13.0
    stored.update(_complete_day(hourly, midnight=60.0))
    stored.update(_complete_day(today_rows, midnight=9.0, other=0.0))

    totals, redownload = _coarse_days_from_stored_shapes(
        _stored(stored),
        completed={damaged.isoformat(), single_completed.isoformat(), hourly.isoformat()},
        today=TODAY,
        monthly_min=200.0,
    )

    assert totals == {
        damaged.isoformat(): COARSE_TIER_DAILY,
        single_completed.isoformat(): COARSE_TIER_DAILY,
    }
    assert redownload == {damaged.isoformat()}


def test_shape_scan_labels_first_of_month_totals_and_never_redownloads_them():
    big_first = date(2026, 9, 1)  # monthly-sized, with a zeroed sibling
    small_first = date(2026, 10, 1)  # small account: next day empty, so a period total
    daily_first = date(2026, 11, 1)  # damaged hourly day; the 2nd has rows

    stored: dict[datetime, float] = {}
    stored[_slots(big_first)[0]] = 300.0
    stored[_slots(big_first)[5]] = 0.0
    stored[_slots(small_first)[0]] = 150.0
    stored[_slots(small_first)[2]] = 0.0
    stored.update(_complete_day(daily_first, midnight=15.0, other=0.0))
    stored.update(_complete_day(date(2026, 11, 2), midnight=1.0))

    totals, redownload = _coarse_days_from_stored_shapes(
        _stored(stored), completed=set(), today=TODAY, monthly_min=200.0
    )

    assert totals == {
        big_first.isoformat(): COARSE_TIER_MONTHLY,
        small_first.isoformat(): COARSE_TIER_MONTHLY,
        daily_first.isoformat(): COARSE_TIER_DAILY,
    }
    assert redownload == {daily_first.isoformat()}


def test_shape_scan_ignores_days_with_more_than_one_non_zero_row():
    stored = {**_complete_day(DAY, midnight=175.0), **_complete_day(DAY + timedelta(days=1), midnight=0.0)}
    totals, redownload = _coarse_days_from_stored_shapes(
        _stored(stored), completed={ISO}, today=TODAY, monthly_min=200.0
    )
    assert totals == {}
    assert redownload == set()
