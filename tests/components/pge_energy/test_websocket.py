from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.pge_energy.billing_models import (
    ProgramsSnapshot,
    TodBillComparisonRow,
    TodSavingsSummary,
    TodSummarySnapshot,
)
from custom_components.pge_energy.const import (
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    DOMAIN,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    WS_SETUP_KEY,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.models import SyncProgressSnapshot
from custom_components.pge_energy.websocket import (
    _sync_payload,
    _tod_enrolled_from_programs,
    _tod_payload,
    async_announce_entry_setup,
    async_announce_entry_unloaded,
    async_setup_websocket,
    websocket_accounts,
    websocket_sync_subscribe,
)
from tests.loaded_entries import add_loaded_entry


def _spec_hass() -> MagicMock:
    """A ``hass`` limited to the real API, with only what these tests use.

    ``data`` holds the dispatcher's targets; ``config_entries`` answers the
    loaded-entry lookups through ``add_loaded_entry``.
    """
    hass = MagicMock(spec=HomeAssistant)
    hass.data = {}
    hass.config_entries = MagicMock()
    return hass


def _make_coordinator(hass, entry_id: str = "entry1") -> PGECoordinator:
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.title = "PGE 123"
    entry.data = {
        CONF_ACCOUNT_ID: "1234567890",
        CONF_ACCOUNT_KEY: "abcdabcdabcdabcd",
    }
    entry.options = {}
    auth = MagicMock()
    auth.account_key = "abcdabcdabcdabcd"
    auth.token_expires_at = datetime(2026, 7, 24, 12, 0, tzinfo=UTC)
    auth.auth_mode = "credential"
    client = MagicMock()
    coord = PGECoordinator(hass, entry, auth, client)
    coord._sync_progress = SyncProgressSnapshot(
        status="refreshing",
        phase="hourly",
        done=1,
        total=4,
        percent=25,
        message="fetching",
        error=None,
        eta_seconds=120.0,
    )
    coord._newest_interval = datetime(2026, 7, 23, 1, 0, tzinfo=UTC)
    coord._last_successful_update = datetime(2026, 7, 24, 2, 0, tzinfo=UTC)
    coord._last_api_error = None
    return coord


def test_async_setup_websocket_idempotent():
    hass = _spec_hass()
    with patch("custom_components.pge_energy.websocket.websocket_api.async_register_command") as register:
        async_setup_websocket(hass)
        async_setup_websocket(hass)
    assert register.call_count == 3
    assert hass.data[WS_SETUP_KEY] is True


def test_websocket_accounts_payload_has_no_credentials():
    hass = MagicMock()
    coord = _make_coordinator(hass)
    hass.data = {}
    add_loaded_entry(hass, coord)

    connection = MagicMock()
    device = MagicMock()
    device.id = "device-1"

    with (
        patch(
            "custom_components.pge_energy.device_lookup.dr.async_get",
            return_value=MagicMock(async_get_device_by_identifier=MagicMock(return_value=device)),
        ),
        patch(
            "custom_components.pge_energy.websocket.er.async_get",
            return_value=MagicMock(
                async_get_entity_id=MagicMock(side_effect=lambda platform, domain, uid: f"{platform}.{uid}")
            ),
        ),
    ):
        websocket_accounts(hass, connection, {"id": 7, "type": f"{DOMAIN}/accounts"})

    connection.send_result.assert_called_once()
    msg_id, payload = connection.send_result.call_args.args
    assert msg_id == 7
    assert "accounts" in payload
    account = payload["accounts"][0]
    assert account["entry_id"] == "entry1"
    assert account["account_id"] == "1234567890"
    assert account["account_key"] == "abcdabcdabcdabcd"
    assert account["device_id"] == "device-1"
    assert account["statistic_ids"]["consumption"] == (f"{DOMAIN}:abcdabcdabcdabcd{STATISTIC_ID_SUFFIX_CONSUMPTION}")
    assert account["entity_ids"]["energy"] == "sensor.abcdabcdabcdabcd_energy"
    assert account["entity_ids"]["autopay"] == "binary_sensor.abcdabcdabcdabcd_autopay"
    assert account["entity_ids"]["est_current_charges"] == ("sensor.abcdabcdabcdabcd_est_current_charges")
    assert account["entity_ids"]["billing_cycle_day"] == "sensor.abcdabcdabcdabcd_billing_cycle_day"
    assert account["entity_ids"]["ptr_event_start"] == "sensor.abcdabcdabcdabcd_ptr_event_start"
    assert account["entity_ids"]["ptr_event_end"] == "sensor.abcdabcdabcdabcd_ptr_event_end"
    assert account["entity_ids"]["ptr_event_active"] == "binary_sensor.abcdabcdabcdabcd_ptr_event_active"
    assert account["entity_ids"]["ptr_event_detected"] == "binary_sensor.abcdabcdabcdabcd_ptr_event_detected"
    blob = str(payload)
    for secret in ("password", "bearer_token", "encrypted_person_id", "refresh_credential"):
        assert secret not in blob


@freeze_time("2026-12-14 08:15:00+00:00")
def test_panel_separates_the_correction_window_from_older_gaps():
    coord = _make_coordinator(_spec_hass())
    coord.correction_window_days = 7
    coord.import_store.failed_local_dates = ["2022-03-01", "2026-12-06", "2026-12-07"]
    coord.import_store.record_failure("2026-12-13", awaiting=True)
    payload = _sync_payload("entry1", coord)
    assert payload["failed_days"] == 1
    assert payload["historical_gaps"] == 2
    assert payload["pending_publication"] == "2026-12-13"
    assert len(coord.failed_ranges) == 3

    coord.import_store.failed_local_dates.remove("2026-12-07")
    coord._sync_progress = SyncProgressSnapshot(status="failed", error="Incomplete days=2 failed=2")
    payload = _sync_payload("entry1", coord)
    assert payload["failed_days"] == 0
    assert payload["historical_gaps"] == 2
    assert payload["history_only"] is True
    coord.sync_progress.error = "Incomplete days=2 failed=2; daily import deferred"
    assert _sync_payload("entry1", coord)["history_only"] is False


def test_websocket_sync_subscribe_pushes_and_tears_down():
    hass = MagicMock()
    coord = _make_coordinator(hass)
    listeners: list = []

    def add_listener(cb):
        listeners.append(cb)
        return MagicMock(name="unsub")

    coord.async_add_listener = add_listener  # type: ignore[method-assign]
    hass.data = {}
    add_loaded_entry(hass, coord)

    connection = MagicMock()
    connection.subscriptions = {}

    websocket_sync_subscribe(hass, connection, {"id": 9, "type": f"{DOMAIN}/sync/subscribe"})

    connection.send_result.assert_called_once_with(9)
    connection.send_message.assert_called()
    event = connection.send_message.call_args.args[0]
    # event_message returns a dict-like structure from websocket_api
    assert event["id"] == 9
    assert event["type"] == "event"
    assert event["event"]["entries"][0]["entry_id"] == "entry1"
    assert event["event"]["entries"][0]["percent"] == 25
    assert event["event"]["entries"][0]["auth_expiration"].startswith("2026-07-24")

    assert 9 in connection.subscriptions
    assert len(listeners) == 1

    # Listener fire pushes again
    connection.send_message.reset_mock()
    listeners[0]()
    assert connection.send_message.call_count == 1

    # Teardown
    connection.subscriptions[9]()


@pytest.mark.parametrize(
    "state",
    [ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_RETRY],
)
def test_websocket_lists_only_loaded_entries(state: ConfigEntryState):
    """An entry that is not loaded keeps its coordinator in runtime_data; the panel must not see it."""
    hass = _spec_hass()
    live = _make_coordinator(hass, "entry1")
    gone = _make_coordinator(hass, "entry2")
    gone.retire()
    add_loaded_entry(hass, live)
    add_loaded_entry(hass, gone, state=state)
    gone.async_add_listener = MagicMock()  # type: ignore[method-assign]
    connection = MagicMock()
    connection.subscriptions = {}

    with patch("custom_components.pge_energy.websocket._account_payload", lambda _h, eid, _c: {"entry_id": eid}):
        websocket_accounts(hass, connection, {"id": 7, "type": f"{DOMAIN}/accounts"})
    websocket_sync_subscribe(hass, connection, {"id": 9, "type": f"{DOMAIN}/sync/subscribe"})

    assert connection.send_result.call_args_list[0].args == (7, {"accounts": [{"entry_id": "entry1"}]})
    event = connection.send_message.call_args.args[0]
    assert [row["entry_id"] for row in event["event"]["entries"]] == ["entry1"]
    gone.async_add_listener.assert_not_called()


def test_tod_payload_without_a_pge_comparison():
    """Nothing fetched, or PGE has no comparison yet: the official keys stay null."""
    hass = MagicMock()
    coord = _make_coordinator(hass)
    for snapshot in (None, TodSummarySnapshot(enrollment_status="Enrolled", summary=None)):
        coord.tod_summary = snapshot
        payload = _tod_payload(coord)
        assert payload["savings_total"] is None
        assert payload["savings_source"] is None
        assert payload["tod_summary"] is None
        assert "rate_compare" not in payload


@pytest.mark.parametrize("delta", [12.25, -7.5, 0.0])
def test_tod_payload_carries_pge_comparison(delta):
    """``savings_total`` is PGE's ``deltaBasicToTodAmount`` with its sign (fork issue 214)."""
    hass = MagicMock()
    coord = _make_coordinator(hass)
    coord.tod_summary = TodSummarySnapshot(
        enrollment_status="Enrolled",
        summary=TodSavingsSummary(
            basic_bill_amount=410.5,
            tod_bill_amount=398.25,
            delta_basic_to_tod_amount=delta,
            number_of_calculated_bills=3,
            total_number_of_bills=4,
            bills=(TodBillComparisonRow("2026-11-04", 130.5, 128.75),),
        ),
    )
    payload = _tod_payload(coord)
    assert payload["savings_total"] == delta
    assert payload["savings_source"] == "pge_tod_summary"
    assert payload["tod_summary"] == {
        "basic_bill_amount": 410.5,
        "tod_bill_amount": 398.25,
        "delta_basic_to_tod_amount": delta,
        "number_of_calculated_bills": 3,
        "total_number_of_bills": 4,
        "bills": [{"bill_date": "2026-11-04", "basic_bill_amount": 130.5, "tod_bill_amount": 128.75}],
    }


def test_tod_payload_summary_without_a_delta_is_not_official():
    hass = MagicMock()
    coord = _make_coordinator(hass)
    coord.tod_summary = TodSummarySnapshot(summary=TodSavingsSummary(number_of_calculated_bills=0))
    payload = _tod_payload(coord)
    assert payload["savings_total"] is None
    assert payload["savings_source"] is None


def test_tod_enrolled_from_programs_snapshot_dataclass():
    """Live coordinators store ProgramsSnapshot, not a program-id mapping."""
    assert _tod_enrolled_from_programs(None) is None
    assert _tod_enrolled_from_programs(ProgramsSnapshot(time_of_day_enrolled=False)) is False
    assert _tod_enrolled_from_programs(ProgramsSnapshot(time_of_day_enrolled=True)) is True
    assert _tod_enrolled_from_programs(ProgramsSnapshot()) is None


def test_tod_payload_survives_programs_snapshot_dataclass():
    """Regression: treating ProgramsSnapshot as a dict crashed /pge (Unknown error)."""
    hass = _spec_hass()
    coord = _make_coordinator(hass)
    coord.programs_snapshot = ProgramsSnapshot(time_of_day_enrolled=False)
    payload = _tod_payload(coord)
    assert payload["enrolled"] is False


def test_websocket_accounts_with_programs_snapshot():
    hass = MagicMock()
    coord = _make_coordinator(hass)
    coord.programs_snapshot = ProgramsSnapshot(time_of_day_enrolled=False)
    hass.data = {}
    add_loaded_entry(hass, coord)

    connection = MagicMock()
    device = MagicMock()
    device.id = "device-1"

    with (
        patch(
            "custom_components.pge_energy.device_lookup.dr.async_get",
            return_value=MagicMock(async_get_device_by_identifier=MagicMock(return_value=device)),
        ),
        patch(
            "custom_components.pge_energy.websocket.er.async_get",
            return_value=MagicMock(
                async_get_entity_id=MagicMock(side_effect=lambda platform, domain, uid: f"{platform}.{uid}")
            ),
        ),
    ):
        websocket_accounts(hass, connection, {"id": 11, "type": f"{DOMAIN}/accounts"})

    connection.send_result.assert_called_once()
    _msg_id, payload = connection.send_result.call_args.args
    assert payload["accounts"][0]["tod"]["enrolled"] is False


def test_tod_payload_carries_the_bundled_catalog_and_the_rate_card_basic():
    """Fork issue 50: rates ship with releases; no updater status, no empty catalog."""
    # Spec the double (issue 61) and pin the clock: the rate card follows the
    # Pacific date, so a row added ahead of its date must not change this test.
    hass = MagicMock(spec=HomeAssistant)
    hass.data = {}
    coord = _make_coordinator(hass)
    with freeze_time(datetime(2026, 8, 3, 19, tzinfo=UTC)):
        payload = _tod_payload(coord)
    assert "tariff_status" not in payload
    assert [row["effective_from"] for row in payload["catalogs"]["tod"]] == ["2026-04-01", "2026-07-08"]
    assert [row["effective_from"] for row in payload["catalogs"]["basic"]] == ["2026-04-01", "2026-07-08"]
    assert set(payload["catalogs"]["tod"][-1]["source"]) == {"url", "title", "verified_on"}
    assert payload["rate_source"] == "catalog"
    assert set(payload["sources"].values()) == {"catalog"}
    assert payload["basic_rate"] == 0.16908
    assert payload["basic_rate_source"] == "catalog"
    assert payload["basic_comparison_rate"] == payload["basic_rate"]
    assert payload["basic_comparison_source"] == "catalog"
    assert payload["basic_comparison_effective_from"] == "2026-07-08"
    assert payload["basic_comparison_component_basis"] == "Schedule 7 base + Schedule 125"
    assert payload["override_scope"] is None


# --- fork issue 107: the sync subscription follows an entry reload ---------


def _listener_count(coordinator: PGECoordinator) -> int:
    return len(coordinator._listeners)


def _subscribe(hass, connection) -> None:
    connection.subscriptions = {}
    websocket_sync_subscribe(hass, connection, {"id": 9, "type": f"{DOMAIN}/sync/subscribe"})


def _pushed_entry_ids(connection) -> list[list[str]]:
    return [
        [row["entry_id"] for row in call.args[0]["event"]["entries"]] for call in connection.send_message.call_args_list
    ]


def test_sync_subscription_moves_to_the_new_coordinator_on_reload():
    hass = _spec_hass()
    old = _make_coordinator(hass, "entry1")
    add_loaded_entry(hass, old)
    connection = MagicMock()
    _subscribe(hass, connection)
    assert _listener_count(old) == 1

    # A reload: the old coordinator is retired and unloaded, then the entry is
    # set up again with a new coordinator that is not LOADED yet.
    old.retire()
    async_announce_entry_unloaded(hass, "entry1")
    assert _listener_count(old) == 0
    new = _make_coordinator(hass, "entry1")
    new._sync_progress = SyncProgressSnapshot(
        status="complete", phase="done", done=4, total=4, percent=100, message="", error=None, eta_seconds=None
    )
    add_loaded_entry(hass, new, state=ConfigEntryState.SETUP_IN_PROGRESS)
    connection.send_message.reset_mock()
    async_announce_entry_setup(hass, "entry1", new)

    # A fresh snapshot of the new coordinator went out on the same message id.
    assert _pushed_entry_ids(connection) == [["entry1"]]
    snapshot = connection.send_message.call_args.args[0]
    assert snapshot["id"] == 9
    assert snapshot["event"]["entries"][0]["status"] == "complete"
    assert _listener_count(new) == 1

    # A sync event on the new coordinator reaches the subscriber; the retired
    # one reaches nothing.
    connection.send_message.reset_mock()
    new.async_update_listeners()
    assert connection.send_message.call_count == 1
    old.async_update_listeners()
    assert connection.send_message.call_count == 1


def test_setup_signal_moves_the_listener_even_without_an_unload_signal():
    """A second setup of the same entry id must not leave the old listener behind."""
    hass = _spec_hass()
    old = _make_coordinator(hass, "entry1")
    add_loaded_entry(hass, old)
    connection = MagicMock()
    _subscribe(hass, connection)

    new = _make_coordinator(hass, "entry1")
    async_announce_entry_setup(hass, "entry1", new)
    assert (_listener_count(old), _listener_count(new)) == (0, 1)
    # Announcing the same coordinator again does not stack a second listener.
    async_announce_entry_setup(hass, "entry1", new)
    assert _listener_count(new) == 1


def test_sync_subscription_follows_an_entry_added_while_open():
    hass = _spec_hass()
    first = _make_coordinator(hass, "entry1")
    add_loaded_entry(hass, first)
    connection = MagicMock()
    _subscribe(hass, connection)

    second = _make_coordinator(hass, "entry2")
    add_loaded_entry(hass, second, state=ConfigEntryState.SETUP_IN_PROGRESS)
    connection.send_message.reset_mock()
    async_announce_entry_setup(hass, "entry2", second)
    assert _pushed_entry_ids(connection) == [["entry2"]]
    assert _listener_count(second) == 1

    # Either account's event pushes both from then on.
    connection.send_message.reset_mock()
    second.async_update_listeners()
    assert sorted(_pushed_entry_ids(connection)[0]) == ["entry1", "entry2"]


def test_sync_subscription_drops_a_removed_entry():
    hass = _spec_hass()
    first = _make_coordinator(hass, "entry1")
    second = _make_coordinator(hass, "entry2")
    add_loaded_entry(hass, first)
    add_loaded_entry(hass, second)
    connection = MagicMock()
    _subscribe(hass, connection)

    async_announce_entry_unloaded(hass, "entry2")
    assert (_listener_count(first), _listener_count(second)) == (1, 0)
    connection.send_message.reset_mock()
    first.async_update_listeners()
    assert _pushed_entry_ids(connection) == [["entry1"]]


def test_unsubscribe_removes_every_listener_and_ignores_later_signals():
    hass = _spec_hass()
    first = _make_coordinator(hass, "entry1")
    second = _make_coordinator(hass, "entry2")
    add_loaded_entry(hass, first)
    add_loaded_entry(hass, second)
    connection = MagicMock()
    _subscribe(hass, connection)
    late = _make_coordinator(hass, "entry3")
    async_announce_entry_setup(hass, "entry3", late)
    assert [_listener_count(c) for c in (first, second, late)] == [1, 1, 1]

    connection.subscriptions[9]()
    assert [_listener_count(c) for c in (first, second, late)] == [0, 0, 0]
    # The setup and unload listeners are gone too: nothing attaches or sends.
    connection.send_message.reset_mock()
    after = _make_coordinator(hass, "entry4")
    async_announce_entry_setup(hass, "entry4", after)
    async_announce_entry_unloaded(hass, "entry1")
    assert _listener_count(after) == 0
    connection.send_message.assert_not_called()
    assert not any(hass.data.get("dispatcher", {}).values())
    # A second call is harmless.
    connection.subscriptions[9]()
