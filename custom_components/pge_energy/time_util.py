from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

PGE_TZ = ZoneInfo("America/Los_Angeles")


def local_day_bounds(day: date) -> tuple[datetime, datetime]:
    """Return [start, end) UTC bounds for a PGE-local calendar day."""
    start_local = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=PGE_TZ)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def parse_pacific_bound(value: str, *, end_of_day: bool = False) -> datetime:
    """Parse a user-supplied ISO date or datetime into an aware UTC datetime.

    A value without a time zone is Pacific time, never the time zone of the
    process: the panel sends Pacific calendar dates, and a naive datetime would
    be read in the server's zone and move the range by a day. A date-only value
    is the start of that Pacific day, or with ``end_of_day`` its last
    millisecond, so the requested last day is part of the range (the same bound
    ``history_window_datetimes`` uses). A value with an offset or ``Z`` keeps
    its instant.

    Raises ``ValueError`` for anything that is not an ISO date or datetime, and
    for a value too close to the calendar limits to convert.
    """
    text = value.strip()
    try:
        day = date.fromisoformat(text)
    except ValueError:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=PGE_TZ)
        try:
            return parsed.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError(f"Date out of range: {value}") from exc
    try:
        start, end = local_day_bounds(day)
    except OverflowError as exc:
        raise ValueError(f"Date out of range: {value}") from exc
    return end - timedelta(milliseconds=1) if end_of_day else start


def iter_local_days(start: datetime, end: datetime) -> list[date]:
    """Return PGE-local calendar dates from start through end (inclusive by local date)."""
    start_day = start.astimezone(PGE_TZ).date()
    end_day = end.astimezone(PGE_TZ).date()
    if end_day < start_day:
        return []
    days: list[date] = []
    current = start_day
    while current <= end_day:
        days.append(current)
        current = current + timedelta(days=1)
    return days


def today_local() -> date:
    return datetime.now(PGE_TZ).date()
