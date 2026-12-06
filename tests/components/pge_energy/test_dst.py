from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from custom_components.pge_energy.api import _parse_hourly_timestamp, _parse_interval, _parse_usage_response
from custom_components.pge_energy.day_validation import clip_hourly_to_local_day, validate_hourly_day
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.time_util import (
    is_fall_back_day,
    is_repeated_pacific_time,
    local_day_bounds,
    second_pacific_occurrence,
)


class TestDSTBounds:
    def test_spring_forward_day_length(self):
        # 2025-03-09 Pacific spring forward
        start, end = local_day_bounds(datetime(2025, 3, 9).date())
        assert (end - start).total_seconds() == 23 * 3600

    def test_fall_back_day_length(self):
        # 2025-11-02 Pacific fall back
        start, end = local_day_bounds(datetime(2025, 11, 2).date())
        assert (end - start).total_seconds() == 25 * 3600

    def test_parse_spring_forward_morning(self):
        # 02:00 local does not exist; zoneinfo may fold — document via parse of 03:00
        ts = _parse_hourly_timestamp("09-MAR-2025 03:00:00")
        assert ts.tzinfo == UTC
        assert ts.hour in (10, 11)  # PDT UTC offset


# --- Repeated 01:00 hour of the fall-back day (fork issue 19) -------------------------

FALL_BACK = date(2026, 11, 1)
SPRING_FORWARD = date(2026, 3, 8)
KEY = "dstkeydstkeydstk"
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _utc(hour: int, day: int = 1, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=UTC)


def _raw_hour(day: date, hour: int, kwh: str | None = "1.25", amount: float | None = 0.2) -> dict:
    """One HOURLY row as ``getUsageCompare`` sends it (naive Pacific wall time)."""
    return {
        "efficientSimilarHomesKwh": None,
        "intervalTime": f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year} {hour:02d}:00:00",
        "kwh": kwh,
        "intervalSize": 60,
        "usageStatus": "kWh-Delivered" if kwh is not None else None,
        "rank": None,
        "similarHomesKwh": None,
        "amount": amount,
        "startDate": None,
        "endDate": None,
        "temperature": "48",
    }


def _response(rows: list[dict], list_field: str = "hourlyUsageList") -> dict:
    return {"data": {"getUsageCompare": {"isCustomerEnrolledInTOD": False, list_field: rows}}}


def _hourly(rows: list[dict]) -> list[UsageInterval]:
    return _parse_usage_response(_response(rows), UsageResolution.HOURLY, KEY).intervals


def _live_fall_back_rows(*, one_am: list[dict] | None = None) -> list[dict]:
    """The 2026-11-01 shape seen live: one row per wall-clock hour, plus the boundary row."""
    rows: list[dict] = []
    for hour in range(24):
        if hour == 1 and one_am is not None:
            rows.extend(one_am)
        else:
            rows.append(_raw_hour(FALL_BACK, hour, kwh="12.5" if hour == 0 else "1.25"))
    rows.append(_raw_hour(FALL_BACK + timedelta(days=1), 0))
    return rows


class TestPacificHelpers:
    def test_fall_back_day(self):
        assert is_fall_back_day(date(2026, 11, 1))
        assert is_fall_back_day(date(2025, 11, 2))
        assert not is_fall_back_day(date(2026, 3, 8))
        assert not is_fall_back_day(date(2026, 11, 2))

    def test_only_the_fall_back_01_hour_is_repeated(self):
        assert is_repeated_pacific_time(_utc(8))
        assert is_repeated_pacific_time(_utc(9))
        assert not is_repeated_pacific_time(_utc(7))
        assert not is_repeated_pacific_time(_utc(10))
        # Spring forward: 01:00 PST then 03:00 PDT; nothing repeats.
        for hour in range(6, 13):
            assert not is_repeated_pacific_time(_utc(hour, day=8, month=3))

    def test_second_occurrence(self):
        assert second_pacific_occurrence(_utc(8)) == _utc(9)
        assert second_pacific_occurrence(_utc(10)) == _utc(10)


class TestFallBackParser:
    def test_two_rows_take_both_instants_in_response_order(self):
        intervals = _hourly(
            _live_fall_back_rows(one_am=[_raw_hour(FALL_BACK, 1, kwh="0.75"), _raw_hour(FALL_BACK, 1, kwh="0.5")])
        )
        assert len(intervals) == 26
        assert [(iv.start, iv.end, iv.kwh) for iv in intervals[1:3]] == [
            (_utc(8), _utc(9), Decimal("0.75")),
            (_utc(9), _utc(10), Decimal("0.5")),
        ]
        assert intervals[3].start == _utc(10)

    def test_one_row_and_the_following_hour_get_a_null_second_hour(self, caplog):
        caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.api")
        intervals = _hourly(_live_fall_back_rows())
        assert len(intervals) == 26
        first, gap, after = intervals[1:4]
        assert (first.start, first.kwh) == (_utc(8), Decimal("1.25"))
        assert after.start == _utc(10)
        assert gap == UsageInterval(
            account_key=KEY,
            resolution=UsageResolution.HOURLY,
            start=_utc(9),
            end=_utc(10),
            kwh=None,
            amount=None,
            temperature=None,
            usage_status=None,
            interval_size=first.interval_size,
            source_timestamp=None,
        )
        infos = [r for r in caplog.records if r.levelno == logging.INFO]
        assert len(infos) == 1
        assert "2026-11-01" in infos[0].getMessage()
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_one_row_as_the_last_row_adds_nothing(self):
        rows = [_raw_hour(FALL_BACK, 0), _raw_hour(FALL_BACK, 1)]
        intervals = _hourly(rows)
        assert [iv.start for iv in intervals] == [_utc(7), _utc(8)]

    def test_following_hour_is_found_anywhere_in_the_response(self):
        rows = [_raw_hour(FALL_BACK, 2), _raw_hour(FALL_BACK, 0), _raw_hour(FALL_BACK, 1)]
        intervals = _hourly(rows)
        assert [iv.start for iv in intervals] == [_utc(10), _utc(7), _utc(8), _utc(9)]
        assert intervals[3].kwh is None

    def test_one_null_row_gives_two_null_hours(self):
        intervals = _hourly(_live_fall_back_rows(one_am=[_raw_hour(FALL_BACK, 1, kwh=None, amount=None)]))
        assert [(iv.start, iv.kwh) for iv in intervals[1:3]] == [(_utc(8), None), (_utc(9), None)]

    def test_third_row_stays_a_duplicate(self):
        one_am = [_raw_hour(FALL_BACK, 1, kwh=str(k)) for k in ("0.1", "0.2", "0.3")]
        intervals = _hourly(_live_fall_back_rows(one_am=one_am))
        assert [(iv.start, iv.kwh) for iv in intervals[1:4]] == [
            (_utc(8), Decimal("0.1")),
            (_utc(9), Decimal("0.2")),
            (_utc(8), Decimal("0.3")),
        ]
        clipped = clip_hourly_to_local_day(FALL_BACK, intervals)
        assert validate_hourly_day(FALL_BACK, clipped, clip_boundary=False) == (False, "duplicate_starts")

    @pytest.mark.parametrize("day", [date(2026, 11, 3), SPRING_FORWARD])
    def test_other_days_parse_as_before(self, day):
        hours = [h for h in range(24) if not (day == SPRING_FORWARD and h == 2)]
        rows = [_raw_hour(day, h) for h in hours] + [_raw_hour(day + timedelta(days=1), 0)]
        expected = [_parse_interval(row, UsageResolution.HOURLY, KEY) for row in rows]
        assert _hourly(rows) == expected
        clipped = clip_hourly_to_local_day(day, expected)
        assert validate_hourly_day(day, clipped, clip_boundary=False) == (True, "complete")

    def test_duplicate_ordinary_hour_is_unchanged(self):
        day = date(2026, 11, 3)
        rows = [_raw_hour(day, h) for h in range(24)] + [_raw_hour(day, 5), _raw_hour(day + timedelta(days=1), 0)]
        expected = [_parse_interval(row, UsageResolution.HOURLY, KEY) for row in rows]
        intervals = _hourly(rows)
        assert intervals == expected
        clipped = clip_hourly_to_local_day(day, intervals)
        assert validate_hourly_day(day, clipped, clip_boundary=False) == (False, "duplicate_starts")

    @pytest.mark.parametrize(
        ("resolution", "list_field", "row"),
        [
            (
                UsageResolution.DAILY,
                "dailyUsageList",
                {
                    "kwh": "27.0",
                    "amount": 0,
                    "startDate": "2026-11-01T07:00:00.000Z",
                    "endDate": "2026-11-02T08:00:00.000Z",
                },
            ),
            (
                UsageResolution.MONTHLY,
                "monthlyUsageList",
                {
                    "kwh": "700",
                    "amount": 90,
                    "startDate": "2026-10-15T07:00:00.000Z",
                    "endDate": "2026-11-14T08:00:00.000Z",
                },
            ),
        ],
    )
    def test_daily_and_monthly_unchanged(self, resolution, list_field, row):
        rows = [row, dict(row)]
        intervals = _parse_usage_response(_response(rows, list_field), resolution, KEY).intervals
        assert intervals == [_parse_interval(r, resolution, KEY) for r in rows]


class TestFallBackValidation:
    def test_live_one_row_day_is_complete_with_gap(self):
        intervals = _hourly(_live_fall_back_rows())
        clipped = clip_hourly_to_local_day(FALL_BACK, intervals)
        assert len(clipped) == 25
        assert validate_hourly_day(FALL_BACK, clipped, clip_boundary=False) == (True, "complete_with_gap")

    def test_two_row_day_is_complete(self):
        intervals = _hourly(_live_fall_back_rows(one_am=[_raw_hour(FALL_BACK, 1), _raw_hour(FALL_BACK, 1)]))
        clipped = clip_hourly_to_local_day(FALL_BACK, intervals)
        assert validate_hourly_day(FALL_BACK, clipped, clip_boundary=False) == (True, "complete")

    def test_before_the_fix_the_live_day_was_a_gap(self):
        """The live log said ``gap``: 24 distinct starts for a 25-hour day."""
        rows = _live_fall_back_rows()
        intervals = [_parse_interval(row, UsageResolution.HOURLY, KEY) for row in rows]
        clipped = clip_hourly_to_local_day(FALL_BACK, intervals)
        assert validate_hourly_day(FALL_BACK, clipped, clip_boundary=False) == (False, "gap")
