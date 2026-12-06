"""Coarse/fine rules found in review of issue 45.

Rule A: a stored midnight row equal to the incoming value of that hour, beside
other incoming hours with energy, is that hour's own value, not a day total.
Rule B: explicit null hours count toward a complete hourly day.
Rule C: a MONTHLY total is rejected when another day of its calendar month
already holds energy, and the stored rows of the 1st are kept as they are.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from custom_components.pge_energy.const import COARSE_TIER_DAILY, COARSE_TIER_MONTHLY
from custom_components.pge_energy.day_validation import validate_hourly_day
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import (
    CoarseReconcile,
    _dedupe_intervals,
    _directional_overlays,
    _reconcile_coarse_fine_rows,
    record_hourly_null_hours,
    stage_coarse_totals,
)
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import local_day_bounds

DAY = date(2026, 6, 10)
ISO = DAY.isoformat()


def _slots(day: date) -> list[datetime]:
    start, end = local_day_bounds(day)
    out = []
    while start < end:
        out.append(start)
        start += timedelta(hours=1)
    return out


def _stored(values: dict[datetime, float]) -> dict[datetime, dict[str, float]]:
    return {start: {"state": value} for start, value in values.items()}


def _iv(
    start: datetime,
    kwh: float | None,
    resolution: UsageResolution = UsageResolution.HOURLY,
    amount: float | None = None,
) -> UsageInterval:
    span = {
        UsageResolution.HOURLY: timedelta(hours=1),
        UsageResolution.DAILY: timedelta(days=1),
        UsageResolution.MONTHLY: timedelta(days=30),
    }[resolution]
    return UsageInterval(
        account_key="k",
        resolution=resolution,
        start=start,
        end=start + span,
        kwh=None if kwh is None else Decimal(str(kwh)),
        amount=None if amount is None else Decimal(str(amount)),
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


def _day_after(stored: dict[datetime, float], overlay: dict[datetime, float], day: date) -> dict[datetime, float]:
    """What the recorder holds for the day once ``overlay`` is written."""
    return {slot: overlay.get(slot, stored.get(slot, 0.0)) for slot in _slots(day)}


# --- Rule B: explicit null hours ----------------------------------------------------------


def test_overlays_list_null_hourly_rows_as_gaps_only():
    slots = _slots(DAY)
    overlays = _directional_overlays(
        [
            _iv(slots[0], 1.0),
            _iv(slots[1], None),
            _iv(_slots(DAY + timedelta(days=1))[0], None, UsageResolution.DAILY),
            _iv(_slots(date(2026, 7, 1))[0], None, UsageResolution.MONTHLY),
        ]
    )
    assert overlays.gap_starts == {slots[1]}
    assert slots[1] not in overlays.consumption


@pytest.mark.parametrize(("hour0", "expected_sum"), [(15.0, 37.0), (15.2, 37.2)])
def test_damaged_day_downloaded_again_with_a_null_hour_is_restored(hour0, expected_sum):
    """F1: the migration recorded a damaged day as "daily"; the re-download has one null hour.

    With hour 0 equal to the stored value both rules heal the day; with a value
    PGE revised (15.2) only rule B does.
    """
    slots = _slots(DAY)
    stored = {slot: 0.0 for slot in slots}
    stored[slots[0]] = 15.0  # real hour 0, the other hours zeroed by the old size rule
    batch = [_iv(slots[0], hour0)] + [_iv(slot, None if hour == 7 else 1.0) for hour, slot in enumerate(slots) if hour]
    assert validate_hourly_day(DAY, batch, clip_boundary=False) == (True, "complete_with_gap")

    overlays = _directional_overlays(_dedupe_intervals(batch))
    overlay = overlays.consumption
    incoming = dict(overlay)
    outcome = _reconcile_coarse_fine_rows(
        _stored(stored),
        overlay,
        coarse_starts=overlays.coarse_consumption,
        record={ISO: COARSE_TIER_DAILY},
        gap_starts=overlays.gap_starts,
    )

    assert overlay == incoming
    assert sum(_day_after(stored, overlay, DAY).values()) == pytest.approx(expected_sum)
    assert outcome.dropped == (ISO,)
    record = {ISO: COARSE_TIER_DAILY}
    outcome.apply_to(record)
    assert record == {}


def test_complete_day_with_a_null_midnight_retires_the_total_and_zeroes_its_row():
    slots = _slots(DAY)
    stored = {slots[0]: 30.0}
    overlay = dict.fromkeys(slots[1:], 1.0)

    outcome = _reconcile_coarse_fine_rows(
        _stored(stored),
        overlay,
        coarse_starts={},
        record={ISO: COARSE_TIER_DAILY},
        gap_starts={slots[0]},
    )

    assert overlay == {slots[0]: 0.0, **dict.fromkeys(slots[1:], 1.0)}
    assert outcome.retired == (ISO,)
    assert outcome.adjusted == 1
    assert sum(_day_after(stored, overlay, DAY).values()) == pytest.approx(23.0)


@pytest.mark.parametrize("gap_hours", [(), (12,)])
def test_partial_day_still_defers_to_a_recorded_daily_total(gap_hours):
    """Rule B needs every hour: ten hours (plus a null hour) are still partial."""
    slots = _slots(DAY)
    overlay = {slots[0]: 1.2, **dict.fromkeys(slots[1:10], 1.0)}

    outcome = _reconcile_coarse_fine_rows(
        _stored({slots[0]: 30.0}),
        overlay,
        coarse_starts={},
        record={ISO: COARSE_TIER_DAILY},
        gap_starts={slots[hour] for hour in gap_hours},
    )

    assert overlay == dict.fromkeys(slots[1:10], 0.0)
    assert outcome.dropped == ()


def test_null_hour_on_an_unrecorded_day_writes_and_erases_nothing():
    slots = _slots(DAY)
    stored = {slots[0]: 30.0, slots[5]: 2.0}
    overlay = {slot: 1.0 for slot in slots if slot not in (slots[0], slots[5])}
    incoming = dict(overlay)

    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={}, record={}, gap_starts={slots[0], slots[5]}
    )

    assert overlay == incoming
    assert outcome == CoarseReconcile()


# --- Rule A: the stored midnight row is the incoming hour 0 --------------------------------


@pytest.mark.parametrize("tier", [COARSE_TIER_DAILY, COARSE_TIER_MONTHLY])
def test_stale_entry_over_a_lone_real_hour_0_lets_partial_hours_land(tier):
    """F3: a failed DAILY import left its write-ahead entry over PGE's real hour 0."""
    day = date(2026, 9, 1) if tier == COARSE_TIER_MONTHLY else date(2026, 11, 20)
    iso = day.isoformat()
    slots = _slots(day)
    stored = {slots[0]: 2.0}
    overlay = {slots[0]: 2.0, **dict.fromkeys(slots[1:10], 1.5)}
    incoming = dict(overlay)

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts={}, record={iso: tier})

    assert overlay == incoming
    assert sum(_day_after(stored, overlay, day).values()) == pytest.approx(15.5)
    assert outcome.stale == (iso,)
    assert outcome.retired == ()
    assert outcome.adjusted == 0


@pytest.mark.parametrize("others", [None, 0.0])
def test_equal_midnight_without_other_energy_is_no_evidence(others):
    """Only hour 0, or hour 0 beside zero hours: the recorded total keeps the day."""
    slots = _slots(DAY)
    stored = {slots[0]: 2.0}
    overlay = {slots[0]: 2.0}
    if others is not None:
        overlay.update(dict.fromkeys(slots[1:10], others))

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts={}, record={ISO: COARSE_TIER_DAILY})

    assert sum(_day_after(stored, overlay, DAY).values()) == pytest.approx(2.0)
    assert outcome.dropped == ()


def test_midnight_value_just_off_the_stored_total_still_defers():
    """Rule A uses a tight tolerance: 15.001 beside a 15.0 total is not the same hour."""
    slots = _slots(DAY)
    overlay = {slots[0]: 15.001, **dict.fromkeys(slots[1:6], 1.0)}

    outcome = _reconcile_coarse_fine_rows(
        _stored({slots[0]: 15.0}), overlay, coarse_starts={}, record={ISO: COARSE_TIER_DAILY}
    )

    assert overlay == dict.fromkeys(slots[1:6], 0.0)
    assert outcome.dropped == ()


# --- Rule C: a MONTHLY total over a month that already holds energy -----------------------

SEPT = date(2025, 9, 1)
SEPT_ISO = SEPT.isoformat()


def _month_total(day: date, total: float = 600.0) -> tuple[dict[datetime, float], dict[datetime, str]]:
    start = _slots(day)[0]
    return {start: total}, {start: COARSE_TIER_MONTHLY}


def test_monthly_total_over_parked_daily_totals_is_kept_out():
    """F2: thirty DAILY totals already own September; the period total would count it twice."""
    stored = {_slots(SEPT + timedelta(days=offset))[0]: 20.0 for offset in range(30)}
    record = {(SEPT + timedelta(days=offset)).isoformat(): COARSE_TIER_DAILY for offset in range(30)}
    record[SEPT_ISO] = COARSE_TIER_MONTHLY  # the write-ahead overwrote the 1st
    overlay, coarse = _month_total(SEPT)

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts=coarse, record=record)

    assert overlay == {}
    assert outcome.kept == (SEPT_ISO,)
    assert outcome.recorded == ()
    assert outcome.dropped == ()
    before = dict(record)
    outcome.apply_to(record)
    assert record == before


def test_monthly_total_is_kept_out_by_hourly_rows_on_another_day():
    slots = _slots(date(2025, 9, 15))
    stored = dict.fromkeys(slots[3:6], 1.0)
    overlay, coarse = _month_total(SEPT)

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts=coarse, record={})

    assert overlay == {}
    assert outcome.kept == (SEPT_ISO,)
    assert outcome.dropped == ()


def test_monthly_total_can_be_imported_again_over_itself():
    overlay, coarse = _month_total(SEPT)
    stored = {_slots(SEPT)[0]: 600.0}

    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts=coarse, record={SEPT_ISO: COARSE_TIER_MONTHLY}
    )

    assert overlay == {_slots(SEPT)[0]: 600.0}
    assert outcome.recorded == ((SEPT_ISO, COARSE_TIER_MONTHLY),)
    assert outcome.kept == ()


def test_monthly_total_is_written_when_other_days_hold_only_zeros():
    stored = dict.fromkeys(_slots(date(2025, 9, 10)), 0.0)
    overlay, coarse = _month_total(SEPT)

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts=coarse, record={})

    assert overlay == {_slots(SEPT)[0]: 600.0}
    assert outcome.recorded == ((SEPT_ISO, COARSE_TIER_MONTHLY),)
    assert outcome.kept == ()


@pytest.mark.parametrize("neighbour", [date(2025, 8, 31), date(2025, 10, 1)])
def test_energy_in_a_neighbouring_month_does_not_keep_a_monthly_total_out(neighbour):
    stored = {_slots(neighbour)[0]: 20.0, _slots(neighbour)[1]: 1.0}
    overlay, coarse = _month_total(SEPT)

    outcome = _reconcile_coarse_fine_rows(_stored(stored), overlay, coarse_starts=coarse, record={})

    assert overlay == {_slots(SEPT)[0]: 600.0}
    assert outcome.recorded == ((SEPT_ISO, COARSE_TIER_MONTHLY),)


@pytest.mark.parametrize(
    ("first", "inside", "outside"),
    [
        # March 2026 starts on standard time and ends on daylight time.
        (date(2026, 3, 1), date(2026, 3, 31), date(2026, 2, 28)),
        # November 2025 starts on daylight time and ends on standard time.
        (date(2025, 11, 1), date(2025, 11, 30), date(2025, 10, 31)),
    ],
)
def test_monthly_total_uses_pacific_month_bounds_across_daylight_saving(first, inside, outside):
    """The last local hour of a month falls on the next UTC day and must still count."""
    iso = first.isoformat()
    last_hour_inside = _slots(inside)[-1]
    last_hour_outside = _slots(outside)[-1]
    # The last local hour of the day before the 1st is already the 1st in UTC.
    assert last_hour_outside.date() == first

    overlay, coarse = _month_total(first)
    outcome = _reconcile_coarse_fine_rows(_stored({last_hour_outside: 2.0}), overlay, coarse_starts=coarse, record={})
    assert outcome.recorded == ((iso, COARSE_TIER_MONTHLY),)

    overlay, coarse = _month_total(first)
    outcome = _reconcile_coarse_fine_rows(_stored({last_hour_inside: 2.0}), overlay, coarse_starts=coarse, record={})
    assert overlay == {}
    assert outcome.kept == (iso,)


def test_same_day_finer_energy_still_rejects_and_drops_the_entry():
    """The existing same-day rule keeps its ``rejected`` outcome."""
    slots = _slots(SEPT)
    stored = {slots[3]: 1.0, _slots(date(2025, 9, 20))[0]: 20.0}
    overlay, coarse = _month_total(SEPT)

    outcome = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts=coarse, record={SEPT_ISO: COARSE_TIER_MONTHLY}
    )

    assert overlay == {}
    assert outcome.rejected == (SEPT_ISO,)
    assert outcome.kept == ()


# --- Putting write-ahead entries back -------------------------------------------------------


def test_stage_restore_puts_back_prior_entries_per_series():
    first = date(2026, 9, 1)
    other = date(2026, 9, 2)
    untouched = "2026-01-05"
    store = ImportStoreData(
        account_key="k",
        coarse_kwh_dates={first.isoformat(): COARSE_TIER_DAILY, untouched: COARSE_TIER_DAILY},
        coarse_cost_dates={first.isoformat(): COARSE_TIER_DAILY},
    )
    stage = stage_coarse_totals(
        store,
        [
            _iv(_slots(first)[0], 600.0, UsageResolution.MONTHLY, amount=80.0),
            _iv(_slots(other)[0], 20.0, UsageResolution.DAILY, amount=3.0),
        ],
        include_cost=True,
    )
    assert store.coarse_kwh_dates[first.isoformat()] == COARSE_TIER_MONTHLY
    assert store.coarse_cost_dates[first.isoformat()] == COARSE_TIER_MONTHLY

    stage.restore(store, kwh_days=(first.isoformat(), other.isoformat(), untouched))
    assert store.coarse_kwh_dates == {first.isoformat(): COARSE_TIER_DAILY, untouched: COARSE_TIER_DAILY}
    # The cost record is separate and keeps its write-ahead entries.
    assert store.coarse_cost_dates == {
        first.isoformat(): COARSE_TIER_MONTHLY,
        other.isoformat(): COARSE_TIER_DAILY,
    }

    stage.restore(store, cost_days=(other.isoformat(),))
    assert store.coarse_cost_dates == {first.isoformat(): COARSE_TIER_MONTHLY}
    assert store.coarse_kwh_dates == {first.isoformat(): COARSE_TIER_DAILY, untouched: COARSE_TIER_DAILY}


# --- A DAILY total over a complete fall-back day stored hourly (fork issue 19) --------

FALL_BACK = date(2026, 11, 1)
ORDINARY = date(2026, 11, 2)


def test_daily_total_is_rejected_over_a_complete_ordinary_hourly_day():
    slots = _slots(ORDINARY)
    stored = _stored(dict.fromkeys(slots, 1.25))
    overlay = {slots[0]: 30.0}
    result = _reconcile_coarse_fine_rows(stored, overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={})
    assert result.rejected == (ORDINARY.isoformat(),)
    assert overlay == {}


def test_daily_total_is_rejected_over_a_complete_fall_back_hourly_day():
    """24 stored rows on the 25-hour day: the second 01:00 (09:00 UTC) is an explicit gap, no row."""
    slots = _slots(FALL_BACK)
    assert len(slots) == 25
    gap = slots[2]
    assert gap == datetime(2026, 11, 1, 9, tzinfo=UTC)
    stored = _stored({s: 1.25 for s in slots if s != gap})
    overlay = {slots[0]: 27.0}
    result = _reconcile_coarse_fine_rows(stored, overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={})
    assert result.rejected == (FALL_BACK.isoformat(),)
    assert overlay == {}


@pytest.mark.parametrize("missing_hour", [1, 3])
def test_fall_back_day_missing_another_hour_is_not_complete(missing_hour):
    """Only the second 01:00 may be missing; the first 01:00 (08:00 UTC) or any other hour may not."""
    slots = _slots(FALL_BACK)
    stored = _stored({s: 1.25 for i, s in enumerate(slots) if i not in (2, missing_hour)})
    overlay = {slots[0]: 27.0}
    result = _reconcile_coarse_fine_rows(stored, overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={})
    assert result.rejected == ()
    assert result.recorded == ((FALL_BACK.isoformat(), COARSE_TIER_DAILY),)


# --- A DAILY total over a stored day with recorded PGE null hours (fork issue 170) ----

NULL_DAY = date(2025, 12, 17)  # the owner's day with 6 null hours
NULL_ISO = NULL_DAY.isoformat()


def _stored_with_nulls(null_hours: tuple[int, ...]) -> tuple[list[datetime], dict[datetime, float]]:
    """The stored rows of a day imported hourly: every hour but the null ones; 12.5 kWh at midnight."""
    slots = _slots(NULL_DAY)
    values = {slot: (12.5 if hour == 0 else 1.25) for hour, slot in enumerate(slots) if hour not in null_hours}
    return slots, values


@pytest.mark.parametrize("null_hours", [(2, 3, 4, 13, 14, 15), (0, 1, 2, 3, 4, 5), (0,)])
def test_daily_total_is_rejected_over_a_day_whose_missing_hours_are_recorded_nulls(null_hours):
    slots, stored = _stored_with_nulls(null_hours)
    overlay = {slots[0]: 40.0}
    result = _reconcile_coarse_fine_rows(
        _stored(stored),
        overlay,
        coarse_starts={slots[0]: COARSE_TIER_DAILY},
        record={},
        null_hours={slots[hour] for hour in null_hours},
    )
    assert result.rejected == (NULL_ISO,)
    assert result.recorded == ()
    assert overlay == {}


@pytest.mark.parametrize("unrecorded", [7, 0])
def test_daily_total_is_still_written_when_a_missing_hour_was_not_recorded_as_null(unrecorded):
    """Hours 2-4 are recorded nulls; one more hour is missing with no record (it never arrived)."""
    recorded = (2, 3, 4)
    slots, stored = _stored_with_nulls((*recorded, unrecorded))
    overlay = {slots[0]: 40.0}
    result = _reconcile_coarse_fine_rows(
        _stored(stored),
        overlay,
        coarse_starts={slots[0]: COARSE_TIER_DAILY},
        record={},
        null_hours={slots[hour] for hour in recorded},
    )
    assert result.rejected == ()
    assert result.recorded == ((NULL_ISO, COARSE_TIER_DAILY),)
    assert overlay[slots[0]] == 40.0
    # The total holds the day's energy: every other stored row is set to 0.
    assert sum(_day_after(stored, overlay, NULL_DAY).values()) == pytest.approx(40.0)


def test_recorded_nulls_do_not_turn_a_total_shape_into_hourly_detail():
    """One non-zero row among zeros is still a total's shape, null hours or not."""
    slots = _slots(NULL_DAY)
    nulls = {slots[hour] for hour in (2, 3, 4)}
    stored = {slot: (30.0 if hour == 0 else 0.0) for hour, slot in enumerate(slots) if slot not in nulls}
    overlay = {slots[0]: 40.0}
    result = _reconcile_coarse_fine_rows(
        _stored(stored), overlay, coarse_starts={slots[0]: COARSE_TIER_DAILY}, record={}, null_hours=nulls
    )
    assert result.recorded == ((NULL_ISO, COARSE_TIER_DAILY),)
    assert overlay == {slots[0]: 40.0}


def _hourly_day(day: date, null_hours: tuple[int, ...]) -> list[UsageInterval]:
    return [_iv(slot, None if hour in null_hours else 1.0) for hour, slot in enumerate(_slots(day))]


def _null_isos(day: date, hours: tuple[int, ...]) -> list[str]:
    slots = _slots(day)
    return sorted(slots[hour].astimezone(UTC).isoformat() for hour in hours)


def test_null_hours_of_a_complete_hourly_day_are_recorded_replaced_and_removed():
    store = ImportStoreData()
    other = NULL_DAY + timedelta(days=1)

    record_hourly_null_hours(store, _hourly_day(NULL_DAY, (15, 2, 3)), [NULL_ISO])
    assert store.hourly_null_hours == {NULL_ISO: _null_isos(NULL_DAY, (2, 3, 15))}
    assert store.hourly_null_hours[NULL_ISO][0] == "2025-12-17T10:00:00+00:00"

    # PGE filled hours 2 and 15 later: the entry is replaced, not merged.
    record_hourly_null_hours(store, _hourly_day(NULL_DAY, (3,)), [NULL_ISO])
    assert store.hourly_null_hours == {NULL_ISO: _null_isos(NULL_DAY, (3,))}

    # A day not listed as complete is left alone, so are days with no HOURLY rows.
    record_hourly_null_hours(store, _hourly_day(other, (5,)), [])
    daily = _iv(_slots(other)[0], 30.0, UsageResolution.DAILY)
    record_hourly_null_hours(store, [daily], [NULL_ISO, other.isoformat()])
    assert store.hourly_null_hours == {NULL_ISO: _null_isos(NULL_DAY, (3,))}

    # Every hour arrived: the entry goes, and nothing is added for the other day.
    record_hourly_null_hours(store, _hourly_day(NULL_DAY, ()) + _hourly_day(other, ()), [NULL_ISO, other.isoformat()])
    assert store.hourly_null_hours == {}


def test_null_hours_of_only_the_listed_days_are_recorded():
    store = ImportStoreData()
    other = NULL_DAY + timedelta(days=1)
    record_hourly_null_hours(store, _hourly_day(NULL_DAY, (1,)) + _hourly_day(other, (4,)), [other.isoformat()])
    assert store.hourly_null_hours == {other.isoformat(): _null_isos(other, (4,))}


def test_null_hour_record_survives_a_round_trip_and_an_old_store_loads_without_it():
    store = ImportStoreData(hourly_null_hours={NULL_ISO: _null_isos(NULL_DAY, (2, 3))})
    assert ImportStoreData.from_dict(store.to_dict()).hourly_null_hours == store.hourly_null_hours

    old = store.to_dict()
    del old["hourly_null_hours"]
    assert ImportStoreData.from_dict(old).hourly_null_hours == {}

    for bad in (None, [], "x", {NULL_ISO: "2025-12-17T10:00:00+00:00"}, {NULL_ISO: []}, {NULL_ISO: [3]}):
        assert ImportStoreData.from_dict({**old, "hourly_null_hours": bad}).hourly_null_hours == {}
