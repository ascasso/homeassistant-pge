from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import tod_pricing
from custom_components.pge_energy.billing_models import TodSnapshot
from custom_components.pge_energy.const import (
    CONF_TOD_RATE_BASIC_SERVICE,
    CONF_TOD_RATE_MID_PEAK,
    CONF_TOD_RATE_OFF_PEAK,
    CONF_TOD_RATE_ON_PEAK,
    RATE_SOURCE_CATALOG,
    RATE_SOURCE_DEFAULT,
    RATE_SOURCE_OVERRIDE,
    TodPeriod,
)
from custom_components.pge_energy.tod_pricing import (
    TodPricingCoordinator,
    resolve_rate_card,
    tod_overrides_from_entry,
    tod_snapshot_from_dict,
    tod_snapshot_to_dict,
)
from custom_components.pge_energy.tod_tariff import BasicComparisonRow, SourceInfo, TodTariffRow

PACIFIC = ZoneInfo("America/Los_Angeles")
_SRC = SourceInfo(url="https://example.invalid/rates", title="test", verified_on="2026-01-01")
TOD_ROWS = [
    TodTariffRow(effective_from="2026-04-01", off_peak=0.10, mid_peak=0.20, on_peak=0.40, source=_SRC),
    TodTariffRow(effective_from="2026-07-08", off_peak=0.11, mid_peak=0.21, on_peak=0.41, source=_SRC),
]
BASIC_ROWS = [
    BasicComparisonRow(effective_from="2026-04-01", base_rate=0.12, schedule_125=0.05, rate=0.17, source=_SRC),
    BasicComparisonRow(effective_from="2026-07-08", base_rate=0.11, schedule_125=0.05, rate=0.16, source=_SRC),
]
NO_OVERRIDES: dict[str, float | None] = {"off_peak": None, "mid_peak": None, "on_peak": None, "basic_service": None}


def _pacific(*args: int) -> datetime:
    return datetime(*args, tzinfo=PACIFIC)


def _card(overrides: dict[str, float | None] | None, now: datetime):
    return resolve_rate_card(overrides, now, tod_rows=TOD_ROWS, basic_rows=BASIC_ROWS)


def _portal(*, partial: bool = False) -> TodSnapshot:
    rates = {"off_peak": 0.09, "mid_peak": 0.16, "on_peak": 0.42}
    if partial:
        rates = {"off_peak": 0.09}
    return TodSnapshot(
        rates=rates,
        basic_rate=0.11,
        savings_total=12.5,
        fetched_at=datetime(2026, 7, 13, 7, tzinfo=UTC),
        attributes={"op": "tod"},
    )


def _entry(**options: Any) -> MagicMock:
    entry = MagicMock()
    entry.options = dict(options)
    entry.data = {}
    return entry


class TestResolveRateCard:
    def test_catalog_row_when_nothing_configured(self):
        card = _card(None, _pacific(2026, 8, 1, 12))
        assert card.rates == {"off_peak": 0.11, "mid_peak": 0.21, "on_peak": 0.41}
        assert card.sources == dict.fromkeys(("off_peak", "mid_peak", "on_peak"), RATE_SOURCE_CATALOG)
        assert card.tod_effective_from == "2026-07-08"
        assert card.tod_component_basis == "Schedule 7 base + Schedule 125"
        assert card.basic_rate == 0.16
        assert card.basic_source == RATE_SOURCE_CATALOG
        assert card.basic_effective_from == "2026-07-08"
        assert card.basic_component_basis == "Schedule 7 base + Schedule 125"
        assert card.basic_exclusions

    def test_override_beats_the_catalog_per_period(self):
        card = _card({**NO_OVERRIDES, "off_peak": 0.05}, _pacific(2026, 8, 1, 12))
        assert card.rates == {"off_peak": 0.05, "mid_peak": 0.21, "on_peak": 0.41}
        assert card.sources["off_peak"] == RATE_SOURCE_OVERRIDE
        assert card.sources["mid_peak"] == RATE_SOURCE_CATALOG
        assert card.tod_effective_from == "2026-07-08"
        assert card.basic_source == RATE_SOURCE_CATALOG

    def test_all_periods_overridden_name_no_catalog_row(self):
        card = _card(
            {"off_peak": 0.05, "mid_peak": 0.06, "on_peak": 0.07, "basic_service": 0.08}, _pacific(2026, 8, 1, 12)
        )
        assert card.rates == {"off_peak": 0.05, "mid_peak": 0.06, "on_peak": 0.07}
        assert set(card.sources.values()) == {RATE_SOURCE_OVERRIDE}
        assert card.tod_effective_from is None
        assert card.basic_rate == 0.08
        assert card.basic_source == RATE_SOURCE_OVERRIDE
        assert card.basic_effective_from is None
        assert card.basic_component_basis is None

    def test_a_row_effective_tomorrow_is_not_used_today(self):
        card = _card(None, _pacific(2026, 7, 7, 23, 59))
        assert card.rates["on_peak"] == 0.40
        assert card.tod_effective_from == "2026-04-01"
        assert card.basic_rate == 0.17
        assert card.basic_effective_from == "2026-04-01"

    def test_a_row_applies_from_pacific_midnight_of_its_date(self):
        card = _card(None, _pacific(2026, 7, 8, 0, 0))
        assert card.tod_effective_from == "2026-07-08"
        assert card.basic_effective_from == "2026-07-08"

    def test_the_pacific_date_decides_not_the_utc_date(self):
        # 2026-07-08 05:00 UTC is still 2026-07-07 22:00 in Portland.
        card = _card(None, datetime(2026, 7, 8, 5, 0, tzinfo=UTC))
        assert card.tod_effective_from == "2026-04-01"

    def test_before_the_first_row_uses_the_earliest_row_as_default(self):
        card = _card(None, _pacific(2025, 12, 31, 12))
        assert card.rates == {"off_peak": 0.10, "mid_peak": 0.20, "on_peak": 0.40}
        assert card.sources == dict.fromkeys(("off_peak", "mid_peak", "on_peak"), RATE_SOURCE_DEFAULT)
        assert card.tod_effective_from == "2026-04-01"
        # Basic has no default: no row covers the date.
        assert card.basic_rate is None
        assert card.basic_source is None
        assert card.basic_effective_from is None

    def test_basic_override_then_catalog(self):
        card = _card({**NO_OVERRIDES, "basic_service": 0.2}, _pacific(2026, 8, 1, 12))
        assert card.basic_rate == 0.2
        assert card.basic_source == RATE_SOURCE_OVERRIDE
        assert card.sources["on_peak"] == RATE_SOURCE_CATALOG

    def test_non_positive_overrides_are_ignored(self):
        card = _card({"off_peak": 0.0, "mid_peak": -3, "on_peak": None, "basic_service": 0}, _pacific(2026, 8, 1))
        assert card.rates == {"off_peak": 0.11, "mid_peak": 0.21, "on_peak": 0.41}
        assert set(card.sources.values()) == {RATE_SOURCE_CATALOG}
        assert card.basic_source == RATE_SOURCE_CATALOG

    def test_bundled_catalog_is_the_default(self):
        card = resolve_rate_card(None, _pacific(2026, 12, 3, 12))
        assert card.rates == {"off_peak": 0.0893, "mid_peak": 0.1670, "on_peak": 0.4313}
        assert card.tod_effective_from == "2026-07-08"
        assert card.basic_rate == 0.16908
        assert card.basic_source == RATE_SOURCE_CATALOG

    def test_portal_snapshot_is_not_a_rate_source(self):
        # Fork issue 50: the resolver takes no portal snapshot at all.
        coordinator = _coordinator(_pacific(2026, 8, 1, 12))
        coordinator._parent.tod_snapshot = _portal()
        with freeze_time(_pacific(2026, 8, 3, 12)):
            _update(coordinator)
        assert coordinator.rate_card.rates == {"off_peak": 0.0893, "mid_peak": 0.1670, "on_peak": 0.4313}
        assert coordinator.rate_card.basic_rate == 0.16908


# --- TodPricingCoordinator wake (fork issue 50, question 7) -----------------


def _coordinator(now: datetime, **options: Any) -> TodPricingCoordinator:
    coordinator = object.__new__(TodPricingCoordinator)
    coordinator.hass = MagicMock(spec=HomeAssistant)
    coordinator._entry = _entry(**options)
    coordinator._parent = MagicMock()
    coordinator._parent.tod_snapshot = None
    coordinator._wake_unsub = None
    coordinator._next_wake_at = None
    coordinator._next_transition_at = None
    coordinator._period = TodPeriod.OFF_PEAK
    coordinator._is_holiday = False
    coordinator._is_weekend = False
    coordinator._rate_card = resolve_rate_card(None, now)
    return coordinator


def _update(coordinator: TodPricingCoordinator) -> list[datetime]:
    """Run one recompute; return the UTC instants handed to the HA timer helper."""
    scheduled: list[datetime] = []

    def track(hass, action, when):
        scheduled.append(when)
        return MagicMock()

    with patch.object(tod_pricing, "async_track_point_in_utc_time", side_effect=track):
        asyncio.run(coordinator._async_update_data())
    return scheduled


class TestWake:
    def test_weekday_wakes_at_the_next_transition(self):
        coordinator = _coordinator(_pacific(2026, 8, 3, 10))
        with freeze_time(_pacific(2026, 8, 3, 10)):  # Monday mid-peak
            scheduled = _update(coordinator)
        assert scheduled == [datetime(2026, 8, 4, 0, 0, tzinfo=UTC)]  # 17:00 PDT
        assert coordinator.next_transition_at == _pacific(2026, 8, 3, 17)
        assert coordinator.next_wake_at == scheduled[0]

    def test_friday_night_wakes_at_midnight_not_monday(self):
        coordinator = _coordinator(_pacific(2026, 8, 7, 21, 30))
        with freeze_time(_pacific(2026, 8, 7, 21, 30)):
            scheduled = _update(coordinator)
        # Saturday 00:00 PDT, though the next period change is Monday 07:00.
        assert scheduled == [datetime(2026, 8, 8, 7, 0, tzinfo=UTC)]
        assert coordinator.next_transition_at == _pacific(2026, 8, 10, 7)
        assert coordinator.is_weekend is False
        with freeze_time(datetime(2026, 8, 8, 7, 0, 1, tzinfo=UTC)):
            _update(coordinator)
        assert coordinator.is_weekend is True

    def test_spring_forward_midnight_is_the_utc_instant(self):
        # Sunday 2026-03-08 00:30 PST; clocks jump at 02:00. The next midnight
        # is Monday 00:00 PDT = 07:00 UTC, 22.5 real hours later (not 23.5).
        coordinator = _coordinator(_pacific(2026, 3, 8, 0, 30))
        with freeze_time(_pacific(2026, 3, 8, 0, 30)):
            scheduled = _update(coordinator)
        assert scheduled == [datetime(2026, 3, 9, 7, 0, tzinfo=UTC)]

    def test_fall_back_midnight_is_the_utc_instant(self):
        # Sunday 2026-11-01 00:30 PDT; clocks fall back at 02:00. Monday
        # 00:00 PST = 08:00 UTC.
        coordinator = _coordinator(_pacific(2026, 11, 1, 0, 30))
        with freeze_time(_pacific(2026, 11, 1, 0, 30)):
            scheduled = _update(coordinator)
        assert scheduled == [datetime(2026, 11, 2, 8, 0, tzinfo=UTC)]

    def test_a_row_effective_at_midnight_reaches_the_rate_card(self):
        coordinator = _coordinator(_pacific(2026, 7, 7, 23, 59))
        with freeze_time(_pacific(2026, 7, 7, 23, 59)):  # Tuesday off-peak
            scheduled = _update(coordinator)
        assert coordinator.rate_card.tod_effective_from == "2026-04-01"
        assert coordinator.current_rate == 0.0901
        # The next transition is 07:00; midnight comes first and brings the new row.
        assert scheduled == [datetime(2026, 7, 8, 7, 0, tzinfo=UTC)]
        with freeze_time(scheduled[0]):
            _update(coordinator)
        assert coordinator.rate_card.tod_effective_from == "2026-07-08"
        assert coordinator.current_rate == 0.0893
        assert coordinator.current_rate_source == RATE_SOURCE_CATALOG

    def test_a_new_schedule_cancels_the_previous_wake(self):
        coordinator = _coordinator(_pacific(2026, 8, 3, 10))
        unsub = MagicMock()
        coordinator._wake_unsub = unsub
        with freeze_time(_pacific(2026, 8, 3, 10)):
            _update(coordinator)
        unsub.assert_called_once_with()

    @pytest.mark.parametrize("day", [date(2026, 8, 3), date(2026, 8, 8)])
    def test_stop_cancels_the_wake(self, day: date):
        coordinator = _coordinator(_pacific(day.year, day.month, day.day, 10))
        unsub = MagicMock()
        coordinator._wake_unsub = unsub
        asyncio.run(coordinator.async_stop())
        unsub.assert_called_once_with()
        assert coordinator.next_wake_at is None


class TestTodOverridesFromEntry:
    def test_unset_options_yield_none(self):
        entry = _entry()
        overrides = tod_overrides_from_entry(entry)
        assert overrides == {
            TodPeriod.OFF_PEAK.value: None,
            TodPeriod.MID_PEAK.value: None,
            TodPeriod.ON_PEAK.value: None,
            "basic_service": None,
        }

    def test_configured_overrides_round_trip(self):
        entry = _entry(
            **{
                CONF_TOD_RATE_OFF_PEAK: 0.05,
                CONF_TOD_RATE_MID_PEAK: 0.14,
                CONF_TOD_RATE_ON_PEAK: 0.4,
                CONF_TOD_RATE_BASIC_SERVICE: 0.08,
            }
        )
        assert tod_overrides_from_entry(entry) == {
            TodPeriod.OFF_PEAK.value: 0.05,
            TodPeriod.MID_PEAK.value: 0.14,
            TodPeriod.ON_PEAK.value: 0.4,
            "basic_service": 0.08,
        }

    def test_invalid_values_yield_none(self):
        entry = _entry(
            **{
                CONF_TOD_RATE_OFF_PEAK: "",
                CONF_TOD_RATE_MID_PEAK: "0.99",
                CONF_TOD_RATE_ON_PEAK: -1,
                CONF_TOD_RATE_BASIC_SERVICE: None,
            }
        )
        overrides = tod_overrides_from_entry(entry)
        assert overrides == {
            TodPeriod.OFF_PEAK.value: None,
            TodPeriod.MID_PEAK.value: None,
            TodPeriod.ON_PEAK.value: None,
            "basic_service": None,
        }


class TestSnapshotSerialization:
    def test_round_trip(self):
        snap = _portal()
        rebuilt = tod_snapshot_from_dict(tod_snapshot_to_dict(snap))
        assert rebuilt == snap

    def test_none_round_trip(self):
        assert tod_snapshot_to_dict(None) is None
        assert tod_snapshot_from_dict(None) is None
        assert tod_snapshot_from_dict({}) is None

    def test_malformed_is_none(self):
        assert tod_snapshot_from_dict({"rates": "nope", "basic_rate": "bogus"}) is None

    def test_zulu_timestamp_accepted(self):
        data = tod_snapshot_to_dict(_portal())
        data["fetched_at"] = "2026-07-13T07:00:00Z"
        rebuilt = tod_snapshot_from_dict(data)
        assert rebuilt is not None
        assert rebuilt.fetched_at == datetime(2026, 7, 13, 7, tzinfo=UTC)

    def test_savings_only_snapshot_persists(self):
        rebuilt = tod_snapshot_from_dict({"savings_total": 12.34})
        assert rebuilt is not None
        assert rebuilt.savings_total == 12.34
        assert rebuilt.rates == {}
        assert rebuilt.basic_rate is None
