"""Websocket API for the PGE Energy panel."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send

from .bill_pdf_view import retained_bill_pdf_url
from .billing_models import TodSummarySnapshot
from .billing_statements import previous_statement_known, statement_periods_payload
from .const import (
    BILL_PDF_SIGNED_URL_TTL,
    BINARY_UNIQUE_AUTOPAY,
    BINARY_UNIQUE_PAPERLESS_BILL,
    BINARY_UNIQUE_PROGRAM_GREEN_FUTURE,
    BINARY_UNIQUE_PROGRAM_HABITAT_SUPPORT,
    BINARY_UNIQUE_PROGRAM_PEAK_TIME_REBATES,
    BINARY_UNIQUE_PROGRAM_SMART_BATTERY,
    BINARY_UNIQUE_PROGRAM_SMART_CHARGING,
    BINARY_UNIQUE_PROGRAM_SMART_THERMOSTAT,
    BINARY_UNIQUE_PROGRAM_TIME_OF_DAY,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_AUTO_BACKFILL,
    CONF_BILL_PDF_FORM,
    CONF_BILL_PDF_RETENTION,
    CONF_BILL_PDF_ROLLING_COUNT,
    CONF_DOWNLOAD_BILL_PDFS,
    CONF_HISTORY_MODE,
    CONF_HISTORY_START_DATE,
    CONF_HOURLY_BACKFILL_DAYS,
    CONF_INCLUDE_BILLING,
    CONF_INCLUDE_COST,
    CONF_INCLUDE_DIAGNOSTICS,
    CONF_POLLING_INTERVAL,
    CONF_POLLING_INTERVAL_UNIT,
    CONF_SYNC_LOCAL_TIME,
    CONF_TOD_RATE_BASIC_SERVICE,
    CONF_TOD_RATE_MID_PEAK,
    CONF_TOD_RATE_OFF_PEAK,
    CONF_TOD_RATE_ON_PEAK,
    DEFAULT_AUTO_BACKFILL,
    DEFAULT_BILL_PDF_FORM,
    DEFAULT_BILL_PDF_RETENTION,
    DEFAULT_BILL_PDF_ROLLING_COUNT,
    DEFAULT_DOWNLOAD_BILL_PDFS,
    DEFAULT_HISTORY_MODE,
    DEFAULT_HOURLY_BACKFILL_DAYS,
    DEFAULT_INCLUDE_BILLING,
    DEFAULT_INCLUDE_COST,
    DEFAULT_INCLUDE_DIAGNOSTICS,
    DEFAULT_POLLING_INTERVAL,
    DEFAULT_POLLING_INTERVAL_UNIT,
    DEFAULT_SYNC_LOCAL_TIME,
    DOMAIN,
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
    ENTITY_UNIQUE_PTR_EVENT_ACTIVE,
    ENTITY_UNIQUE_PTR_EVENT_DETECTED,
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
    STATISTIC_ID_SUFFIX_BILL_KWH,
    STATISTIC_ID_SUFFIX_COMPENSATION,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_LAST_PAYMENT_AMOUNT,
    STATISTIC_ID_SUFFIX_PAYMENT_AMOUNT,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_TEMPERATURE,
    STATISTIC_ID_SUFFIX_YTD_PROGRAM_SAVINGS,
    WS_SETUP_KEY,
)
from .coordinator import PGECoordinator, loaded_coordinators
from .device_lookup import async_device_for_entry
from .options import get_entry_option
from .sync_progress import failed_only_for_days
from .tod_pricing import tod_overrides_from_entry
from .tod_tariff import bundled_basic_rows, bundled_tod_rows, serialize_tariff_catalogs

_LOGGER = logging.getLogger(__name__)

# Dispatcher signals that let an open sync subscription follow an entry reload.
SIGNAL_ENTRY_SETUP = f"{DOMAIN}_entry_setup"
SIGNAL_ENTRY_UNLOADED = f"{DOMAIN}_entry_unloaded"

_SENSOR_ROLES: dict[str, str] = {
    "energy": ENTITY_UNIQUE_ENERGY,
    "return": ENTITY_UNIQUE_RETURN,
    "cost": ENTITY_UNIQUE_COST,
    "compensation": ENTITY_UNIQUE_COMPENSATION,
    "temperature": ENTITY_UNIQUE_TEMPERATURE,
    "hourly_energy": ENTITY_UNIQUE_HOURLY_ENERGY,
    "hourly_return": ENTITY_UNIQUE_HOURLY_RETURN,
    "hourly_cost": ENTITY_UNIQUE_HOURLY_COST,
    "hourly_compensation": ENTITY_UNIQUE_HOURLY_COMPENSATION,
    "current_day_energy": "current_day_energy",
    "current_day_cost": "current_day_cost",
    "yesterday_energy": ENTITY_UNIQUE_YESTERDAY_ENERGY,
    "yesterday_return": ENTITY_UNIQUE_YESTERDAY_RETURN,
    "yesterday_cost": ENTITY_UNIQUE_YESTERDAY_COST,
    "yesterday_compensation": ENTITY_UNIQUE_YESTERDAY_COMPENSATION,
    "last_update": "last_update",
    "latest_interval": "latest_interval",
    "data_age": "data_age",
    "auth_expiration": "auth_expiration",
    "last_api_error": "last_api_error",
    "sync_status": ENTITY_UNIQUE_SYNC_STATUS,
    "sync_phase": ENTITY_UNIQUE_SYNC_PHASE,
    "sync_progress": ENTITY_UNIQUE_SYNC_PROGRESS,
    "sync_eta": ENTITY_UNIQUE_SYNC_ETA,
    "sync_detail": ENTITY_UNIQUE_SYNC_DETAIL,
    "sync_error": ENTITY_UNIQUE_SYNC_ERROR,
    "account_balance": ENTITY_UNIQUE_ACCOUNT_BALANCE,
    "amount_due": ENTITY_UNIQUE_AMOUNT_DUE,
    "due_date": ENTITY_UNIQUE_DUE_DATE,
    "last_payment_amount": ENTITY_UNIQUE_LAST_PAYMENT_AMOUNT,
    "last_payment_date": ENTITY_UNIQUE_LAST_PAYMENT_DATE,
    "current_bill_amount": ENTITY_UNIQUE_CURRENT_BILL_AMOUNT,
    "current_bill_kwh": ENTITY_UNIQUE_CURRENT_BILL_KWH,
    "current_bill_start": ENTITY_UNIQUE_CURRENT_BILL_START,
    "current_bill_end": ENTITY_UNIQUE_CURRENT_BILL_END,
    "bill_previous_balance": ENTITY_UNIQUE_BILL_PREVIOUS_BALANCE,
    "bill_current_charges": ENTITY_UNIQUE_BILL_CURRENT_CHARGES,
    "bill_avg_temperature": ENTITY_UNIQUE_BILL_AVG_TEMPERATURE,
    "ytd_program_savings": ENTITY_UNIQUE_YTD_PROGRAM_SAVINGS,
    "lifetime_payments": ENTITY_UNIQUE_LIFETIME_PAYMENTS,
    "lifetime_billed": ENTITY_UNIQUE_LIFETIME_BILLED,
    "billing_last_sync": ENTITY_UNIQUE_BILLING_LAST_SYNC,
    "est_current_charges": ENTITY_UNIQUE_EST_CURRENT_CHARGES,
    "est_next_bill_min": ENTITY_UNIQUE_EST_NEXT_BILL_MIN,
    "est_next_bill_max": ENTITY_UNIQUE_EST_NEXT_BILL_MAX,
    "billing_cycle_day": ENTITY_UNIQUE_BILLING_CYCLE_DAY,
    "billing_cycle_total_days": ENTITY_UNIQUE_BILLING_CYCLE_TOTAL_DAYS,
    "tod_period": ENTITY_UNIQUE_TOD_PERIOD,
    "tod_price": ENTITY_UNIQUE_TOD_PRICE,
    "tod_vs_basic_savings": ENTITY_UNIQUE_TOD_VS_BASIC_SAVINGS,
    "next_ptr_event_date": ENTITY_UNIQUE_NEXT_PTR_EVENT_DATE,
    "ptr_event_start": ENTITY_UNIQUE_PTR_EVENT_START,
    "ptr_event_end": ENTITY_UNIQUE_PTR_EVENT_END,
    "net_metering": ENTITY_UNIQUE_NET_METERING,
}

_BINARY_ROLES: dict[str, str] = {
    "autopay": BINARY_UNIQUE_AUTOPAY,
    "paperless_bill": BINARY_UNIQUE_PAPERLESS_BILL,
    "program_peak_time_rebates": BINARY_UNIQUE_PROGRAM_PEAK_TIME_REBATES,
    "program_green_future": BINARY_UNIQUE_PROGRAM_GREEN_FUTURE,
    "program_time_of_day": BINARY_UNIQUE_PROGRAM_TIME_OF_DAY,
    "program_smart_thermostat": BINARY_UNIQUE_PROGRAM_SMART_THERMOSTAT,
    "program_habitat_support": BINARY_UNIQUE_PROGRAM_HABITAT_SUPPORT,
    "program_smart_charging": BINARY_UNIQUE_PROGRAM_SMART_CHARGING,
    "program_smart_battery": BINARY_UNIQUE_PROGRAM_SMART_BATTERY,
    "ptr_event_active": ENTITY_UNIQUE_PTR_EVENT_ACTIVE,
    "ptr_event_detected": ENTITY_UNIQUE_PTR_EVENT_DETECTED,
}

_STAT_SUFFIXES: dict[str, str] = {
    "consumption": STATISTIC_ID_SUFFIX_CONSUMPTION,
    "return": STATISTIC_ID_SUFFIX_RETURN,
    "cost": STATISTIC_ID_SUFFIX_COST,
    "compensation": STATISTIC_ID_SUFFIX_COMPENSATION,
    "temperature": STATISTIC_ID_SUFFIX_TEMPERATURE,
    "account_balance": STATISTIC_ID_SUFFIX_ACCOUNT_BALANCE,
    "amount_due": STATISTIC_ID_SUFFIX_AMOUNT_DUE,
    "last_payment_amount": STATISTIC_ID_SUFFIX_LAST_PAYMENT_AMOUNT,
    "bill_avg_temperature": STATISTIC_ID_SUFFIX_BILL_AVG_TEMPERATURE,
    "ytd_program_savings": STATISTIC_ID_SUFFIX_YTD_PROGRAM_SAVINGS,
    "bill_amount": STATISTIC_ID_SUFFIX_BILL_AMOUNT,
    "bill_kwh": STATISTIC_ID_SUFFIX_BILL_KWH,
    "payment_amount": STATISTIC_ID_SUFFIX_PAYMENT_AMOUNT,
}


def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register panel websocket commands once per HA instance."""
    if hass.data.get(WS_SETUP_KEY):
        return
    websocket_api.async_register_command(hass, websocket_accounts)
    websocket_api.async_register_command(hass, websocket_sync_subscribe)
    websocket_api.async_register_command(hass, websocket_bill_pdf_sign)
    hass.data[WS_SETUP_KEY] = True
    _LOGGER.debug("Registered PGE Energy websocket commands")


@callback
def _resolve_entity_id(
    hass: HomeAssistant,
    platform: str,
    account_key: str,
    unique_suffix: str,
) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{account_key}_{unique_suffix}")


@callback
def _statistic_ids(account_key: str) -> dict[str, str]:
    return {role: f"{DOMAIN}:{account_key}{suffix}" for role, suffix in _STAT_SUFFIXES.items()}


@callback
def _entity_ids(hass: HomeAssistant, account_key: str) -> dict[str, str | None]:
    entities: dict[str, str | None] = {
        role: _resolve_entity_id(hass, "sensor", account_key, suffix) for role, suffix in _SENSOR_ROLES.items()
    }
    for role, suffix in _BINARY_ROLES.items():
        entities[role] = _resolve_entity_id(hass, "binary_sensor", account_key, suffix)
    return entities


@callback
def _account_payload(hass: HomeAssistant, entry_id: str, coordinator: PGECoordinator) -> dict[str, Any]:
    entry = coordinator.entry
    account_key = entry.data.get(CONF_ACCOUNT_KEY) or coordinator.account_key
    account_id = entry.data.get(CONF_ACCOUNT_ID) or coordinator.account_id
    device = async_device_for_entry(hass, entry_id, account_key)
    include_billing = bool(get_entry_option(entry, CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING))
    return {
        "entry_id": entry_id,
        "title": entry.title,
        "account_id": account_id,
        "account_key": account_key,
        "device_id": device.id if device is not None else None,
        "options": {
            "include_billing": include_billing,
            "include_cost": bool(get_entry_option(entry, CONF_INCLUDE_COST, DEFAULT_INCLUDE_COST)),
            "include_diagnostics": bool(get_entry_option(entry, CONF_INCLUDE_DIAGNOSTICS, DEFAULT_INCLUDE_DIAGNOSTICS)),
            "auto_backfill": bool(get_entry_option(entry, CONF_AUTO_BACKFILL, DEFAULT_AUTO_BACKFILL)),
            "polling_interval": get_entry_option(entry, CONF_POLLING_INTERVAL, DEFAULT_POLLING_INTERVAL),
            "polling_interval_unit": str(
                get_entry_option(entry, CONF_POLLING_INTERVAL_UNIT, DEFAULT_POLLING_INTERVAL_UNIT)
            ),
            "sync_local_time": get_entry_option(entry, CONF_SYNC_LOCAL_TIME, DEFAULT_SYNC_LOCAL_TIME),
            "history_mode": str(get_entry_option(entry, CONF_HISTORY_MODE, DEFAULT_HISTORY_MODE)),
            "history_start_date": get_entry_option(entry, CONF_HISTORY_START_DATE, None),
            "hourly_backfill_days": get_entry_option(entry, CONF_HOURLY_BACKFILL_DAYS, DEFAULT_HOURLY_BACKFILL_DAYS),
            "download_bill_pdfs": bool(get_entry_option(entry, CONF_DOWNLOAD_BILL_PDFS, DEFAULT_DOWNLOAD_BILL_PDFS)),
            "bill_pdf_form": str(get_entry_option(entry, CONF_BILL_PDF_FORM, DEFAULT_BILL_PDF_FORM)),
            "bill_pdf_retention": str(get_entry_option(entry, CONF_BILL_PDF_RETENTION, DEFAULT_BILL_PDF_RETENTION)),
            "bill_pdf_rolling_count": int(
                get_entry_option(entry, CONF_BILL_PDF_ROLLING_COUNT, DEFAULT_BILL_PDF_ROLLING_COUNT)
            ),
            "tod_rate_off_peak": get_entry_option(entry, CONF_TOD_RATE_OFF_PEAK, None),
            "tod_rate_mid_peak": get_entry_option(entry, CONF_TOD_RATE_MID_PEAK, None),
            "tod_rate_on_peak": get_entry_option(entry, CONF_TOD_RATE_ON_PEAK, None),
            "tod_rate_basic_service": get_entry_option(entry, CONF_TOD_RATE_BASIC_SERVICE, None),
        },
        "statistic_ids": _statistic_ids(account_key),
        "bill_pdf": dict(coordinator.bill_pdf_summary or {}),
        # Statement periods for the Last cycle preset, newest first, whether
        # they hold the statement directly before the current one or PGE lists
        # none, and their digest, which the sync message repeats (fork issue
        # 189). Empty and False with billing import off.
        **_statement_fields_with_revision(coordinator),
        "tod": _tod_payload(coordinator),
        "entity_ids": _entity_ids(hass, account_key),
    }


def _tod_enrolled_from_programs(programs_snap: object | None) -> bool | None:
    """Read TOD enrollment from ``ProgramsSnapshot`` (dataclass, not a mapping)."""
    if programs_snap is None:
        return None
    enrolled = getattr(programs_snap, "time_of_day_enrolled", None)
    return enrolled if isinstance(enrolled, bool) else None


# ``savings_source`` when ``savings_total`` is PGE's ``timeOfDaySummaryInfo``.
TOD_SUMMARY_SAVINGS_SOURCE = "pge_tod_summary"


@callback
def _tod_payload(coordinator: PGECoordinator) -> dict[str, Any]:
    """Effective E-TOU period/rates/sources + savings + the bundled rate catalog for the panel."""
    tod = coordinator.tod
    rate_card = tod.rate_card
    # PGE's own Time of Day vs Basic comparison (fork issue 214): positive
    # ``savings_total`` means Time of Day cost less than Basic over the bills
    # PGE compared. ``None`` while PGE has no comparison; the panel then shows
    # only its local estimate.
    summary_snapshot = coordinator.tod_summary
    summary = summary_snapshot.summary if isinstance(summary_snapshot, TodSummarySnapshot) else None
    savings_total = summary.delta_basic_to_tod_amount if summary is not None else None
    savings_source = TOD_SUMMARY_SAVINGS_SOURCE if savings_total is not None else None

    enrolled = _tod_enrolled_from_programs(coordinator.programs_snapshot)

    # The bundled effective-dated catalog (rates ship with releases, fork
    # issue 50); the panel prices each hour with the row effective that day.
    catalogs_payload = serialize_tariff_catalogs(bundled_tod_rows(), bundled_basic_rows())

    # Manual override validity check — "entire_range" only when all three TOD
    # periods and basic_service have overrides (estimator requires all four).
    overrides = tod_overrides_from_entry(coordinator.entry)
    override_valid = {k: v for k, v in overrides.items() if isinstance(v, (int, float)) and v > 0}
    has_all_tod_overrides = all(p in override_valid for p in ("off_peak", "mid_peak", "on_peak"))
    has_all_overrides = has_all_tod_overrides and "basic_service" in override_valid

    return {
        "period": tod.period.value,
        "is_holiday": tod.is_holiday,
        "is_weekend": tod.is_weekend,
        "next_transition_at": (tod.next_transition_at.isoformat() if tod.next_transition_at is not None else None),
        "rate_source": tod.current_rate_source,
        "rates": dict(rate_card.rates),
        "sources": dict(rate_card.sources),
        "basic_rate": rate_card.basic_rate,
        "basic_rate_source": rate_card.basic_source,
        "savings_total": savings_total,
        "savings_source": savings_source,
        # The comparison behind ``savings_total`` (``TodSavingsSummary.to_dict``),
        # or ``None`` while PGE has none.
        "tod_summary": summary.to_dict() if summary is not None else None,
        # New fields for v0.10.0
        "enrolled": enrolled,
        "catalogs": catalogs_payload,
        "basic_comparison_rate": rate_card.basic_rate,
        "basic_comparison_source": rate_card.basic_source,
        "basic_comparison_effective_from": rate_card.basic_effective_from,
        "basic_comparison_component_basis": rate_card.basic_component_basis,
        "basic_comparison_exclusions": rate_card.basic_exclusions,
        "override_rates": override_valid,
        "override_scope": "entire_range" if has_all_overrides else None,
    }


def _statement_fields(coordinator: PGECoordinator) -> dict[str, Any]:
    """``billing_statements`` and ``previous_statement_known`` as ``pge_energy/accounts`` sends them."""
    if not bool(get_entry_option(coordinator.entry, CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING)):
        return {"billing_statements": [], "previous_statement_known": False}
    store = coordinator.import_store
    return {
        "billing_statements": statement_periods_payload(store),
        "previous_statement_known": previous_statement_known(store, coordinator.account_snapshot),
    }


def _revision_of(fields: dict[str, Any]) -> str:
    blob = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.blake2s(blob.encode(), digest_size=8).hexdigest()


def _statements_revision(coordinator: PGECoordinator) -> str:
    """Short digest of the statement fields of ``pge_energy/accounts`` (fork issue 189).

    It changes exactly when a new read of the account list would give the
    panel other statement dates or another ``previous_statement_known``,
    whichever sync step changed them. The account list carries the same
    digest as ``statements_revision``, so an open panel compares the one in
    each sync message with the one it holds and reads the list again only
    when they differ, without getting the list in every sync message.
    """
    return _revision_of(_statement_fields(coordinator))


def _statement_fields_with_revision(coordinator: PGECoordinator) -> dict[str, Any]:
    """The statement fields of ``pge_energy/accounts`` plus their ``statements_revision``."""
    fields = _statement_fields(coordinator)
    return {**fields, "statements_revision": _revision_of(fields)}


@callback
def _sync_payload(entry_id: str, coordinator: PGECoordinator) -> dict[str, Any]:
    snap = coordinator.sync_progress
    freshness = coordinator.freshness
    auth = coordinator.auth_manager
    current, historical = coordinator.day_failure_counts()
    history_only = not current and historical > 0 and failed_only_for_days(snap)
    return {
        "entry_id": entry_id,
        "status": snap.status,
        "phase": snap.phase,
        "done": snap.done,
        "total": snap.total,
        "percent": snap.percent,
        "eta_seconds": snap.eta_seconds,
        "message": snap.message,
        "error": snap.error,
        "last_successful_update": (
            freshness.last_successful_update.isoformat() if freshness.last_successful_update else None
        ),
        "newest_interval": (freshness.newest_interval.isoformat() if freshness.newest_interval else None),
        "data_age_seconds": freshness.data_age_seconds,
        "last_api_error": freshness.last_api_error,
        "last_poll_at": coordinator.last_poll_at.isoformat() if coordinator.last_poll_at else None,
        "pending_publication": coordinator.import_store.pending_publication,
        "failed_days": current,
        "historical_gaps": historical,
        "history_only": history_only,
        "auth_expiration": (auth.token_expires_at.isoformat() if auth.token_expires_at else None),
        "statements_revision": _statements_revision(coordinator),
    }


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/accounts"})
@websocket_api.require_admin
@callback
def websocket_accounts(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return credential-free account metadata for every loaded entry."""
    accounts = [
        _account_payload(hass, entry_id, coordinator) for entry_id, coordinator in loaded_coordinators(hass).items()
    ]
    connection.send_result(msg["id"], {"accounts": accounts})


@callback
def async_announce_entry_setup(hass: HomeAssistant, entry_id: str, coordinator: PGECoordinator) -> None:
    """Tell open sync subscriptions that an entry was set up (or set up again).

    Sent at the end of a successful ``async_setup_entry``, while the entry is
    still in SETUP_IN_PROGRESS, so the coordinator travels with the signal.
    """
    async_dispatcher_send(hass, SIGNAL_ENTRY_SETUP, entry_id, coordinator)


@callback
def async_announce_entry_unloaded(hass: HomeAssistant, entry_id: str) -> None:
    """Tell open sync subscriptions that an entry was unloaded."""
    async_dispatcher_send(hass, SIGNAL_ENTRY_UNLOADED, entry_id)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/sync/subscribe"})
@websocket_api.require_admin
@callback
def websocket_sync_subscribe(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Push sync progress for all entries; follows reloads; tears down on close.

    A reload replaces the entry's coordinator, so the subscription listens for
    the setup and unload signals and moves its listener with the entry. A
    retired coordinator keeps no listener from here.
    """
    # entry id -> (coordinator listened to, its remove-listener callback)
    attached: dict[str, tuple[PGECoordinator, CALLBACK_TYPE]] = {}
    closed = False

    def _push(coordinators: dict[str, PGECoordinator]) -> None:
        payload = {"entries": [_sync_payload(entry_id, coordinator) for entry_id, coordinator in coordinators.items()]}
        connection.send_message(websocket_api.event_message(msg["id"], payload))

    def _push_all() -> None:
        _push({entry_id: coordinator for entry_id, (coordinator, _unsub) in attached.items()})

    def _detach(entry_id: str) -> None:
        current = attached.pop(entry_id, None)
        if current is not None:
            current[1]()

    def _attach(entry_id: str, coordinator: PGECoordinator) -> None:
        current = attached.get(entry_id)
        if current is not None and current[0] is coordinator:
            return
        _detach(entry_id)
        attached[entry_id] = (coordinator, coordinator.async_add_listener(_push_all))

    @callback
    def _on_entry_setup(entry_id: str, coordinator: PGECoordinator) -> None:
        if closed:
            return
        _attach(entry_id, coordinator)
        # The entry is not LOADED yet, so send its snapshot directly. The panel
        # merges snapshots by entry id.
        _push({entry_id: coordinator})

    @callback
    def _on_entry_unloaded(entry_id: str) -> None:
        if not closed:
            _detach(entry_id)

    for entry_id, coordinator in loaded_coordinators(hass).items():
        _attach(entry_id, coordinator)
    setup_unsub = async_dispatcher_connect(hass, SIGNAL_ENTRY_SETUP, _on_entry_setup)
    unloaded_unsub = async_dispatcher_connect(hass, SIGNAL_ENTRY_UNLOADED, _on_entry_unloaded)

    @callback
    def _unsubscribe() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        setup_unsub()
        unloaded_unsub()
        for entry_id in list(attached):
            _detach(entry_id)

    connection.subscriptions[msg["id"]] = _unsubscribe
    connection.send_result(msg["id"])
    _push_all()


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/bill_pdf/sign",
        vol.Required("entry_id"): str,
        vol.Optional("filename"): str,
    }
)
@websocket_api.require_admin
@callback
def websocket_bill_pdf_sign(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return a short-lived signed URL for one retained bill PDF of one entry.

    A browser tab cannot send the login token with a plain link, so the panel
    asks for this URL when the user goes for **View bill PDF**. The signature
    is bound to the asking admin's own refresh token and to the exact path;
    without ``filename`` it covers the newest retained PDF.
    """
    path = retained_bill_pdf_url(hass, msg["entry_id"], msg.get("filename"))
    if path is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "No retained bill PDF for this entry")
        return
    refresh_token_id = connection.refresh_token_id
    if refresh_token_id is None:
        # Without it Home Assistant would sign as its read-only content user,
        # which the admin-only view rejects.
        connection.send_error(msg["id"], websocket_api.ERR_UNAUTHORIZED, "Signing needs a user login session")
        return
    signed = async_sign_path(hass, path, BILL_PDF_SIGNED_URL_TTL, refresh_token_id=refresh_token_id)
    connection.send_result(
        msg["id"],
        {"url": signed, "expires_in": int(BILL_PDF_SIGNED_URL_TTL.total_seconds())},
    )
