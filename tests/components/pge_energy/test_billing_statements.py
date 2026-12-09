"""Statement periods for the panel's Last cycle preset (fork issue 189).

The billing sync records each statement's start and end in the import Store
(``billing_statements``); the websocket account payload hands them to the
panel, which takes the statement before the current one as Last cycle.
"""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import store as store_mod
from custom_components.pge_energy.billing_api import PGEBillingApiClient
from custom_components.pge_energy.billing_models import (
    AccountSnapshot,
    BillDetails,
    BillingFreshness,
    EnergyTrackerEstimates,
    LedgerEvent,
    LedgerEventType,
    ProgramsSnapshot,
)
from custom_components.pge_energy.billing_statements import (
    STATEMENT_HISTORY_LIMIT,
    PreviousStatementScan,
    is_earlier_statement,
    previous_statement_known,
    record_statement_from_snapshot,
    record_statement_period,
    record_statements_from_ledger,
    statement_periods_payload,
)
from custom_components.pge_energy.billing_sync import async_run_billing_sync
from custom_components.pge_energy.const import CONF_ACCOUNT_ID, CONF_ACCOUNT_KEY, CONF_INCLUDE_BILLING, DOMAIN
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.exceptions import PGEConnectionError, PGEGraphQLError
from custom_components.pge_energy.store import ImportStoreData, async_load_import_state, async_save_import_state
from custom_components.pge_energy.websocket import _sync_payload, websocket_accounts
from tests.loaded_entries import add_loaded_entry

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "billing"
PACIFIC = ZoneInfo("America/Los_Angeles")


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


def _midnight(ymd: str) -> datetime:
    """UTC instant of Pacific midnight on ``ymd``."""
    year, month, day = (int(part) for part in ymd.split("-"))
    return datetime(year, month, day, tzinfo=PACIFIC).astimezone(UTC)


def _period(start: str, end: str) -> dict[str, str]:
    return {"start": _midnight(start).isoformat(), "end": _midnight(end).isoformat()}


def _bill(start: str, end: str, *, amount: float = 100.0) -> LedgerEvent:
    return LedgerEvent(
        event_type=LedgerEventType.BILL,
        date=_midnight(end),
        amount_due=amount,
        period_start=_midnight(start),
        period_end=_midnight(end),
    )


# Every BILL row of tests/fixtures/billing/payment_history_page.json, newest first.
FIXTURE_STATEMENTS = [
    _period("2026-06-04", "2026-07-06"),
    _period("2026-05-05", "2026-06-04"),
    _period("2026-04-15", "2026-05-05"),
    _period("2026-03-06", "2026-04-06"),
    _period("2026-02-05", "2026-03-06"),
    _period("2026-01-06", "2026-02-05"),
    _period("2025-12-04", "2026-01-06"),
    _period("2025-11-03", "2025-12-04"),
]


# -- Recording ------------------------------------------------------------


def test_record_keeps_newest_start_first_and_replaces_a_corrected_end():
    store = ImportStoreData(account_key="k")
    assert record_statement_period(store, _midnight("2026-05-05"), _midnight("2026-06-04")) is True
    assert record_statement_period(store, _midnight("2026-06-04"), _midnight("2026-07-06")) is True
    assert store.billing_statements == [_period("2026-06-04", "2026-07-06"), _period("2026-05-05", "2026-06-04")]
    # The same dates again change nothing.
    assert record_statement_period(store, _midnight("2026-06-04"), _midnight("2026-07-06")) is False
    # A corrected statement with the same start replaces the end, not a second entry.
    assert record_statement_period(store, _midnight("2026-06-04"), _midnight("2026-07-07")) is True
    assert store.billing_statements == [_period("2026-06-04", "2026-07-07"), _period("2026-05-05", "2026-06-04")]


def test_record_keeps_only_the_newest_statements():
    store = ImportStoreData(account_key="k")
    for year in (2025, 2026):
        for month in range(1, 13):
            start = datetime(year, month, 1, 8, tzinfo=UTC)
            record_statement_period(store, start, start.replace(day=20))
    assert len(store.billing_statements) == STATEMENT_HISTORY_LIMIT
    assert store.billing_statements[0]["start"] == datetime(2026, 12, 1, 8, tzinfo=UTC).isoformat()
    assert store.billing_statements[-1]["start"] == datetime(2025, 12, 1, 8, tzinfo=UTC).isoformat()


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (None, datetime(2026, 6, 4, 7, tzinfo=UTC)),
        (datetime(2026, 5, 5, 7, tzinfo=UTC), None),
        (datetime(2026, 5, 5, 7), datetime(2026, 6, 4, 7)),  # no time zone
        (datetime(2026, 6, 4, 7, tzinfo=UTC), datetime(2026, 6, 4, 7, tzinfo=UTC)),  # empty
        (datetime(2026, 6, 4, 7, tzinfo=UTC), datetime(2026, 5, 5, 7, tzinfo=UTC)),  # reversed
    ],
)
def test_record_refuses_a_period_without_two_ordered_aware_dates(start, end):
    store = ImportStoreData(account_key="k")
    assert record_statement_period(store, start, end) is False
    assert store.billing_statements == []


def test_ledger_records_bill_rows_only_and_a_zero_dollar_statement_counts():
    store = ImportStoreData(account_key="k")
    payment = LedgerEvent(
        event_type=LedgerEventType.PAYMENT,
        date=_midnight("2026-06-30"),
        amount_paid=293.01,
        period_start=_midnight("2026-06-10"),
        period_end=_midnight("2026-06-20"),
    )
    no_dates = LedgerEvent(event_type=LedgerEventType.BILL, date=_midnight("2026-04-01"), amount_due=5.0)
    zero = _bill("2026-05-05", "2026-06-04", amount=0.0)
    assert record_statements_from_ledger(store, [payment, no_dates, zero]) is True
    assert store.billing_statements == [_period("2026-05-05", "2026-06-04")]


def test_snapshot_without_a_bill_records_nothing():
    store = ImportStoreData(account_key="k")
    assert record_statement_from_snapshot(store, None) is False
    assert record_statement_from_snapshot(store, AccountSnapshot(account_number="1")) is False
    assert store.billing_statements == []


def test_a_store_without_the_field_or_with_bad_entries_loads():
    raw = ImportStoreData(account_key="k").to_dict()
    del raw["billing_statements"]
    assert ImportStoreData.from_dict(raw).billing_statements == []
    raw["billing_statements"] = [
        "junk",
        {"start": "2026-06-04T07:00:00+00:00"},
        {"start": "2026-06-04T07:00:00", "end": "2026-07-06T07:00:00"},  # naive
        {"start": "2026-07-06T07:00:00+00:00", "end": "2026-06-04T07:00:00+00:00"},  # reversed
        {"start": "not a date", "end": "2026-07-06T07:00:00+00:00"},
        _period("2026-05-05", "2026-06-04"),
        _period("2026-06-04", "2026-07-06"),
    ]
    assert ImportStoreData.from_dict(raw).billing_statements == [
        _period("2026-06-04", "2026-07-06"),
        _period("2026-05-05", "2026-06-04"),
    ]
    raw["billing_statements"] = {"not": "a list"}
    assert ImportStoreData.from_dict(raw).billing_statements == []


# -- The billing sync ------------------------------------------------------


def _sync_coordinator(*, include_billing: bool = True) -> MagicMock:
    coord = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.options = {CONF_INCLUDE_BILLING: include_billing}
    entry.data = {}
    coord.entry = entry
    coord.account_key = "keykeykeykeykeyk"
    coord.account_id = "0000000000"
    auth = MagicMock()
    auth.ensure_valid_token = AsyncMock(return_value="tok")
    auth.force_renew = AsyncMock(return_value="tok2")
    auth.encrypted_account_number = "enc-a"
    auth.encrypted_person_id = "enc-p"
    auth.encrypted_premise_id = "enc-prem"
    auth.encrypted_sa_id = "enc-sa"
    coord.auth_manager = auth
    coord.import_store = ImportStoreData(account_key="keykeykeykeykeyk")
    coord.async_save_store = AsyncMock(return_value=True)
    coord.sync_job_in_progress = False
    coord.billing_freshness = BillingFreshness()
    coord.account_snapshot = None
    coord.programs_snapshot = None
    coord.tracker_estimates = None
    coord.net_metering_snapshot = None
    coord.rate_compare_snapshot = None
    coord.lifetime_return_kwh = None
    # Alert calls (fork issue 202) are covered in test_alert_billing_wiring.py.
    coord.alerts = MagicMock()
    coord.alerts.async_flush = AsyncMock()
    return coord


def _bill_row(start: str, end: str, *, date: str | None = None) -> dict[str, Any]:
    """A payment-history ``Bill`` row as PGE sends it (dates as UTC ISO)."""
    return {
        "date": f"{date or end}T07:00:00.000Z",
        "amountPaid": 0,
        "type": "Bill",
        "amountDue": 100.0,
        "kwh": 500,
        "billingPeriodStartDate": _midnight(start).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "billingPeriodEndDate": _midnight(end).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "encryptedBillId": "<REDACTED>",
    }


def _fixture_client(
    coord: MagicMock,
    *,
    ledger_rows: int | None = None,
    rows: list[dict[str, Any]] | None = None,
    current: tuple[str, str] | None = None,
    report_total: bool = True,
    raw_total: Any = None,
) -> PGEBillingApiClient:
    """A real billing client whose GraphQL answers come from the billing fixtures.

    ``rows`` replaces the payment-history rows (newest first) and ``current``
    the snapshot bill's start and end. ``raw_total`` replaces the value sent as
    ``totalDetailsRecords``.
    """
    client = PGEBillingApiClient(MagicMock(), coord.auth_manager)

    async def _graphql(_query: str, variables: dict[str, Any], _op: str) -> dict[str, Any]:
        if "php" not in variables:
            detail = copy.deepcopy(_load("get_account_detail_list.json"))
            if current is not None:
                bill = detail["getAccountDetailList"]["accounts"][0]["billInfo"]["billDetails"]
                bill["billingPeriodStartDate"] = _midnight(current[0]).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                bill["billingPeriodEndDate"] = _midnight(current[1]).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            return detail
        page = copy.deepcopy(_load("payment_history_page.json"))
        history = page["getAccountDetailList"]["accounts"][0]["paymentHistory"]
        all_rows = copy.deepcopy(rows) if rows is not None else history["paymentHistoryDetails"]
        rows_now = all_rows[:ledger_rows]
        paging = variables["php"]["pagingParams"]
        history["totalDetailsRecords"] = len(rows_now)
        if not report_total:
            del history["totalDetailsRecords"]
        elif raw_total is not None:
            history["totalDetailsRecords"] = raw_total
        history["paymentHistoryDetails"] = rows_now[paging["offset"] : paging["offset"] + paging["limit"]]
        return page

    client._post_graphql = AsyncMock(side_effect=_graphql)
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_energy_tracker_estimates = AsyncMock(return_value=EnergyTrackerEstimates())
    client.get_rate_compare = AsyncMock(side_effect=PGEGraphQLError("not applicable"))
    return client


async def _run_sync(coord: MagicMock, client: PGEBillingApiClient | MagicMock, **kwargs: int) -> None:
    with (
        patch("custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession"),
        patch("custom_components.pge_energy.billing_sync.PGEBillingApiClient", return_value=client),
        patch("custom_components.pge_energy.billing_sync.async_import_billing_snapshot", new=AsyncMock()),
        patch("custom_components.pge_energy.billing_sync.async_import_ledger_events", new=AsyncMock()),
        patch("custom_components.pge_energy.billing_sync.async_wait_recorder_queue", new=AsyncMock(return_value=True)),
        patch("custom_components.pge_energy.billing_sync.async_import_programs_metrics", new=AsyncMock()),
        patch(
            "custom_components.pge_energy.billing_sync.async_refresh_billing_lifetime_totals",
            new=AsyncMock(return_value=(None, None)),
        ),
    ):
        await async_run_billing_sync(MagicMock(spec=HomeAssistant), coord, **kwargs)


@pytest.mark.asyncio
async def test_billing_sync_records_every_statement_of_the_fixtures():
    coord = _sync_coordinator()
    await _run_sync(coord, _fixture_client(coord))
    assert coord.billing_freshness.last_error is None
    assert coord.import_store.billing_statements == FIXTURE_STATEMENTS
    # The current statement (bill sensors) and the one before it.
    assert coord.account_snapshot.bill.period_start == _midnight("2026-06-04")
    assert coord.import_store.billing_statements[1] == _period("2026-05-05", "2026-06-04")
    coord.async_save_store.assert_awaited()


@pytest.mark.asyncio
async def test_billing_sync_with_one_statement_records_only_the_current_one():
    coord = _sync_coordinator()
    # The ledger holds the current bill and a payment, nothing older.
    await _run_sync(coord, _fixture_client(coord, ledger_rows=2))
    assert coord.import_store.billing_statements == [_period("2026-06-04", "2026-07-06")]


@pytest.mark.asyncio
async def test_a_failed_billing_sync_keeps_the_recorded_statements():
    coord = _sync_coordinator()
    coord.import_store.billing_statements = list(FIXTURE_STATEMENTS[:2])
    client = MagicMock()
    client.get_account_detail = AsyncMock(side_effect=PGEConnectionError("PGE unreachable"))
    await _run_sync(coord, client)
    assert coord.billing_freshness.last_error
    assert coord.import_store.billing_statements == FIXTURE_STATEMENTS[:2]


@pytest.mark.asyncio
async def test_billing_off_records_no_statement():
    coord = _sync_coordinator(include_billing=False)
    client = _fixture_client(coord)
    await _run_sync(coord, client)
    client._post_graphql.assert_not_awaited()
    assert coord.import_store.billing_statements == []


# -- Payload and restart ---------------------------------------------------


def _spec_hass() -> MagicMock:
    hass = MagicMock(spec=HomeAssistant)
    hass.data = {}
    hass.config_entries = MagicMock()
    return hass


def _payload_coordinator(hass: MagicMock, *, include_billing: bool = True, client: Any = None) -> PGECoordinator:
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.title = "PGE 123"
    entry.data = {CONF_ACCOUNT_ID: "1234567890", CONF_ACCOUNT_KEY: "abcdabcdabcdabcd"}
    entry.options = {CONF_INCLUDE_BILLING: include_billing}
    auth = MagicMock()
    auth.account_key = "abcdabcdabcdabcd"
    auth.token_expires_at = None
    return PGECoordinator(hass, entry, auth, client if client is not None else MagicMock())


def _account_payload(hass: MagicMock, coord: PGECoordinator) -> dict[str, Any]:
    add_loaded_entry(hass, coord)
    connection = MagicMock()
    with (
        patch(
            "custom_components.pge_energy.device_lookup.dr.async_get",
            return_value=MagicMock(async_get_device_by_identifier=MagicMock(return_value=None)),
        ),
        patch(
            "custom_components.pge_energy.websocket.er.async_get",
            return_value=MagicMock(async_get_entity_id=MagicMock(return_value=None)),
        ),
    ):
        websocket_accounts(hass, connection, {"id": 1, "type": f"{DOMAIN}/accounts"})
    _msg_id, payload = connection.send_result.call_args.args
    return payload["accounts"][0]


class _JsonStore:
    """The HA Store as JSON on disk, for a save and a load across a restart."""

    def __init__(self) -> None:
        self.hass = None
        self.text: str | None = None

    async def async_save(self, payload: dict[str, Any]) -> None:
        self.text = json.dumps(payload)

    async def async_load(self) -> dict[str, Any] | None:
        return json.loads(self.text) if self.text is not None else None


class _SaveHass:
    is_stopping = False

    def async_create_background_task(self, target, *, name=None, eager_start=False):  # noqa: ARG002
        return asyncio.get_running_loop().create_task(target)


@pytest.mark.asyncio
async def test_statements_survive_a_restart_and_reach_the_payload_without_pge():
    disk = _JsonStore()
    with patch.object(store_mod, "_store_for_entry", return_value=disk):
        data = ImportStoreData(account_key="abcdabcdabcdabcd", billing_statements=list(FIXTURE_STATEMENTS[:3]))
        await async_save_import_state(_SaveHass(), "entry1", data, critical=True)
        store_mod._SAVE_STATES.clear()
        # Restart: a new coordinator reads the Store. No PGE request is made.
        loaded = await async_load_import_state(_SaveHass(), "entry1")
    store_mod._SAVE_STATES.clear()
    store_mod._STORES.clear()
    hass = _spec_hass()
    client = MagicMock()
    coord = _payload_coordinator(hass, client=client)
    coord._import_store = loaded
    account = _account_payload(hass, coord)
    assert account["billing_statements"] == FIXTURE_STATEMENTS[:3]
    # Read from the Store: no PGE client call and no login.
    assert client.mock_calls == []
    assert coord.auth_manager.mock_calls == []
    assert statement_periods_payload(loaded) == FIXTURE_STATEMENTS[:3]


def test_payload_with_billing_off_has_no_statements():
    hass = _spec_hass()
    coord = _payload_coordinator(hass, include_billing=False)
    # Left over from when billing import was on.
    coord.import_store.billing_statements = list(FIXTURE_STATEMENTS[:2])
    assert _account_payload(hass, coord)["billing_statements"] == []


def test_payload_with_one_statement_and_with_none():
    hass = _spec_hass()
    coord = _payload_coordinator(hass)
    assert _account_payload(hass, coord)["billing_statements"] == []
    record_statement_from_snapshot(
        coord.import_store,
        AccountSnapshot(
            account_number="1234567890",
            bill=BillDetails(period_start=_midnight("2026-06-04"), period_end=_midnight("2026-07-06")),
        ),
    )
    hass = _spec_hass()
    account = _account_payload(hass, coord)
    assert account["billing_statements"] == [_period("2026-06-04", "2026-07-06")]
    # Dates only: no amount, bill id or account number in the new field.
    assert set(account["billing_statements"][0]) == {"start", "end"}


# -- Precedence for one start (review item 3) ------------------------------


def test_rows_in_ledger_order_keep_the_row_nearest_the_top():
    """Newest first, as PGE serves the history: the top row's end is kept."""
    store = ImportStoreData(account_key="k")
    reissued = _bill("2026-05-05", "2026-06-05")  # listed first: nearer the top
    original = _bill("2026-05-05", "2026-06-04")
    assert record_statements_from_ledger(store, [reissued, original]) is True
    assert store.billing_statements == [_period("2026-05-05", "2026-06-05")]


def test_settled_starts_are_not_overwritten_by_later_pages():
    store = ImportStoreData(account_key="k")
    settled: set[datetime] = set()
    record_statements_from_ledger(store, [_bill("2026-05-05", "2026-06-05")], settled)
    # The next page of the same walk re-reads an older row with the same start.
    assert record_statements_from_ledger(store, [_bill("2026-05-05", "2026-06-04")], settled) is False
    assert store.billing_statements == [_period("2026-05-05", "2026-06-05")]


@pytest.mark.asyncio
async def test_the_snapshot_bill_wins_over_a_ledger_row_with_the_same_start():
    coord = _sync_coordinator()
    rows = [_bill_row("2026-06-04", "2026-07-05"), *_load_rows()[1:]]  # the snapshot says 07-06
    await _run_sync(coord, _fixture_client(coord, rows=rows))
    assert coord.import_store.billing_statements[0] == _period("2026-06-04", "2026-07-06")


@pytest.mark.asyncio
async def test_a_same_start_pair_split_across_two_pages_keeps_the_top_row():
    coord = _sync_coordinator()
    rows = [
        _bill_row("2026-06-04", "2026-07-06", date="2026-07-13"),
        _bill_row("2026-05-05", "2026-06-05", date="2026-06-10"),  # re-issued, last row of page 0
        _bill_row("2026-05-05", "2026-06-04", date="2026-06-04"),  # original, first row of page 1
        _bill_row("2026-04-15", "2026-05-05", date="2026-05-05"),
    ]
    await _run_sync(coord, _fixture_client(coord, rows=rows), page_limit=2)
    assert coord.import_store.billing_statements[:2] == [
        _period("2026-06-04", "2026-07-06"),
        _period("2026-05-05", "2026-06-05"),
    ]


@pytest.mark.asyncio
async def test_the_snapshot_is_recorded_when_the_walk_fails():
    coord = _sync_coordinator()
    # Recorded earlier from a ledger row with another end.
    coord.import_store.billing_statements = [_period("2026-06-04", "2026-07-05")]
    client = _fixture_client(coord)
    client.fetch_payment_history_page = AsyncMock(side_effect=PGEGraphQLError("history down"))
    await _run_sync(coord, client)
    assert coord.billing_freshness.last_error
    assert coord.import_store.billing_statements == [_period("2026-06-04", "2026-07-06")]


def _load_rows() -> list[dict[str, Any]]:
    page = _load("payment_history_page.json")
    return list(page["getAccountDetailList"]["accounts"][0]["paymentHistory"]["paymentHistoryDetails"])


# -- Whether the previous statement is known (review item 1) -----------------


def test_is_earlier_statement():
    current = _midnight("2026-06-04")
    assert is_earlier_statement(_midnight("2026-05-05"), _midnight("2026-06-04"), current)
    # The same date written at UTC midnight is not earlier.
    utc = datetime(2026, 6, 4, tzinfo=UTC)
    assert not is_earlier_statement(utc, datetime(2026, 7, 6, tzinfo=UTC), current)
    # A version of the current statement that starts a day earlier lies mostly after the current start.
    assert not is_earlier_statement(current - timedelta(days=1), _midnight("2026-07-06"), current)
    # A one-day overlap and a short earlier statement still count.
    assert is_earlier_statement(_midnight("2026-05-05"), _midnight("2026-06-05"), current)
    assert is_earlier_statement(_midnight("2026-05-29"), _midnight("2026-06-04"), current)


@pytest.mark.asyncio
async def test_a_first_walk_from_the_top_knows_the_previous_statement():
    coord = _sync_coordinator()
    await _run_sync(coord, _fixture_client(coord))
    assert coord.import_store.billing_statements_known_for == _midnight("2026-06-04").isoformat()
    assert previous_statement_known(coord.import_store, coord.account_snapshot) is True


@pytest.mark.asyncio
async def test_a_new_account_with_no_earlier_statement_is_known():
    coord = _sync_coordinator()
    # The ledger holds the current bill and a payment: the walk reaches the end.
    await _run_sync(coord, _fixture_client(coord, ledger_rows=2))
    assert coord.import_store.billing_statements == [_period("2026-06-04", "2026-07-06")]
    assert previous_statement_known(coord.import_store, coord.account_snapshot) is True


def _older_store(**fields: Any) -> ImportStoreData:
    """An import Store written before fork issue 189 (no statement fields)."""
    raw = ImportStoreData(account_key="keykeykeykeykeyk").to_dict()
    del raw["billing_statements"]
    del raw["billing_statements_known_for"]
    raw.update(fields)
    return ImportStoreData.from_dict(raw)


@pytest.mark.asyncio
async def test_an_upgraded_install_with_a_complete_walk_learns_the_previous_statement_in_one_sync():
    coord = _sync_coordinator()
    coord.import_store = _older_store(
        billing_history_complete=True, billing_history_offset=15, billing_history_total=15
    )
    assert coord.import_store.billing_statements_known_for is None
    await _run_sync(coord, _fixture_client(coord))
    # Only the newest page is refreshed, and it holds the previous statement.
    assert coord.import_store.billing_statements[:2] == FIXTURE_STATEMENTS[:2]
    assert previous_statement_known(coord.import_store, coord.account_snapshot) is True


@pytest.mark.asyncio
async def test_an_upgraded_install_with_a_walk_deep_in_the_history_waits_for_the_top():
    coord = _sync_coordinator()
    coord.import_store = _older_store(billing_history_complete=False, billing_history_offset=6)
    await _run_sync(coord, _fixture_client(coord))
    store = coord.import_store
    # The walk resumed at offset 6 and finished: the previous statement (row 2) was never read.
    assert store.billing_history_complete is True
    assert _period("2026-05-05", "2026-06-04") not in store.billing_statements
    assert previous_statement_known(store, coord.account_snapshot) is False
    # The next sync refreshes the newest page.
    await _run_sync(coord, _fixture_client(coord))
    assert store.billing_statements[:2] == FIXTURE_STATEMENTS[:2]
    assert previous_statement_known(store, coord.account_snapshot) is True


@pytest.mark.asyncio
async def test_a_newest_page_without_an_earlier_bill_does_not_make_it_known():
    coord = _sync_coordinator()
    coord.import_store.billing_history_complete = True
    # The refresh reads two rows: the current bill and a payment; more follow.
    await _run_sync(coord, _fixture_client(coord), page_limit=2)
    assert previous_statement_known(coord.import_store, coord.account_snapshot) is False


@pytest.mark.asyncio
async def test_a_new_current_statement_is_known_after_the_same_sync_and_never_flaps():
    coord = _sync_coordinator()
    await _run_sync(coord, _fixture_client(coord))
    assert previous_statement_known(coord.import_store, coord.account_snapshot) is True
    # PGE issues the next statement: the same sync reads it and the newest page.
    rows = [_bill_row("2026-07-06", "2026-08-05"), *_load_rows()]
    for _ in range(2):
        await _run_sync(coord, _fixture_client(coord, rows=rows, current=("2026-07-06", "2026-08-05")))
        assert coord.import_store.billing_statements[:2] == [
            _period("2026-07-06", "2026-08-05"),
            _period("2026-06-04", "2026-07-06"),
        ]
        assert previous_statement_known(coord.import_store, coord.account_snapshot) is True


@pytest.mark.asyncio
async def test_a_new_current_statement_with_the_walk_deep_in_the_history_is_not_known():
    coord = _sync_coordinator()
    coord.import_store.billing_statements_known_for = _midnight("2026-05-05").isoformat()
    coord.import_store.billing_history_offset = 6
    await _run_sync(coord, _fixture_client(coord))
    assert previous_statement_known(coord.import_store, coord.account_snapshot) is False


@pytest.mark.asyncio
async def test_the_empty_page_rule_does_not_make_it_known():
    coord = _sync_coordinator()
    coord.import_store.billing_history_empty_runs = 2  # the third empty run gives up
    client = _fixture_client(coord, rows=[])
    real = client._post_graphql.side_effect

    async def _overstated(query: str, variables: dict[str, Any], op: str) -> dict[str, Any]:
        page = await real(query, variables, op)
        if "php" in variables:
            page["getAccountDetailList"]["accounts"][0]["paymentHistory"]["totalDetailsRecords"] = 9
        return page

    client._post_graphql = AsyncMock(side_effect=_overstated)
    await _run_sync(coord, client)
    assert coord.import_store.billing_history_complete is True
    assert previous_statement_known(coord.import_store, coord.account_snapshot) is False


def test_payload_flag_follows_the_store_and_billing():
    hass = _spec_hass()
    coord = _payload_coordinator(hass)
    snapshot = AccountSnapshot(
        account_number="1234567890",
        bill=BillDetails(period_start=_midnight("2026-06-04"), period_end=_midnight("2026-07-06")),
    )
    coord.account_snapshot = snapshot
    assert _account_payload(hass, coord)["previous_statement_known"] is False
    coord.import_store.billing_statements_known_for = _midnight("2026-06-04").isoformat()
    hass = _spec_hass()
    assert _account_payload(hass, coord)["previous_statement_known"] is True
    # Billing turned off: no statements and nothing known.
    hass = _spec_hass()
    coord_off = _payload_coordinator(hass, include_billing=False)
    coord_off.account_snapshot = snapshot
    coord_off.import_store.billing_statements_known_for = _midnight("2026-06-04").isoformat()
    assert _account_payload(hass, coord_off)["previous_statement_known"] is False


def test_the_known_marker_survives_a_store_round_trip_and_an_older_store_loads_none():
    store = ImportStoreData(account_key="k", billing_statements_known_for=_midnight("2026-06-04").isoformat())
    assert ImportStoreData.from_dict(store.to_dict()).billing_statements_known_for == store.billing_statements_known_for
    assert _older_store().billing_statements_known_for is None
    raw = store.to_dict()
    raw["billing_statements_known_for"] = 12
    assert ImportStoreData.from_dict(raw).billing_statements_known_for is None


# -- Round 3: what decides the flag (review items 1 to 3) ---------------------


def _payment_row(date: str) -> dict[str, Any]:
    return {
        "date": f"{date}T07:00:00.000Z",
        "amountPaid": 10.0,
        "type": "Payment",
        "amountDue": 0,
        "kwh": 0,
        "billingPeriodStartDate": "",
        "billingPeriodEndDate": "",
        "encryptedBillId": "<REDACTED>",
    }


def _dateless_row(date: str, kind: str = "Adjustment") -> dict[str, Any]:
    """A row PGE does not type as a payment, so it parses as a BILL, with no period dates."""
    return {**_payment_row(date), "type": kind, "amountPaid": 0, "amountDue": 5.0}


async def _known_after(rows: list[dict[str, Any]], **kwargs: Any) -> tuple[bool, ImportStoreData]:
    coord = _sync_coordinator()
    page_limit = kwargs.pop("page_limit", 15)
    client = _fixture_client(coord, rows=rows, current=("2026-06-04", "2026-07-06"), **kwargs)
    await _run_sync(coord, client, page_limit=page_limit)
    return previous_statement_known(coord.import_store, coord.account_snapshot), coord.import_store


@pytest.mark.asyncio
async def test_a_dateless_bill_row_below_the_current_one_decides_not_known():
    """Probe P1: an older statement below a dateless BILL row must not count as the previous one."""
    known, store = await _known_after(
        [
            _bill_row("2026-06-04", "2026-07-06"),
            _payment_row("2026-06-30"),
            _dateless_row("2026-06-04", kind="Bill"),
            _payment_row("2026-06-01"),
            _bill_row("2026-04-05", "2026-05-05"),
        ]
    )
    assert known is False
    # The list still records what it read; the panel's gap rule decides.
    assert store.billing_statements == [_period("2026-06-04", "2026-07-06"), _period("2026-04-05", "2026-05-05")]


@pytest.mark.asyncio
async def test_a_dateless_bill_row_above_the_current_one_decides_not_known():
    known, _store = await _known_after(
        [
            _dateless_row("2026-07-20"),
            _bill_row("2026-06-04", "2026-07-06"),
            _bill_row("2026-05-05", "2026-06-04"),
        ]
    )
    assert known is False


@pytest.mark.asyncio
async def test_versions_of_the_current_statement_are_passed_over():
    utc_copy = _bill_row("2026-06-04", "2026-07-06")
    utc_copy["billingPeriodStartDate"] = "2026-06-04T00:00:00.000Z"
    utc_copy["billingPeriodEndDate"] = "2026-07-06T00:00:00.000Z"
    known, _store = await _known_after(
        [
            utc_copy,
            _bill_row("2026-06-03", "2026-07-06"),  # an earlier-starting version, mostly inside
            _bill_row("2026-06-04", "2026-07-06"),
            _payment_row("2026-06-01"),
            _bill_row("2026-05-05", "2026-06-04"),
        ]
    )
    assert known is True


@pytest.mark.asyncio
async def test_the_deciding_row_on_a_later_page_of_the_same_walk():
    rows = [
        _bill_row("2026-06-04", "2026-07-06", date="2026-07-13"),
        _payment_row("2026-06-30"),
        _payment_row("2026-06-20"),
        _bill_row("2026-05-05", "2026-06-04", date="2026-06-04"),
    ]
    assert (await _known_after(rows, page_limit=2))[0] is True
    dateless = [*rows[:3], _dateless_row("2026-06-10"), *rows[3:]]
    assert (await _known_after(dateless, page_limit=2))[0] is False
    # The same rows on one page decide the same way.
    assert (await _known_after(rows))[0] is True
    assert (await _known_after(dateless))[0] is False


@pytest.mark.asyncio
async def test_a_row_that_does_not_parse_before_any_earlier_statement_decides_not_known():
    unparsed = {**_bill_row("2026-05-05", "2026-06-04"), "date": "not a date"}
    known, _store = await _known_after(
        [_bill_row("2026-06-04", "2026-07-06"), unparsed, _bill_row("2026-04-05", "2026-05-05")]
    )
    assert known is False


def test_scan_decides_once():
    current = _midnight("2026-06-04")
    dateless = LedgerEvent(event_type=LedgerEventType.BILL, date=_midnight("2026-06-10"), amount_due=5.0)
    scan = PreviousStatementScan(current)
    assert scan.feed([_bill("2026-06-04", "2026-07-06")]) is None
    assert scan.feed([dateless]) is False
    assert scan.feed([_bill("2026-05-05", "2026-06-04")]) is False
    assert scan.end_reached(total_reported=True) is False
    scan = PreviousStatementScan(current)
    assert scan.feed([_bill("2026-05-05", "2026-06-04"), dateless]) is True
    scan = PreviousStatementScan(current)
    assert scan.end_reached(total_reported=False) is None
    assert scan.end_reached(total_reported=True) is True


@pytest.mark.asyncio
async def test_an_end_of_history_without_a_reported_total_is_not_the_end():
    """Probe P2: a response without totalDetailsRecords looks like the whole history."""
    rows = [_bill_row("2026-06-04", "2026-07-06"), _payment_row("2026-06-30")]
    known, store = await _known_after(rows, report_total=False)
    assert known is False
    # The ledger walk itself pages and ends exactly as before.
    assert store.billing_history_complete is True
    assert store.billing_history_total == 2
    assert store.billing_history_offset == 2
    known, _store = await _known_after(rows)
    assert known is True


@pytest.mark.asyncio
async def test_the_page_says_whether_pge_reported_the_total():
    coord = _sync_coordinator()
    for report, expected in ((True, True), (False, False)):
        client = _fixture_client(coord, ledger_rows=3, report_total=report)
        page = await client.fetch_payment_history_page(
            "enc-a", "enc-p", account_number=coord.account_id, limit=15, offset=0
        )
        assert page.total_reported is expected
        assert page.total == 3
        assert page.row_count == 3


@pytest.mark.asyncio
async def test_only_a_positive_total_counts_as_reported():
    # A zero beside rows is not a count of them: the history's end reached with
    # it must not let the panel say PGE lists no earlier statement.
    coord = _sync_coordinator()
    cases = [
        (3, True, 3),
        ("3", True, 3),
        (3.0, True, 3),
        (0, False, 3),
        ("0", False, 0),
        ("", False, 3),
        (False, False, 3),
        (True, False, 1),
    ]
    for raw, expected, total in cases:
        client = _fixture_client(coord, ledger_rows=3, raw_total=raw)
        page = await client.fetch_payment_history_page(
            "enc-a", "enc-p", account_number=coord.account_id, limit=15, offset=0
        )
        assert page.total_reported is expected, raw
        assert page.total == total, raw
        assert page.row_count == 3, raw


@pytest.mark.asyncio
async def test_a_zero_total_beside_rows_does_not_make_the_previous_statement_known():
    # Only the current bill and a payment on the page, and PGE reports 0 rows.
    coord = _sync_coordinator()
    await _run_sync(coord, _fixture_client(coord, ledger_rows=2, raw_total=0))
    assert coord.import_store.billing_statements_known_for is None


# -- Round 3: the sync message tells an open panel the statements changed -----


def test_the_sync_payload_revision_follows_the_statement_fields():
    hass = _spec_hass()
    coord = _payload_coordinator(hass)
    coord.auth_manager.token_expires_at = None
    first = _sync_payload("entry1", coord)["statements_revision"]
    assert isinstance(first, str) and first
    # Nothing changed: the same revision, as on a poll that keeps failing one day.
    assert _sync_payload("entry1", coord)["statements_revision"] == first
    coord.import_store.billing_statements = list(FIXTURE_STATEMENTS[:2])
    second = _sync_payload("entry1", coord)["statements_revision"]
    assert second != first
    coord.account_snapshot = AccountSnapshot(
        account_number="1234567890",
        bill=BillDetails(period_start=_midnight("2026-06-04"), period_end=_midnight("2026-07-06")),
    )
    assert _sync_payload("entry1", coord)["statements_revision"] == second
    coord.import_store.billing_statements_known_for = _midnight("2026-06-04").isoformat()
    assert _sync_payload("entry1", coord)["statements_revision"] not in (first, second)
    # Billing off: the account list sends nothing, so the revision does not move.
    off = _payload_coordinator(_spec_hass(), include_billing=False)
    off.auth_manager.token_expires_at = None
    blank = _sync_payload("entry1", off)["statements_revision"]
    off.import_store.billing_statements = list(FIXTURE_STATEMENTS[:2])
    assert _sync_payload("entry1", off)["statements_revision"] == blank
    # Dates only: the payload carries a digest, not the dates.
    assert "billing_statements" not in _sync_payload("entry1", coord)


def test_the_account_list_carries_the_same_revision_as_the_sync_message():
    """Round 4: the panel holds the revision of the list it has and compares the sync message's."""
    hass = _spec_hass()
    coord = _payload_coordinator(hass)
    coord.auth_manager.token_expires_at = None
    coord.account_snapshot = AccountSnapshot(
        account_number="1234567890",
        bill=BillDetails(period_start=_midnight("2026-06-04"), period_end=_midnight("2026-07-06")),
    )
    states = [
        lambda: None,
        lambda: setattr(coord.import_store, "billing_statements", list(FIXTURE_STATEMENTS[:2])),
        lambda: setattr(coord.import_store, "billing_statements_known_for", _midnight("2026-06-04").isoformat()),
    ]
    seen = set()
    for change in states:
        change()
        account = _account_payload(_spec_hass(), coord)
        revision = account["statements_revision"]
        assert revision == _sync_payload("entry1", coord)["statements_revision"]
        seen.add(revision)
    assert len(seen) == 3
    # Billing off: constant, and still equal on both sides.
    off = _payload_coordinator(_spec_hass(), include_billing=False)
    off.auth_manager.token_expires_at = None
    blank = _account_payload(_spec_hass(), off)["statements_revision"]
    off.import_store.billing_statements = list(FIXTURE_STATEMENTS[:2])
    off.import_store.billing_statements_known_for = _midnight("2026-06-04").isoformat()
    assert _account_payload(_spec_hass(), off)["statements_revision"] == blank
    assert _sync_payload("entry1", off)["statements_revision"] == blank
