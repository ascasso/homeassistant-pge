"""PGE Energy sensors — current values plus attributes linking to statistics."""

from __future__ import annotations

import logging
import zoneinfo
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api_host import public_hostname, resolver_from_client
from .billing_models import BillDetails, EnergyTrackerEstimates
from .const import (
    CONF_INCLUDE_BILLING,
    CONF_INCLUDE_DIAGNOSTICS,
    DEFAULT_INCLUDE_BILLING,
    DEFAULT_INCLUDE_DIAGNOSTICS,
    E_TOU_PERIODS,
    ENABLE_TOD_SENSORS,
    ENTITY_NAME_LIFETIME_COMPENSATION,
    ENTITY_NAME_LIFETIME_COST,
    ENTITY_NAME_LIFETIME_EXPORT,
    ENTITY_NAME_LIFETIME_IMPORT,
    ENTITY_NAME_OUTDOOR_TEMPERATURE,
    ENTITY_UNIQUE_ACCOUNT_BALANCE,
    ENTITY_UNIQUE_AMOUNT_DUE,
    ENTITY_UNIQUE_BILL_AVG_TEMPERATURE,
    ENTITY_UNIQUE_BILL_CURRENT_CHARGES,
    ENTITY_UNIQUE_BILL_PREVIOUS_BALANCE,
    ENTITY_UNIQUE_BILLING_CYCLE_DAY,
    ENTITY_UNIQUE_BILLING_CYCLE_TOTAL_DAYS,
    ENTITY_UNIQUE_BILLING_LAST_SYNC,
    ENTITY_UNIQUE_COMPENSATION,
    ENTITY_UNIQUE_COST,
    ENTITY_UNIQUE_CURRENT_BILL_AMOUNT,
    ENTITY_UNIQUE_CURRENT_BILL_END,
    ENTITY_UNIQUE_CURRENT_BILL_KWH,
    ENTITY_UNIQUE_CURRENT_BILL_START,
    ENTITY_UNIQUE_DUE_DATE,
    ENTITY_UNIQUE_ENERGY,
    ENTITY_UNIQUE_EST_CURRENT_CHARGES,
    ENTITY_UNIQUE_EST_NEXT_BILL_MAX,
    ENTITY_UNIQUE_EST_NEXT_BILL_MIN,
    ENTITY_UNIQUE_FAILED_DAYS,
    ENTITY_UNIQUE_HOURLY_COMPENSATION,
    ENTITY_UNIQUE_HOURLY_COST,
    ENTITY_UNIQUE_HOURLY_ENERGY,
    ENTITY_UNIQUE_HOURLY_RETURN,
    ENTITY_UNIQUE_LAST_PAYMENT_AMOUNT,
    ENTITY_UNIQUE_LAST_PAYMENT_DATE,
    ENTITY_UNIQUE_LIFETIME_BILLED,
    ENTITY_UNIQUE_LIFETIME_PAYMENTS,
    ENTITY_UNIQUE_NET_METERING,
    ENTITY_UNIQUE_NEXT_PTR_EVENT_DATE,
    ENTITY_UNIQUE_PTR_EVENT_END,
    ENTITY_UNIQUE_PTR_EVENT_START,
    ENTITY_UNIQUE_RETURN,
    ENTITY_UNIQUE_SYNC_DETAIL,
    ENTITY_UNIQUE_SYNC_ERROR,
    ENTITY_UNIQUE_SYNC_ETA,
    ENTITY_UNIQUE_SYNC_PHASE,
    ENTITY_UNIQUE_SYNC_PROGRESS,
    ENTITY_UNIQUE_SYNC_STATUS,
    ENTITY_UNIQUE_TEMPERATURE,
    ENTITY_UNIQUE_TOD_PERIOD,
    ENTITY_UNIQUE_TOD_PRICE,
    ENTITY_UNIQUE_TOD_VS_BASIC_SAVINGS,
    ENTITY_UNIQUE_YESTERDAY_COMPENSATION,
    ENTITY_UNIQUE_YESTERDAY_COST,
    ENTITY_UNIQUE_YESTERDAY_ENERGY,
    ENTITY_UNIQUE_YESTERDAY_RETURN,
    ENTITY_UNIQUE_YTD_PROGRAM_SAVINGS,
    STATISTIC_ID_SUFFIX_ACCOUNT_BALANCE,
    STATISTIC_ID_SUFFIX_AMOUNT_DUE,
    STATISTIC_ID_SUFFIX_BILL_AMOUNT,
    STATISTIC_ID_SUFFIX_BILL_AVG_TEMPERATURE,
    STATISTIC_ID_SUFFIX_COMPENSATION,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_LAST_PAYMENT_AMOUNT,
    STATISTIC_ID_SUFFIX_PAYMENT_AMOUNT,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_TEMPERATURE,
    STATISTIC_ID_SUFFIX_YTD_PROGRAM_SAVINGS,
)
from .coordinator import PGEConfigEntry, PGECoordinator
from .entity import PGEBaseEntity
from .models import UsageInterval
from .options import get_entry_option
from .statistics import _get_statistic_id
from .usage_direction import split_signed_usage

_LOGGER = logging.getLogger(__name__)

_PGE_TZ = zoneinfo.ZoneInfo("America/Los_Angeles")


def _pacific_day_bounds_utc(day_offset: int = 0) -> tuple[datetime, datetime]:
    """Return [start, end) UTC for a Pacific local calendar day."""
    now_pacific = datetime.now(_PGE_TZ)
    day_start = (now_pacific - timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    return day_start.astimezone(UTC), day_end.astimezone(UTC)


def _intervals_in_range(
    intervals: list[UsageInterval],
    start: datetime,
    end: datetime,
) -> list[UsageInterval]:
    return [iv for iv in intervals if start <= iv.start < end]


def _sum_kwh(intervals: list[UsageInterval]) -> float | None:
    """Sum non-negative grid-import kWh from signed intervals."""
    total = 0.0
    any_value = False
    for iv in intervals:
        if iv.kwh is None:
            continue
        any_value = True
        total += float(split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution).consumption)
    return total if any_value else None


def _sum_return_kwh(intervals: list[UsageInterval]) -> float | None:
    """Sum non-negative grid-export kWh from signed hourly intervals.

    Returns ``0`` when published intervals exist but none exported; ``None``
    only when there is no usable kWh data in the range.
    """
    total = 0.0
    any_published = False
    for iv in intervals:
        if iv.kwh is None:
            continue
        any_published = True
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        total += float(split.return_kwh)
    return total if any_published else None


def _sum_cost(intervals: list[UsageInterval]) -> float | None:
    total = 0.0
    any_value = False
    for iv in intervals:
        if iv.kwh is None or iv.amount is None:
            continue
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        if split.cost is None:
            continue
        any_value = True
        total += float(split.cost)
    return total if any_value else None


def _sum_compensation(intervals: list[UsageInterval]) -> float | None:
    """Sum export credits; ``0`` when amounts exist but none are credits."""
    total = 0.0
    any_published = False
    for iv in intervals:
        if iv.kwh is None or iv.amount is None:
            continue
        any_published = True
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        if split.compensation is not None and split.compensation > 0:
            total += float(split.compensation)
    return total if any_published else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PGEConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    account_key = coordinator.account_key

    entities: list[PGEBaseEntity] = [
        PGEEnergySensor(coordinator, account_key),
        PGEReturnSensor(coordinator, account_key),
        PGECostSensor(coordinator, account_key),
        PGECompensationSensor(coordinator, account_key),
        PGEOutdoorTemperatureSensor(coordinator, account_key),
        PGEHourlyEnergySensor(coordinator, account_key),
        PGEHourlyReturnSensor(coordinator, account_key),
        PGEHourlyCostSensor(coordinator, account_key),
        PGEHourlyCompensationSensor(coordinator, account_key),
        PGECurrentDayEnergySensor(coordinator, account_key),
        PGECurrentDayCostSensor(coordinator, account_key),
        PGEYesterdayEnergySensor(coordinator, account_key),
        PGEYesterdayReturnSensor(coordinator, account_key),
        PGEYesterdayCostSensor(coordinator, account_key),
        PGEYesterdayCompensationSensor(coordinator, account_key),
        PGELastUpdateSensor(coordinator, account_key),
        PGELatestIntervalSensor(coordinator, account_key),
        PGEDataAgeSensor(coordinator, account_key),
        PGESyncStatusSensor(coordinator, account_key),
        PGESyncPhaseSensor(coordinator, account_key),
        PGESyncProgressSensor(coordinator, account_key),
        PGESyncEtaSensor(coordinator, account_key),
        PGESyncDetailSensor(coordinator, account_key),
        PGESyncErrorSensor(coordinator, account_key),
        PGEFailedDaysSensor(coordinator, account_key),
    ]
    if bool(get_entry_option(entry, CONF_INCLUDE_DIAGNOSTICS, DEFAULT_INCLUDE_DIAGNOSTICS)):
        entities.extend(
            [
                PGEAuthExpirationSensor(coordinator, account_key),
                PGELastApiErrorSensor(coordinator, account_key),
            ]
        )

    if ENABLE_TOD_SENSORS:
        entities.extend(
            [
                PGETodPeriodSensor(coordinator, account_key),
                PGETodPriceSensor(coordinator, account_key),
                PGETodVsBasicSavingsSensor(coordinator, account_key),
            ]
        )

    entities.extend(
        [
            PGEPtrEventStartSensor(coordinator, account_key),
            PGEPtrEventEndSensor(coordinator, account_key),
        ]
    )

    if bool(get_entry_option(entry, CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING)):
        entities.extend(
            [
                PGEAccountBalanceSensor(coordinator, account_key),
                PGEAmountDueSensor(coordinator, account_key),
                PGEDueDateSensor(coordinator, account_key),
                PGELastPaymentAmountSensor(coordinator, account_key),
                PGELastPaymentDateSensor(coordinator, account_key),
                PGECurrentBillAmountSensor(coordinator, account_key),
                PGECurrentBillKwhSensor(coordinator, account_key),
                PGECurrentBillStartSensor(coordinator, account_key),
                PGECurrentBillEndSensor(coordinator, account_key),
                PGEBillPreviousBalanceSensor(coordinator, account_key),
                PGEBillCurrentChargesSensor(coordinator, account_key),
                PGEBillAvgTemperatureSensor(coordinator, account_key),
                PGEYtdProgramSavingsSensor(coordinator, account_key),
                PGELifetimePaymentsSensor(coordinator, account_key),
                PGELifetimeBilledSensor(coordinator, account_key),
                PGEEstCurrentChargesSensor(coordinator, account_key),
                PGEEstNextBillMinSensor(coordinator, account_key),
                PGEEstNextBillMaxSensor(coordinator, account_key),
                PGEBillingCycleDaySensor(coordinator, account_key),
                PGEBillingCycleTotalDaysSensor(coordinator, account_key),
                PGEBillingLastSyncSensor(coordinator, account_key),
                PGENextPtrEventDateSensor(coordinator, account_key),
                PGENetMeteringSensor(coordinator, account_key),
            ]
        )

    async_add_entities(entities)


def _bill_pdf_attrs(coordinator: PGECoordinator) -> dict[str, Any]:
    """Bill PDF attributes for the current-bill sensors.

    ``pdf_url`` is the authenticated API path (admin login required), never a
    ``/local/`` link. ``pdf_path`` is relative to the Home Assistant config
    directory.
    """
    summary = coordinator.bill_pdf_summary or {}
    attrs: dict[str, Any] = {}
    if not summary:
        return attrs
    if summary.get("url"):
        attrs["pdf_url"] = summary["url"]
    if summary.get("path"):
        attrs["pdf_path"] = summary["path"]
    if summary.get("form"):
        attrs["bill_pdf_form"] = summary["form"]
    return attrs


class _StatisticLinkedSensor(PGEBaseEntity, SensorEntity):
    """Sensor that exposes the matching external statistic_id for automations/cards."""

    _statistic_suffix: str
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str, unique_suffix: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{unique_suffix}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "account_key": self._account_key,
            "external_statistic_id": _get_statistic_id(self._account_key, self._statistic_suffix),
            "entity_statistic_id": self.entity_id,
        }
        if self.coordinator.account_id:
            attrs["account_id"] = self.coordinator.account_id
        latest = self._latest_interval()
        if latest is not None:
            attrs["interval_start"] = latest.start.isoformat()
            attrs["interval_end"] = latest.end.isoformat()
        return attrs

    def _latest_interval(self) -> UsageInterval | None:
        intervals = self.coordinator.recent_intervals
        if not intervals:
            return None
        return max(intervals, key=lambda x: x.end)


class PGEEnergySensor(_StatisticLinkedSensor):
    """Lifetime grid-imported energy (kWh). State is lifetime cumulative sum."""

    _attr_name = ENTITY_NAME_LIFETIME_IMPORT
    # Keep documented object-id suffix ``_energy`` on fresh installs (unique_id
    # remains ``…_energy``; existing registry rows are never renamed).
    _attr_suggested_object_id = "energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _statistic_suffix = STATISTIC_ID_SUFFIX_CONSUMPTION

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_ENERGY)

    @property
    def suggested_object_id(self) -> str | None:
        """Force ``…_energy`` object id even though the friendly name is Lifetime import."""
        return "energy"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.lifetime_energy_kwh


class PGEReturnSensor(_StatisticLinkedSensor):
    """Lifetime grid-exported energy (kWh). State is lifetime cumulative sum."""

    _attr_name = ENTITY_NAME_LIFETIME_EXPORT
    # Keep documented object-id suffix ``_return`` on fresh installs.
    _attr_suggested_object_id = "return"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _statistic_suffix = STATISTIC_ID_SUFFIX_RETURN

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_RETURN)

    @property
    def suggested_object_id(self) -> str | None:
        """Force ``…_return`` even though the friendly name is Lifetime export."""
        return "return"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.lifetime_return_kwh


class PGECostSensor(_StatisticLinkedSensor):
    """Lifetime imported cost (USD). State is lifetime cumulative sum."""

    _attr_name = ENTITY_NAME_LIFETIME_COST
    # Keep documented object-id suffix ``_cost`` on fresh installs.
    _attr_suggested_object_id = "cost"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _statistic_suffix = STATISTIC_ID_SUFFIX_COST

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_COST)

    @property
    def suggested_object_id(self) -> str | None:
        """Force ``…_cost`` even though the friendly name is Lifetime cost."""
        return "cost"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.lifetime_cost_usd


class PGECompensationSensor(_StatisticLinkedSensor):
    """Lifetime export compensation (USD). State is lifetime cumulative sum."""

    _attr_name = ENTITY_NAME_LIFETIME_COMPENSATION
    # Keep documented object-id suffix ``_compensation`` on fresh installs.
    _attr_suggested_object_id = "compensation"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _statistic_suffix = STATISTIC_ID_SUFFIX_COMPENSATION
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_COMPENSATION)

    @property
    def suggested_object_id(self) -> str | None:
        """Force ``…_compensation`` even though the friendly name is Lifetime compensation."""
        return "compensation"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.lifetime_compensation_usd


class PGEOutdoorTemperatureSensor(_StatisticLinkedSensor):
    """Latest PGE-reported outdoor temperature (°F) for an interval."""

    _attr_name = ENTITY_NAME_OUTDOOR_TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _statistic_suffix = STATISTIC_ID_SUFFIX_TEMPERATURE

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        # Keep legacy unique_id so existing entity registry rows continue to work.
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_TEMPERATURE)

    @property
    def native_value(self) -> float | None:
        intervals = self.coordinator.recent_intervals
        with_temp = [iv for iv in intervals if iv.temperature is not None]
        if not with_temp:
            return self.coordinator.latest_temperature_f
        latest = max(with_temp, key=lambda x: x.end)
        assert latest.temperature is not None
        return float(latest.temperature)


class PGEHourlyEnergySensor(PGEBaseEntity, SensorEntity):
    """Most recent hourly interval energy (kWh for that hour)."""

    _attr_name = "Hourly energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    # No ENERGY device_class: HA rejects energy + measurement; this is a
    # point-in-time tip sample (lifetime sensors own Energy dashboard).
    _attr_device_class = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_HOURLY_ENERGY}"

    @property
    def native_value(self) -> float | None:
        intervals = [iv for iv in self.coordinator.recent_intervals if iv.kwh is not None]
        if not intervals:
            return None
        latest = max(intervals, key=lambda x: x.end)
        assert latest.kwh is not None
        return float(split_signed_usage(latest.kwh, latest.amount, resolution=latest.resolution).consumption)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "account_key": self._account_key,
            "external_statistic_id": _get_statistic_id(self._account_key, STATISTIC_ID_SUFFIX_CONSUMPTION),
            "note": "Point value for the latest hour; full history is on Energy / external stats",
        }


class PGEHourlyReturnSensor(PGEBaseEntity, SensorEntity):
    """Most recent hourly interval grid export (kWh for that hour)."""

    _attr_name = "Hourly return"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_HOURLY_RETURN}"

    @property
    def native_value(self) -> float | None:
        intervals = [iv for iv in self.coordinator.recent_intervals if iv.kwh is not None]
        if not intervals:
            return None
        latest = max(intervals, key=lambda x: x.end)
        assert latest.kwh is not None
        return float(split_signed_usage(latest.kwh, latest.amount, resolution=latest.resolution).return_kwh)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "account_key": self._account_key,
            "external_statistic_id": _get_statistic_id(self._account_key, STATISTIC_ID_SUFFIX_RETURN),
            "note": "Point value for the latest hour; full history is on Return / external stats",
        }


class PGEHourlyCostSensor(PGEBaseEntity, SensorEntity):
    """Most recent hourly interval cost (USD for that hour)."""

    _attr_name = "Hourly cost"
    _attr_native_unit_of_measurement = "USD"
    # No MONETARY device_class: HA rejects monetary + measurement; this is a
    # point-in-time tip sample (lifetime sensors own Energy dashboard).
    _attr_device_class = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_HOURLY_COST}"

    @property
    def native_value(self) -> float | None:
        intervals = [iv for iv in self.coordinator.recent_intervals if iv.kwh is not None and iv.amount is not None]
        if not intervals:
            return None
        latest = max(intervals, key=lambda x: x.end)
        assert latest.kwh is not None
        split = split_signed_usage(latest.kwh, latest.amount, resolution=latest.resolution)
        return float(split.cost) if split.cost is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "account_key": self._account_key,
            "external_statistic_id": _get_statistic_id(self._account_key, STATISTIC_ID_SUFFIX_COST),
            "note": "Point value for the latest hour; full history is on Cost / external stats",
        }


class PGEHourlyCompensationSensor(PGEBaseEntity, SensorEntity):
    """Most recent hourly export compensation (USD for that hour)."""

    _attr_name = "Hourly compensation"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id: str
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_HOURLY_COMPENSATION}"

    @property
    def native_value(self) -> float | None:
        intervals = [iv for iv in self.coordinator.recent_intervals if iv.kwh is not None and iv.amount is not None]
        if not intervals:
            return None
        latest = max(intervals, key=lambda x: x.end)
        assert latest.kwh is not None
        split = split_signed_usage(latest.kwh, latest.amount, resolution=latest.resolution)
        if split.compensation is None:
            return 0.0
        return float(split.compensation)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "account_key": self._account_key,
            "external_statistic_id": _get_statistic_id(self._account_key, STATISTIC_ID_SUFFIX_COMPENSATION),
            "note": "Point value for the latest hour; full history is on Compensation / external stats",
        }


class _PacificDayTotalSensor(PGEBaseEntity, SensorEntity):
    """A TOTAL sensor whose value is the sum of one Pacific day (fork issue 99).

    Home Assistant's statistics compile adds ``new_state - old_state`` to the sum
    of a ``total`` sensor, decreases included, unless ``last_reset`` changed:
    then it starts a new cycle. These sensors drop at every day change (30 kWh
    yesterday, 25 kWh the day after), so each reports the start of the Pacific
    day its value sums, ``_day_offset`` days before the current Pacific day, and
    no ``last_reset`` while it has no value.
    """

    _day_offset: int
    _attr_state_class = SensorStateClass.TOTAL

    def _day_sum(self, intervals: list[UsageInterval]) -> float | None:
        raise NotImplementedError

    @property
    def native_value(self) -> float | None:
        start, end = _pacific_day_bounds_utc(self._day_offset)
        return self._day_sum(_intervals_in_range(self.coordinator.recent_intervals, start, end))

    @property
    def last_reset(self) -> datetime | None:
        if self.native_value is None:
            return None
        return _pacific_day_bounds_utc(self._day_offset)[0]


class PGECurrentDayEnergySensor(_PacificDayTotalSensor):
    _attr_name = "Current day energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _day_offset = 0
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_current_day_energy"

    def _day_sum(self, intervals: list[UsageInterval]) -> float | None:
        return _sum_kwh(intervals)


class PGECurrentDayCostSensor(_PacificDayTotalSensor):
    _attr_name = "Current day cost"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _day_offset = 0
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_current_day_cost"

    def _day_sum(self, intervals: list[UsageInterval]) -> float | None:
        return _sum_cost(intervals)


class PGEYesterdayEnergySensor(_PacificDayTotalSensor):
    _attr_name = "Yesterday energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _day_offset = 1
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_YESTERDAY_ENERGY}"

    def _day_sum(self, intervals: list[UsageInterval]) -> float | None:
        return _sum_kwh(intervals)


class PGEYesterdayReturnSensor(_PacificDayTotalSensor):
    _attr_name = "Yesterday return"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _day_offset = 1
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_YESTERDAY_RETURN}"

    def _day_sum(self, intervals: list[UsageInterval]) -> float | None:
        return _sum_return_kwh(intervals)


class PGEYesterdayCostSensor(_PacificDayTotalSensor):
    _attr_name = "Yesterday cost"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _day_offset = 1
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_YESTERDAY_COST}"

    def _day_sum(self, intervals: list[UsageInterval]) -> float | None:
        return _sum_cost(intervals)


class PGEYesterdayCompensationSensor(_PacificDayTotalSensor):
    _attr_name = "Yesterday compensation"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _day_offset = 1
    _attr_unique_id: str
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_YESTERDAY_COMPENSATION}"

    def _day_sum(self, intervals: list[UsageInterval]) -> float | None:
        return _sum_compensation(intervals)


class PGELastUpdateSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Last successful update"
    _attr_unique_id: str
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_last_update"

    @property
    def native_value(self) -> datetime | None:
        if self.coordinator.freshness.last_successful_update:
            return self.coordinator.freshness.last_successful_update
        return None


class PGELatestIntervalSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Latest available interval"
    _attr_unique_id: str
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_latest_interval"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.freshness.newest_interval


class PGEDataAgeSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Data age"
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_data_age"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.freshness.data_age_seconds


class PGEAuthExpirationSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Authentication expiration"
    _attr_unique_id: str
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_auth_expiration"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.auth_manager.token_expires_at


class PGELastApiErrorSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Last API error"
    _attr_unique_id: str
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_last_api_error"

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> str | None:
        return self.coordinator.freshness.last_api_error


class PGESyncStatusSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Sync status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_SYNC_STATUS}"

    @property
    def available(self) -> bool:
        # Always show sync health, including after auth/poll failures.
        return True

    @property
    def native_value(self) -> str:
        return self.coordinator.sync_progress.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        resolver = resolver_from_client(getattr(self.coordinator, "client", None))
        host = resolver.sticky
        return {
            "api_host": public_hostname(host) if host else None,
            "last_host_switch": resolver.last_switch_reason,
        }


class PGESyncPhaseSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Sync phase"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_SYNC_PHASE}"

    @property
    def native_value(self) -> str:
        return self.coordinator.sync_progress.phase


class PGESyncProgressSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Sync progress"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_SYNC_PROGRESS}"

    @property
    def native_value(self) -> int:
        return int(self.coordinator.sync_progress.percent)


class PGESyncEtaSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Sync ETA"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_device_class = SensorDeviceClass.DURATION

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_SYNC_ETA}"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.sync_progress.eta_seconds


class PGESyncDetailSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Sync detail"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_SYNC_DETAIL}"

    @property
    def native_value(self) -> str:
        return self.coordinator.sync_progress.message or "—"


class PGESyncErrorSensor(PGEBaseEntity, SensorEntity):
    _attr_name = "Sync last error"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_SYNC_ERROR}"

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> str | None:
        return self.coordinator.sync_progress.error


# Newest failed dates listed in the Failed days attributes.
FAILED_DAYS_LISTED = 31


class PGEFailedDaysSensor(PGEBaseEntity, SensorEntity):
    """How many Pacific days are on the failed list (fork issue 202).

    No device class and no state class, so it records no statistics. The
    list is the import Store's ``failed_local_dates``, a short list of ISO
    dates, so reading it on every state write is cheap. Publication lag puts
    recent days on it for a while; an automation that wants only a long
    outage reads ``oldest``.
    """

    _attr_translation_key = "failed_days"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_FAILED_DAYS}"

    @property
    def available(self) -> bool:
        return True

    def _dates(self) -> list[str]:
        return sorted({iso for iso in self.coordinator.import_store.failed_local_dates if isinstance(iso, str)})

    @property
    def native_value(self) -> int:
        return len(self._dates())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        dates = self._dates()
        return {
            "dates": dates[-FAILED_DAYS_LISTED:],
            "oldest": dates[0] if dates else None,
            "newest": dates[-1] if dates else None,
        }


# ---------------------------------------------------------------------------
# Billing / programs sensors (gated on include_billing)
# ---------------------------------------------------------------------------


class _BillingStatSensor(PGEBaseEntity, SensorEntity):
    """Billing sensor that links to its dual-publish external statistic id."""

    _statistic_suffix: str
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str, unique_suffix: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{unique_suffix}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "account_key": self._account_key,
            "external_statistic_id": _get_statistic_id(self._account_key, self._statistic_suffix),
            "entity_statistic_id": self.entity_id,
        }
        if self.coordinator.account_id:
            attrs["account_id"] = self.coordinator.account_id
        return attrs


def _bill(coordinator: PGECoordinator) -> BillDetails | None:
    snapshot = coordinator.account_snapshot
    return snapshot.bill if snapshot is not None else None


class PGEAccountBalanceSensor(_BillingStatSensor):
    """Account balance; today the same value as amount due (fork issue 100).

    The integration reads no separate balance field yet, so this sensor and its
    ``_account_balance`` series report ``billInfo.amountDue``. The entity and
    statistic ids stay so a real balance source can replace the value later.
    """

    _attr_translation_key = "account_balance"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    # HA rejects measurement + monetary; balance is a point sample (stats use mean).
    _attr_state_class = None
    _statistic_suffix = STATISTIC_ID_SUFFIX_ACCOUNT_BALANCE

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_ACCOUNT_BALANCE)

    @property
    def native_value(self) -> float | None:
        snapshot = self.coordinator.account_snapshot
        return snapshot.amount_due if snapshot is not None else None


class PGEAmountDueSensor(_BillingStatSensor):
    _attr_translation_key = "amount_due"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _statistic_suffix = STATISTIC_ID_SUFFIX_AMOUNT_DUE

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_AMOUNT_DUE)

    @property
    def native_value(self) -> float | None:
        snapshot = self.coordinator.account_snapshot
        return snapshot.amount_due if snapshot is not None else None


class PGEDueDateSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "due_date"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_DUE_DATE}"

    @property
    def native_value(self) -> datetime | None:
        snapshot = self.coordinator.account_snapshot
        return snapshot.due_date if snapshot is not None else None


class PGELastPaymentAmountSensor(_BillingStatSensor):
    _attr_translation_key = "last_payment_amount"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _statistic_suffix = STATISTIC_ID_SUFFIX_LAST_PAYMENT_AMOUNT

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_LAST_PAYMENT_AMOUNT)

    @property
    def native_value(self) -> float | None:
        snapshot = self.coordinator.account_snapshot
        return snapshot.last_payment_amount if snapshot is not None else None


class PGELastPaymentDateSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "last_payment_date"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_LAST_PAYMENT_DATE}"

    @property
    def native_value(self) -> datetime | None:
        snapshot = self.coordinator.account_snapshot
        return snapshot.last_payment_date if snapshot is not None else None


class PGECurrentBillAmountSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "current_bill_amount"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_CURRENT_BILL_AMOUNT}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = {
            "account_key": self._account_key,
            "external_statistic_id": _get_statistic_id(self._account_key, STATISTIC_ID_SUFFIX_BILL_AMOUNT),
        }
        attrs.update(_bill_pdf_attrs(self.coordinator))
        return attrs

    @property
    def native_value(self) -> float | None:
        bill = _bill(self.coordinator)
        if bill is None:
            return None
        if bill.amount_due is not None:
            return bill.amount_due
        return bill.total_current_charges


class PGECurrentBillKwhSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "current_bill_kwh"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    # Point sample of the current bill (not a cumulative meter).
    _attr_state_class = None
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_CURRENT_BILL_KWH}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return _bill_pdf_attrs(self.coordinator)

    @property
    def native_value(self) -> float | None:
        bill = _bill(self.coordinator)
        return bill.kwh if bill is not None else None


class PGECurrentBillStartSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "current_bill_start"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_CURRENT_BILL_START}"

    @property
    def native_value(self) -> datetime | None:
        bill = _bill(self.coordinator)
        return bill.period_start if bill is not None else None


class PGECurrentBillEndSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "current_bill_end"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_CURRENT_BILL_END}"

    @property
    def native_value(self) -> datetime | None:
        bill = _bill(self.coordinator)
        return bill.period_end if bill is not None else None


class PGEBillPreviousBalanceSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "bill_previous_balance"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_BILL_PREVIOUS_BALANCE}"

    @property
    def native_value(self) -> float | None:
        bill = _bill(self.coordinator)
        return bill.previous_balance if bill is not None else None


class PGEBillCurrentChargesSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "bill_current_charges"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_BILL_CURRENT_CHARGES}"

    @property
    def native_value(self) -> float | None:
        bill = _bill(self.coordinator)
        return bill.total_current_charges if bill is not None else None


class PGEBillAvgTemperatureSensor(_BillingStatSensor):
    _attr_translation_key = "bill_avg_temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _statistic_suffix = STATISTIC_ID_SUFFIX_BILL_AVG_TEMPERATURE

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_BILL_AVG_TEMPERATURE)

    @property
    def native_value(self) -> float | None:
        bill = _bill(self.coordinator)
        return bill.avg_temperature_f if bill is not None else None


class PGEYtdProgramSavingsSensor(_BillingStatSensor):
    _attr_translation_key = "ytd_program_savings"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _statistic_suffix = STATISTIC_ID_SUFFIX_YTD_PROGRAM_SAVINGS

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_YTD_PROGRAM_SAVINGS)

    @property
    def native_value(self) -> float | None:
        programs = self.coordinator.programs_snapshot
        return programs.ytd_flex_load_earnings if programs is not None else None


class PGELifetimePaymentsSensor(_BillingStatSensor):
    _attr_translation_key = "lifetime_payments"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _statistic_suffix = STATISTIC_ID_SUFFIX_PAYMENT_AMOUNT

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_LIFETIME_PAYMENTS)

    @property
    def native_value(self) -> float | None:
        return self.coordinator.lifetime_payments_usd


class PGELifetimeBilledSensor(_BillingStatSensor):
    _attr_translation_key = "lifetime_billed"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _statistic_suffix = STATISTIC_ID_SUFFIX_BILL_AMOUNT

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_LIFETIME_BILLED)

    @property
    def native_value(self) -> float | None:
        return self.coordinator.lifetime_billed_usd


def _tracker(coordinator: PGECoordinator) -> EnergyTrackerEstimates | None:
    """Open-cycle estimates; only surfaced once PGE marks details available."""
    estimates = coordinator.tracker_estimates
    if estimates is None or not estimates.details_available:
        return None
    return estimates


class _TrackerEstimateSensor(PGEBaseEntity, SensorEntity):
    """Estimate sensor sourced from the portal Current Use card.

    PGE derives these itself; they intentionally do not reconcile with the
    imported hourly intervals.
    """

    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str, unique_suffix: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{unique_suffix}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {"account_key": self._account_key, "source": "getEnergyTrackerData"}
        estimates = self.coordinator.tracker_estimates
        if estimates is not None:
            attrs["details_available"] = estimates.details_available
            attrs["has_more_than_15_days"] = estimates.has_more_than_15_days
        return attrs


class PGEEstCurrentChargesSensor(_TrackerEstimateSensor):
    _attr_translation_key = "est_current_charges"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_EST_CURRENT_CHARGES)

    @property
    def native_value(self) -> float | None:
        estimates = _tracker(self.coordinator)
        return estimates.bill_to_date_amount if estimates is not None else None


class PGEEstNextBillMinSensor(_TrackerEstimateSensor):
    _attr_translation_key = "est_next_bill_min"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_EST_NEXT_BILL_MIN)

    @property
    def native_value(self) -> float | None:
        estimates = _tracker(self.coordinator)
        return estimates.projected_min_amount if estimates is not None else None


class PGEEstNextBillMaxSensor(_TrackerEstimateSensor):
    _attr_translation_key = "est_next_bill_max"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_EST_NEXT_BILL_MAX)

    @property
    def native_value(self) -> float | None:
        estimates = _tracker(self.coordinator)
        return estimates.projected_max_amount if estimates is not None else None


class PGEBillingCycleDaySensor(_TrackerEstimateSensor):
    _attr_translation_key = "billing_cycle_day"
    _attr_native_unit_of_measurement = "d"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_BILLING_CYCLE_DAY)

    @property
    def native_value(self) -> int | None:
        estimates = _tracker(self.coordinator)
        return estimates.billing_cycle_day if estimates is not None else None


class PGEBillingCycleTotalDaysSensor(_TrackerEstimateSensor):
    _attr_translation_key = "billing_cycle_total_days"
    _attr_native_unit_of_measurement = "d"
    _attr_state_class = None

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_BILLING_CYCLE_TOTAL_DAYS)

    @property
    def native_value(self) -> int | None:
        estimates = _tracker(self.coordinator)
        return estimates.billing_cycle_total_days if estimates is not None else None


class PGENextPtrEventDateSensor(PGEBaseEntity, SensorEntity):
    """Nearest future Peak Time Rebates event date (Pacific today or later)."""

    _attr_translation_key = "next_ptr_event_date"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.DATE
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_NEXT_PTR_EVENT_DATE}"

    @property
    def native_value(self) -> date | None:
        programs = self.coordinator.programs_snapshot
        if programs is None:
            return None
        detail = programs.attributes.get("peak_time_rebate")
        if not isinstance(detail, dict):
            return None
        events = detail.get("peak_time_events")
        if not events:
            return None
        today_iso = datetime.now(_PGE_TZ).strftime("%Y-%m-%d")
        for ev in events:
            event_date = ev.get("event_date", "")
            if event_date >= today_iso:
                try:
                    return date.fromisoformat(event_date)
                except ValueError:
                    continue
        return None


class PGEPtrEventStartSensor(PGEBaseEntity, SensorEntity):
    """Scheduled PTR event start time (Pacific ISO)."""

    _attr_translation_key = "ptr_event_start"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_PTR_EVENT_START}"

    @property
    def native_value(self) -> datetime | None:
        event = self.coordinator.ptr.scheduled_event
        if not event:
            return None
        raw = event.get("start")
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                from .time_util import PGE_TZ

                dt = dt.replace(tzinfo=PGE_TZ)
            return dt
        except (ValueError, TypeError):
            return None


class PGEPtrEventEndSensor(PGEBaseEntity, SensorEntity):
    """Scheduled PTR event end time (Pacific ISO)."""

    _attr_translation_key = "ptr_event_end"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_PTR_EVENT_END}"

    @property
    def native_value(self) -> datetime | None:
        event = self.coordinator.ptr.scheduled_event
        if not event:
            return None
        raw = event.get("end")
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                from .time_util import PGE_TZ

                dt = dt.replace(tzinfo=PGE_TZ)
            return dt
        except (ValueError, TypeError):
            return None


class PGENetMeteringSensor(PGEBaseEntity, SensorEntity):
    """Diagnostic sensor exposing raw net-metering portal fields."""

    _attr_translation_key = "net_metering"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_NET_METERING}"

    @property
    def native_value(self) -> str | None:
        """Mirror the portal's card: billing started, else the application step.

        ``enrolled`` once PGE has generated the first net metering bill; before
        that the application status in lower case (``application_received``,
        ``review_in_progress``, ``approval``, ``meter_updates_and_inspection``,
        ``solar_on``), or ``unknown`` when that application has no status;
        ``not_enrolled`` when PGE says no bill and sends no application
        (fork issue 34).
        """
        snapshot = self.coordinator.net_metering_snapshot
        if snapshot is None:
            return None
        attrs = snapshot.attributes
        first_bill = attrs.get("is_first_bill_generated")
        if first_bill is True:
            return "enrolled"
        if "application_status" in attrs:
            # PGE sent an application; with no status the portal shows
            # "unknown" too. Capped at the 255 characters a state can hold.
            status = attrs.get("application_status")
            if isinstance(status, str) and status.strip():
                return status.strip().lower()[:255]
            return "unknown"
        if first_bill is False:
            return "not_enrolled"
        return "unknown"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        snapshot = self.coordinator.net_metering_snapshot
        if snapshot is None:
            return {}
        attrs: dict[str, Any] = {}
        for key, val in snapshot.attributes.items():
            if val is not None:
                attrs[key] = val
        if snapshot.fetched_at is not None:
            attrs["fetched_at"] = snapshot.fetched_at.isoformat()
        return attrs


class PGEBillingLastSyncSensor(PGEBaseEntity, SensorEntity):
    _attr_translation_key = "billing_last_sync"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{account_key}_{ENTITY_UNIQUE_BILLING_LAST_SYNC}"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.billing_freshness.last_success


# ---------------------------------------------------------------------------
# Time of Day (E-TOU) sensors
# ---------------------------------------------------------------------------


class _TodSensor(PGEBaseEntity, SensorEntity):
    """TOD sensor backed by the transition coordinator's live rate card."""

    _attr_unique_id: str

    def __init__(self, coordinator: PGECoordinator, account_key: str, unique_suffix: str) -> None:
        super().__init__(coordinator)
        self._account_key = account_key
        self._attr_unique_id = f"{account_key}_{unique_suffix}"

    def _tod_attrs(self) -> dict[str, Any]:
        tod = self.coordinator.tod
        rate_card = tod.rate_card
        attrs: dict[str, Any] = {
            "account_key": self._account_key,
            "rate_source": tod.current_rate_source,
            "rate_effective_from": rate_card.tod_effective_from,
            "basic_rate": rate_card.basic_rate,
            "basic_rate_source": rate_card.basic_source,
            "basic_rate_effective_from": rate_card.basic_effective_from,
        }
        for period in E_TOU_PERIODS:
            attrs[f"{period}_rate"] = rate_card.rates.get(period)
            attrs[f"{period}_source"] = rate_card.sources.get(period)
        if tod.next_transition_at is not None:
            attrs["next_transition_at"] = tod.next_transition_at.isoformat()
        return attrs


class PGETodPeriodSensor(_TodSensor):
    """Current E-TOU period (off_peak / mid_peak / on_peak)."""

    _attr_translation_key = "tod_period"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(E_TOU_PERIODS)

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_TOD_PERIOD)

    @property
    def native_value(self) -> str | None:
        return self.coordinator.tod.period.value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._tod_attrs()


class PGETodPriceSensor(_TodSensor):
    """Effective rate for the current period (USD/kWh)."""

    _attr_translation_key = "tod_price"
    _attr_native_unit_of_measurement = "USD/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_TOD_PRICE)

    @property
    def native_value(self) -> float | None:
        return self.coordinator.tod.current_rate

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._tod_attrs()
        attrs["period"] = self.coordinator.tod.period.value
        return attrs


class PGETodVsBasicSavingsSensor(_TodSensor):
    """PGE's own Time of Day vs Basic comparison (USD), fork issue 214.

    The state is ``deltaBasicToTodAmount`` from ``getAccountDetails``
    ``timeOfDaySummaryInfo``: positive means Time of Day cost less than Basic
    over the bills PGE compared, negative means Basic would have cost less.
    ``unknown`` while PGE has no comparison (a null summary) or nothing was
    fetched yet. Not a local estimate: the panel computes that separately.
    Monetary with no state class: a running figure that can be negative.
    """

    _attr_translation_key = "tod_vs_basic_savings"
    _attr_native_unit_of_measurement = "USD"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None

    def __init__(self, coordinator: PGECoordinator, account_key: str) -> None:
        super().__init__(coordinator, account_key, ENTITY_UNIQUE_TOD_VS_BASIC_SAVINGS)

    @property
    def native_value(self) -> float | None:
        snapshot = self.coordinator.tod_summary
        if snapshot is None or snapshot.summary is None:
            return None
        return snapshot.summary.delta_basic_to_tod_amount

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._tod_attrs()
        snapshot = self.coordinator.tod_summary
        if snapshot is None or snapshot.summary is None:
            return attrs
        summary = snapshot.summary
        attrs.update(
            {
                "basic_bill_amount": summary.basic_bill_amount,
                "tod_bill_amount": summary.tod_bill_amount,
                "number_of_calculated_bills": summary.number_of_calculated_bills,
                "total_number_of_bills": summary.total_number_of_bills,
                # Oldest first, the newest 12, as the portal plots them.
                "bills": [row.to_dict() for row in summary.bills],
            }
        )
        return attrs
