"""Unit tests for billing sensors and binary sensors."""

from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.pge_energy.billing_models import (
    AccountSnapshot,
    BillDetails,
    EnergyTrackerEstimates,
    NetMeteringSnapshot,
    ProgramsSnapshot,
    TodBillComparisonRow,
    TodSavingsSummary,
    TodSummarySnapshot,
)
from custom_components.pge_energy.binary_sensor import (
    PGEAutopayBinarySensor,
    PGEGreenFutureBinarySensor,
    PGEPaperlessBinarySensor,
    PGEPeakTimeRebatesBinarySensor,
    PGESmartBatteryBinarySensor,
    PGESmartChargingBinarySensor,
    PGETimeOfDayBinarySensor,
)
from custom_components.pge_energy.sensor import (
    PGEAccountBalanceSensor,
    PGEBillingCycleDaySensor,
    PGEBillingCycleTotalDaysSensor,
    PGECurrentBillAmountSensor,
    PGECurrentBillKwhSensor,
    PGEEstCurrentChargesSensor,
    PGEEstNextBillMaxSensor,
    PGEEstNextBillMinSensor,
    PGELifetimePaymentsSensor,
    PGENetMeteringSensor,
    PGENextPtrEventDateSensor,
    PGETodPriceSensor,
    PGETodVsBasicSavingsSensor,
    PGEYtdProgramSavingsSensor,
)
from custom_components.pge_energy.tod_pricing import resolve_rate_card


def _coord() -> MagicMock:
    coord = MagicMock()
    coord.account_id = "0000000000"
    coord.account_snapshot = AccountSnapshot(
        account_number="0000000000",
        amount_due=300.13,
        autopay_enrolled=True,
        paperless_enrolled=True,
        bill=BillDetails(
            amount_due=300.13,
            kwh=1358.0,
            period_start=datetime(2026, 6, 4, 7, tzinfo=UTC),
            period_end=datetime(2026, 7, 6, 7, tzinfo=UTC),
        ),
    )
    coord.programs_snapshot = ProgramsSnapshot(
        green_future_enrolled=True,
        green_future_pct=73.0,
        ytd_flex_load_earnings=3.7,
        on_bill_flex_load_earnings=0.0,
    )
    coord.lifetime_payments_usd = 1200.0
    coord.tracker_estimates = EnergyTrackerEstimates(
        details_available=True,
        has_more_than_15_days=True,
        billing_cycle_day=17,
        billing_cycle_total_days=30,
        bill_to_date_amount=124.0,
        projected_min_amount=186.3,
        projected_max_amount=227.7,
    )
    coord.tod_summary = None
    return coord


class TestBillingSensors:
    def test_account_balance(self):
        sensor = PGEAccountBalanceSensor(_coord(), "key")
        assert sensor.native_value == 300.13
        attrs = sensor.extra_state_attributes
        assert attrs["external_statistic_id"].endswith("account_balance")
        assert "entity_statistic_id" in attrs

    def test_current_bill_fields(self):
        coord = _coord()
        assert PGECurrentBillAmountSensor(coord, "key").native_value == 300.13
        assert PGECurrentBillKwhSensor(coord, "key").native_value == 1358.0

    def test_lifetime_and_ytd(self):
        coord = _coord()
        assert PGELifetimePaymentsSensor(coord, "key").native_value == 1200.0
        assert PGEYtdProgramSavingsSensor(coord, "key").native_value == 3.7


class TestTrackerEstimateSensors:
    def test_estimate_values(self):
        coord = _coord()
        assert PGEEstCurrentChargesSensor(coord, "key").native_value == 124.0
        assert PGEEstNextBillMinSensor(coord, "key").native_value == 186.3
        assert PGEEstNextBillMaxSensor(coord, "key").native_value == 227.7
        assert PGEBillingCycleDaySensor(coord, "key").native_value == 17
        assert PGEBillingCycleTotalDaysSensor(coord, "key").native_value == 30

    def test_estimates_hidden_until_details_available(self):
        coord = _coord()
        coord.tracker_estimates = EnergyTrackerEstimates(
            details_available=False,
            billing_cycle_day=3,
            bill_to_date_amount=12.0,
        )
        assert PGEEstCurrentChargesSensor(coord, "key").native_value is None
        assert PGEBillingCycleDaySensor(coord, "key").native_value is None

    def test_attributes_flag_source(self):
        attrs = PGEEstCurrentChargesSensor(_coord(), "key").extra_state_attributes
        assert attrs["source"] == "getEnergyTrackerData"
        assert attrs["details_available"] is True


class TestBillingBinarySensors:
    def test_autopay_paperless(self):
        coord = _coord()
        assert PGEAutopayBinarySensor(coord, "key").is_on is True
        assert PGEPaperlessBinarySensor(coord, "key").is_on is True

    def test_green_future_attrs(self):
        sensor = PGEGreenFutureBinarySensor(_coord(), "key")
        assert sensor.is_on is True
        assert sensor.extra_state_attributes["green_future_pct"] == 73.0

    def test_smart_charging_and_battery(self):
        coord = _coord()
        coord.programs_snapshot = ProgramsSnapshot(
            smart_charging_enrolled=True,
            smart_charging_eligible=True,
            smart_battery_enrolled=False,
            smart_battery_eligible=True,
            attributes={
                "smart_charging_detail": {"vehicles": 1},
                "smart_battery_detail": {"capacity_kwh": 13.5},
            },
        )
        charging = PGESmartChargingBinarySensor(coord, "key")
        assert charging.is_on is True
        assert charging.extra_state_attributes["is_eligible"] is True
        assert charging.extra_state_attributes["smart_charging_detail"] == {"vehicles": 1}
        battery = PGESmartBatteryBinarySensor(coord, "key")
        assert battery.is_on is False
        assert battery.extra_state_attributes["is_eligible"] is True
        assert battery.extra_state_attributes["smart_battery_detail"] == {"capacity_kwh": 13.5}

    def test_ptr_and_tod_detail_attrs(self):
        coord = _coord()
        coord.programs_snapshot = ProgramsSnapshot(
            peak_time_rebates_enrolled=True,
            time_of_day_enrolled=True,
            attributes={
                "peak_time_rebate": {
                    "peak_time_events": [{"event_date": "2099-01-15"}],
                    "activePTRSeason": "summer",
                },
                "tod_enrollment_detail": {
                    "planSavings": 42.5,
                    "onPeakCharges": 10.0,
                },
            },
        )
        ptr = PGEPeakTimeRebatesBinarySensor(coord, "key")
        assert ptr.is_on is True
        assert ptr.extra_state_attributes["peak_time_events"] == [{"event_date": "2099-01-15"}]
        assert ptr.extra_state_attributes["activePTRSeason"] == "summer"
        tod = PGETimeOfDayBinarySensor(coord, "key")
        assert tod.is_on is True
        assert tod.extra_state_attributes["planSavings"] == 42.5
        assert tod.extra_state_attributes["onPeakCharges"] == 10.0


def _freeze_pacific_now(monkeypatch, when: datetime) -> None:
    import custom_components.pge_energy.sensor as sensor_mod

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return when.replace(tzinfo=None)
            return when.astimezone(tz)

    monkeypatch.setattr(sensor_mod, "datetime", _FixedDateTime)


class TestPtrAndNetMeteringSensors:
    def test_next_ptr_event_date_skips_past(self, monkeypatch):
        _freeze_pacific_now(
            monkeypatch,
            datetime(2026, 8, 10, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
        )
        coord = _coord()
        coord.programs_snapshot = ProgramsSnapshot(
            attributes={
                "peak_time_rebate": {
                    "peak_time_events": [
                        {"event_date": "2026-08-01"},
                        {"event_date": "2026-08-15"},
                    ]
                }
            }
        )
        assert PGENextPtrEventDateSensor(coord, "key").native_value == date(2026, 8, 15)

    def test_next_ptr_event_date_none_when_all_past(self, monkeypatch):
        _freeze_pacific_now(
            monkeypatch,
            datetime(2026, 8, 10, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
        )
        coord = _coord()
        coord.programs_snapshot = ProgramsSnapshot(
            attributes={"peak_time_rebate": {"peak_time_events": [{"event_date": "2026-08-01"}]}}
        )
        assert PGENextPtrEventDateSensor(coord, "key").native_value is None

    def test_net_metering_enrolled_state_and_attrs(self):
        coord = _coord()
        coord.net_metering_snapshot = NetMeteringSnapshot(
            fetched_at=datetime(2026, 8, 10, 16, tzinfo=UTC),
            attributes={
                "is_first_bill_generated": True,
                "application_status": "SOLAR_ON",
                "excess_generation": 12.5,
                "consumption": None,
            },
        )
        sensor = PGENetMeteringSensor(coord, "key")
        assert sensor.native_value == "enrolled"
        attrs = sensor.extra_state_attributes
        assert attrs["is_first_bill_generated"] is True
        assert attrs["excess_generation"] == 12.5
        # A null field is not an attribute.
        assert "consumption" not in attrs
        assert attrs["fetched_at"].startswith("2026-08-10")

    @pytest.mark.parametrize(
        ("attributes", "state"),
        [
            pytest.param({"is_first_bill_generated": True}, "enrolled", id="first-bill"),
            pytest.param(
                {"is_first_bill_generated": True, "application_status": "REVIEW_IN_PROGRESS"},
                "enrolled",
                id="first-bill-wins-over-status",
            ),
            pytest.param(
                {"is_first_bill_generated": False, "application_status": "REVIEW_IN_PROGRESS"},
                "review_in_progress",
                id="status-lower-cased",
            ),
            pytest.param(
                {"is_first_bill_generated": None, "application_status": "  Application_Received "},
                "application_received",
                id="status-stripped",
            ),
            pytest.param(
                {"is_first_bill_generated": False, "application_status": "   "},
                "unknown",
                id="blank-status-no-bill",
            ),
            # PGE sent an application with no status: the portal shows "unknown" too.
            pytest.param(
                {"is_first_bill_generated": False, "application_status": None},
                "unknown",
                id="application-without-status",
            ),
            pytest.param({"application_status": "X" * 300}, "x" * 255, id="status-capped-at-255"),
            pytest.param({"is_first_bill_generated": False}, "not_enrolled", id="no-bill-no-application"),
            pytest.param({"is_first_bill_generated": None, "application_status": None}, "unknown", id="all-null"),
            pytest.param({}, "unknown", id="empty"),
            pytest.param({"application_status": 3}, "unknown", id="non-string-status"),
        ],
    )
    def test_net_metering_state(self, attributes, state):
        coord = _coord()
        coord.net_metering_snapshot = NetMeteringSnapshot(attributes=attributes)
        assert PGENetMeteringSensor(coord, "key").native_value == state

    def test_net_metering_without_snapshot_is_none(self):
        coord = _coord()
        coord.net_metering_snapshot = None
        sensor = PGENetMeteringSensor(coord, "key")
        assert sensor.native_value is None
        assert sensor.extra_state_attributes == {}


def _tod_summary(delta: float | None) -> TodSummarySnapshot:
    return TodSummarySnapshot(
        fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
        enrollment_status="Enrolled",
        summary=TodSavingsSummary(
            basic_bill_amount=410.5,
            tod_bill_amount=398.25,
            delta_basic_to_tod_amount=delta,
            number_of_calculated_bills=3,
            total_number_of_bills=4,
            bills=(
                TodBillComparisonRow("2026-10-05", 140.0, 135.5),
                TodBillComparisonRow("2026-11-04", 130.5, 128.75),
            ),
        ),
    )


class TestTodVsBasicSavingsSensor:
    """PGE's own comparison, ``deltaBasicToTodAmount`` (fork issue 214)."""

    def test_unknown_with_nothing_fetched(self):
        coord = _coord()
        sensor = PGETodVsBasicSavingsSensor(coord, "key")
        assert sensor.native_value is None
        attrs = sensor.extra_state_attributes
        assert not any(key.startswith("rate_compare") for key in attrs)
        assert "bills" not in attrs
        assert sensor.native_unit_of_measurement == "USD"
        assert sensor.device_class == "monetary"
        assert sensor.state_class is None

    def test_unknown_when_pge_has_no_comparison_yet(self):
        coord = _coord()
        coord.tod_summary = TodSummarySnapshot(enrollment_status="Enrolled", summary=None)
        sensor = PGETodVsBasicSavingsSensor(coord, "key")
        assert sensor.native_value is None
        assert "basic_bill_amount" not in sensor.extra_state_attributes

    @pytest.mark.parametrize("delta", [12.25, -7.5, 0.0])
    def test_state_is_the_signed_delta_with_its_bills(self, delta):
        """Positive: Time of Day cost less than Basic. Negative: Basic would have."""
        coord = _coord()
        coord.tod_summary = _tod_summary(delta)
        sensor = PGETodVsBasicSavingsSensor(coord, "key")
        assert sensor.native_value == delta
        attrs = sensor.extra_state_attributes
        assert attrs["basic_bill_amount"] == 410.5
        assert attrs["tod_bill_amount"] == 398.25
        assert attrs["number_of_calculated_bills"] == 3
        assert attrs["total_number_of_bills"] == 4
        assert attrs["bills"] == [
            {"bill_date": "2026-10-05", "basic_bill_amount": 140.0, "tod_bill_amount": 135.5},
            {"bill_date": "2026-11-04", "basic_bill_amount": 130.5, "tod_bill_amount": 128.75},
        ]
        # The rate card attributes stay.
        assert attrs["account_key"] == "key"
        assert "basic_rate" in attrs

    def test_program_eligibility_attrs(self):
        coord = _coord()
        coord.programs_snapshot = ProgramsSnapshot(
            peak_time_rebates_enrolled=False,
            peak_time_rebates_eligible=True,
            green_future_enrolled=False,
            green_future_eligible=True,
            time_of_day_enrolled=False,
            time_of_day_eligible=True,
            smart_thermostat_enrolled=False,
            smart_thermostat_eligible=False,
            habitat_support_enrolled=False,
            habitat_support_eligible=None,
        )
        assert PGEPeakTimeRebatesBinarySensor(coord, "key").extra_state_attributes["is_eligible"] is True
        assert PGEGreenFutureBinarySensor(coord, "key").extra_state_attributes["is_eligible"] is True
        assert PGETimeOfDayBinarySensor(coord, "key").extra_state_attributes["is_eligible"] is True
        from custom_components.pge_energy.binary_sensor import (
            PGEHabitatSupportBinarySensor,
            PGESmartThermostatBinarySensor,
        )

        thermostat = PGESmartThermostatBinarySensor(coord, "key")
        assert thermostat.extra_state_attributes["is_eligible"] is False
        habitat = PGEHabitatSupportBinarySensor(coord, "key")
        assert "is_eligible" not in habitat.extra_state_attributes


class TestTodRateAttributes:
    def test_catalog_rates_name_their_effective_dates(self):
        """Fork issue 50: the rate card comes from the bundled catalog and says which row."""
        coord = _coord()
        coord.tod.rate_card = resolve_rate_card(None, datetime(2026, 8, 3, 19, tzinfo=UTC))
        coord.tod.current_rate_source = "catalog"
        coord.tod.next_transition_at = None
        attrs = PGETodPriceSensor(coord, "key").extra_state_attributes
        assert attrs["rate_source"] == "catalog"
        assert attrs["rate_effective_from"] == "2026-07-08"
        assert attrs["on_peak_rate"] == 0.4313
        assert attrs["on_peak_source"] == "catalog"
        assert attrs["basic_rate"] == 0.16908
        assert attrs["basic_rate_source"] == "catalog"
        assert attrs["basic_rate_effective_from"] == "2026-07-08"
