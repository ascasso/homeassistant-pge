"""End-to-end: a real Home Assistant, the real integration, a fake PGE on the wire.

The config flow logs in, the entry sets up, the first poll and the tiered
backfill run, entities and statistics land in the recorder, every service is
called as the admin user, diagnostics are downloaded, and the entry unloads,
loads again, and is removed. HTTP is faked at the aiohttp layer by
``pge_fake_backend``; no integration function is patched. Two pacing
constants are shortened (see the ``e2e`` fixture).

Run:
  .venv/bin/python -m pytest tests/recorder/test_end_to_end.py -p homeassistant -o addopts= -q

Scenario (the clock starts at 12:02 Pacific on Wednesday 2026-07-22 and runs at
real speed, no DST change nearby). PGE has published through 01:00 Pacific
today. History starts on 2026-07-16 with three hourly days and a two-day
correction window, so the set-up sync ends with:

- 07-19, 07-20, 07-21 as hourly days (07-20 has a 19.50 kWh midnight hour) and
  the one published hour of today, 07-22 00:00, from the poll's correction
  window and the hourly backfill tier;
- 07-16..07-18 as DAILY totals, one row at each local midnight, from one DAILY
  request padded to 31 days.

Set-up order: the first poll runs before the backfill. This test found the
first refresh refused at set-up and a reload-loop ERROR with no reload (fork
issue 82); both are fixed, so the fixture fails on any ERROR record that a test
does not declare in ``EndToEnd.expected_errors``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.auth.models import User
from homeassistant.components.recorder.models.statistics import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.const import __version__ as ha_version
from homeassistant.core import Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.json import json_dumps
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter
from pytest_homeassistant_custom_component.common import async_fire_time_changed, mock_component
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

import custom_components.pge_energy as pge_init
from custom_components.pge_energy import alerts as pge_alerts
from custom_components.pge_energy import api_host, backfill
from custom_components.pge_energy import store as store_module
from custom_components.pge_energy.auth import generate_stable_account_key
from custom_components.pge_energy.const import (
    CONF_BEARER_TOKEN,
    CONF_DEVICE_KEY,
    CONF_PASSWORD_MFA_REQUIRED,
    CONF_PASSWORD_REJECTED,
    CONF_REFRESH_CREDENTIAL,
    CONF_TOKEN_EXPIRES_AT,
    DOMAIN,
    VERSION,
)
from custom_components.pge_energy.coordinator import PGECoordinator, clear_refresh_admission
from custom_components.pge_energy.diagnostics import async_get_config_entry_diagnostics
from custom_components.pge_energy.panel_settings import PanelSettings, async_save_panel_settings
from custom_components.pge_energy.websocket import websocket_accounts, websocket_sync_subscribe
from tests.recorder.pge_fake_backend import (
    API_HOST,
    BIG_MIDNIGHT,
    BIG_MIDNIGHT_KWH,
    BILL_PDF_PATH,
    COGNITO_DEVICE_KEY,
    COGNITO_HOST,
    COGNITO_REFRESH,
    COGNITO_TARGET,
    PACIFIC,
    FakePgeBackend,
    RecordedRequest,
    day_amount,
    day_kwh,
    day_temp,
    hourly_amount,
    hourly_kwh,
    hourly_temp,
    local_hours,
)

NOW = datetime(2026, 7, 22, 19, 2, tzinfo=UTC)
PUBLISHED_END = datetime(2026, 7, 22, 1, tzinfo=PACIFIC).astimezone(UTC)
HISTORY_START = date(2026, 7, 16)
DAILY_DAYS = (date(2026, 7, 16), date(2026, 7, 17), date(2026, 7, 18))
HOURLY_DAYS = (date(2026, 7, 19), date(2026, 7, 20), date(2026, 7, 21))
TODAY_HOUR = datetime(2026, 7, 22, 0, tzinfo=PACIFIC)
# Before the oldest row of the billing ledger fixture.
BILLING_HISTORY_START = datetime(2019, 1, 1, tzinfo=UTC)

EMAIL = "e2e-user@example.com"
# Synthetic. Asserted by comparison only, so a failure never prints it.
PASSWORD = "synthetic-password-for-tests"
# Synthetic SMS code; the ``backend`` fixture takes it as its parameter.
SMS_CODE = "016835"
ACCOUNT_ID = "0000000000"
ACCOUNT_KEY = generate_stable_account_key(ACCOUNT_ID)

SHORT_HISTORY = {
    "history_mode": "start_date",
    "history_start_date": HISTORY_START.isoformat(),
    "hourly_backfill_days": 3,
    "correction_window": 2,
}

SERVICES = (
    "refresh",
    "backfill",
    "retry_failed_ranges",
    "reset_import_checkpoint",
    "set_ptr_event",
    "clear_ptr_event",
    "acknowledge_ptr_event",
    "download_bill_pdf",
)

# Left by the bill PDF parser that 0.13 removed (fork issue 51). Seeded before
# set-up, as an upgraded install has them; the upgrade clean-up removes both.
LEGACY_PDF_UNIQUE_ID = f"{ACCOUNT_KEY}_bill_pdf_basic_charge"
LEGACY_PDF_STATISTIC = f"{DOMAIN}:{ACCOUNT_KEY}_bill_pdf_amount_due"

# ``tick=True``: the clock starts at NOW and runs at real speed. A fully frozen
# clock also freezes the event loop (Home Assistant's loop reads the patched
# monotonic clock), and the recorder never finishes starting. The fixed start
# keeps every date in the scenario and the fake's published window fixed.
pytestmark = pytest.mark.freeze_time(NOW, tick=True)


@dataclass
class EndToEnd:
    hass: HomeAssistant
    entry: ConfigEntry
    backend: FakePgeBackend
    # Every service is admin only; calls carry the test's admin user.
    admin: Context
    # Prefixes of the ERROR messages a test causes on purpose, one per record,
    # in order. Teardown fails on any other ERROR record.
    expected_errors: list[str] = field(default_factory=list)
    # Every ``pge_energy_alert`` bus event since before the config flow.
    alerts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def coordinator(self) -> PGECoordinator:
        return self.entry.runtime_data

    def entity_id(self, platform: str, suffix: str) -> str:
        entity_id = er.async_get(self.hass).async_get_entity_id(platform, DOMAIN, f"{ACCOUNT_KEY}_{suffix}")
        assert entity_id is not None, f"no {platform} entity with unique id suffix {suffix}"
        return entity_id

    def state(self, platform: str, suffix: str) -> State:
        state = self.hass.states.get(self.entity_id(platform, suffix))
        assert state is not None, suffix
        return state

    async def call(self, service: str, data: dict[str, Any]) -> None:
        await self.hass.services.async_call(DOMAIN, service, data, blocking=True, context=self.admin)


def _reset_process_state() -> None:
    """Module-level state outlives one Home Assistant instance; start and end clean."""
    api_host.set_resolver(None)
    api_host._ENTRY_RESOLVERS.clear()
    clear_refresh_admission()
    pge_init._UPDATE_LISTENER_GENERATION.clear()
    for cancel in pge_init._POST_SETUP_RESUMES.values():
        cancel()
    pge_init._POST_SETUP_RESUMES.clear()


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Bill PDF folders and the legacy www/ sweep stay inside a temp dir."""
    return hass_tmp_config_dir


@pytest.fixture
def backend(request: pytest.FixtureRequest) -> FakePgeBackend:
    return FakePgeBackend(
        email=EMAIL,
        account_id=ACCOUNT_ID,
        published_end=PUBLISHED_END,
        service_start=date(2026, 1, 1),
        password=PASSWORD,
        sms_code=getattr(request, "param", None),
    )


def _pending_pge_tasks() -> list[asyncio.Task[Any]]:
    current = asyncio.current_task()
    return [
        task
        for task in asyncio.all_tasks()
        if task is not current and not task.done() and task.get_name().startswith(DOMAIN)
    ]


async def _settle(
    hass: HomeAssistant,
    until: Callable[[], bool] = lambda: True,
    *,
    timeout: float = 15.0,
    describe: Callable[[], object] = lambda: None,
) -> None:
    """Wait for the integration's own tasks, then for ``until``.

    Backfill and the manual refresh run as background tasks, which
    ``async_block_till_done`` does not wait for, so wait on those tasks
    directly. A refresh asked for inside the coordinator's 10-second request
    debounce waits on a loop timer, so fire time forward until ``until`` holds.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if tasks := _pending_pge_tasks():
            _done, pending = await asyncio.wait(tasks, timeout=max(deadline - loop.time(), 0))
            if pending:
                raise AssertionError(f"PGE tasks still running: {pending!r}")
            continue
        await hass.async_block_till_done()
        if until() and not _pending_pge_tasks():
            return
        if loop.time() > deadline:
            raise AssertionError(f"condition not reached before the deadline: {describe()!r}")
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
        await asyncio.sleep(0)


async def _seed_legacy_bill_pdf_leftovers(hass: HomeAssistant) -> None:
    """One parsed-bill sensor and one ``_bill_pdf_*`` statistic, as 0.12 left them."""
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, LEGACY_PDF_UNIQUE_ID, suggested_object_id="pge_0000000000_bill_pdf_basic_charge"
    )
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_mean=False,
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="PGE 0000000000 bill PDF amount due",
            source=DOMAIN,
            statistic_id=LEGACY_PDF_STATISTIC,
            unit_class=None,
            unit_of_measurement="USD",
        ),
        [StatisticData(start=datetime(2026, 7, 13, 7, tzinfo=UTC), state=300.13, sum=300.13)],
    )
    await async_wait_recording_done(hass)
    assert await _statistics(hass, LEGACY_PDF_STATISTIC)


@pytest.fixture
async def e2e(
    recorder_mock: Any,
    enable_custom_integrations: None,
    hass: HomeAssistant,
    hass_admin_user: User,
    backend: FakePgeBackend,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    off_loop_event_sets: list[str],
) -> AsyncIterator[EndToEnd]:
    """Add the entry through the config flow and wait for the first full sync."""
    _reset_process_state()
    # Two real-time pauses, shortened as the component tests do: the courtesy
    # pause between backfill chunks (0.5 s) and the import-state save debounce
    # (3 s). Both are plain ``asyncio.sleep`` lengths; no function is replaced.
    # Left alone they add seconds of real time to every set-up and service.
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    monkeypatch.setattr(store_module, "IMPORT_STATE_SAVE_DEBOUNCE_SECONDS", 0.01)
    caplog.set_level(logging.INFO, logger="custom_components.pge_energy")
    # The frontend integration needs the hass_frontend package, which is not a
    # test requirement. Marking it loaded lets panel_custom register /pge.
    mock_component(hass, "frontend")
    await _seed_legacy_bill_pdf_leftovers(hass)

    @callback
    def _short_history(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        # The config flow creates the entry without options, so the default
        # history (everything since 2019, 365 hourly days) would apply. Set the
        # options a user would pick under Configure -> Sync settings. The
        # ADDED signal is sent before Home Assistant sets the entry up, so
        # setup reads them and no reload follows.
        if change is ConfigEntryChange.ADDED and entry.domain == DOMAIN:
            hass.config_entries.async_update_entry(entry, options=SHORT_HISTORY)

    alerts: list[dict[str, Any]] = []

    @callback
    def _record_alert(event: Event) -> None:
        alerts.append(dict(event.data))

    unsub_alerts = hass.bus.async_listen(pge_alerts.ALERT_DOMAIN_EVENT, _record_alert)
    with backend.patch():
        unsub = async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _short_history)
        try:
            result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
            assert result["type"] is FlowResultType.FORM
            assert result["step_id"] == "credential"
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {"email": EMAIL, "password": PASSWORD, "account_id": ACCOUNT_ID},
            )
            if backend.sms_code is not None:
                assert result["type"] is FlowResultType.FORM
                assert result["step_id"] == "sms_code"
                assert backend.srp_logins == 1
                assert not backend.device_confirmed
                assert not backend.usage_requests("HOURLY")
                result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": backend.sms_code})
        finally:
            unsub()
        assert result["type"] is FlowResultType.CREATE_ENTRY, result
        entry: ConfigEntry = result["result"]
        assert entry.state is ConfigEntryState.LOADED

        setup = EndToEnd(hass, entry, backend, Context(user_id=hass_admin_user.id), alerts=alerts)
        # Done when the history job is complete and the tip (today 00:00) is in.
        await _settle(
            hass,
            lambda: (
                setup.coordinator.sync_progress.status == "complete"
                and setup.coordinator.freshness.newest_interval == PUBLISHED_END
            ),
            describe=lambda: (setup.coordinator.sync_progress, setup.coordinator.freshness),
        )
        await async_wait_recording_done(hass)
        try:
            yield setup
        finally:
            await _settle(hass)
            # Pytest stops capturing output for a moment between phases; an
            # idle recorder thread does not log into that gap.
            await async_wait_recording_done(hass)
            assert backend.unmatched == []
            # Fork issue 65: an Event set on the recorder thread hangs the
            # debug loop; the spy turns that into this failure.
            assert off_loop_event_sets == []
            records = caplog.get_records("setup") + caplog.get_records("call")
            assert not any(PASSWORD in record.getMessage() for record in records)
            errors = [r.getMessage() for r in records if r.levelno >= logging.ERROR]
            assert len(errors) == len(setup.expected_errors), errors
            for message, prefix in zip(errors, setup.expected_errors, strict=True):
                assert message.startswith(prefix), errors
    unsub_alerts()
    _reset_process_state()


# ---------------------------------------------------------------------------
# Expected values, computed from the same generator the fake backend serves.
# ---------------------------------------------------------------------------


def _midnight(day: date) -> datetime:
    return local_hours(day)[0].astimezone(UTC)


def _expected_rows(
    hourly: Callable[[datetime], Any],
    coarse: Callable[[date], Any],
    *,
    daily_days: tuple[date, ...] = DAILY_DAYS,
    hourly_days: tuple[date, ...] = HOURLY_DAYS,
) -> list[tuple[datetime, Any]]:
    """(UTC hour start, value) for one series; a DAILY total is one row at the local midnight."""
    rows = [(_midnight(day), coarse(day)) for day in daily_days]
    for day in hourly_days:
        rows.extend((h.astimezone(UTC), hourly(h)) for h in local_hours(day))
    rows.append((TODAY_HOUR.astimezone(UTC), hourly(TODAY_HOUR)))
    return sorted(rows)


def _expected_consumption_rows(**days: Any) -> list[tuple[datetime, Decimal]]:
    return _expected_rows(hourly_kwh, day_kwh, **days)


def _expected_cost_rows(**days: Any) -> list[tuple[datetime, Decimal]]:
    # DAILY amounts are whole dollars on the wire.
    return _expected_rows(hourly_amount, lambda day: day_amount(day).quantize(Decimal(1)), **days)


def _expected_temperature_rows() -> list[tuple[datetime, float]]:
    """(UTC hour start, mean degrees F); a DAILY day is one row at local midnight."""
    return _expected_rows(hourly_temp, lambda day: float(day_temp(day)))


def _celsius(fahrenheit: float) -> float:
    return TemperatureConverter.convert(fahrenheit, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS)


def _cumulative(rows: list[tuple[datetime, Decimal]]) -> list[tuple[datetime, float, float]]:
    total = Decimal(0)
    out: list[tuple[datetime, float, float]] = []
    for start, value in rows:
        total += value
        out.append((start, float(value), float(total)))
    return out


async def _statistics(
    hass: HomeAssistant, statistic_id: str, start: datetime = datetime(2026, 7, 1, tzinfo=UTC)
) -> list[dict[str, Any]]:
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        datetime(2026, 7, 23, tzinfo=UTC),
        {statistic_id},
        "hour",
        None,
        {"state", "sum", "mean"},
    )
    return stats.get(statistic_id, [])


def _as_rows(stats: list[dict[str, Any]]) -> list[tuple[datetime, float, float]]:
    return [(dt_util.utc_from_timestamp(row["start"]), row["state"], row["sum"]) for row in stats]


def _approx_rows(expected: list[tuple[datetime, float, float]]) -> list[tuple[datetime, Any, Any]]:
    return [(start, pytest.approx(state, abs=1e-6), pytest.approx(total, abs=1e-6)) for start, state, total in expected]


def _external(suffix: str) -> str:
    return f"{DOMAIN}:{ACCOUNT_KEY}_{suffix}"


def _start(request: Any) -> str:
    return request.json["variables"]["params"]["startDate"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", [None, SMS_CODE], indirect=True, ids=["password", "sms"])
async def test_config_flow_logs_in_and_creates_the_entry(e2e: EndToEnd) -> None:
    entry = e2e.entry
    assert entry.title == f"PGE {ACCOUNT_ID}"
    assert entry.unique_id == f"pge_account_{ACCOUNT_ID}"
    assert entry.data["account_id"] == ACCOUNT_ID
    assert entry.data["account_key"] == ACCOUNT_KEY
    assert entry.data["email"] == EMAIL
    assert entry.data["auth_mode"] == "credential"

    backend = e2e.backend
    logins = [r for r in backend.requests if r.url.host == COGNITO_HOST]
    first = logins[0]
    assert first.method == "POST"
    assert str(first.url) == f"https://{COGNITO_HOST}/"
    assert first.headers["Content-Type"] == "application/x-amz-json-1.1"
    assert first.headers["X-Amz-Target"] == COGNITO_TARGET + "InitiateAuth"
    # The config flow signs in with SRP: the password itself never leaves.
    assert first.json["AuthFlow"] == "USER_SRP_AUTH"
    assert first.json["ClientId"] == "4q9nbgmi0gcks5t7d6fkhubfnm"
    assert first.json["AuthParameters"]["USERNAME"] == EMAIL
    # The password goes to Cognito and nowhere else.
    for request in backend.requests:
        if request.url.host != COGNITO_HOST:
            assert PASSWORD not in repr(request.json)
            assert PASSWORD not in str(request.url)
    stored = json_dumps(dict(entry.data))
    assert entry.data[CONF_REFRESH_CREDENTIAL] == COGNITO_REFRESH
    assert backend.sms_sent == backend.sms_verifications == int(backend.sms_code is not None)

    if backend.sms_code is None:
        # Password mode, as before SMS sign-in existed: the entry keeps the
        # password, confirms no device, and the sync logs in with the password.
        # Two logins in the whole set-up: the config flow's, and one for the
        # sync. The poll and the backfill job share the second token, because
        # the login budget never replaces a token obtained less than 60 s ago.
        assert [r.headers["X-Amz-Target"].removeprefix(COGNITO_TARGET) for r in logins] == [
            "InitiateAuth",
            "RespondToAuthChallenge",
            "InitiateAuth",
        ]
        assert logins[1].json["ChallengeName"] == "PASSWORD_VERIFIER"
        assert logins[2].json["AuthFlow"] == "USER_PASSWORD_AUTH"
        password_sent = logins[2].json["AuthParameters"].get("PASSWORD") == PASSWORD
        assert password_sent, "the sync login did not carry the configured password"
        assert backend.srp_logins == backend.password_logins == 1
        assert backend.refresh_logins == 0
        assert not backend.device_confirmed
        assert entry.data["password"] == PASSWORD
        assert entry.data[CONF_PASSWORD_REJECTED] is False
        assert CONF_DEVICE_KEY not in entry.data
        await async_wait_recording_done(e2e.hass)
        return

    # SMS mode: the code step, then device confirmation. Neither the first
    # poll nor the backfill needs another login: the bearer is still valid.
    assert [r.headers["X-Amz-Target"].removeprefix(COGNITO_TARGET) for r in logins] == [
        "InitiateAuth",
        "RespondToAuthChallenge",
        "RespondToAuthChallenge",
        "ConfirmDevice",
    ]
    assert [r.json["ChallengeName"] for r in logins[1:-1]] == ["PASSWORD_VERIFIER", "SMS_MFA"]
    assert backend.device_confirmed
    assert backend.password_logins == 0
    assert entry.data[CONF_DEVICE_KEY] == COGNITO_DEVICE_KEY
    for request in backend.requests:
        assert PASSWORD not in repr(request.json)
        assert PASSWORD not in str(request.url)
    verifier_proof = logins[1].json["ChallengeResponses"]
    device_verifier = logins[-1].json["DeviceSecretVerifierConfig"]
    transient_values = (
        PASSWORD,
        verifier_proof["PASSWORD_CLAIM_SECRET_BLOCK"],
        verifier_proof["PASSWORD_CLAIM_SIGNATURE"],
        device_verifier["PasswordVerifier"],
        device_verifier["Salt"],
        *(request.json["Session"] for request in logins[1:-1]),
        logins[-1].json["AccessToken"],
    )
    assert "password" not in entry.data
    assert not any(value in stored for value in transient_values)
    assert backend.sms_code not in stored
    assert await _statistics(e2e.hass, _external("consumption"))


@pytest.mark.parametrize("backend", [None, SMS_CODE], indirect=True, ids=["password", "sms"])
async def test_expired_bearer_renews_after_reload(e2e: EndToEnd, freezer: FrozenDateTimeFactory) -> None:
    """A password entry logs in with its password; an SMS entry refreshes with its device key. No text either way."""
    hass, backend, entry = e2e.hass, e2e.backend, e2e.entry
    original_bearer = entry.data[CONF_BEARER_TOKEN]
    expires_at = datetime.fromisoformat(entry.data[CONF_TOKEN_EXPIRES_AT])
    texts = backend.sms_sent
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    request_count = len(backend.requests)
    freezer.move_to(expires_at + timedelta(seconds=1))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert entry.state is ConfigEntryState.LOADED

    renewed_requests = backend.requests[request_count:]
    (login,) = [r for r in renewed_requests if r.url.host == COGNITO_HOST]
    assert login.headers["X-Amz-Target"] == COGNITO_TARGET + "InitiateAuth"
    if backend.sms_code is None:
        assert login.json["AuthFlow"] == "USER_PASSWORD_AUTH"
        assert backend.refresh_logins == 0
        assert entry.data["password"] == PASSWORD
    else:
        assert login.json["AuthFlow"] == "REFRESH_TOKEN_AUTH"
        assert login.json["AuthParameters"] == {"REFRESH_TOKEN": COGNITO_REFRESH, "DEVICE_KEY": COGNITO_DEVICE_KEY}
        assert backend.refresh_logins == 1
        assert "password" not in entry.data
        # This refresh response omits both fields; keep the confirmed pair.
        assert entry.data[CONF_DEVICE_KEY] == COGNITO_DEVICE_KEY
    assert backend.sms_sent == texts
    bearer = entry.data[CONF_BEARER_TOKEN]
    assert bearer != original_bearer
    for operation in ("GetUsageCompare", "getAccountDetailList"):
        reads = [r for r in renewed_requests if r.operation == operation]
        assert reads, operation
        assert {r.headers["authorization"] for r in reads} == {f"Bearer {bearer}"}
    assert e2e.coordinator.freshness.last_api_error is None
    assert e2e.coordinator.billing_freshness.last_error is None
    assert e2e.state("binary_sensor", "reauth_required").state == "off"
    assert entry.data[CONF_REFRESH_CREDENTIAL] == COGNITO_REFRESH
    await async_wait_recording_done(hass)


async def test_upgraded_password_entry_keeps_renewing_with_its_password(
    e2e: EndToEnd, freezer: FrozenDateTimeFactory
) -> None:
    """An entry saved before SMS sign-in existed keeps working with no user action."""
    hass, backend, entry = e2e.hass, e2e.backend, e2e.entry
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # The shape 0.15 saved at setup: password, refresh credential, a bearer,
    # and no device key, reject flag or MFA flag (only this version writes the last).
    dropped = (CONF_PASSWORD_REJECTED, CONF_PASSWORD_MFA_REQUIRED, CONF_DEVICE_KEY)
    legacy = {k: v for k, v in entry.data.items() if k not in dropped}
    hass.config_entries.async_update_entry(entry, data=legacy)
    assert not set(dropped) & set(entry.data)
    request_count = len(backend.requests)
    # Past the 60-second refresh breaker and the freshness window of the sync's token.
    freezer.tick(timedelta(seconds=62))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert entry.state is ConfigEntryState.LOADED

    logins = [r for r in backend.requests[request_count:] if r.url.host == COGNITO_HOST]
    assert [r.json["AuthFlow"] for r in logins] == ["USER_PASSWORD_AUTH"]
    assert backend.sms_sent == 0
    assert entry.data["password"] == PASSWORD
    assert entry.data[CONF_PASSWORD_REJECTED] is False
    assert entry.data[CONF_PASSWORD_MFA_REQUIRED] is False
    assert CONF_DEVICE_KEY not in entry.data
    assert e2e.coordinator.freshness.last_api_error is None
    assert e2e.state("binary_sensor", "reauth_required").state == "off"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    await async_wait_recording_done(hass)


async def test_first_sync_requests_the_expected_ranges(e2e: EndToEnd) -> None:
    hourly = e2e.backend.usage_requests("HOURLY")
    for request in hourly:
        params = request.json["variables"]["params"]
        assert params["accountId"] == ACCOUNT_ID
        assert params["endDate"].endswith(".999Z")
    # The config flow checks yesterday with its own token.
    assert _start(hourly[0]) == "2026-07-21T07:00:00.000Z"
    assert hourly[0].headers["authorization"] == "Bearer SYNTHETIC_APIGEE_TOKEN_1"
    # The first poll comes before the backfill (fork issue 82): its correction
    # window 07-20..07-22, oldest first, then the hourly tier asks only for
    # 07-19, the one hourly day the poll did not complete. All on one token.
    assert [_start(r) for r in hourly[1:]] == [
        "2026-07-20T07:00:00.000Z",
        "2026-07-21T07:00:00.000Z",
        "2026-07-22T07:00:00.000Z",
        "2026-07-19T07:00:00.000Z",
    ]
    assert {r.headers["authorization"] for r in hourly[1:]} == {"Bearer SYNTHETIC_APIGEE_TOKEN_2"}
    usage = e2e.backend.operations("GetUsageCompare")
    # The DAILY tier runs after every hourly request.
    assert [r.json["variables"]["params"]["displayMode"] for r in usage[-2:]] == ["HOURLY", "DAILY"]

    daily = e2e.backend.usage_requests("DAILY")
    assert len(daily) == 1
    params = daily[0].json["variables"]["params"]
    # Padded to the 31-day minimum that the live DAILY mode needs.
    assert params["endDate"] == "2026-07-19T06:59:59.999Z"
    assert params["startDate"] == "2026-06-18T07:00:00.000Z"
    assert e2e.backend.usage_requests("MONTHLY") == []


# From tests/fixtures/billing/payment_history_page.json: the current statement and the one before.
FIXTURE_LAST_TWO_STATEMENTS = [
    {"start": "2026-06-04T07:00:00+00:00", "end": "2026-07-06T07:00:00+00:00"},
    {"start": "2026-05-05T07:00:00+00:00", "end": "2026-06-04T07:00:00+00:00"},
]


def _panel_statements(hass: HomeAssistant) -> list[dict[str, str]]:
    """``billing_statements`` of the one account in the panel's ``pge_energy/accounts`` answer.

    The billing sync walked the history from its top, so the answer also says
    the list holds the previous statement (``previous_statement_known``), and
    its ``statements_revision`` is the one the sync messages carry, so an open
    panel holding this list reads nothing more.
    """
    connection = MagicMock()
    websocket_accounts(hass, connection, {"id": 1, "type": f"{DOMAIN}/accounts"})
    (account,) = connection.send_result.call_args.args[1]["accounts"]
    assert account["previous_statement_known"] is True
    subscription = MagicMock()
    subscription.subscriptions = {}
    websocket_sync_subscribe(hass, subscription, {"id": 2, "type": f"{DOMAIN}/sync/subscribe"})
    (snapshot,) = subscription.send_message.call_args.args[0]["event"]["entries"]
    subscription.subscriptions[2]()
    assert snapshot["statements_revision"] == account["statements_revision"]
    return account["billing_statements"]


async def test_entities_show_the_synced_values(e2e: EndToEnd) -> None:
    lifetime_kwh = sum(kwh for _start, kwh in _expected_consumption_rows())
    lifetime_cost = sum(cost for _start, cost in _expected_cost_rows())

    assert float(e2e.state("sensor", "energy").state) == pytest.approx(float(lifetime_kwh))
    assert float(e2e.state("sensor", "cost").state) == pytest.approx(float(lifetime_cost))
    assert e2e.state("sensor", "latest_interval").state == PUBLISHED_END.isoformat()
    assert e2e.state("sensor", "sync_status").state == "complete"
    last_update = datetime.fromisoformat(e2e.state("sensor", "last_update").state)
    assert NOW <= last_update <= dt_util.utcnow()
    assert float(e2e.state("sensor", "yesterday_energy").state) == pytest.approx(float(day_kwh(date(2026, 7, 21))))
    assert float(e2e.state("sensor", "yesterday_cost").state) == pytest.approx(float(day_amount(date(2026, 7, 21))))
    assert float(e2e.state("sensor", "current_day_energy").state) == pytest.approx(float(hourly_kwh(TODAY_HOUR)))
    assert float(e2e.state("sensor", "latest_hourly_energy").state) == pytest.approx(float(hourly_kwh(TODAY_HOUR)))
    # The sensor is in degrees F; the test instance shows metric units.
    latest_temperature = e2e.state("sensor", "latest_temperature")
    assert latest_temperature.attributes["unit_of_measurement"] == UnitOfTemperature.CELSIUS
    assert float(latest_temperature.state) == pytest.approx(_celsius(hourly_temp(TODAY_HOUR)))

    # Billing, from tests/fixtures/billing/get_account_detail_list.json.
    assert float(e2e.state("sensor", "amount_due").state) == 300.13
    assert float(e2e.state("sensor", "last_payment_amount").state) == 293.01
    assert float(e2e.state("sensor", "current_bill_kwh").state) == 1358
    assert e2e.coordinator.billing_freshness.last_error is None
    assert NOW <= e2e.coordinator.billing_freshness.last_success <= dt_util.utcnow()
    # The statement dates for the panel's Last cycle (fork issue 189): the
    # current statement, then the one before it, from the payment history.
    assert _panel_statements(e2e.hass)[:2] == FIXTURE_LAST_TWO_STATEMENTS
    # Net metering (fork issue 34): the portal's document, flattened, and no
    # rate compare request (PGE rejected it and the portal no longer has one).
    net_metering_requests = e2e.backend.operations("GetNetMeteringDetails")
    assert net_metering_requests  # one per billing sync
    for request in net_metering_requests:
        assert "isFirstBillGenerated" in request.json["query"]
        assert set(request.json["variables"]["params"]) == {"encryptedAccountId", "encryptedPremiseId"}
    net_metering = e2e.state("sensor", "net_metering")
    assert net_metering.state == "review_in_progress"
    assert net_metering.attributes["application_submit_date"] == "2026-06-30"
    assert net_metering.attributes["is_first_bill_generated"] is False
    assert "excess_generation" not in net_metering.attributes
    assert not [r for r in e2e.backend.requests if r.operation and r.operation.lower() == "getratecompare"]
    # PGE's Time of Day vs Basic comparison (fork issue 214): the portal's
    # variables, and a null summary leaves the sensor unknown.
    summary_requests = e2e.backend.operations("getAccountDetails")
    assert summary_requests  # one per billing sync
    for request in summary_requests:
        assert "timeOfDaySummaryInfo" in request.json["query"]
        (entry,) = request.json["variables"]["params"]["accountNumberList"]
        assert entry["accountNumber"] == e2e.backend.account_id
        assert entry["encryptedPersonId"]
    assert e2e.coordinator.tod_summary is not None
    assert e2e.coordinator.tod_summary.summary is None
    assert e2e.coordinator.import_store.tod_summary_snapshot["summary"] is None
    assert e2e.state("sensor", "tod_vs_basic_savings").state == "unknown"

    # The alert summary entities (fork issue 202): healthy after a clean sync.
    assert e2e.state("binary_sensor", "sync_problem").state == "off"
    assert e2e.state("binary_sensor", "reauth_required").state == "off"
    assert e2e.state("binary_sensor", "reauth_required").attributes["consecutive_auth_failures"] == 0
    failed_days = e2e.state("sensor", "failed_days")
    assert failed_days.state == "0"
    assert failed_days.attributes["dates"] == []
    assert "state_class" not in failed_days.attributes
    assert e2e.state("event", "alerts").state == "unknown"

    store = e2e.coordinator.import_store
    assert sorted(store.completed_local_dates) == [d.isoformat() for d in DAILY_DAYS + HOURLY_DAYS]
    assert store.failed_local_dates == []
    assert store.target_start is None


async def test_alert_entities_follow_the_alert_state_and_alerts(e2e: EndToEnd) -> None:
    hass = e2e.hass
    alert_state = e2e.coordinator.import_store.alert_state
    alert_state.billing.count = 3
    alert_state.billing.since = "2026-07-22T10:00:00+00:00"
    alert_state.billing.reason = "api"
    alert_state.billing.alerted = True
    e2e.coordinator.import_store.failed_local_dates.append("2026-07-21")
    e2e.coordinator.async_update_listeners()
    await hass.async_block_till_done()

    problem = e2e.state("binary_sensor", "sync_problem")
    assert problem.state == "on"
    assert problem.attributes["reasons"] == ["billing_sync"]
    assert problem.attributes["billing_failed_syncs"] == 3
    assert e2e.state("binary_sensor", "reauth_required").state == "off"
    failed_days = e2e.state("sensor", "failed_days")
    assert failed_days.state == "1"
    assert failed_days.attributes["newest"] == "2026-07-21"

    # Another entry's alert does not reach this entry's entity; its own does.
    pge_alerts.async_fire_pge_alert(hass, "new_bill", entry_id="another-entry", source="billing", amount=1)
    await hass.async_block_till_done()
    assert e2e.state("event", "alerts").state == "unknown"
    pge_alerts.async_fire_pge_alert(
        hass, "new_bill", entry_id=e2e.entry.entry_id, account_key=ACCOUNT_KEY, source="billing", amount=300.13
    )
    await hass.async_block_till_done()
    alert = e2e.state("event", "alerts")
    assert alert.attributes["event_type"] == "new_bill"
    assert alert.attributes["amount"] == 300.13
    assert "entry_id" not in alert.attributes

    alert_state.billing.count = 0
    alert_state.billing.alerted = False
    e2e.coordinator.import_store.failed_local_dates.remove("2026-07-21")
    e2e.coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert e2e.state("binary_sensor", "sync_problem").state == "off"


async def test_statistics_are_imported_on_external_ids_only(e2e: EndToEnd) -> None:
    hass = e2e.hass
    consumption = _cumulative(_expected_consumption_rows())
    cost = _cumulative(_expected_cost_rows())

    external = await _statistics(hass, _external("consumption"))
    assert _as_rows(external) == _approx_rows(consumption)
    external_cost = await _statistics(hass, _external("cost"))
    assert _as_rows(external_cost) == _approx_rows(cost)

    temperature = await _statistics(hass, _external("temperature"))
    assert [(dt_util.utc_from_timestamp(r["start"]), r["mean"]) for r in temperature] == [
        (start, pytest.approx(temp)) for start, temp in _expected_temperature_rows()
    ]

    # Fork issues 35 and 52: Home Assistant alone writes the sensors' own
    # statistic ids. Its periodic compile is off in this test, so any row on
    # them would be one the integration wrote.
    for suffix in ("energy", "return", "cost", "compensation", "latest_temperature"):
        assert await _statistics(hass, e2e.entity_id("sensor", suffix), BILLING_HISTORY_START) == [], suffix

    # Nothing was exported. Hourly rows still write an explicit zero return
    # (DAILY net rows never invent one); compensation gets no rows at all.
    hourly_starts = [start for start, _temp in _expected_temperature_rows()[len(DAILY_DAYS) :]]
    returned = await _statistics(hass, _external("return"))
    assert _as_rows(returned) == [(start, 0.0, 0.0) for start in hourly_starts]
    assert await _statistics(hass, _external("compensation")) == []


async def test_billing_sums_are_imported_on_external_ids_only(e2e: EndToEnd) -> None:
    """Lifetime billed and Lifetime payments: the ledger sums land only on external ids."""
    hass = e2e.hass
    for suffix, sensor in (("bill_amount", "lifetime_billed"), ("payment_amount", "lifetime_payments")):
        external = await _statistics(hass, _external(suffix), BILLING_HISTORY_START)
        # The first ledger page, one cumulative chain whose total the sensor shows.
        assert len(external) > 1, suffix
        running = 0.0
        for row in external:
            running += row["state"]
            assert row["sum"] == pytest.approx(running), suffix
        assert float(e2e.state("sensor", sensor).state) == pytest.approx(running), sensor
        assert await _statistics(hass, e2e.entity_id("sensor", sensor), BILLING_HISTORY_START) == [], sensor


async def test_coarse_totals_sit_on_midnight_and_are_never_counted_twice(e2e: EndToEnd) -> None:
    """Fork issue 45: a DAILY total is told apart by provenance, not by size."""
    hass, store = e2e.hass, e2e.coordinator.import_store
    by_start = {
        start: (state, total) for start, state, total in _as_rows(await _statistics(hass, _external("consumption")))
    }

    # Each DAILY day is one row at its local midnight, recorded as a total.
    for day in DAILY_DAYS:
        day_rows = [start for start in by_start if start.astimezone(PACIFIC).date() == day]
        assert day_rows == [_midnight(day)]
        assert by_start[_midnight(day)][0] == pytest.approx(float(day_kwh(day)))
    assert sorted(store.coarse_kwh_dates) == [d.isoformat() for d in DAILY_DAYS]
    assert sorted(store.coarse_cost_dates) == [d.isoformat() for d in DAILY_DAYS]

    # A real 19.50 kWh midnight hour is an hour, not a total: it is kept and
    # the other 23 hours of that day are not zeroed.
    big = local_hours(BIG_MIDNIGHT)
    assert by_start[big[0].astimezone(UTC)][0] == pytest.approx(float(BIG_MIDNIGHT_KWH))
    assert all(by_start[h.astimezone(UTC)][0] == pytest.approx(float(hourly_kwh(h))) for h in big[1:])
    assert BIG_MIDNIGHT.isoformat() not in store.coarse_kwh_dates

    # Download 07-18 again, hourly this time: its 24 hours replace the DAILY
    # total instead of adding to it, so lifetime kWh does not move.
    lifetime_kwh = float(e2e.state("sensor", "energy").state)
    lifetime_cost = float(e2e.state("sensor", "cost").state)
    redone = DAILY_DAYS[-1]
    await e2e.call("reset_import_checkpoint", {"entry_id": e2e.entry.entry_id})
    await e2e.call(
        "backfill",
        {"entry_id": e2e.entry.entry_id, "start_date": redone.isoformat(), "end_date": redone.isoformat()},
    )
    await _settle(hass, lambda: e2e.coordinator.sync_progress.status == "complete")
    await async_wait_recording_done(hass)

    store = e2e.coordinator.import_store
    assert redone.isoformat() in store.completed_local_dates
    assert sorted(store.coarse_kwh_dates) == [d.isoformat() for d in DAILY_DAYS[:-1]]
    days = {"daily_days": DAILY_DAYS[:-1], "hourly_days": (redone, *HOURLY_DAYS)}
    assert _as_rows(await _statistics(hass, _external("consumption"))) == _approx_rows(
        _cumulative(_expected_consumption_rows(**days))
    )
    assert _as_rows(await _statistics(hass, _external("cost"))) == _approx_rows(
        _cumulative(_expected_cost_rows(**days))
    )
    assert float(e2e.state("sensor", "energy").state) == pytest.approx(lifetime_kwh)
    # Cost moves only by the whole-dollar rounding of the DAILY amount.
    rounding = day_amount(redone) - day_amount(redone).quantize(Decimal(1))
    assert float(e2e.state("sensor", "cost").state) == pytest.approx(lifetime_cost + float(rounding))


async def test_services(e2e: EndToEnd, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    hass, backend, entry_id = e2e.hass, e2e.backend, e2e.entry.entry_id
    for service in SERVICES:
        assert hass.services.has_service(DOMAIN, service), service
    # Nine; reparse_bill_pdfs went with the bill PDF parser (fork issue 51).
    assert set(hass.services.async_services_for_domain(DOMAIN)) == set(SERVICES)

    # refresh: a user presses it a while after set-up, past the 60-second
    # reload breaker. PGE has meanwhile published a new Peak Time Rebate event.
    backend.ptr_events.append({"eventDate": "2026-07-21", "eventEarnedCredit": 2.1})
    # The refresh the backfill asked for when it ended fell inside the
    # breaker window set-up claimed, so it was deferred; it runs once the
    # breaker opens. Let it finish, then open the breaker again.
    freezer.tick(timedelta(seconds=62))
    await _settle(hass)
    freezer.tick(timedelta(seconds=62))
    logins = backend.password_logins
    hourly_before = len(backend.usage_requests("HOURLY"))
    await e2e.call("refresh", {"entry_id": entry_id})
    await _settle(hass, lambda: e2e.coordinator.sync_progress.status == "complete")
    # The sync token is more than 60 s old, so the refresh logs in once.
    assert backend.password_logins == logins + 1
    # The correction window again: 07-20, 07-21, 07-22.
    assert len(backend.usage_requests("HOURLY")) == hourly_before + 3
    assert e2e.coordinator.sync_progress.message == "Refresh done"
    assert e2e.state("binary_sensor", "ptr_event_detected").state == "on"

    # acknowledge_ptr_event clears the detection.
    await e2e.call("acknowledge_ptr_event", {"entry_id": entry_id})
    assert e2e.state("binary_sensor", "ptr_event_detected").state == "off"
    assert "2026-07-21" in e2e.coordinator.import_store.ptr_seen_event_dates

    # backfill: two days before the configured history start, hourly because
    # the span is within the three hourly days.
    lifetime_before = float(e2e.state("sensor", "energy").state)
    await e2e.call(
        "backfill",
        {"entry_id": entry_id, "start_date": "2026-07-14T07:00:00+00:00", "end_date": "2026-07-16T06:59:59+00:00"},
    )
    await _settle(hass, lambda: e2e.coordinator.sync_progress.status == "complete")
    assert e2e.coordinator.sync_progress.error is None
    added = day_kwh(date(2026, 7, 14)) + day_kwh(date(2026, 7, 15))
    assert float(e2e.state("sensor", "energy").state) == pytest.approx(lifetime_before + float(added))
    assert {"2026-07-14", "2026-07-15"} <= set(e2e.coordinator.import_store.completed_local_dates)

    # retry_failed_ranges: nothing failed, so nothing is fetched.
    requests_before = len(backend.requests)
    await e2e.call("retry_failed_ranges", {"entry_id": entry_id})
    await _settle(hass)
    assert len(backend.requests) == requests_before
    assert "No failed ranges to retry" in caplog.text

    # set_ptr_event: a manual window around now makes the event active.
    start = datetime(2026, 7, 22, 11, tzinfo=PACIFIC)
    end = datetime(2026, 7, 22, 14, tzinfo=PACIFIC)
    await e2e.call(
        "set_ptr_event",
        {"entry_id": entry_id, "start_date": start.isoformat(), "end_date": end.isoformat(), "label": "e2e"},
    )
    assert e2e.state("binary_sensor", "ptr_event_active").state == "on"
    assert e2e.coordinator.import_store.ptr_scheduled_event == {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "label": "e2e",
    }
    await e2e.call("clear_ptr_event", {"entry_id": entry_id})
    assert e2e.state("binary_sensor", "ptr_event_active").state == "off"
    assert e2e.coordinator.import_store.ptr_scheduled_event is None

    # Bill PDFs are off by default. A known bill date is accepted and does
    # nothing; an unknown one is refused.
    assert "2026-07-13" in e2e.coordinator.import_store.bill_pdf_index
    await e2e.call("download_bill_pdf", {"entry_id": entry_id, "bill_date": "2026-07-13"})
    assert not [r for r in backend.requests if r.url.path == BILL_PDF_PATH]
    with pytest.raises(HomeAssistantError, match="Unknown bill date"):
        await e2e.call("download_bill_pdf", {"entry_id": entry_id, "bill_date": "2020-01-01"})

    # reset_import_checkpoint forgets the import bookkeeping, not the history,
    # the record of DAILY totals or the bill PDF index (fork issue 87).
    lifetime = e2e.state("sensor", "energy").state
    pdf_index = dict(e2e.coordinator.import_store.bill_pdf_index)
    assert pdf_index
    await e2e.call("reset_import_checkpoint", {"entry_id": entry_id})
    assert e2e.coordinator.import_store.completed_local_dates == []
    assert sorted(e2e.coordinator.import_store.coarse_kwh_dates) == [d.isoformat() for d in DAILY_DAYS]
    assert e2e.coordinator.import_store.bill_pdf_index == pdf_index
    assert e2e.state("sensor", "energy").state == lifetime
    assert await _statistics(hass, _external("consumption")), "reset_import_checkpoint must not purge history"

    # Still the one login of the user's refresh: the backfill job reuses that
    # token, which is less than 60 s old.
    assert backend.password_logins == logins + 1
    assert backend.refresh_logins == 0
    await async_wait_recording_done(hass)


async def test_upgrade_removes_the_bill_pdf_parser_leftovers(e2e: EndToEnd) -> None:
    """Fork issue 51: the parser's entities and statistics are gone after the first set-up."""
    registry = er.async_get(e2e.hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, LEGACY_PDF_UNIQUE_ID) is None
    assert await _statistics(e2e.hass, LEGACY_PDF_STATISTIC) == []
    assert e2e.coordinator.import_store.bill_pdf_parse_cleanup_done is True
    pge_unique_ids = [e.unique_id for e in registry.entities.values() if e.platform == DOMAIN]
    assert pge_unique_ids, "the entry registered no entities"
    assert not [uid for uid in pge_unique_ids if "bill_pdf" in uid]


async def test_download_diagnostics(e2e: EndToEnd) -> None:
    """Download diagnostics on the real ``hass`` (fork issue 61 was hidden by a mock)."""
    result = await async_get_config_entry_diagnostics(e2e.hass, e2e.entry)

    data = result["diagnostics"]
    assert data["ha_version"] == ha_version
    assert data["integration_version"] == VERSION
    assert data["auth_mode"] == "credential"
    assert data["account_key"] == ACCOUNT_KEY
    assert data["api_host"] == API_HOST
    assert data["failed_ranges_count"] == 0
    assert data["newest_interval"] == str(PUBLISHED_END)
    assert data["lifetime_energy_kwh"] == pytest.approx(float(sum(k for _s, k in _expected_consumption_rows())))
    assert data["external_statistics"]["consumption"] == _external("consumption")
    assert data["entity_statistics"]["energy"] == e2e.entity_id("sensor", "energy")
    # Downloads are off; the bills of the billing history are still indexed.
    # The parser's parse_status is gone (fork issue 51).
    assert data["bill_pdf"] == {
        "download_enabled": False,
        "indexed_bills": 8,
        "last_success": None,
        "last_error": None,
    }

    entry_data = result["config_entry_data"]
    # The default scenario is a password entry; the SMS entry's device key is
    # in TO_REDACT too (``test_diagnostics.py``).
    for key in ("email", "password", CONF_REFRESH_CREDENTIAL, "account_id"):
        assert entry_data[key] == "**REDACTED**", key
    # Serialized the way the download is; no secret survives anywhere in it.
    text = json_dumps(result)
    for secret in (
        EMAIL,
        PASSWORD,
        COGNITO_DEVICE_KEY,
        "SYNTHETIC_APIGEE_TOKEN",
        "SYNTHETIC_COGNITO",
        "SYNTHETIC_ID_TOKEN",
    ):
        assert secret not in text, secret


def _is_pge_handle(handle: asyncio.TimerHandle) -> bool:
    # repr(handle) shortens each argument (reprlib), so a HassJob named
    # "pge_energy ..." shows as "<Job pge_ener...>" and matched nothing. Read
    # the full repr of the callback and of each argument (fork issue 151).
    parts = [repr(handle), repr(handle._callback), *(repr(arg) for arg in handle._args or ())]
    text = " ".join(parts)
    return "pge_energy" in text or "PGE" in text


async def test_unload_and_reload_from_stored_state(e2e: EndToEnd, caplog: pytest.LogCaptureFixture) -> None:
    hass, entry, backend = e2e.hass, e2e.entry, e2e.backend
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.coordinator")
    watched = {
        "sensor": ("energy", "cost", "latest_interval", "sync_status", "yesterday_energy", "amount_due"),
        "binary_sensor": ("ptr_event_active",),
    }
    before = {(p, s): e2e.state(p, s).state for p, suffixes in watched.items() for s in suffixes}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    for service in SERVICES:
        assert not hass.services.has_service(DOMAIN, service), service
    assert DOMAIN not in hass.data
    assert _pending_pge_tasks() == []
    lingering = [h for h in hass.loop._scheduled if not h.cancelled() and _is_pge_handle(h)]
    assert lingering == []

    # Set up again inside the 60-second reload breaker: no network refresh,
    # and every sensor comes back from the import Store and the recorder.
    requests_before = len(backend.requests)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert len(backend.requests) == requests_before
    # One reload inside the window is not a loop (fork issue 39): the new
    # coordinator finds the window claimed by the one it replaced and defers
    # at DEBUG, with no ERROR.
    assert "PGE reload loop detected" not in caplog.text
    assert "deferred after a reload" in caplog.text
    after = {(p, s): e2e.state(p, s).state for p, suffixes in watched.items() for s in suffixes}
    assert after == before
    # The panel's statement dates come back from the Store too (fork issue 189).
    assert _panel_statements(hass)[:2] == FIXTURE_LAST_TWO_STATEMENTS
    # Pytest stops capturing output for a moment between the test and its
    # teardown; a busy recorder thread would log straight to the terminal.
    await async_wait_recording_done(hass)


async def test_poll_after_a_history_sync_imports_while_the_next_sync_runs(
    e2e: EndToEnd, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fork issue 178: polls armed by a finished history sync must not be taken for that run.

    The set-up sync's last act is a refresh request that arms the interval
    polls. Home Assistant copies the caller's context into those timers, so
    unless the run unbinds its generation first, every later poll carries it. A
    second run (held open here) moves the generation on, and each poll would
    then defer its correction import until that run ends.
    """
    hass, backend, coordinator = e2e.hass, e2e.backend, e2e.coordinator
    # The refresh the set-up sync asked for fell inside the reload breaker and
    # waits for it to open; it arms the poll chain once it ran.
    freezer.tick(timedelta(seconds=62))
    await _settle(hass)
    assert coordinator.update_interval is not None
    interval = coordinator.update_interval

    # Hold the second history sync open: it ends only when the test says so.
    release = asyncio.Event()

    async def _held_backfill(*_args: Any, **_kwargs: Any) -> None:
        await release.wait()

    monkeypatch.setattr(pge_init, "async_backfill_range", _held_backfill)
    generation = coordinator.backfill_generation
    await e2e.call(
        "backfill",
        {
            "entry_id": e2e.entry.entry_id,
            "start_date": "2026-07-14T07:00:00+00:00",
            "end_date": "2026-07-16T06:59:59+00:00",
        },
    )
    assert coordinator.backfill_generation == generation + 1
    assert coordinator.backfill_in_progress
    try:
        hourly_before = len(backend.usage_requests("HOURLY"))
        updated_before = coordinator.freshness.last_successful_update
        freezer.tick(interval + timedelta(minutes=1))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        # Wait for the poll to end, in success or in a soft failure.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 15
        while loop.time() < deadline:
            await asyncio.sleep(0.05)
            await hass.async_block_till_done()
            freshness = coordinator.freshness
            if freshness.last_successful_update != updated_before or freshness.last_api_error is not None:
                break
        # The poll fetched the correction window 07-20..07-22 and imported it.
        assert len(backend.usage_requests("HOURLY")) == hourly_before + 3
        await async_wait_recording_done(hass)
        assert "correction import deferred" not in caplog.text
        freshness = coordinator.freshness
        assert freshness.last_api_error is None
        assert freshness.last_successful_update != updated_before
        assert coordinator.backfill_in_progress  # the run was still going
    finally:
        release.set()
    await _settle(hass)


async def test_open_panel_subscription_follows_an_entry_reload(e2e: EndToEnd) -> None:
    """Fork issue 107: the subscription moves to the coordinator of a reloaded entry."""
    hass, entry = e2e.hass, e2e.entry
    old = e2e.coordinator
    connection = MagicMock()
    connection.subscriptions = {}
    entity_listeners = len(old._listeners)
    websocket_sync_subscribe(hass, connection, {"id": 5, "type": f"{DOMAIN}/sync/subscribe"})
    assert len(old._listeners) == entity_listeners + 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert old._listeners == {}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    new = e2e.coordinator
    assert new is not old
    # The new entities listen too; the subscription added one more.
    assert old._listeners == {}
    entity_listeners = len(new._listeners) - 1
    assert entity_listeners > 0

    # The reload sent a snapshot of the new coordinator, and a sync event on it
    # reaches the panel.
    pushed = [call.args[0] for call in connection.send_message.call_args_list]
    assert pushed[-1]["id"] == 5
    assert [row["entry_id"] for row in pushed[-1]["event"]["entries"]] == [entry.entry_id]
    connection.send_message.reset_mock()
    new.async_update_listeners()
    assert connection.send_message.call_count == 1

    connection.subscriptions[5]()
    assert len(new._listeners) == entity_listeners
    await async_wait_recording_done(hass)


async def test_three_reloads_in_a_row_log_one_reload_loop_error(
    e2e: EndToEnd, caplog: pytest.LogCaptureFixture
) -> None:
    """Fork issue 39: reloads one and two defer at DEBUG, the third logs the ERROR."""
    hass, entry, backend = e2e.hass, e2e.entry, e2e.backend
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.coordinator")
    requests_before = len(backend.requests)
    for reload_number in (1, 2, 3):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        assert entry.state is ConfigEntryState.LOADED
        assert caplog.text.count("PGE reload loop detected") == (1 if reload_number == 3 else 0)
    assert caplog.text.count("deferred after a reload") == 2
    assert len(backend.requests) == requests_before
    e2e.expected_errors.append(f"PGE reload loop detected for {entry.entry_id[:8]}; next refresh in ")
    await async_wait_recording_done(hass)


async def test_remove_entry_clears_its_statistics(e2e: EndToEnd, hass_storage: dict[str, Any]) -> None:
    hass, entry = e2e.hass, e2e.entry
    import_state_key = f"{DOMAIN}.import_state.{entry.entry_id}"
    panel_key = f"{DOMAIN}.panel"
    await async_save_panel_settings(hass, PanelSettings(show_sidebar=False))
    assert import_state_key in hass_storage
    assert panel_key in hass_storage
    sensor_id = e2e.entity_id("sensor", "energy")
    assert await _statistics(hass, _external("consumption"))
    # Home Assistant's own compile of the Lifetime import sensor: the 19:55
    # period, which also writes the 19:00 hourly row.
    do_adhoc_statistics(hass, start=NOW.replace(minute=55))
    await async_wait_recording_done(hass)
    compiled = await _statistics(hass, sensor_id)
    assert [dt_util.utc_from_timestamp(row["start"]) for row in compiled] == [NOW.replace(minute=0)]

    # Removal unloads the entry, then waits for the recorder to clear the
    # entry's external statistics (an ``on_done`` callback, fork issue 65).
    await hass.config_entries.async_remove(entry.entry_id)
    await async_wait_recording_done(hass)

    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    for suffix in ("consumption", "cost", "return", "compensation", "temperature"):
        assert await _statistics(hass, _external(suffix)) == [], suffix
    # The entity statistics belong to Home Assistant's sensor and stay.
    assert await _statistics(hass, sensor_id) == compiled
    # The entry's import state goes with it, and the last entry takes the
    # panel settings, so a new install starts with the sidebar link shown.
    assert import_state_key not in hass_storage
    assert panel_key not in hass_storage
    assert _pending_pge_tasks() == []


# ---------------------------------------------------------------------------
# Alerts for automations (fork issue 202)
# ---------------------------------------------------------------------------


class _AlertsEntityLog:
    """Each alert the Alerts event entity shows, in order, as (event_type, attributes).

    A state change is a new alert when its state (the time of the alert)
    differs from every one seen before: a reload removes the entity and
    restores its last alert, which is not a new one.
    """

    def __init__(self, e2e: EndToEnd) -> None:
        self.alerts: list[tuple[str, dict[str, Any]]] = []
        self._seen: set[str] = set()
        self.unsub = async_track_state_change_event(e2e.hass, [e2e.entity_id("event", "alerts")], self._on_change)

    @callback
    def _on_change(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        if state is None or state.state in ("unknown", "unavailable") or state.state in self._seen:
            return
        self._seen.add(state.state)
        attributes = dict(state.attributes)
        self.alerts.append((attributes.pop("event_type"), attributes))

    @property
    def types(self) -> list[str]:
        return [alert_type for alert_type, _attributes in self.alerts]


def _alert_types(e2e: EndToEnd) -> list[str]:
    return [alert["alert_type"] for alert in e2e.alerts]


async def _open_refresh_breaker(e2e: EndToEnd, freezer: FrozenDateTimeFactory) -> None:
    """Let the refresh the set-up sync asked for run, as ``test_services`` does."""
    freezer.tick(timedelta(seconds=62))
    await _settle(e2e.hass)


async def _refresh(e2e: EndToEnd, freezer: FrozenDateTimeFactory) -> None:
    """One manual refresh past the 60-second breaker; returns when its poll ended."""
    freezer.tick(timedelta(seconds=62))
    hourly_before = len(e2e.backend.usage_requests("HOURLY"))
    await e2e.call("refresh", {"entry_id": e2e.entry.entry_id})
    coordinator = e2e.coordinator
    await _settle(
        e2e.hass,
        lambda: (
            len(e2e.backend.usage_requests("HOURLY")) >= hourly_before + 3
            and coordinator.sync_progress.status in ("complete", "failed")
        ),
        describe=lambda: coordinator.sync_progress,
    )


async def test_poll_repairs_an_aged_out_failure_during_publication_lag(e2e: EndToEnd, freezer: FrozenDateTimeFactory):
    """The panel and sensors follow a pending day, a verified retry, then the arrival of the remaining hours."""
    await _open_refresh_breaker(e2e, freezer)
    coord = e2e.coordinator
    store = coord.import_store
    # July 20 was recorded but a later correction failed. At midnight it falls outside the two-day window.
    old = HOURLY_DAYS[1]
    store.failed_local_dates.append(old.isoformat())
    last_success = coord.freshness.last_successful_update
    freezer.tick(timedelta(hours=13))
    before = len(e2e.backend.usage_requests("HOURLY"))
    subscription = MagicMock()
    subscription.subscriptions = {}
    websocket_sync_subscribe(e2e.hass, subscription, {"id": 7, "type": f"{DOMAIN}/sync/subscribe"})
    try:
        await coord.async_refresh()
        await _settle(e2e.hass)
        requests = e2e.backend.usage_requests("HOURLY")[before:]
        assert len(requests) == 4
        assert any(_start(r).startswith(old.isoformat()) for r in requests)
        (waiting,) = subscription.send_message.call_args.args[0]["event"]["entries"]
        assert waiting["pending_publication"] == "2026-07-22"
        assert waiting["failed_days"] == 0
        assert waiting["last_api_error"] is None
        assert last_success and datetime.fromisoformat(waiting["last_poll_at"]) > last_success
        assert coord.freshness.last_successful_update == last_success
        assert e2e.state("sensor", "failed_days").state == "0"
        assert old.isoformat() not in store.failed_local_dates
        assert "2026-07-22" not in store.completed_local_dates
        assert _as_rows(await _statistics(e2e.hass, _external("consumption"))) == _approx_rows(
            _cumulative(_expected_consumption_rows())
        )

        e2e.backend.published_end = _midnight(date(2026, 7, 23))
        await _refresh(e2e, freezer)
        (recovered,) = subscription.send_message.call_args.args[0]["event"]["entries"]
        assert recovered["pending_publication"] is None
        assert recovered["failed_days"] == 0
        assert recovered["last_api_error"] is None
        assert coord.freshness.last_successful_update > last_success
        assert "2026-07-22" in store.completed_local_dates
        expected = float(day_kwh(date(2026, 7, 22)))
        assert float(e2e.state("sensor", "yesterday_energy").state) == pytest.approx(expected)
    finally:
        subscription.subscriptions[7]()


async def test_account_changes_send_one_alert_each(e2e: EndToEnd, freezer: FrozenDateTimeFactory) -> None:
    """New bill, Auto Pay and program alerts: once each, none at install, none again after a reload."""
    hass, backend, entry = e2e.hass, e2e.backend, e2e.entry
    # The first sync took the baselines and sent nothing.
    assert e2e.alerts == []
    alert_state = e2e.coordinator.import_store.alert_state
    assert alert_state.account_baseline is not None
    assert alert_state.account_baseline["bill_date"] == "2026-07-13"
    assert alert_state.programs_baseline is not None
    assert alert_state.programs_baseline["time_of_day"] is False
    entity = _AlertsEntityLog(e2e)
    try:
        await _open_refresh_breaker(e2e, freezer)
        assert e2e.alerts == []

        # PGE closes a statement: one new_bill, and the amount due moves with it.
        backend.issue_bill(
            bill_date=date(2026, 7, 21),
            period_start=date(2026, 7, 6),
            period_end=date(2026, 7, 20),
            amount_due=150.25,
            due_date=date(2026, 8, 7),
            kwh=700,
        )
        await _refresh(e2e, freezer)
        assert _alert_types(e2e) == ["new_bill", "amount_due_changed"]
        new_bill, amount_due = e2e.alerts
        assert new_bill == {
            "alert_type": "new_bill",
            "entry_id": entry.entry_id,
            "account_key": ACCOUNT_KEY,
            "source": "billing",
            "bill_date": "2026-07-21",
            "period_start": "2026-07-06",
            "period_end": "2026-07-20",
            "amount": 150.25,
            "kwh": 700,
            "due_date": "2026-08-07",
        }
        assert amount_due == {
            "alert_type": "amount_due_changed",
            "entry_id": entry.entry_id,
            "account_key": ACCOUNT_KEY,
            "source": "billing",
            "amount_due": 150.25,
            "previous_amount_due": 300.13,
            "due_date": "2026-08-07",
            "previous_due_date": "2026-07-30",
            "cause": "new_bill",
        }

        # Auto Pay off and Time of Day on in the same sync: Auto Pay at once,
        # the program flip only when the next sync shows it again.
        backend.autopay_enrolled = False
        backend.time_of_day_enrolled = True
        await _refresh(e2e, freezer)
        assert _alert_types(e2e)[2:] == ["autopay_changed"]
        assert e2e.alerts[2]["enrolled"] is False
        assert e2e.alerts[2]["previous"] is True
        assert e2e.coordinator.import_store.alert_state.program_candidates == {"time_of_day": True}

        await _refresh(e2e, freezer)
        assert _alert_types(e2e)[3:] == ["program_enrollment_changed"]
        assert {key: e2e.alerts[3][key] for key in ("program", "enrolled", "previous", "source")} == {
            "program": "time_of_day",
            "enrolled": True,
            "previous": False,
            "source": "billing",
        }
        # A sync with nothing new sends nothing.
        await _refresh(e2e, freezer)
        assert len(e2e.alerts) == 4

        # The Alerts entity showed the same alerts, without entry_id.
        assert entity.types == _alert_types(e2e)
        for (_alert_type, attributes), payload in zip(entity.alerts, e2e.alerts, strict=True):
            assert "entry_id" not in attributes
            expected = {k: v for k, v in payload.items() if k not in ("entry_id", "alert_type")}
            assert {k: attributes[k] for k in expected} == expected

        # No identifier, email or server text in any payload.
        text = json_dumps(e2e.alerts)
        for secret in (ACCOUNT_ID, EMAIL, "<REDACTED>", "SYNTHETIC_"):
            assert secret not in text, secret

        # Reload, then refresh: the stored state holds, nothing is sent again.
        stored = e2e.coordinator.import_store.alert_state.to_dict()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        assert e2e.coordinator.import_store.alert_state.to_dict() == stored
        await _refresh(e2e, freezer)
        assert len(e2e.alerts) == 4
        assert len(entity.alerts) == 4
        assert e2e.state("event", "alerts").attributes["event_type"] == "program_enrollment_changed"
    finally:
        entity.unsub()
    await async_wait_recording_done(hass)


async def test_three_failed_polls_send_sync_failed_once(e2e: EndToEnd, freezer: FrozenDateTimeFactory) -> None:
    """Usage answers HTTP 500: the third failed poll sends sync_failed, a good poll sync_recovered."""
    hass, backend = e2e.hass, e2e.backend
    entity = _AlertsEntityLog(e2e)
    try:
        await _open_refresh_breaker(e2e, freezer)
        backend.usage_error_status = 500
        for failed_polls in (1, 2):
            await _refresh(e2e, freezer)
            assert e2e.alerts == [], failed_polls
            problem = e2e.state("binary_sensor", "sync_problem")
            assert problem.state == "off"
            assert problem.attributes["usage_failed_polls"] == failed_polls
            assert problem.attributes["usage_reason"] == "api"

        await _refresh(e2e, freezer)
        assert _alert_types(e2e) == ["sync_failed"]
        (failed,) = e2e.alerts
        assert {key: failed[key] for key in ("entry_id", "account_key", "source", "reason", "failed_polls")} == {
            "entry_id": e2e.entry.entry_id,
            "account_key": ACCOUNT_KEY,
            "source": "poll",
            "reason": "api",
            "failed_polls": 3,
        }
        # The streak began at the first failed poll; the set-up sync was the last success.
        since = datetime.fromisoformat(failed["since"])
        last_success = datetime.fromisoformat(failed["last_success"])
        assert NOW <= last_success < since <= dt_util.utcnow()
        problem = e2e.state("binary_sensor", "sync_problem")
        assert problem.state == "on"
        assert problem.attributes["reasons"] == ["usage_sync"]
        assert problem.attributes["usage_failing_since"] == failed["since"]
        assert e2e.state("binary_sensor", "reauth_required").state == "off"
        # Every correction day failed.
        assert e2e.state("sensor", "failed_days").attributes["dates"] == ["2026-07-20", "2026-07-21", "2026-07-22"]
        # A fourth failed poll sends nothing more.
        await _refresh(e2e, freezer)
        assert _alert_types(e2e) == ["sync_failed"]

        backend.usage_error_status = None
        await _refresh(e2e, freezer)
        assert _alert_types(e2e) == ["sync_failed", "sync_recovered"]
        recovered = e2e.alerts[1]
        assert recovered["since"] == failed["since"]
        assert recovered["failed_polls"] == 4
        assert recovered["source"] == "poll"
        assert e2e.state("binary_sensor", "sync_problem").state == "off"
        # The closed days completed again. Today, still being published, stays
        # on the list from its failed fetch until a later poll completes it.
        assert e2e.state("sensor", "failed_days").attributes["dates"] == ["2026-07-22"]
        assert entity.types == _alert_types(e2e)
    finally:
        entity.unsub()
    # Each failed poll logs the soft-fail ERROR (retained data kept).
    e2e.expected_errors.extend(["PGE poll failed (API error on 2026-07-20: "] * 4)
    await async_wait_recording_done(hass)


def _reauth_flows(hass: HomeAssistant) -> list[Any]:
    return [f for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN) if f["context"]["source"] == "reauth"]


async def test_background_sms_challenge_fails_closed_until_the_user_signs_in(
    e2e: EndToEnd, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """PGE turns on SMS MFA for a password entry (fork pull request 227).

    The poll's password login meets the challenge: one text, no second Cognito
    call, one reauth flow and one WARNING. Later polls renew with the refresh
    credential, never the password. Signing in again with the code moves the
    entry to the device-bound session and removes the password.
    """
    hass, backend, entry = e2e.hass, e2e.backend, e2e.entry
    coordinator = e2e.coordinator
    await _open_refresh_breaker(e2e, freezer)
    assert entry.data["password"] == PASSWORD
    backend.sms_code = SMS_CODE

    def _cognito_since(count: int) -> list[RecordedRequest]:
        return [r for r in backend.requests[count:] if r.url.host == COGNITO_HOST]

    def _warnings() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and "asked for a verification code" in r.getMessage()
        ]

    # The first poll after PGE turned MFA on.
    freezer.tick(timedelta(seconds=62))
    before = len(backend.requests)
    hourly_before = len(backend.usage_requests("HOURLY"))
    e2e.expected_errors.append("PGE poll failed (Authentication failed: ")
    await e2e.call("refresh", {"entry_id": entry.entry_id})
    await _settle(
        hass, lambda: coordinator.sync_progress.status == "failed", describe=lambda: coordinator.sync_progress
    )
    (login,) = _cognito_since(before)
    assert login.json["AuthFlow"] == "USER_PASSWORD_AUTH"
    assert backend.sms_sent == 1
    assert len(backend.usage_requests("HOURLY")) == hourly_before
    assert entry.data[CONF_PASSWORD_MFA_REQUIRED] is True
    assert entry.data["password"] == PASSWORD
    assert len(_reauth_flows(hass)) == 1
    assert len(_warnings()) == 1
    assert e2e.state("binary_sensor", "reauth_required").state == "on"
    assert _alert_types(e2e) == ["auth_failed"]
    assert await _statistics(hass, _external("consumption")), "retained history must stay"

    # Later polls: the refresh credential only, so no text and no new prompt.
    for _ in range(2):
        before = len(backend.requests)
        await _refresh(e2e, freezer)
        assert [r.json["AuthFlow"] for r in _cognito_since(before)] == ["REFRESH_TOKEN_AUTH"]
        assert backend.sms_sent == 1
        assert coordinator.sync_progress.status == "complete"
    assert backend.password_logins == 2  # set-up's sync and the poll that met the challenge
    assert len(_reauth_flows(hass)) == 1
    assert len(_warnings()) == 1
    assert _alert_types(e2e) == ["auth_failed"]

    # The user signs in again: password, then the texted code.
    (flow,) = _reauth_flows(hass)
    before = len(backend.requests)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"email": EMAIL, "password": PASSWORD})
    assert result["step_id"] == "sms_code"
    assert backend.sms_sent == 2
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"code": SMS_CODE})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await _settle(hass)
    assert [r.headers["X-Amz-Target"].removeprefix(COGNITO_TARGET) for r in _cognito_since(before)] == [
        "InitiateAuth",
        "RespondToAuthChallenge",
        "RespondToAuthChallenge",
        "ConfirmDevice",
    ]
    assert "password" not in entry.data
    assert entry.data[CONF_DEVICE_KEY] == COGNITO_DEVICE_KEY
    assert entry.data[CONF_PASSWORD_MFA_REQUIRED] is False
    assert entry.data[CONF_PASSWORD_REJECTED] is False
    assert _reauth_flows(hass) == []

    # The next poll reuses the bearer the sign-in got: no login at all.
    before = len(backend.requests)
    await _refresh(e2e, freezer)
    assert _cognito_since(before) == []
    assert coordinator.sync_progress.status == "complete"
    assert e2e.state("binary_sensor", "reauth_required").state == "off"
    assert backend.password_logins == 2
    await async_wait_recording_done(hass)
