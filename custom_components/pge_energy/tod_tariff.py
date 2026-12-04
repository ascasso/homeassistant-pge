"""Effective-dated rate catalog for local TOD and Basic comparison estimates.

Pure functions and immutable models — no Home Assistant imports.

The rates ship only with integration releases (fork issue 50): nothing fetches
or stores them at runtime. Each catalog is a chronologically sorted list of rows
with an ``effective_from`` date (Pacific local). Lookup selects the newest row
whose effective date is on or before the queried timestamp's Pacific date.

Maintainer procedure for a PGE price change (also in ``docs/DATA_CONTRACT.md``):
append a row to ``_TOD_ROWS`` (and to ``_BASIC_ROWS`` when Basic changed) in
ascending date order, never edit or delete an older row, add the same tuple to
the pinned list in ``tests/components/pge_energy/test_tod_tariff.py``, and add
a release-notes line.

Public API:
    - :class:`TodTariffRow` / :class:`BasicComparisonRow` / :class:`SourceInfo`
    - :func:`bundled_tod_rows` / :func:`bundled_basic_rows`
    - :func:`tod_rate_card_at` / :func:`basic_comparison_rate_at`
    - :func:`validate_tod_catalog` / :func:`validate_basic_catalog`
    - :func:`serialize_tariff_catalogs`
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from .const import PGE_TOD_PAGE_URL
from .time_util import PGE_TZ

# ---------------------------------------------------------------------------
# Immutable row models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceInfo:
    """Provenance for a single catalog row.

    ``verified_on`` is the date (YYYY-MM-DD) a maintainer last checked the row
    against the PGE source.
    """

    url: str
    title: str
    verified_on: str


@dataclass(frozen=True, slots=True)
class TodTariffRow:
    """One effective-dated set of bundled TOD variable rates (USD/kWh).

    Rates include transmission + distribution + energy + Schedule 125.
    """

    effective_from: str  # YYYY-MM-DD (Pacific local)
    off_peak: float
    mid_peak: float
    on_peak: float
    source: SourceInfo
    component_basis: str = "Schedule 7 base + Schedule 125"
    exclusions: str = (
        "Excludes taxes, fixed charges, discounts, Income-Qualified Bill Discount, "
        "outdoor area lighting, and other non-modeled items."
    )

    def __post_init__(self) -> None:
        for attr in ("off_peak", "mid_peak", "on_peak"):
            v = getattr(self, attr)
            if not isinstance(v, (int, float)) or not (0 < v < 10):
                raise ValueError(f"{attr} must be a positive finite rate < $10/kWh, got {v!r}")


@dataclass(frozen=True, slots=True)
class BasicComparisonRow:
    """One effective-dated Basic comparison rate (USD/kWh).

    ``rate`` = Schedule 7 BASE RATE + Schedule 125, matching the published
    TOD basis.  Not a full effective Schedule 7 rate.
    """

    effective_from: str  # YYYY-MM-DD (Pacific local)
    base_rate: float
    schedule_125: float
    rate: float  # base_rate + schedule_125
    source: SourceInfo
    component_basis: str = "Schedule 7 base + Schedule 125"
    exclusions: str = (
        "Excludes Schedule 102 BPA credit tiers, taxes, fixed charges, discounts, "
        "Income-Qualified Bill Discount, and other common adjustments."
    )

    def __post_init__(self) -> None:
        if not isinstance(self.base_rate, (int, float)) or self.base_rate <= 0:
            raise ValueError(f"base_rate must be positive, got {self.base_rate!r}")
        if not isinstance(self.schedule_125, (int, float)) or self.schedule_125 < 0:
            raise ValueError(f"schedule_125 must be non-negative, got {self.schedule_125!r}")
        if self.base_rate > 2.0:
            raise ValueError(f"base_rate exceeds sanity limit (>2.0 $/kWh), got {self.base_rate!r}")
        if self.schedule_125 > 2.0:
            raise ValueError(f"schedule_125 exceeds sanity limit (>2.0 $/kWh), got {self.schedule_125!r}")
        expected = round(self.base_rate + self.schedule_125, 6)
        if abs(self.rate - expected) > 0.0001:
            raise ValueError(
                f"rate ({self.rate}) must equal base_rate ({self.base_rate}) "
                f"+ schedule_125 ({self.schedule_125}) = {expected}"
            )


# ---------------------------------------------------------------------------
# The catalog (changes only in a release; rows verified 2026-08-16)
# ---------------------------------------------------------------------------

_TOD_ROWS: list[TodTariffRow] = [
    TodTariffRow(
        effective_from="2026-04-01",
        off_peak=0.0901,
        mid_peak=0.1689,
        on_peak=0.4365,
        source=SourceInfo(
            url="https://assets.ctfassets.net/416ywc1laqmd/5dwmGyRIAextaJClWmn80k/c0e3dae29b0f163e2227e0125a03d4fe/Update_04_01_26.pdf",
            title="PGE April 1 tariff update",
            verified_on="2026-08-16",
        ),
    ),
    TodTariffRow(
        effective_from="2026-07-08",
        off_peak=0.0893,
        mid_peak=0.1670,
        on_peak=0.4313,
        source=SourceInfo(
            url=PGE_TOD_PAGE_URL,
            title="PGE Time of Day pricing page (July 8)",
            verified_on="2026-08-16",
        ),
    ),
]

_BASIC_ROWS: list[BasicComparisonRow] = [
    BasicComparisonRow(
        effective_from="2026-04-01",
        base_rate=0.11945,
        schedule_125=0.05685,
        rate=0.17630,
        source=SourceInfo(
            url="https://assets.ctfassets.net/416ywc1laqmd/7qcBwObijoHCwzn4woPRvQ/890abbe871e9e4f10dfec61fd2722585/2026-4-1-standard-service-schedules.pdf",
            title="April standard-service price summary",
            verified_on="2026-08-16",
        ),
    ),
    BasicComparisonRow(
        effective_from="2026-07-08",
        base_rate=0.11289,
        schedule_125=0.05619,
        rate=0.16908,
        source=SourceInfo(
            url="https://assets.ctfassets.net/416ywc1laqmd/7oUUePrMAWx7dPNnCl9P02/97d19f2529b0cbf5ad2906d16d990106/2026-7-8-standard-service-schedules.pdf",
            title="July standard-service price summary",
            verified_on="2026-08-16",
        ),
    ),
]


def bundled_tod_rows() -> list[TodTariffRow]:
    """Return the bundled TOD rows (a new list of the immutable rows)."""
    return list(_TOD_ROWS)


def bundled_basic_rows() -> list[BasicComparisonRow]:
    """Return the bundled Basic comparison rows (a new list of the immutable rows)."""
    return list(_BASIC_ROWS)


# ---------------------------------------------------------------------------
# Effective-date lookup
# ---------------------------------------------------------------------------


def _parse_ymd(ymd: str) -> date:
    """Parse YYYY-MM-DD string to date; raise on malformed input."""
    parts = ymd.split("-")
    if len(parts) != 3:
        raise ValueError(f"Invalid date format: {ymd!r}")
    return date(int(parts[0]), int(parts[1]), int(parts[2]))


def _date_of(dt: datetime | date) -> date:
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return dt
    # datetime → Pacific-local date (caller must ensure tz-aware or UTC for
    # panel-only use; the catalog date is the *Pacific* date).
    if isinstance(dt, datetime):
        if dt.tzinfo is not None:
            return dt.astimezone(PGE_TZ).date()
        return dt.date()
    return dt


def tod_rate_card_at(
    timestamp: datetime | date,
    rows: list[TodTariffRow] | None,
) -> TodTariffRow | None:
    """Select the newest TOD row effective on *timestamp*'s Pacific date.

    Returns ``None`` when no row covers the date (fail-closed).
    """
    if not rows:
        return None
    qdate = _date_of(timestamp)
    best: TodTariffRow | None = None
    for row in rows:
        try:
            eff = _parse_ymd(row.effective_from)
        except (ValueError, TypeError):
            continue
        if eff <= qdate and (best is None or eff > _parse_ymd(best.effective_from)):
            best = row
    return best


def basic_comparison_rate_at(
    timestamp: datetime | date,
    rows: list[BasicComparisonRow] | None,
) -> BasicComparisonRow | None:
    """Select the newest Basic comparison row effective on *timestamp*'s date.

    Returns ``None`` when no row covers the date (fail-closed).
    """
    if not rows:
        return None
    qdate = _date_of(timestamp)
    best: BasicComparisonRow | None = None
    for row in rows:
        try:
            eff = _parse_ymd(row.effective_from)
        except (ValueError, TypeError):
            continue
        if eff <= qdate and (best is None or eff > _parse_ymd(best.effective_from)):
            best = row
    return best


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_tod_catalog(rows: list[TodTariffRow]) -> list[str]:
    """Return a list of validation errors (empty = valid).

    Checks: strictly increasing dates, positive rates, on > mid > off,
    effective_from format.
    """
    errors: list[str] = []
    dates_seen: list[date] = []
    for i, row in enumerate(rows):
        try:
            d = _parse_ymd(row.effective_from)
        except (ValueError, TypeError) as exc:
            errors.append(f"Row {i}: invalid effective_from {row.effective_from!r}: {exc}")
            continue
        if dates_seen and d <= dates_seen[-1]:
            errors.append(
                f"Row {i}: effective_from {row.effective_from} is not after previous {dates_seen[-1].isoformat()}"
            )
        dates_seen.append(d)
        if not (0 < row.off_peak < 10):
            errors.append(f"Row {i}: off_peak {row.off_peak} out of range")
        if not (0 < row.mid_peak < 10):
            errors.append(f"Row {i}: mid_peak {row.mid_peak} out of range")
        if not (0 < row.on_peak < 10):
            errors.append(f"Row {i}: on_peak {row.on_peak} out of range")
        if row.on_peak <= row.mid_peak:
            errors.append(f"Row {i}: on_peak ({row.on_peak}) must exceed mid_peak ({row.mid_peak})")
        if row.mid_peak <= row.off_peak:
            errors.append(f"Row {i}: mid_peak ({row.mid_peak}) must exceed off_peak ({row.off_peak})")
        if not row.source.url.startswith("https://"):
            errors.append(f"Row {i}: source URL must be HTTPS, got {row.source.url[:40]}")
    return errors


# Upper bound for a residential Basic comparison rate (USD/kWh); a value above
# it is a typo (cents entered as dollars), not a price.
_BASIC_RATE_LIMIT = 1.0


def validate_basic_catalog(rows: list[BasicComparisonRow]) -> list[str]:
    """Return a list of validation errors (empty = valid)."""
    errors: list[str] = []
    dates_seen: list[date] = []
    for i, row in enumerate(rows):
        try:
            d = _parse_ymd(row.effective_from)
        except (ValueError, TypeError) as exc:
            errors.append(f"Row {i}: invalid effective_from {row.effective_from!r}: {exc}")
            continue
        if dates_seen and d <= dates_seen[-1]:
            errors.append(
                f"Row {i}: effective_from {row.effective_from} is not after previous {dates_seen[-1].isoformat()}"
            )
        dates_seen.append(d)
        if row.base_rate <= 0:
            errors.append(f"Row {i}: base_rate must be positive, got {row.base_rate}")
        if not (0 < row.rate < _BASIC_RATE_LIMIT):
            errors.append(f"Row {i}: rate {row.rate} out of range (0, {_BASIC_RATE_LIMIT})")
        if not row.source.url.startswith("https://"):
            errors.append(f"Row {i}: source URL must be HTTPS, got {row.source.url[:40]}")
    return errors


# ---------------------------------------------------------------------------
# Serialization (credential-free JSON for the panel)
# ---------------------------------------------------------------------------


def _source_to_dict(src: SourceInfo) -> dict[str, Any]:
    return {
        "url": src.url,
        "title": src.title,
        "verified_on": src.verified_on,
    }


def _tod_row_to_dict(row: TodTariffRow) -> dict[str, Any]:
    return {
        "effective_from": row.effective_from,
        "off_peak": row.off_peak,
        "mid_peak": row.mid_peak,
        "on_peak": row.on_peak,
        "source": _source_to_dict(row.source),
        "component_basis": row.component_basis,
        "exclusions": row.exclusions,
    }


def _basic_row_to_dict(row: BasicComparisonRow) -> dict[str, Any]:
    return {
        "effective_from": row.effective_from,
        "base_rate": row.base_rate,
        "schedule_125": row.schedule_125,
        "rate": row.rate,
        "source": _source_to_dict(row.source),
        "component_basis": row.component_basis,
        "exclusions": row.exclusions,
    }


def serialize_tariff_catalogs(
    tod_rows: list[TodTariffRow],
    basic_rows: list[BasicComparisonRow],
) -> dict[str, Any]:
    """Credential-free JSON-serializable snapshot of both catalogs."""
    return {
        "tod": [_tod_row_to_dict(r) for r in tod_rows],
        "basic": [_basic_row_to_dict(r) for r in basic_rows],
    }
