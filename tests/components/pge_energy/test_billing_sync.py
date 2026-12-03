"""Unit tests for billing_sync orchestration (soft-fail + checkpoint)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pge_energy.billing_models import (
    AccountSnapshot,
    BillingFreshness,
    EnergyTrackerEstimates,
    LedgerEvent,
    LedgerEventType,
    NetMeteringSnapshot,
    ProgramsSnapshot,
    RateCompareSnapshot,
)
from custom_components.pge_energy.billing_sync import _async_page_ledger, async_run_billing_sync
from custom_components.pge_energy.const import CONF_INCLUDE_BILLING
from custom_components.pge_energy.exceptions import PGEGraphQLError
from custom_components.pge_energy.store import ImportStoreData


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
    coord.sync_job_in_progress = False
    coord.update_sync_progress = MagicMock()
    coord.billing_freshness = BillingFreshness()
    coord.account_snapshot = None
    coord.programs_snapshot = None
    coord.tracker_estimates = None
    coord.net_metering_snapshot = None
    coord.rate_compare_snapshot = None
    coord.lifetime_return_kwh = None
    coord.lifetime_payments_usd = None
    coord.lifetime_billed_usd = None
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
    client.get_payment_history_page = AsyncMock(return_value=(events, 1))
    client.get_programs = AsyncMock(return_value=programs)
    client.get_energy_tracker_estimates = AsyncMock(return_value=estimates)
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("not applicable"))
    client.get_rate_compare = AsyncMock(side_effect=PGEGraphQLError("not applicable"))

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
        patch(
            "custom_components.pge_energy.billing_sync.async_save_import_state",
            new=AsyncMock(),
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
    client.get_payment_history_page.assert_awaited()
    assert client.get_payment_history_page.await_args.kwargs["account_number"] == "0000000000"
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
    client.get_payment_history_page = AsyncMock(return_value=([], 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_rate_compare = AsyncMock(side_effect=PGEGraphQLError("nope"))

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
        patch(
            "custom_components.pge_energy.billing_sync.async_save_import_state",
            new=AsyncMock(),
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
        attributes={"creditBalance": "12.5"},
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
    client.get_payment_history_page = AsyncMock(return_value=([], 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(
        return_value=NetMeteringSnapshot(fetched_at=datetime(2026, 8, 10, tzinfo=UTC), attributes={})
    )
    client.get_rate_compare = AsyncMock(side_effect=PGEGraphQLError("nope"))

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
        patch(
            "custom_components.pge_energy.billing_sync.async_save_import_state",
            new=AsyncMock(),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    assert coord.net_metering_snapshot is previous


@pytest.mark.asyncio
async def test_empty_rate_compare_payload_keeps_previous_snapshot():
    """A null getRateCompare payload must not blank the last-good comparison."""
    coord = _coordinator()
    hass = MagicMock()
    previous = RateCompareSnapshot(
        fetched_at=datetime(2026, 8, 1, tzinfo=UTC),
        attributes={"savings": 25.0},
    )
    coord.rate_compare_snapshot = previous
    snap = AccountSnapshot(
        account_number="0000000000",
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )
    client = MagicMock()
    client.get_account_detail = AsyncMock(return_value=snap)
    client.get_payment_history_page = AsyncMock(return_value=([], 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_rate_compare = AsyncMock(
        return_value=RateCompareSnapshot(fetched_at=datetime(2026, 8, 10, tzinfo=UTC), attributes={})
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
        patch(
            "custom_components.pge_energy.billing_sync.async_save_import_state",
            new=AsyncMock(),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    assert coord.rate_compare_snapshot is previous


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
        patch(
            "custom_components.pge_energy.billing_sync.async_save_import_state",
            new=AsyncMock(),
        ),
    ):
        await async_run_billing_sync(hass, coord)
    assert coord.billing_freshness.last_error == "boom"
    assert coord.import_store.billing_last_error == "boom"


@pytest.mark.asyncio
async def test_all_null_rate_compare_payload_keeps_previous_snapshot():
    """GraphQL often returns keys with null values — treat as blank."""
    coord = _coordinator()
    hass = MagicMock()
    previous = RateCompareSnapshot(
        fetched_at=datetime(2026, 8, 1, tzinfo=UTC),
        attributes={"savings": 25.0},
    )
    coord.rate_compare_snapshot = previous
    snap = AccountSnapshot(
        account_number="0000000000",
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )
    client = MagicMock()
    client.get_account_detail = AsyncMock(return_value=snap)
    client.get_payment_history_page = AsyncMock(return_value=([], 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_rate_compare = AsyncMock(
        return_value=RateCompareSnapshot(
            fetched_at=datetime(2026, 8, 10, tzinfo=UTC),
            attributes={"savings": None, "touTotal": None, "basicTotal": None, "comparisonPeriod": None},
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
        patch(
            "custom_components.pge_energy.billing_sync.async_save_import_state",
            new=AsyncMock(),
        ),
    ):
        await async_run_billing_sync(hass, coord)

    assert coord.rate_compare_snapshot is previous


@pytest.mark.asyncio
async def test_all_null_net_metering_payload_keeps_previous_snapshot():
    coord = _coordinator()
    hass = MagicMock()
    coord.lifetime_return_kwh = 12.0
    previous = NetMeteringSnapshot(
        fetched_at=datetime(2026, 8, 1, tzinfo=UTC),
        attributes={"creditBalance": "12.5"},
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
    client.get_payment_history_page = AsyncMock(return_value=([], 0))
    client.get_programs = AsyncMock(return_value=ProgramsSnapshot())
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(
        return_value=NetMeteringSnapshot(
            fetched_at=datetime(2026, 8, 10, tzinfo=UTC),
            attributes={"isEnrolled": None, "creditBalance": None},
        )
    )
    client.get_rate_compare = AsyncMock(side_effect=PGEGraphQLError("nope"))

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
        patch(
            "custom_components.pge_energy.billing_sync.async_save_import_state",
            new=AsyncMock(),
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
    client.get_payment_history_page = AsyncMock(return_value=([], 0))
    client.get_programs = AsyncMock(side_effect=RuntimeError("programs boom"))
    client.get_energy_tracker_estimates = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_net_metering_details = AsyncMock(side_effect=PGEGraphQLError("nope"))
    client.get_rate_compare = AsyncMock(side_effect=PGEGraphQLError("nope"))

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
            "custom_components.pge_energy.billing_sync.async_save_import_state",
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
        return events[offset : offset + limit], len(events)

    client = MagicMock()
    client.get_payment_history_page = AsyncMock(side_effect=fetch)
    queued = []
    imported = []
    checkpoints = []
    saved_store = None

    async def drain(hass):
        imported.extend(queued)
        queued.clear()

    async def save(hass, entry_id, store):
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
        patch("custom_components.pge_energy.billing_sync.async_save_import_state", side_effect=save),
    ):
        with pytest.raises(PGEGraphQLError, match="page unavailable"):
            await walk()
        assert checkpoints == [(2, events[:2])]
        coord = _coordinator()
        coord.import_store = ImportStoreData.from_dict(saved_store)
        assert not coord.import_store.billing_history_complete
        await walk()

    assert client.get_payment_history_page.await_args_list[2].kwargs["offset"] == 2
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
        return events[offset : offset + limit], len(events)

    client = MagicMock()
    client.get_payment_history_page = AsyncMock(side_effect=fetch)
    with (
        patch("custom_components.pge_energy.billing_sync.async_import_ledger_events") as import_page,
        patch("custom_components.pge_energy.billing_sync.async_wait_recorder_queue"),
        patch("custom_components.pge_energy.billing_sync.async_save_import_state"),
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
                max_pages=1,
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
        patch("custom_components.pge_energy.billing_sync.async_save_import_state") as save,
    ):
        await async_run_billing_sync(MagicMock(), coord)

    assert save.await_args.args[2].billing_last_error == expected
    assert coord.billing_freshness.last_error == expected
    assert expected in caplog.text
    for value in private_values:
        assert value not in caplog.text
