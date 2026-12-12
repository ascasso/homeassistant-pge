"""Unit tests for billing_sync orchestration (soft-fail + checkpoint)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pge_energy.billing_api import PaymentHistoryPage
from custom_components.pge_energy.billing_models import (
    AccountSnapshot,
    BillingFreshness,
    EnergyTrackerEstimates,
    LedgerEvent,
    LedgerEventType,
    NetMeteringSnapshot,
    ProgramsSnapshot,
    TodSavingsSummary,
    TodSummarySnapshot,
)
from custom_components.pge_energy.billing_statistics import _floor_hour
from custom_components.pge_energy.billing_sync import _async_page_ledger, async_run_billing_sync
from custom_components.pge_energy.const import CONF_INCLUDE_BILLING
from custom_components.pge_energy.exceptions import (
    RATE_LIMIT_COGNITO,
    RATE_LIMIT_PGE_API,
    PGEAuthenticationError,
    PGEConnectionError,
    PGEDocumentRejectedError,
    PGEGraphQLError,
    PGELoginConnectionError,
    PGERateLimitError,
)
from custom_components.pge_energy.store import ImportStoreData
from tests.save_store import bind_save


def _coordinator(*, include_billing: bool = True) -> MagicMock:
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
    auth.encrypted_account_number = "enc-a"
    auth.encrypted_person_id = "enc-p"
    auth.encrypted_premise_id = "enc-prem"
    auth.encrypted_sa_id = "enc-sa"
    auth.update_identity = MagicMock()
    coord.auth_manager = auth
    coord.import_store = ImportStoreData(account_key="keykeykeykeykeyk")
    coord.persist_auth_to_entry = MagicMock()
    coord.async_save_store = AsyncMock(return_value=True)
    coord.sync_job_in_progress = False
    coord.update_sync_progress = MagicMock()
    coord.billing_freshness = BillingFreshness()
    coord.account_snapshot = None
    coord.programs_snapshot = None
    coord.tracker_estimates = None
    coord.net_metering_snapshot = None
    coord.tod_summary = None
    # A bare MagicMock attribute is truthy; the real coordinator starts False.
    coord.net_metering_rejection_logged = False
    coord.lifetime_return_kwh = None
    coord.lifetime_payments_usd = None
    coord.lifetime_billed_usd = None
    # Alert calls (fork issue 202) are covered in test_alert_billing_wiring.py.
    coord.alerts = MagicMock()
    coord.alerts.async_flush = AsyncMock()
    return coord


@pytest.mark.asyncio
async def test_include_billing_false_skips():
    coord = _coordinator(include_billing=False)
    hass = MagicMock()
    with patch("custom_components.pge_energy.billing_sync.PGEBillingApiClient") as client_cls:
        await async_run_billing_sync(hass, coord)
        client_cls.assert_not_called()


@pytest.mark.asyncio
async def test_happy_path_persists_ids_and_checkpoints():
    coord = _coordinator()
    hass = MagicMock()
    snap = AccountSnapshot(
        account_number="0000000000",
        amount_due=300.13,
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )
    events = [
        LedgerEvent(
            event_type=LedgerEventType.BILL,
            date=datetime(2026, 7, 13, 7, tzinfo=UTC),
            amount_due=300.13,
        )
    ]
    programs = ProgramsSnapshot(
        peak_time_rebates_enrolled=True,
        green_future_enrolled=True,
        ytd_flex_load_earnings=3.7,
    )
    estimates = EnergyTrackerEstimates(
        details_available=True,
        billing_cycle_day=17,
        billing_cycle_total_days=30,
        bill_to_date_amount=124.0,
        projected_min_amount=186.3,
        projected_max_amount=227.7,
    )
    client = MagicMock()
    client.get_account_detail = AsyncMock(return_value=snap)
    client.fetch_payment_history_page = AsyncMock(return_value=PaymentHistoryPage(events, 1, 1))
    client.get_programs = AsyncMock(return_value=programs)
    client.get_tod_summary = AsyncMock(return_value=None)
    client.get_energy_tracker_estimates = AsyncMock(return_value=estimates)
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("not applicable"))

    with (
        patch(
            "custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.PGEBillingApiClient",
            return_value=client,
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_billing_snapshot",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_ledger_events",
            new=AsyncMock(),
        ) as import_ledger,
        patch("custom_components.pge_energy.billing_sync.async_wait_recorder_queue"),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_programs_metrics",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_refresh_billing_lifetime_totals",
            new=AsyncMock(return_value=(100.0, 200.0)),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    coord.auth_manager.update_identity.assert_called()
    coord.persist_auth_to_entry.assert_called()
    assert coord.account_snapshot is snap
    assert coord.programs_snapshot is programs
    assert coord.tracker_estimates is estimates
    assert coord.lifetime_payments_usd == 100.0
    assert coord.import_store.billing_history_complete is True
    assert coord.billing_freshness.last_error is None
    assert coord.billing_freshness.last_success is not None
    client.fetch_payment_history_page.assert_awaited()
    assert client.fetch_payment_history_page.await_args.kwargs["account_number"] == "0000000000"
    import_ledger.assert_awaited_once()
    assert import_ledger.await_args.args[3] == events


@pytest.mark.asyncio
async def test_tracker_failure_keeps_previous_and_continues():
    coord = _coordinator()
    hass = MagicMock()
    previous = EnergyTrackerEstimates(details_available=True, billing_cycle_day=16)
    coord.tracker_estimates = previous
    snap = AccountSnapshot(
        account_number="0000000000",
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )
    client = MagicMock()
    client.get_account_detail = AsyncMock(return_value=snap)
    client.fetch_payment_history_page = AsyncMock(return_value=PaymentHistoryPage([], 0, 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_tod_summary = AsyncMock(return_value=None)
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("nope"))

    with (
        patch(
            "custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.PGEBillingApiClient",
            return_value=client,
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_billing_snapshot",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_programs_metrics",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_refresh_billing_lifetime_totals",
            new=AsyncMock(return_value=(1.0, 2.0)),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    assert coord.tracker_estimates is previous
    assert coord.billing_freshness.last_error is None
    client.get_programs.assert_awaited()


@pytest.mark.asyncio
async def test_empty_net_metering_payload_keeps_previous_snapshot():
    """A null getNetMeteringDetails payload must not blank the last-good snapshot."""
    coord = _coordinator()
    hass = MagicMock()
    coord.lifetime_return_kwh = 12.0  # gate: solar export evidence present
    previous = NetMeteringSnapshot(
        fetched_at=datetime(2026, 8, 1, tzinfo=UTC),
        attributes={"excess_generation": 12.5},
    )
    coord.net_metering_snapshot = previous
    snap = AccountSnapshot(
        account_number="0000000000",
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )
    client = MagicMock()
    client.get_account_detail = AsyncMock(return_value=snap)
    client.fetch_payment_history_page = AsyncMock(return_value=PaymentHistoryPage([], 0, 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_tod_summary = AsyncMock(return_value=None)
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(
        return_value=NetMeteringSnapshot(fetched_at=datetime(2026, 8, 10, tzinfo=UTC), attributes={})
    )

    with (
        patch(
            "custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.PGEBillingApiClient",
            return_value=client,
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_billing_snapshot",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_programs_metrics",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_refresh_billing_lifetime_totals",
            new=AsyncMock(return_value=(1.0, 2.0)),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    assert coord.net_metering_snapshot is previous


@pytest.mark.asyncio
async def test_soft_fail_does_not_raise():
    coord = _coordinator()
    hass = MagicMock()
    with (
        patch(
            "custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.PGEBillingApiClient",
            side_effect=RuntimeError("boom"),
        ),
    ):
        await async_run_billing_sync(hass, coord)
    assert coord.billing_freshness.last_error == "boom"
    assert coord.import_store.billing_last_error == "boom"


@pytest.mark.asyncio
async def test_all_null_net_metering_payload_keeps_previous_snapshot():
    coord = _coordinator()
    hass = MagicMock()
    coord.lifetime_return_kwh = 12.0
    previous = NetMeteringSnapshot(
        fetched_at=datetime(2026, 8, 1, tzinfo=UTC),
        attributes={"excess_generation": 12.5},
    )
    coord.net_metering_snapshot = previous
    snap = AccountSnapshot(
        account_number="0000000000",
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )
    client = MagicMock()
    client.get_account_detail = AsyncMock(return_value=snap)
    client.fetch_payment_history_page = AsyncMock(return_value=PaymentHistoryPage([], 0, 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_tod_summary = AsyncMock(return_value=None)
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(
        return_value=NetMeteringSnapshot(
            fetched_at=datetime(2026, 8, 10, tzinfo=UTC),
            attributes={"is_first_bill_generated": None, "excess_generation": None},
        )
    )

    with (
        patch(
            "custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.PGEBillingApiClient",
            return_value=client,
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_billing_snapshot",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_programs_metrics",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_refresh_billing_lifetime_totals",
            new=AsyncMock(return_value=(1.0, 2.0)),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    assert coord.net_metering_snapshot is previous


@pytest.mark.asyncio
async def test_soft_fail_after_account_fetch_persists_warm_snapshots():
    """A failure mid-sync must still persist freshly fetched account/programs/tracker snapshots."""
    coord = _coordinator()
    hass = MagicMock()
    snap = AccountSnapshot(
        account_number="0000000000",
        amount_due=300.13,
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )
    client = MagicMock()
    client.get_account_detail = AsyncMock(return_value=snap)
    client.fetch_payment_history_page = AsyncMock(return_value=PaymentHistoryPage([], 0, 0))
    client.get_programs = AsyncMock(side_effect=RuntimeError("programs boom"))
    client.get_tod_summary = AsyncMock(return_value=None)
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("nope"))

    with (
        patch(
            "custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.pge_energy.billing_sync.PGEBillingApiClient",
            return_value=client,
        ),
        patch(
            "custom_components.pge_energy.billing_sync.async_import_billing_snapshot",
            new=AsyncMock(),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    assert coord.billing_freshness.last_error == "programs boom"
    assert coord.import_store.account_snapshot is not None
    assert coord.import_store.account_snapshot["account_number"] == "0000000000"


@pytest.mark.asyncio
async def test_ledger_retry_resumes_after_imported_events():
    coord = _coordinator()
    events = [
        LedgerEvent(LedgerEventType.PAYMENT, datetime(2026, 7, day, tzinfo=UTC), amount_paid=day)
        for day in (5, 4, 3, 2, 1)
    ]
    fail_next = True

    async def fetch(*args, offset, limit, **kwargs):
        nonlocal fail_next
        if offset == 2 and fail_next:
            fail_next = False
            raise PGEGraphQLError("page unavailable")
        chunk = events[offset : offset + limit]
        return PaymentHistoryPage(chunk, len(events), len(chunk))

    client = MagicMock()
    client.fetch_payment_history_page = AsyncMock(side_effect=fetch)
    queued = []
    imported = []
    checkpoints = []
    saved_store = None

    async def drain(hass):
        imported.extend(queued)
        queued.clear()
        return True

    async def save(hass, entry_id, store, *, critical=True):
        nonlocal saved_store
        saved_store = store.to_dict()
        checkpoints.append((store.billing_history_offset, list(imported)))

    async def walk():
        await _async_page_ledger(
            MagicMock(),
            coord,
            client,
            account_number=coord.account_id,
            encrypted_account_number="enc-a",
            encrypted_person_id="enc-p",
            page_limit=2,
            max_pages=10,
        )

    with (
        patch(
            "custom_components.pge_energy.billing_sync.async_import_ledger_events",
            side_effect=lambda hass, key, account, page: queued.extend(page),
        ),
        patch("custom_components.pge_energy.billing_sync.async_wait_recorder_queue", side_effect=drain),
    ):
        bind_save(coord, save)
        with pytest.raises(PGEGraphQLError, match="page unavailable"):
            await walk()
        # Each page stops before its last hour, which the next request re-reads.
        assert checkpoints == [(1, events[:1]), (2, events[:2])]
        coord = _coordinator()
        coord.import_store = ImportStoreData.from_dict(saved_store)
        bind_save(coord, save)
        assert not coord.import_store.billing_history_complete
        await walk()

    calls = client.fetch_payment_history_page.await_args_list
    assert calls[2].kwargs["offset"] == 2  # the failed request
    assert calls[3].kwargs["offset"] == 2  # the retry resumes there
    assert imported == events
    assert checkpoints[-1] == (len(events), events)
    assert coord.import_store.billing_history_complete


@pytest.mark.asyncio
async def test_ledger_keeps_same_hour_payments_in_one_import():
    coord = _coordinator()
    events = [
        LedgerEvent(LedgerEventType.PAYMENT, datetime(2026, 7, day, tzinfo=UTC), amount_paid=amount)
        for amount, day in enumerate((5, 4, 4, 4, 4, 3, 2), start=1)
    ]

    async def fetch(*args, offset, limit, **kwargs):
        chunk = events[offset : offset + limit]
        return PaymentHistoryPage(chunk, len(events), len(chunk))

    client = MagicMock()
    client.fetch_payment_history_page = AsyncMock(side_effect=fetch)
    with (
        patch("custom_components.pge_energy.billing_sync.async_import_ledger_events") as import_page,
        patch("custom_components.pge_energy.billing_sync.async_wait_recorder_queue"),
    ):
        for _ in range(len(events)):
            await _async_page_ledger(
                MagicMock(),
                coord,
                client,
                account_number=coord.account_id,
                encrypted_account_number="enc-a",
                encrypted_person_id="enc-p",
                page_limit=2,
                # Every request counts (fork issue 70): the four-row hour needs three.
                max_pages=3,
            )
            if coord.import_store.billing_history_complete:
                break
    pages = [call.args[3] for call in import_page.await_args_list]
    assert [event for page in pages for event in page] == events
    assert any(all(event in page for event in events[1:5]) for page in pages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("Unauthorized", "GraphQL rejected the session as unauthenticated"),
        ("Access denied", "GraphQL rejected the request as access denied"),
        ("Invalid input", "GraphQL request failed (code BAD_USER_INPUT, field getAccountDetailList)"),
    ],
)
async def test_billing_graphql_soft_failure_keeps_server_details_private(caplog, reason, expected):
    coord = _coordinator()
    private_values = ("user@example.com", "0000000000", "eyJmock.payload.signature")
    error = {
        "message": " ".join((reason, *private_values)),
        "extensions": {"code": "BAD_USER_INPUT"},
        "path": ["getAccountDetailList"],
    }
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock(return_value={"errors": [error]})
    with (
        patch("custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession", return_value=session),
    ):
        await async_run_billing_sync(MagicMock(), coord)

    coord.async_save_store.assert_awaited()
    assert coord.import_store.billing_last_error == expected
    assert coord.billing_freshness.last_error == expected
    assert expected in caplog.text
    for value in private_values:
        assert value not in caplog.text


# ---------------------------------------------------------------------------
# Ledger offset follows the rows the server sent (fork issue 70)
# ---------------------------------------------------------------------------

_LEDGER_BASE = datetime(2026, 7, 1, 12, tzinfo=UTC)


def _ledger_rows(hours: list[int]) -> list[LedgerEvent]:
    """Newest-first payments; ``hours[i]`` is how many hours row i is before the base."""
    return [
        LedgerEvent(
            LedgerEventType.PAYMENT,
            # Minutes only fall within the hour, newest first inside it.
            _LEDGER_BASE - timedelta(hours=hour) + timedelta(minutes=59 - index % 60),
            amount_paid=float(index + 1),
        )
        for index, hour in enumerate(hours)
    ]


class _FakeLedgerServer:
    """Payment history behind ``fetch_payment_history_page``; ``None`` rows fail to parse."""

    def __init__(self, rows, *, cap=None, fail_offsets=(), max_calls=200, total=None, empty_offsets=()):
        self.rows = rows
        self.cap = cap
        # ``total`` overstates the feed when it is larger than the number of rows.
        self.total = len(rows) if total is None else total
        self.fail_offsets = set(fail_offsets)
        # Offsets answered once with an empty page (a glitch), then normally.
        self.empty_offsets = set(empty_offsets)
        self.max_calls = max_calls
        self.calls: list[int] = []

    async def fetch(self, *args, offset, limit, **kwargs):
        self.calls.append(offset)
        if len(self.calls) > self.max_calls:
            raise AssertionError("ledger walk did not end")
        if offset in self.fail_offsets:
            self.fail_offsets.discard(offset)
            raise PGEGraphQLError("page unavailable")
        if offset in self.empty_offsets:
            self.empty_offsets.discard(offset)
            return PaymentHistoryPage([], self.total, 0)
        size = limit if self.cap is None else min(limit, self.cap)
        chunk = self.rows[offset : offset + size]
        events = [row for row in chunk if row is not None]
        return PaymentHistoryPage(events, self.total, len(chunk))

    def client(self):
        client = MagicMock(spec=["fetch_payment_history_page"])
        client.fetch_payment_history_page = AsyncMock(side_effect=self.fetch)
        return client


class _FakeLedgerRecorder:
    """Replaces each (type, UTC hour) total per import, like ``_async_import_sum_series``."""

    def __init__(self):
        self.hours: dict[tuple[LedgerEventType, datetime], float] = {}
        self.imports: list[list[LedgerEvent]] = []

    async def import_events(self, hass, account_key, account_id, events):
        self.imports.append(list(events))
        batch: dict[tuple[LedgerEventType, datetime], float] = {}
        for event in events:
            key = (event.event_type, _floor_hour(event.date))
            batch[key] = batch.get(key, 0.0) + event.amount_paid
        self.hours.update(batch)

    @property
    def imported(self) -> list[LedgerEvent]:
        return [event for page in self.imports for event in page]


def _expected_hours(rows) -> dict[tuple[LedgerEventType, datetime], float]:
    expected: dict[tuple[LedgerEventType, datetime], float] = {}
    for event in rows:
        if event is None:
            continue
        key = (event.event_type, _floor_hour(event.date))
        expected[key] = expected.get(key, 0.0) + event.amount_paid
    return expected


class _LedgerHarness:
    """Run ``_async_page_ledger`` repeatedly against one server, store, and recorder."""

    def __init__(self, server: _FakeLedgerServer, *, store: ImportStoreData | None = None):
        self.server = server
        self.client = server.client()
        self.recorder = _FakeLedgerRecorder()
        self.store = store or ImportStoreData(account_key="keykeykeykeykeyk")
        self.saved: list[tuple[int, bool]] = []
        self.saved_empty_runs = self.store.billing_history_empty_runs
        self.calls_per_run: list[int] = []

    async def _save(self, hass, entry_id, store, *, critical=True):
        self.saved.append((store.billing_history_offset, store.billing_history_complete))
        self.saved_empty_runs = store.billing_history_empty_runs

    async def run(self, *, page_limit=15, max_pages=50, waits=()):
        """``waits`` are the recorder wait's first results; True after them."""
        pending_waits = list(waits)

        async def _wait(hass):
            return pending_waits.pop(0) if pending_waits else True

        coord = _coordinator()
        coord.import_store = ImportStoreData.from_dict(self.store.to_dict())
        bind_save(coord, self._save)
        before = len(self.server.calls)
        try:
            with (
                patch(
                    "custom_components.pge_energy.billing_sync.async_import_ledger_events",
                    side_effect=self.recorder.import_events,
                ),
                patch("custom_components.pge_energy.billing_sync.async_wait_recorder_queue", side_effect=_wait),
            ):
                await _async_page_ledger(
                    MagicMock(),
                    coord,
                    self.client,
                    account_number=coord.account_id,
                    encrypted_account_number="enc-a",
                    encrypted_person_id="enc-p",
                    page_limit=page_limit,
                    max_pages=max_pages,
                )
        finally:
            self.calls_per_run.append(len(self.server.calls) - before)
            # Only what was saved survives into the next run.
            if self.saved:
                self.store.billing_history_offset, self.store.billing_history_complete = self.saved[-1]
            self.store.billing_history_empty_runs = self.saved_empty_runs
        return coord

    async def run_until_complete(self, *, page_limit=15, max_pages=50, runs=20):
        for _ in range(runs):
            await self.run(page_limit=page_limit, max_pages=max_pages)
            if self.store.billing_history_complete:
                return
        raise AssertionError("ledger history never completed")


# 40 rows, newest first, with several same-hour runs (one straddles row 14/15).
_HOURS_40 = [0, 1, 1, 2, 3, 4, 5, 5, 5, 6, 7, 8, 9, 10, 10, 10, 10, 11, 12, 13]
_HOURS_40 += [14, 15, 16, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 26, 27, 28, 29, 30, 31]


def _assert_each_event_once(recorder: _FakeLedgerRecorder, rows) -> None:
    events = [row for row in rows if row is not None]
    assert len(recorder.imported) == len(events)
    assert {id(event) for event in recorder.imported} == {id(event) for event in events}
    assert recorder.hours == _expected_hours(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [15, 10])
async def test_ledger_capped_pages_import_every_event_once(cap):
    rows = _ledger_rows(_HOURS_40)
    harness = _LedgerHarness(_FakeLedgerServer(rows, cap=cap))

    await harness.run(page_limit=15, max_pages=50)

    _assert_each_event_once(harness.recorder, rows)
    assert harness.saved[-1] == (40, True)
    # Requests never ask for more than the page size.
    assert all(call.kwargs["limit"] == 15 for call in harness.client.fetch_payment_history_page.await_args_list)


@pytest.mark.asyncio
async def test_ledger_same_hour_across_page_boundary_imported_together():
    rows = _ledger_rows(_HOURS_40)
    harness = _LedgerHarness(_FakeLedgerServer(rows))

    await harness.run(page_limit=15, max_pages=50)

    straddling = rows[13:17]  # hour 10: rows 13 and 14 on page one, 15 and 16 on page two
    assert {_floor_hour(event.date) for event in straddling} == {_floor_hour(rows[13].date)}
    assert any(all(event in page for event in straddling) for page in harness.recorder.imports)
    _assert_each_event_once(harness.recorder, rows)


@pytest.mark.asyncio
async def test_ledger_stops_before_the_checkpoint_when_the_recorder_wait_times_out():
    """A wait that timed out must not checkpoint past rows the recorder has not committed."""
    rows = _ledger_rows(_HOURS_40)
    harness = _LedgerHarness(_FakeLedgerServer(rows, cap=10))

    # The first import commits; the second wait times out.
    await harness.run(page_limit=15, max_pages=50, waits=(True, False))

    assert not harness.store.billing_history_complete
    resume = harness.store.billing_history_offset
    first_import = len(harness.recorder.imports[0])
    # The checkpoint covers only the import whose wait succeeded.
    assert resume == first_import
    assert len(harness.recorder.imports) == 2
    # No page was read after the wait that timed out.
    assert harness.calls_per_run[0] == 2

    await harness.run_until_complete(page_limit=15, max_pages=50)

    assert harness.server.calls[harness.calls_per_run[0]] == resume
    assert harness.recorder.hours == _expected_hours(rows)
    assert harness.saved[-1] == (40, True)


@pytest.mark.asyncio
async def test_ledger_interrupted_walk_resumes_without_loss_or_double_count():
    rows = _ledger_rows(_HOURS_40)
    # With a cap of 10 the walk requests offsets 0, 9, 18, 27, 36; the third fails.
    harness = _LedgerHarness(_FakeLedgerServer(rows, cap=10, fail_offsets={18}))

    with pytest.raises(PGEGraphQLError, match="page unavailable"):
        await harness.run(page_limit=15, max_pages=50)
    assert not harness.store.billing_history_complete
    resume = harness.store.billing_history_offset
    assert resume == 18
    assert harness.recorder.imported == rows[:18]

    await harness.run(page_limit=15, max_pages=50)

    assert harness.server.calls[harness.calls_per_run[0]] == resume
    _assert_each_event_once(harness.recorder, rows)
    assert harness.saved[-1] == (40, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hours", "malformed"),
    [
        # Malformed rows on pages one and two: nothing splits until the end.
        (_HOURS_40, (12, 27)),
        # Page one has a malformed row; page two is all the hour page one ends with.
        (list(range(10)) + [50] * 25 + list(range(60, 80)), (3,)),
    ],
)
async def test_ledger_unparsable_row_does_not_split_or_skip(hours, malformed):
    rows: list[LedgerEvent | None] = list(_ledger_rows(hours))
    for index in malformed:
        rows[index] = None
    harness = _LedgerHarness(_FakeLedgerServer(rows))

    await harness.run(page_limit=15, max_pages=50)

    _assert_each_event_once(harness.recorder, rows)
    assert harness.saved[-1] == (len(rows), True)


@pytest.mark.asyncio
async def test_ledger_max_pages_counts_every_request_and_resumes_pending_rows():
    # Rows 10..29 are one hour: page two (rows 10..24) cannot be split.
    hours = list(range(10)) + [50] * 20 + list(range(60, 70))
    rows = _ledger_rows(hours)
    harness = _LedgerHarness(_FakeLedgerServer(rows))

    await harness.run(page_limit=15, max_pages=2)
    # Rows 0..9 imported; the hour starting at row 10 was pending when the budget ran out.
    assert harness.calls_per_run == [2]
    assert harness.recorder.imported == rows[:10]
    assert harness.store.billing_history_offset == 10
    assert not harness.store.billing_history_complete

    await harness.run_until_complete(page_limit=15, max_pages=2)

    assert all(calls <= 2 for calls in harness.calls_per_run)
    _assert_each_event_once(harness.recorder, rows)
    assert any(all(event in page for event in rows[10:30]) for page in harness.recorder.imports)


@pytest.mark.asyncio
async def test_ledger_whole_page_of_one_hour_then_more_of_it_then_other_hours():
    hours = [7] * 15 + [7] * 6 + list(range(8, 27))
    rows = _ledger_rows(hours)
    harness = _LedgerHarness(_FakeLedgerServer(rows))

    await harness.run(page_limit=15, max_pages=50)

    _assert_each_event_once(harness.recorder, rows)
    assert harness.recorder.imports[0][:21] == rows[:21]
    assert harness.saved[-1] == (40, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [None, 15])
async def test_ledger_complete_history_refresh_keeps_boundary_hour_total(cap):
    rows = _ledger_rows(_HOURS_40)
    store = ImportStoreData(account_key="keykeykeykeykeyk")
    store.billing_history_offset = 40
    store.billing_history_complete = True
    harness = _LedgerHarness(_FakeLedgerServer(rows, cap=cap), store=store)
    harness.recorder.hours = _expected_hours(rows)  # the full history is already imported

    await harness.run(page_limit=15, max_pages=50)

    assert harness.recorder.imports, "the newest page is refreshed"
    assert harness.recorder.hours == _expected_hours(rows)
    assert harness.saved == []  # a complete history keeps its checkpoint


@pytest.mark.asyncio
async def test_ledger_walk_continues_after_an_import_that_keeps_the_offset():
    # Page one is one hour and page two another. Importing page one leaves the
    # offset at page two (its hour may continue), which is progress: the walk
    # fetches page two again and finishes the history in the same run.
    hours = [3] * 15 + [4] * 15 + [5, 6, 7, 8, 9]
    rows = _ledger_rows(hours)
    harness = _LedgerHarness(_FakeLedgerServer(rows, max_calls=20))

    await harness.run(page_limit=15, max_pages=1000)

    assert harness.calls_per_run == [4]
    _assert_each_event_once(harness.recorder, rows)
    assert harness.saved[-1] == (35, True)


# ---------------------------------------------------------------------------
# An empty page before the reported total is not the end of the feed (issue 73)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_empty_page_mid_history_ends_run_incomplete_and_next_run_finishes():
    rows = _ledger_rows(_HOURS_40)
    # Page one ends inside hour 10 (rows 13..16), so the walk asks for offset 13 next.
    harness = _LedgerHarness(_FakeLedgerServer(rows, empty_offsets={13}))

    await harness.run(page_limit=15, max_pages=50)

    assert not harness.store.billing_history_complete
    assert harness.store.billing_history_offset == 13
    assert harness.store.billing_history_empty_runs == 1
    assert harness.recorder.imported == rows[:13]
    assert harness.calls_per_run == [2]  # the run stops on the empty page

    await harness.run(page_limit=15, max_pages=50)

    assert harness.store.billing_history_complete
    assert harness.store.billing_history_empty_runs == 0
    _assert_each_event_once(harness.recorder, rows)
    assert harness.saved[-1] == (40, True)


@pytest.mark.asyncio
async def test_ledger_empty_page_keeps_pending_rows_unimported():
    # Page one is one hour, so it stays pending; the second request is empty.
    rows = _ledger_rows([5] * 15 + list(range(6, 26)))
    harness = _LedgerHarness(_FakeLedgerServer(rows, empty_offsets={15}))

    await harness.run(page_limit=15, max_pages=50)

    assert harness.recorder.imports == []
    assert harness.store.billing_history_offset == 0
    assert not harness.store.billing_history_complete

    await harness.run_until_complete()

    _assert_each_event_once(harness.recorder, rows)


@pytest.mark.asyncio
async def test_ledger_overstated_total_completes_on_the_third_run_with_one_warning(caplog):
    rows = _ledger_rows(_HOURS_40)
    harness = _LedgerHarness(_FakeLedgerServer(rows, total=50))

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        await harness.run()
        assert not harness.store.billing_history_complete
        assert harness.store.billing_history_empty_runs == 1
        await harness.run()
        assert not harness.store.billing_history_complete
        assert harness.store.billing_history_empty_runs == 2
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        await harness.run()

    assert harness.store.billing_history_complete
    assert harness.store.billing_history_empty_runs == 0
    assert harness.saved[-1] == (40, True)
    _assert_each_event_once(harness.recorder, rows)
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "40" in message and "50" in message
    assert "keykey" not in message


@pytest.mark.asyncio
async def test_ledger_empty_run_counter_resets_after_a_run_that_imports():
    rows = _ledger_rows(_HOURS_40)
    store = ImportStoreData(account_key="keykeykeykeykeyk")
    store.billing_history_empty_runs = 2  # two earlier runs ended on an empty page
    harness = _LedgerHarness(_FakeLedgerServer(rows, empty_offsets={13}), store=store)

    await harness.run()

    # This run imported rows, so the earlier count is gone; its own empty page is the first.
    assert harness.recorder.imported == rows[:13]
    assert harness.store.billing_history_empty_runs == 1
    assert not harness.store.billing_history_complete

    await harness.run()

    assert harness.store.billing_history_empty_runs == 0
    assert harness.store.billing_history_complete
    _assert_each_event_once(harness.recorder, rows)


@pytest.mark.asyncio
async def test_ledger_empty_history_is_a_normal_end(caplog):
    harness = _LedgerHarness(_FakeLedgerServer([]))

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        await harness.run()

    assert harness.saved[-1] == (0, True)
    assert harness.store.billing_history_empty_runs == 0
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_ledger_complete_history_refresh_tolerates_an_empty_response():
    rows = _ledger_rows(_HOURS_40)
    store = ImportStoreData(account_key="keykeykeykeykeyk")
    store.billing_history_offset = 40
    store.billing_history_complete = True
    harness = _LedgerHarness(_FakeLedgerServer(rows, empty_offsets={0}), store=store)
    harness.recorder.hours = _expected_hours(rows)

    await harness.run()

    assert harness.recorder.imports == []
    assert harness.saved == []  # nothing is written for a completed history
    assert harness.store.billing_history_complete
    assert harness.store.billing_history_empty_runs == 0


def test_import_store_without_the_empty_run_counter_loads():
    data = ImportStoreData(account_key="keykeykeykeykeyk").to_dict()
    assert data["billing_history_empty_runs"] == 0
    del data["billing_history_empty_runs"]
    assert ImportStoreData.from_dict(data).billing_history_empty_runs == 0

    data["billing_history_empty_runs"] = 2
    assert ImportStoreData.from_dict(data).billing_history_empty_runs == 2
    assert ImportStoreData.from_dict({**data, "billing_history_empty_runs": None}).billing_history_empty_runs == 0


# ---------------------------------------------------------------------------
# A failed login ends the billing sync (fork issue 142)
# ---------------------------------------------------------------------------

_ORIGIN = "https://api.portlandgeneral.com"
# Operations after the account detail and the ledger, in the order the sync sends them.
_PROGRAMS_STATUS = "GetProgramsEnrollmentStatusDetails"
_PTR = "getPeakTimeRebateEnrollmentDetails"
_SMART_BATTERY = "getSmartBatteryDetails"
# PGE's Time of Day vs Basic comparison (fork issue 214), between smart battery and net metering.
_TOD_SUMMARY = "getAccountDetails"
# The portal's operation name (fork issue 34); its root field is still getNetMeteringDetails.
_NET_METERING = "GetNetMeteringDetails"
_NET_METERING_FIELD = "getNetMeteringDetails"
# Rejected by PGE and removed (fork issue 34): no sync may send it.
_RATE_COMPARE = "getRateCompare"


class _FakeGraphQLResponse:
    def __init__(self, status: int, body: dict, headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = {"Content-Type": "application/json", **(headers or {})}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def json(self):
        return self._body

    async def text(self):
        return json.dumps(self._body)


class _FakeGraphQLServer:
    """Answers billing GraphQL by operation name and records every request sent."""

    def __init__(self, answers: dict[str, tuple[int, dict, dict[str, str]]] | None = None):
        self.sent: list[str] = []
        self.answers = answers or {}

    def post(self, url, *, json, **_kwargs):
        op = json["operationName"]
        self.sent.append(op)
        if op in self.answers:
            return _FakeGraphQLResponse(*self.answers[op])
        if op == _PROGRAMS_STATUS:
            data = {"getProgramsEnrollmentStatusDetails": {"energyShifting": [], "renewables": []}}
        elif op == "getEnergyTrackerData":
            data = {op: {"detailsAvailable": True, "details": {"billingCycleDay": 9}}}
        elif op == _NET_METERING:
            data = {_NET_METERING_FIELD: {"isFirstBillGenerated": True, "monthlyBill": {"excessGeneration": 7.5}}}
        elif op == _TOD_SUMMARY:
            entry = json["variables"]["params"]["accountNumberList"][0]
            data = {
                op: [
                    {
                        "accountNumber": entry["accountNumber"],
                        "timeOfDayInfo": {
                            "enrollmentStatus": "Enrolled",
                            "timeOfDaySummaryInfo": {"deltaBasicToTodAmount": -4.5, "numberOfCalculatedBills": 2},
                        },
                    }
                ]
            }
        else:
            data = {op: {"isEnrolled": True, "fresh": "value"}}
        return _FakeGraphQLResponse(200, {"data": data})


class _ExpiringAuth:
    """Hands out a token until the server has seen ``expire_after``.

    After that the token has expired and every token request is a login that
    fails with ``error``.
    """

    def __init__(self, server: _FakeGraphQLServer, *, expire_after: str | None, error: Exception):
        self.server = server
        self.expire_after = expire_after
        self.error = error
        self.logins = 0
        self.encrypted_account_number = "enc-a"
        self.encrypted_person_id = "enc-p"
        self.encrypted_premise_id = "enc-prem"
        self.encrypted_sa_id = "enc-sa"
        self.update_identity = MagicMock()

    async def ensure_valid_token(self, *, force: bool = False) -> str:
        if self.expire_after is None or self.expire_after not in self.server.sent:
            return "tok"
        self.logins += 1
        raise self.error

    async def force_renew(self, rejected_token: str | None = None) -> str:
        self.logins += 1
        raise self.error

    def note_token_accepted(self, token: str) -> None:
        pass


async def _run_sync_against(server: _FakeGraphQLServer, auth: _ExpiringAuth, coord: MagicMock):
    """Run a billing sync with the real client against ``server``.

    The account detail and the ledger are stubbed; every later operation goes
    through ``_post_graphql``, which asks ``auth`` for its token.
    """
    from custom_components.pge_energy.billing_api import PGEBillingApiClient

    coord.auth_manager = auth
    coord.lifetime_return_kwh = 12.0  # net metering runs
    coord.ptr.async_check_detection = AsyncMock()
    snap = AccountSnapshot(
        account_number="0000000000",
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )

    def make_client(session, auth_manager):
        client = PGEBillingApiClient(session, auth_manager)
        client.get_account_detail = AsyncMock(return_value=snap)
        return client

    resolver = MagicMock()
    resolver.acquire = AsyncMock(return_value=_ORIGIN)
    resolver.endpoint_origin = MagicMock(return_value=_ORIGIN)
    lifetime = AsyncMock(return_value=(1.0, 2.0))
    pdfs = AsyncMock()
    with (
        patch(
            "custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession",
            return_value=server,
        ),
        patch("custom_components.pge_energy.billing_sync.PGEBillingApiClient", side_effect=make_client),
        patch("custom_components.pge_energy.billing_api.resolver_from_client", return_value=resolver),
        patch("custom_components.pge_energy.billing_sync._async_page_ledger", new=AsyncMock()),
        patch("custom_components.pge_energy.billing_sync.async_import_billing_snapshot", new=AsyncMock()),
        patch("custom_components.pge_energy.billing_sync.async_import_programs_metrics", new=AsyncMock()),
        patch("custom_components.pge_energy.billing_sync.async_refresh_billing_lifetime_totals", new=lifetime),
        patch("custom_components.pge_energy.billing_sync.async_sync_bill_pdfs", new=pdfs),
    ):
        await async_run_billing_sync(MagicMock(), coord)
    return lifetime, pdfs


def _coordinator_with_last_good() -> tuple[MagicMock, dict]:
    coord = _coordinator()
    previous = {
        "programs": ProgramsSnapshot(peak_time_rebates_enrolled=True, ytd_flex_load_earnings=3.7),
        "net_metering": NetMeteringSnapshot(
            fetched_at=datetime(2026, 8, 1, tzinfo=UTC), attributes={"excess_generation": 1.0}
        ),
        "last_success": datetime(2026, 8, 1, tzinfo=UTC),
    }
    previous["tod_summary"] = TodSummarySnapshot(
        enrollment_status="Enrolled", summary=TodSavingsSummary(delta_basic_to_tod_amount=9.0)
    )
    coord.programs_snapshot = previous["programs"]
    coord.net_metering_snapshot = previous["net_metering"]
    coord.tod_summary = previous["tod_summary"]
    coord.import_store.tod_summary_snapshot = previous["tod_summary"].to_dict()
    coord.billing_freshness = BillingFreshness(last_success=previous["last_success"])
    return coord, previous


_LOGIN_FAILURES = [
    pytest.param(PGELoginConnectionError("PGE Cognito login failed (HTTP 503)"), id="login-connection"),
    pytest.param(
        PGERateLimitError("PGE Cognito rate-limited the login", retry_after=60, service=RATE_LIMIT_COGNITO),
        id="cognito-rate-limit",
    ),
    pytest.param(
        PGERateLimitError("PGE API rate-limited the login (HTTP 429)", retry_after=60, service=RATE_LIMIT_PGE_API),
        id="token-exchange-rate-limit",
    ),
    # A running login cooldown raises with no service: only its source tells it apart.
    pytest.param(PGERateLimitError("PGE login cooldown until later", retry_after=60), id="login-cooldown"),
    pytest.param(PGEAuthenticationError("PGE login not authorized"), id="authentication"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _LOGIN_FAILURES)
async def test_failed_login_in_a_program_detail_op_ends_the_sync(error):
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer()
    auth = _ExpiringAuth(server, expire_after=_PROGRAMS_STATUS, error=error)

    lifetime, pdfs = await _run_sync_against(server, auth, coord)

    # One login, and no request after it: the Peak Time Rebate op asked for
    # the token, and nothing later ran.
    assert auth.logins == 1
    assert server.sent == ["getEnergyTrackerData", _PROGRAMS_STATUS]
    lifetime.assert_not_awaited()
    pdfs.assert_not_awaited()
    # The last-good snapshots stay, in memory and in the Store.
    assert coord.programs_snapshot is previous["programs"]
    assert coord.net_metering_snapshot is previous["net_metering"]
    assert coord.import_store.programs_snapshot == previous["programs"].to_dict()
    assert coord.import_store.billing_last_error == str(error)
    assert coord.billing_freshness.last_error == str(error)
    assert coord.billing_freshness.last_success == previous["last_success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _LOGIN_FAILURES)
async def test_failed_login_for_the_tracker_estimates_ends_the_sync(error):
    coord, previous = _coordinator_with_last_good()
    estimates = EnergyTrackerEstimates(details_available=True, billing_cycle_day=4)
    coord.tracker_estimates = estimates
    server = _FakeGraphQLServer()
    # Expired from the first operation after the account detail.
    auth = _ExpiringAuth(server, expire_after=None, error=error)
    auth.ensure_valid_token = AsyncMock(side_effect=["tok", error, error, error])

    await _run_sync_against(server, auth, coord)

    assert auth.ensure_valid_token.await_count == 2
    assert server.sent == []
    assert coord.tracker_estimates is estimates
    assert coord.programs_snapshot is previous["programs"]
    assert coord.import_store.billing_last_error == str(error)


@pytest.mark.asyncio
async def test_authentication_error_in_net_metering_ends_the_sync():
    """Its wrapper also catches ``Exception``; an auth error must still get out."""
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer()
    error = PGEAuthenticationError("PGE login not authorized")
    # Expired once the Time of Day summary, the op before net metering, was sent.
    auth = _ExpiringAuth(server, expire_after=_TOD_SUMMARY, error=error)

    lifetime, _pdfs = await _run_sync_against(server, auth, coord)

    assert auth.logins == 1
    assert server.sent[-1] == _TOD_SUMMARY
    assert _NET_METERING not in server.sent
    lifetime.assert_not_awaited()
    assert coord.net_metering_snapshot is previous["net_metering"]
    assert coord.import_store.billing_last_error == str(error)
    assert coord.billing_freshness.last_success == previous["last_success"]


@pytest.mark.asyncio
async def test_net_metering_is_the_last_graphql_op_and_no_rate_compare_is_sent():
    """Rate compare is gone (fork issue 34): after net metering no op asks for a token."""
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer()
    error = PGEAuthenticationError("PGE login not authorized")
    auth = _ExpiringAuth(server, expire_after=_NET_METERING, error=error)

    lifetime, pdfs = await _run_sync_against(server, auth, coord)

    assert auth.logins == 0
    assert server.sent[-1] == _NET_METERING
    assert server.sent.count(_NET_METERING) == 1
    assert _RATE_COMPARE not in server.sent
    lifetime.assert_awaited_once()
    pdfs.assert_awaited_once()
    # The fresh answer replaced the last-good snapshot, flattened.
    assert coord.net_metering_snapshot is not previous["net_metering"]
    assert coord.net_metering_snapshot.attributes["is_first_bill_generated"] is True
    assert coord.net_metering_snapshot.attributes["excess_generation"] == 7.5
    assert coord.import_store.net_metering_snapshot == coord.net_metering_snapshot.to_dict()
    assert coord.import_store.billing_last_error is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "sent", "logins"),
    [
        pytest.param((401, {}, {}), 2, 1, id="401-after-renewal"),
        pytest.param(
            (200, {"errors": [{"message": "Syntax Error: Unexpected token", "path": [_NET_METERING_FIELD]}]}, {}),
            1,
            0,
            id="graphql-error-reading-as-auth",
        ),
    ],
)
async def test_authentication_error_from_a_net_metering_answer_soft_fails_that_op(answer, sent, logins):
    """An auth error raised from an answer, not by the login, keeps the old soft-fail."""
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer({_NET_METERING: answer})
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))

    async def renew(rejected_token=None):
        auth.logins += 1
        return "tok2"

    auth.force_renew = renew

    lifetime, pdfs = await _run_sync_against(server, auth, coord)

    # One renewal for the 401 at most, and no second login.
    assert server.sent.count(_NET_METERING) == sent
    assert auth.logins == logins
    assert coord.net_metering_snapshot is previous["net_metering"]
    # The sync ran to the end.
    lifetime.assert_awaited_once()
    pdfs.assert_awaited_once()
    assert coord.import_store.billing_last_error is None
    assert coord.billing_freshness.last_error is None
    assert coord.billing_freshness.last_success != previous["last_success"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param((429, {}, {"Retry-After": "60"}), id="graphql-429"),
        pytest.param(
            (200, {"errors": [{"message": "Not found", "path": [_PTR]}]}, {}),
            id="graphql-error",
        ),
        pytest.param((403, {}, {}), id="forbidden"),
        pytest.param((503, {}, {}), id="api-host-503"),
        # A rejected document of a program detail op is still that op's failure (fork issue 34).
        pytest.param((400, {"errors": [{"message": "Cannot query field"}]}, {}), id="document-rejected"),
    ],
)
async def test_failure_of_one_detail_op_still_soft_fails_that_op(answer):
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer({_PTR: answer})
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))

    lifetime, pdfs = await _run_sync_against(server, auth, coord)

    assert auth.logins == 0
    if answer[0] == 429:
        # The client waits out the rate limit: later ops fail without a request.
        assert server.sent[-1] == _PTR
    else:
        assert server.sent[-1] == _NET_METERING
        assert _SMART_BATTERY in server.sent
    # The sync ran to the end.
    lifetime.assert_awaited_once()
    pdfs.assert_awaited_once()
    assert coord.import_store.billing_last_error is None
    assert coord.billing_freshness.last_error is None
    assert coord.billing_freshness.last_success != previous["last_success"]


# ---------------------------------------------------------------------------
# A rejected net metering document (fork issue 34)
# ---------------------------------------------------------------------------

_REJECTED_DOCUMENT = (
    400,
    {
        "errors": [
            {
                "message": 'Cannot query field "isEnrolled" on type "NetMeteringDetails". '
                "user@example.com eyJmock.payload.signature",
                "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"},
            }
        ]
    },
    {},
)


def _net_metering_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "custom_components.pge_energy.billing_sync" and "net metering" in r.getMessage().lower()
    ]


@pytest.mark.asyncio
async def test_rejected_net_metering_document_warns_once_and_keeps_the_last_good_snapshot(caplog):
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer({_NET_METERING: _REJECTED_DOCUMENT})
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))
    successes = []

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        for _sync in range(2):
            lifetime, pdfs = await _run_sync_against(server, auth, coord)
            # The billing sync still succeeds.
            lifetime.assert_awaited_once()
            pdfs.assert_awaited_once()
            assert coord.import_store.billing_last_error is None
            assert coord.billing_freshness.last_error is None
            successes.append(coord.billing_freshness.last_success)

    assert successes[0] != previous["last_success"]
    assert server.sent.count(_NET_METERING) == 2
    assert _RATE_COMPARE not in server.sent
    # The 400 is a document rejection: no retry, no host failover, no login.
    assert auth.logins == 0
    assert coord.net_metering_snapshot is previous["net_metering"]
    assert coord.net_metering_rejection_logged is True
    records = _net_metering_records(caplog)
    # Sync 1: the WARNING and its detail at DEBUG; sync 2: DEBUG only.
    assert [r.levelno for r in records] == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    assert "PGE rejected the net metering details request" in records[0].getMessage()
    assert "HTTP 400" in records[0].getMessage()
    # The WARNING carries no server text (it can echo encrypted ids); the detail is at DEBUG.
    assert "Cannot query field" not in records[0].getMessage()
    assert "Cannot query field" in records[1].getMessage()
    # The server text that reaches the log is sanitized.
    for private in ("user@example.com", "eyJmock.payload.signature"):
        assert private not in caplog.text


@pytest.mark.asyncio
async def test_rejected_net_metering_document_with_no_last_good_snapshot_stays_empty(caplog):
    coord = _coordinator()
    coord.programs_snapshot = ProgramsSnapshot()
    server = _FakeGraphQLServer({_NET_METERING: _REJECTED_DOCUMENT})
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        lifetime, _pdfs = await _run_sync_against(server, auth, coord)

    lifetime.assert_awaited_once()
    assert coord.net_metering_snapshot is None
    assert coord.import_store.net_metering_snapshot is None
    assert [r.levelno for r in _net_metering_records(caplog)] == [logging.WARNING, logging.DEBUG]


@pytest.mark.asyncio
async def test_a_new_coordinator_warns_again(caplog):
    """The flag lives on the coordinator: a reload or restart warns once more."""
    server = _FakeGraphQLServer({_NET_METERING: _REJECTED_DOCUMENT})
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        for _coord in range(2):
            coord, _previous = _coordinator_with_last_good()
            await _run_sync_against(server, auth, coord)

    assert [r.levelno for r in _net_metering_records(caplog)] == [
        logging.WARNING,
        logging.DEBUG,
        logging.WARNING,
        logging.DEBUG,
    ]


async def _run_sync_with_net_metering_error(
    coord: MagicMock, error: Exception | None, result: NetMeteringSnapshot | None = None
) -> MagicMock:
    """Run a billing sync whose mocked client raises ``error`` (or returns ``result``) for net metering."""
    coord.lifetime_return_kwh = 12.0
    client = MagicMock()
    client.login_error = None
    client.get_account_detail = AsyncMock(
        return_value=AccountSnapshot(
            account_number="0000000000",
            encrypted_account_number="enc-a",
            encrypted_person_id="enc-p",
            encrypted_premise_id="enc-prem",
            encrypted_sa_id="enc-sa",
        )
    )
    client.fetch_payment_history_page = AsyncMock(return_value=PaymentHistoryPage([], 0, 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_tod_summary = AsyncMock(return_value=None)
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(side_effect=error, return_value=result)
    with (
        patch("custom_components.pge_energy.billing_sync.aiohttp_client.async_get_clientsession"),
        patch("custom_components.pge_energy.billing_sync.PGEBillingApiClient", return_value=client),
        patch("custom_components.pge_energy.billing_sync.async_import_billing_snapshot", new=AsyncMock()),
        patch("custom_components.pge_energy.billing_sync.async_import_programs_metrics", new=AsyncMock()),
        patch(
            "custom_components.pge_energy.billing_sync.async_refresh_billing_lifetime_totals",
            new=AsyncMock(return_value=(1.0, 2.0)),
        ),
    ):
        await async_run_billing_sync(MagicMock(), coord)
    client.get_net_metering_details.assert_awaited_once()
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("already_logged", "level"),
    [(False, [logging.WARNING, logging.DEBUG]), (True, [logging.DEBUG])],
    ids=["first", "later"],
)
async def test_rejected_document_level_follows_the_coordinator_flag(caplog, already_logged, level):
    coord = _coordinator()
    coord.net_metering_rejection_logged = already_logged
    previous = NetMeteringSnapshot(attributes={"excess_generation": 1.0})
    coord.net_metering_snapshot = previous

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        await _run_sync_with_net_metering_error(coord, PGEDocumentRejectedError("HTTP 400: {}"))

    assert coord.net_metering_snapshot is previous
    assert coord.net_metering_rejection_logged is True
    assert [r.levelno for r in _net_metering_records(caplog)] == level
    assert coord.billing_freshness.last_error is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        pytest.param(NetMeteringSnapshot(attributes={"excess_generation": 2.0}), id="values"),
        pytest.param(NetMeteringSnapshot(attributes={}), id="null-answer"),
    ],
)
async def test_an_accepted_answer_rearms_the_warning(caplog, result):
    """Rejected, accepted, rejected again: the second outbreak warns too."""
    coord = _coordinator()
    coord.net_metering_snapshot = NetMeteringSnapshot(attributes={"excess_generation": 1.0})

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        await _run_sync_with_net_metering_error(coord, PGEDocumentRejectedError("HTTP 400: {}"))
        assert coord.net_metering_rejection_logged is True
        await _run_sync_with_net_metering_error(coord, None, result)
        assert coord.net_metering_rejection_logged is False
        await _run_sync_with_net_metering_error(coord, PGEDocumentRejectedError("HTTP 400: {}"))

    warnings = [r for r in _net_metering_records(caplog) if r.levelno == logging.WARNING]
    assert len(warnings) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(PGEConnectionError("HTTP 500: {}"), id="other-connection-error"),
        pytest.param(PGEGraphQLError("not applicable"), id="graphql-error"),
    ],
)
async def test_other_net_metering_failures_stay_at_debug(caplog, error):
    coord = _coordinator()
    previous = NetMeteringSnapshot(attributes={"excess_generation": 1.0})
    coord.net_metering_snapshot = previous

    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.billing_sync"):
        await _run_sync_with_net_metering_error(coord, error)

    assert coord.net_metering_snapshot is previous
    assert coord.net_metering_rejection_logged is False
    assert [r.levelno for r in _net_metering_records(caplog)] == [logging.DEBUG]
    assert coord.billing_freshness.last_error is None


def test_import_store_drops_the_removed_rate_compare_snapshot():
    """``rate_compare_snapshot`` was removed (fork issue 34); an old Store still loads."""
    data = ImportStoreData(account_key="keykeykeykeykeyk").to_dict()
    assert "rate_compare_snapshot" not in data
    data["rate_compare_snapshot"] = {"fetched_at": "2026-08-01T00:00:00+00:00", "attributes": {"savings": 25.0}}
    data["net_metering_snapshot"] = {"fetched_at": None, "attributes": {"excess_generation": 1.0}}

    loaded = ImportStoreData.from_dict(data)

    assert not hasattr(loaded, "rate_compare_snapshot")
    assert "rate_compare_snapshot" not in loaded.to_dict()
    assert loaded.net_metering_snapshot == {"fetched_at": None, "attributes": {"excess_generation": 1.0}}


# -- PGE's Time of Day vs Basic comparison (fork issue 214) -------------------


@pytest.mark.asyncio
async def test_tod_summary_answer_replaces_the_last_good_and_is_stored():
    coord, _previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer()
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))

    await _run_sync_against(server, auth, coord)

    # After the programs, before net metering, once.
    assert server.sent.index(_SMART_BATTERY) < server.sent.index(_TOD_SUMMARY) < server.sent.index(_NET_METERING)
    assert server.sent.count(_TOD_SUMMARY) == 1
    assert coord.tod_summary.summary.delta_basic_to_tod_amount == -4.5
    assert coord.tod_summary.summary.number_of_calculated_bills == 2
    assert coord.import_store.tod_summary_snapshot == coord.tod_summary.to_dict()
    assert coord.import_store.billing_last_error is None


@pytest.mark.asyncio
async def test_tod_summary_null_answer_clears_to_no_comparison():
    """A null summary is PGE's answer "no comparison yet", not a failure."""
    coord, _previous = _coordinator_with_last_good()
    answer = {
        _TOD_SUMMARY: (
            200,
            {
                "data": {
                    _TOD_SUMMARY: [
                        {
                            "accountNumber": "0000000000",
                            "timeOfDayInfo": {"enrollmentStatus": "Enrolled", "timeOfDaySummaryInfo": None},
                        }
                    ]
                }
            },
            {},
        )
    }
    server = _FakeGraphQLServer(answer)
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))

    await _run_sync_against(server, auth, coord)

    assert coord.tod_summary.enrollment_status == "Enrolled"
    assert coord.tod_summary.summary is None
    assert coord.import_store.tod_summary_snapshot["summary"] is None
    assert coord.import_store.billing_last_error is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param((400, {"errors": [{"message": "Cannot query field"}]}, {}), id="document-rejected"),
        pytest.param((429, {}, {"Retry-After": "60"}), id="graphql-429"),
        pytest.param((403, {}, {}), id="forbidden"),
        pytest.param((503, {}, {}), id="api-host-503"),
        pytest.param((200, {"errors": [{"message": "Something unexpected happened."}]}, {}), id="graphql-error"),
        pytest.param(
            (200, {"errors": [{"message": "Syntax Error: Unexpected token"}]}, {}), id="graphql-error-reading-as-auth"
        ),
        pytest.param((200, {"data": {_TOD_SUMMARY: []}}, {}), id="no-entry-for-the-account"),
    ],
)
async def test_tod_summary_failure_keeps_the_last_good_and_the_sync_runs_on(answer, caplog):
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer({_TOD_SUMMARY: answer})
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))

    with caplog.at_level(logging.WARNING, logger="custom_components.pge_energy"):
        lifetime, pdfs = await _run_sync_against(server, auth, coord)

    assert coord.tod_summary is previous["tod_summary"]
    assert coord.import_store.tod_summary_snapshot == previous["tod_summary"].to_dict()
    # The rest of the sync ran (a GraphQL 429 holds net metering back unsent).
    assert _TOD_SUMMARY in server.sent
    lifetime.assert_awaited_once()
    pdfs.assert_awaited_once()
    assert coord.import_store.billing_last_error is None
    # No server text at WARNING.
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _LOGIN_FAILURES)
async def test_failed_login_for_the_tod_summary_ends_the_sync(error):
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer()
    # Expired once smart battery, the op before the Time of Day summary, was sent.
    auth = _ExpiringAuth(server, expire_after=_SMART_BATTERY, error=error)

    lifetime, pdfs = await _run_sync_against(server, auth, coord)

    assert auth.logins == 1
    assert server.sent[-1] == _SMART_BATTERY
    assert _TOD_SUMMARY not in server.sent
    assert _NET_METERING not in server.sent
    lifetime.assert_not_awaited()
    pdfs.assert_not_awaited()
    assert coord.tod_summary is previous["tod_summary"]
    assert coord.import_store.tod_summary_snapshot == previous["tod_summary"].to_dict()
    assert coord.import_store.billing_last_error == str(error)


@pytest.mark.asyncio
async def test_tod_summary_is_skipped_without_an_encrypted_person_id():
    coord, previous = _coordinator_with_last_good()
    server = _FakeGraphQLServer()
    auth = _ExpiringAuth(server, expire_after=None, error=PGEAuthenticationError("unused"))
    auth.encrypted_person_id = None

    await _run_sync_against(server, auth, coord)

    assert _TOD_SUMMARY not in server.sent
    assert coord.tod_summary is previous["tod_summary"]
