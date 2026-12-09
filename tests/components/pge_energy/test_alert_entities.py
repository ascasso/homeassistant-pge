"""Alert summary entities: Sync problem, Reauthentication required, Failed days, Alerts (fork issue 202)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import EntityCategory

from custom_components.pge_energy import alerts as alerts_module
from custom_components.pge_energy import binary_sensor as binary_sensor_module
from custom_components.pge_energy import event as event_module
from custom_components.pge_energy import sensor as sensor_module
from custom_components.pge_energy.alert_manager import AlertManager
from custom_components.pge_energy.alert_state import AlertState, FailureStreak
from custom_components.pge_energy.binary_sensor import PGEReauthRequiredBinarySensor, PGESyncProblemBinarySensor
from custom_components.pge_energy.const import (
    ALERT_NEW_BILL,
    ALERT_REASON_CONNECTION,
    ALERT_REASON_PASSWORD_REJECTED,
    ALERT_TYPES,
    BINARY_UNIQUE_REAUTH_REQUIRED,
    BINARY_UNIQUE_SYNC_PROBLEM,
    CONF_INCLUDE_BILLING,
    CONF_INCLUDE_DIAGNOSTICS,
    ENTITY_UNIQUE_ALERTS,
    ENTITY_UNIQUE_FAILED_DAYS,
    PLATFORMS,
)
from custom_components.pge_energy.event import PGEAlertsEvent
from custom_components.pge_energy.sensor import FAILED_DAYS_LISTED, PGEFailedDaysSensor
from custom_components.pge_energy.store import ImportStoreData

ACCOUNT_KEY = "a1b2c3d4e5f6a7b8"
SINCE = "2026-12-08T08:00:00+00:00"
TRANSLATIONS = Path(binary_sensor_module.__file__).parent / "translations" / "en.json"


def _coordinator(alert_state: AlertState | None = None, failed: list[str] | None = None) -> MagicMock:
    """A coordinator with a real store and a real ``AlertManager`` over it."""
    coordinator = MagicMock()
    coordinator.account_key = ACCOUNT_KEY
    coordinator.account_id = "0000000000"
    coordinator.last_update_success = True
    coordinator.import_store = ImportStoreData(
        account_key=ACCOUNT_KEY,
        alert_state=alert_state or AlertState(),
        failed_local_dates=list(failed or []),
    )
    coordinator.alerts = AlertManager(coordinator)
    coordinator.auth_manager.cognito_rate_limit_until.return_value = None
    return coordinator


def _entry(*, include_billing: bool, include_diagnostics: bool = False) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.options = {CONF_INCLUDE_BILLING: include_billing, CONF_INCLUDE_DIAGNOSTICS: include_diagnostics}
    entry.data = {}
    entry.runtime_data = _coordinator()
    return entry


# -- Sync problem ---------------------------------------------------------------


def test_sync_problem_is_off_without_an_alerted_streak() -> None:
    state = AlertState(usage=FailureStreak(count=2, since=SINCE, reason=ALERT_REASON_CONNECTION))
    sensor = PGESyncProblemBinarySensor(_coordinator(state), ACCOUNT_KEY)

    assert sensor.is_on is False
    # The counts below the alert threshold are still in the attributes.
    assert sensor.extra_state_attributes["reasons"] == []
    assert sensor.extra_state_attributes["usage_failed_polls"] == 2


def test_sync_problem_reads_every_alerted_streak() -> None:
    state = AlertState(
        usage=FailureStreak(count=3, since=SINCE, reason=ALERT_REASON_CONNECTION, alerted=True),
        billing=FailureStreak(count=4, since="2026-12-07T08:00:00+00:00", reason="api", alerted=True),
        auth=FailureStreak(count=1, since=SINCE, reason=ALERT_REASON_PASSWORD_REJECTED, alerted=True),
    )
    sensor = PGESyncProblemBinarySensor(_coordinator(state), ACCOUNT_KEY)

    assert sensor.is_on is True
    assert sensor.extra_state_attributes == {
        "reasons": ["auth", "usage_sync", "billing_sync"],
        "usage_failed_polls": 3,
        "usage_failing_since": SINCE,
        "usage_reason": ALERT_REASON_CONNECTION,
        "billing_failed_syncs": 4,
        "billing_failing_since": "2026-12-07T08:00:00+00:00",
        "billing_reason": "api",
    }


def test_sync_problem_follows_the_live_store_object() -> None:
    """The Store object is replaced at load, so the sensor must not cache the state."""
    coordinator = _coordinator()
    sensor = PGESyncProblemBinarySensor(coordinator, ACCOUNT_KEY)
    assert sensor.is_on is False

    coordinator.import_store = ImportStoreData(
        account_key=ACCOUNT_KEY,
        alert_state=AlertState(billing=FailureStreak(count=3, since=SINCE, reason="api", alerted=True)),
    )

    assert sensor.is_on is True
    assert sensor.extra_state_attributes["reasons"] == ["billing_sync"]


# -- Reauthentication required ---------------------------------------------------


def test_reauth_required_is_off_by_default() -> None:
    sensor = PGEReauthRequiredBinarySensor(_coordinator(), ACCOUNT_KEY)

    assert sensor.is_on is False
    assert sensor.extra_state_attributes == {
        "reason": None,
        "since": None,
        "consecutive_auth_failures": 0,
        "login_cooldown_until": None,
    }


def test_reauth_required_reports_the_open_auth_alert() -> None:
    coordinator = _coordinator(
        AlertState(auth=FailureStreak(count=2, since=SINCE, reason=ALERT_REASON_PASSWORD_REJECTED, alerted=True))
    )
    sensor = PGEReauthRequiredBinarySensor(coordinator, ACCOUNT_KEY)

    assert sensor.is_on is True
    attrs = sensor.extra_state_attributes
    assert attrs["reason"] == ALERT_REASON_PASSWORD_REJECTED
    assert attrs["since"] == SINCE
    assert attrs["consecutive_auth_failures"] == 2


def test_reauth_required_is_off_below_the_alert_even_with_failures() -> None:
    coordinator = _coordinator(AlertState(auth=FailureStreak(count=2, since=SINCE, reason="auth", alerted=False)))
    sensor = PGEReauthRequiredBinarySensor(coordinator, ACCOUNT_KEY)

    assert sensor.is_on is False
    assert sensor.extra_state_attributes["consecutive_auth_failures"] == 2


def test_login_cooldown_is_shown_only_while_it_runs() -> None:
    coordinator = _coordinator()
    sensor = PGEReauthRequiredBinarySensor(coordinator, ACCOUNT_KEY)
    future = datetime.now(UTC) + timedelta(minutes=10)

    coordinator.auth_manager.cognito_rate_limit_until.return_value = future
    assert sensor.extra_state_attributes["login_cooldown_until"] == future.isoformat()

    coordinator.auth_manager.cognito_rate_limit_until.return_value = datetime.now(UTC) - timedelta(minutes=1)
    assert sensor.extra_state_attributes["login_cooldown_until"] is None


@pytest.mark.parametrize("cls", [PGESyncProblemBinarySensor, PGEReauthRequiredBinarySensor])
def test_problem_sensors_are_diagnostic_and_stay_available_after_a_failed_poll(cls: type) -> None:
    coordinator = _coordinator()
    coordinator.last_update_success = False
    coordinator.has_retained_state = False
    sensor = cls(coordinator, ACCOUNT_KEY)

    assert sensor.device_class is BinarySensorDeviceClass.PROBLEM
    assert sensor.entity_category is EntityCategory.DIAGNOSTIC
    assert sensor.available is True
    assert sensor.entity_registry_enabled_default is True


# -- Failed days -----------------------------------------------------------------


def test_failed_days_empty() -> None:
    sensor = PGEFailedDaysSensor(_coordinator(), ACCOUNT_KEY)

    assert sensor.native_value == 0
    assert sensor.extra_state_attributes == {"dates": [], "oldest": None, "newest": None}


def test_failed_days_counts_sorts_and_limits_the_listed_dates() -> None:
    days = [(datetime(2026, 10, 1) + timedelta(days=n)).date().isoformat() for n in range(40)]
    shuffled = days[20:] + days[:20] + [days[3]]
    sensor = PGEFailedDaysSensor(_coordinator(failed=shuffled), ACCOUNT_KEY)

    assert sensor.native_value == 40
    attrs = sensor.extra_state_attributes
    assert attrs["dates"] == days[-FAILED_DAYS_LISTED:]
    assert len(attrs["dates"]) == 31
    assert attrs["oldest"] == days[0]
    assert attrs["newest"] == days[-1]


def test_failed_days_has_no_device_class_state_class_or_unit() -> None:
    sensor = PGEFailedDaysSensor(_coordinator(failed=["2026-12-01"]), ACCOUNT_KEY)

    assert sensor.device_class is None
    assert sensor.state_class is None
    assert sensor.native_unit_of_measurement is None
    assert sensor.entity_category is EntityCategory.DIAGNOSTIC
    assert sensor.available is True


def test_failed_days_follows_the_live_store_list() -> None:
    coordinator = _coordinator()
    sensor = PGEFailedDaysSensor(coordinator, ACCOUNT_KEY)
    coordinator.import_store.failed_local_dates.append("2026-12-05")

    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["newest"] == "2026-12-05"


# -- Alerts event entity ----------------------------------------------------------


def test_alerts_event_types_cover_the_catalog() -> None:
    entity = PGEAlertsEvent(_coordinator(), ACCOUNT_KEY, "entry1")

    assert set(ALERT_TYPES) <= set(entity.event_types)
    assert len(entity.event_types) == len(set(entity.event_types))
    assert entity.available is True
    assert entity.entity_category is None


def test_fire_sends_the_signal_for_its_own_entry_without_ids() -> None:
    hass = MagicMock()
    with patch.object(alerts_module, "async_dispatcher_send") as send:
        alerts_module.async_fire_pge_alert(
            hass, ALERT_NEW_BILL, entry_id="entry1", account_key=ACCOUNT_KEY, source="billing", amount=1.5
        )

    hass.bus.async_fire.assert_called_once()
    event_data = hass.bus.async_fire.call_args.args[1]
    assert event_data["entry_id"] == "entry1"
    assert event_data["alert_type"] == ALERT_NEW_BILL
    send.assert_called_once_with(
        hass,
        "pge_energy_alert_entry1",
        ALERT_NEW_BILL,
        {"account_key": ACCOUNT_KEY, "source": "billing", "amount": 1.5},
    )


def test_fire_without_an_entry_id_sends_no_signal() -> None:
    hass = MagicMock()
    with patch.object(alerts_module, "async_dispatcher_send") as send:
        alerts_module.async_fire_pge_alert(hass, ALERT_NEW_BILL, account_key=ACCOUNT_KEY)

    hass.bus.async_fire.assert_called_once()
    send.assert_not_called()


def test_a_failing_signal_never_stops_the_bus_event() -> None:
    hass = MagicMock()
    with patch.object(alerts_module, "async_dispatcher_send", side_effect=RuntimeError("boom")):
        alerts_module.async_fire_pge_alert(hass, ALERT_NEW_BILL, entry_id="entry1")

    hass.bus.async_fire.assert_called_once()


# -- Setup lists -------------------------------------------------------------------


def _unique_ids(entities: list) -> set[str]:
    return {entity.unique_id for entity in entities}


@pytest.mark.asyncio
@pytest.mark.parametrize("include_billing", [False, True])
async def test_binary_sensor_setup_creates_the_two_problem_sensors_whatever_the_options(
    include_billing: bool,
) -> None:
    entry = _entry(include_billing=include_billing)
    added: list = []

    await binary_sensor_module.async_setup_entry(MagicMock(), entry, added.extend)

    ids = _unique_ids(added)
    assert f"{ACCOUNT_KEY}_{BINARY_UNIQUE_SYNC_PROBLEM}" in ids
    assert f"{ACCOUNT_KEY}_{BINARY_UNIQUE_REAUTH_REQUIRED}" in ids


@pytest.mark.asyncio
@pytest.mark.parametrize("include_billing", [False, True])
@pytest.mark.parametrize("include_diagnostics", [False, True])
async def test_sensor_setup_creates_failed_days_whatever_the_options(
    include_billing: bool, include_diagnostics: bool
) -> None:
    entry = _entry(include_billing=include_billing, include_diagnostics=include_diagnostics)
    added: list = []

    await sensor_module.async_setup_entry(MagicMock(), entry, added.extend)

    assert f"{ACCOUNT_KEY}_{ENTITY_UNIQUE_FAILED_DAYS}" in _unique_ids(added)
    assert sum(isinstance(entity, PGEFailedDaysSensor) for entity in added) == 1


@pytest.mark.asyncio
async def test_event_setup_creates_the_alerts_entity() -> None:
    entry = _entry(include_billing=False)
    added: list = []

    await event_module.async_setup_entry(MagicMock(), entry, added.extend)

    assert len(added) == 1
    assert isinstance(added[0], PGEAlertsEvent)
    assert added[0].unique_id == f"{ACCOUNT_KEY}_{ENTITY_UNIQUE_ALERTS}"


def test_event_is_a_forwarded_platform() -> None:
    """Unload and set-up both go through ``PLATFORMS``, so the event platform must be listed."""
    assert "event" in PLATFORMS


# -- Translations --------------------------------------------------------------------


def _translations() -> dict:
    return json.loads(TRANSLATIONS.read_text(encoding="utf-8"))


def test_entities_have_translated_names_under_their_keys() -> None:
    entity = _translations()["entity"]
    coordinator = _coordinator()
    checks = [
        ("binary_sensor", PGESyncProblemBinarySensor(coordinator, ACCOUNT_KEY)),
        ("binary_sensor", PGEReauthRequiredBinarySensor(coordinator, ACCOUNT_KEY)),
        ("sensor", PGEFailedDaysSensor(coordinator, ACCOUNT_KEY)),
        ("event", PGEAlertsEvent(coordinator, ACCOUNT_KEY, "entry1")),
    ]
    for platform, instance in checks:
        key = instance.translation_key
        assert key, instance
        assert entity[platform][key]["name"], (platform, key)


def test_alert_event_types_are_all_named_in_the_translations() -> None:
    states = _translations()["entity"]["event"]["alerts"]["state_attributes"]["event_type"]["state"]

    assert set(states) == set(ALERT_TYPES)
    assert all(isinstance(name, str) and name for name in states.values())


def test_unique_id_suffixes_match_the_translation_keys() -> None:
    entity = _translations()["entity"]

    assert BINARY_UNIQUE_SYNC_PROBLEM in entity["binary_sensor"]
    assert BINARY_UNIQUE_REAUTH_REQUIRED in entity["binary_sensor"]
    assert ENTITY_UNIQUE_FAILED_DAYS in entity["sensor"]
    assert ENTITY_UNIQUE_ALERTS in entity["event"]
