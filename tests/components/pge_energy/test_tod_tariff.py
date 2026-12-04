"""The bundled rate catalog (fork issue 50).

Rates ship only with releases. When PGE changes a price, the maintainer adds a
row to ``tod_tariff.py`` AND the same tuple to the pinned lists below. The
double entry is deliberate: validation catches order and range mistakes, but
only a second copy catches a mistyped rate.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.pge_energy.tod_tariff import (
    BasicComparisonRow,
    SourceInfo,
    TodTariffRow,
    basic_comparison_rate_at,
    bundled_basic_rows,
    bundled_tod_rows,
    serialize_tariff_catalogs,
    tod_rate_card_at,
    validate_basic_catalog,
    validate_tod_catalog,
)

PACIFIC = ZoneInfo("America/Los_Angeles")

# (effective_from, off_peak, mid_peak, on_peak) in USD/kWh, consumer price
# including Schedule 125, as published on PGE's Time of Day page.
PINNED_TOD = [
    ("2026-04-01", 0.0901, 0.1689, 0.4365),
    ("2026-07-08", 0.0893, 0.1670, 0.4313),
]

# (effective_from, base_rate, schedule_125, rate) in USD/kWh from the Standard
# Service price summary: Schedule 7 base energy plus Schedule 125.
PINNED_BASIC = [
    ("2026-04-01", 0.11945, 0.05685, 0.17630),
    ("2026-07-08", 0.11289, 0.05619, 0.16908),
]


def test_tod_rows_equal_the_pinned_tuples():
    assert [(r.effective_from, r.off_peak, r.mid_peak, r.on_peak) for r in bundled_tod_rows()] == PINNED_TOD


def test_basic_rows_equal_the_pinned_tuples():
    assert [(r.effective_from, r.base_rate, r.schedule_125, r.rate) for r in bundled_basic_rows()] == PINNED_BASIC


def test_bundled_rows_pass_validation():
    assert validate_tod_catalog(bundled_tod_rows()) == []
    assert validate_basic_catalog(bundled_basic_rows()) == []


@pytest.mark.parametrize("rows", [bundled_tod_rows(), bundled_basic_rows()], ids=["tod", "basic"])
def test_dates_strictly_ascend(rows):
    dates = [date.fromisoformat(r.effective_from) for r in rows]
    assert dates == sorted(dates)
    assert len(set(dates)) == len(dates)


def test_tod_periods_are_ordered():
    for row in bundled_tod_rows():
        assert 0 < row.off_peak < row.mid_peak < row.on_peak


def test_basic_rate_is_base_plus_schedule_125():
    for row in bundled_basic_rows():
        assert row.base_rate > 0
        assert row.rate == pytest.approx(row.base_rate + row.schedule_125, abs=1e-9)


def test_every_source_is_https_with_a_verified_date():
    for row in [*bundled_tod_rows(), *bundled_basic_rows()]:
        assert row.source.url.startswith("https://")
        assert row.source.title
        date.fromisoformat(row.source.verified_on)


def test_bundled_rows_return_a_fresh_list():
    rows = bundled_tod_rows()
    rows.clear()
    assert len(bundled_tod_rows()) == len(PINNED_TOD)


# --- validation ---------------------------------------------------------------

_SRC = SourceInfo(url="https://example.invalid/r", title="t", verified_on="2026-01-01")


def test_validation_rejects_out_of_order_and_bad_tod_rows():
    first, second = bundled_tod_rows()
    assert validate_tod_catalog([second, first])
    assert validate_tod_catalog([first, replace(second, mid_peak=0.5)])  # mid above on
    assert validate_tod_catalog([first, replace(second, source=replace(_SRC, url="http://x"))])


def test_validation_rejects_a_bad_basic_row():
    first, second = bundled_basic_rows()
    assert validate_basic_catalog([second, first])
    # A rate in cents typed as dollars passes the component checks but not the range.
    typo = BasicComparisonRow(effective_from="2027-01-01", base_rate=1.2, schedule_125=0.5, rate=1.7, source=_SRC)
    assert any("out of range" in error for error in validate_basic_catalog([first, second, typo]))


def test_basic_row_requires_a_positive_base_rate():
    with pytest.raises(ValueError, match="base_rate"):
        BasicComparisonRow(effective_from="2027-01-01", base_rate=0.0, schedule_125=0.05, rate=0.05, source=_SRC)


def test_tod_row_rejects_a_non_positive_rate():
    with pytest.raises(ValueError, match="off_peak"):
        TodTariffRow(effective_from="2027-01-01", off_peak=0.0, mid_peak=0.2, on_peak=0.4, source=_SRC)


# --- lookups --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (date(2026, 4, 1), "2026-04-01"),  # first day of the first row
        (date(2026, 7, 7), "2026-04-01"),  # the day before a new row
        (date(2026, 7, 8), "2026-07-08"),  # the effective day
        (datetime(2026, 7, 8, 0, 0, tzinfo=PACIFIC), "2026-07-08"),
        (datetime(2026, 7, 8, 6, 59, tzinfo=UTC), "2026-04-01"),  # 23:59 PDT on 07-07
        (date(2030, 1, 1), "2026-07-08"),
    ],
)
def test_rate_card_lookups(when, expected):
    assert tod_rate_card_at(when, bundled_tod_rows()).effective_from == expected
    assert basic_comparison_rate_at(when, bundled_basic_rows()).effective_from == expected


def test_lookup_before_the_first_row_is_none():
    assert tod_rate_card_at(date(2026, 3, 31), bundled_tod_rows()) is None
    assert basic_comparison_rate_at(date(2026, 3, 31), bundled_basic_rows()) is None
    assert tod_rate_card_at(date(2026, 8, 1), []) is None


# --- serialization ---------------------------------------------------------------


def test_serialize_has_the_keys_the_panel_reads():
    payload = serialize_tariff_catalogs(bundled_tod_rows(), bundled_basic_rows())
    assert [row["effective_from"] for row in payload["tod"]] == [t[0] for t in PINNED_TOD]
    newest = payload["tod"][-1]
    assert (newest["off_peak"], newest["mid_peak"], newest["on_peak"]) == PINNED_TOD[-1][1:]
    assert payload["basic"][-1]["rate"] == PINNED_BASIC[-1][3]
    assert newest["source"] == {
        "url": bundled_tod_rows()[-1].source.url,
        "title": bundled_tod_rows()[-1].source.title,
        "verified_on": bundled_tod_rows()[-1].source.verified_on,
    }
    for row in [*payload["tod"], *payload["basic"]]:
        assert {"effective_from", "source", "component_basis", "exclusions"} <= set(row)
