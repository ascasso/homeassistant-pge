from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

import custom_components.pge_energy as pge
from custom_components.pge_energy import backfill as backfill_mod
from custom_components.pge_energy import store as store_mod
from custom_components.pge_energy.alert_state import AlertState, FailureStreak
from custom_components.pge_energy.billing_models import BillingFreshness, TodSavingsSummary, TodSummarySnapshot
from custom_components.pge_energy.const import CONF_BEARER_TOKEN, CONF_DEVICE_KEY, CONF_REFRESH_CREDENTIAL
from custom_components.pge_energy.coordinator import PGECoordinator, clear_refresh_admission
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGERateLimitError,
    PGESchemaError,
    PGETokenRejectedError,
)
from custom_components.pge_energy.models import SyncProgressSnapshot, UsageInterval, UsageResolution, UsageResponse
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import local_day_bounds, today_local
from tests.loaded_entries import add_loaded_entry


def _full_day_intervals(day: date, account_key: str = "key") -> list[UsageInterval]:
    day_start, day_end = local_day_bounds(day)
    intervals: list[UsageInterval] = []
    cursor = day_start
    while cursor < day_end:
        intervals.append(
            UsageInterval(
                account_key=account_key,
                resolution=UsageResolution.HOURLY,
                start=cursor,
                end=cursor + timedelta(hours=1),
                kwh=Decimal("1.0"),
                amount=Decimal("0.1"),
                temperature=None,
                usage_status=None,
                interval_size=None,
                source_timestamp=None,
            )
        )
        cursor += timedelta(hours=1)
    return intervals


def _make_coordinator(*, auth_mode: str = "credential", **entry_data) -> PGECoordinator:
    hass = MagicMock()
    hass.config_entries.async_update_entry = MagicMock()
    # Every poll now flushes the alert state (fork issue 202), so a poll whose
    # test does not patch the Store makes an enqueued save. Close its debounce
    # coroutine instead of leaving it unawaited on a mock.
    hass.async_create_background_task = MagicMock(side_effect=lambda coro, **_kwargs: coro.close())
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {
        "account_id": "acct",
        "account_key": "keykeykeykeykeyk",
        "correction_window": 2,
        **entry_data,
    }
    auth = MagicMock()
    auth.account_key = "keykeykeykeykeyk"
    auth.auth_mode = auth_mode
    auth.ensure_valid_token = AsyncMock(return_value="tok")
    auth.force_renew = AsyncMock(return_value="tok2")
    auth.persistable_auth_data = MagicMock(return_value={"bearer_token": "tok"})
    auth.cognito_rate_limit_remaining_seconds = MagicMock(return_value=0.0)
    auth.password_rejected = False
    auth.password_mfa_required = False
    client = MagicMock()
    coord = PGECoordinator(hass, entry, auth, client)
    # The record of parked totals is built: these tests are not about its migration.
    coord._import_store = ImportStoreData(account_key="keykeykeykeykeyk", coarse_provenance_migration_done=True)
    return coord


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_refresh", "new_device"),
    [
        ("new-refresh", "new-device"),
        ("initial-refresh", "new-device"),
        ("new-refresh", "initial-device"),
        ("new-refresh", None),
    ],
    ids=["replacement-pair", "device-only", "refresh-only", "unbound-replacement"],
)
async def test_inflight_auth_write_does_not_overwrite_replacement_credentials(new_refresh, new_device):
    coord = _make_coordinator(**{CONF_REFRESH_CREDENTIAL: "initial-refresh", CONF_DEVICE_KEY: "initial-device"})
    saved = {**coord.entry.data, CONF_BEARER_TOKEN: "new-bearer", CONF_REFRESH_CREDENTIAL: new_refresh}
    if new_device is None:
        del saved[CONF_DEVICE_KEY]
    else:
        saved[CONF_DEVICE_KEY] = new_device
    coord.entry.data = saved.copy()
    coord.auth_manager.persistable_auth_data.return_value = {
        CONF_BEARER_TOKEN: "stale-bearer",
        CONF_REFRESH_CREDENTIAL: "stale-rotation",
        CONF_DEVICE_KEY: "initial-device",
    }

    coord.persist_auth_to_entry()

    coord.hass.config_entries.async_update_entry.assert_not_called()
    assert coord.entry.data == saved


@pytest.mark.asyncio
async def test_auth_write_persists_successive_rotations_for_the_loaded_binding():
    coord = _make_coordinator(**{CONF_REFRESH_CREDENTIAL: "initial-refresh", CONF_DEVICE_KEY: "device"})

    def update(entry, *, data):
        entry.data = data

    coord.hass.config_entries.async_update_entry.side_effect = update
    for generation in range(1, 3):
        coord.auth_manager.persistable_auth_data.return_value = {
            CONF_BEARER_TOKEN: f"bearer-{generation}",
            CONF_REFRESH_CREDENTIAL: f"refresh-{generation}",
            CONF_DEVICE_KEY: "device",
        }
        coord.persist_auth_to_entry()
        assert coord.entry.data[CONF_BEARER_TOKEN] == f"bearer-{generation}"
        assert coord.entry.data[CONF_REFRESH_CREDENTIAL] == f"refresh-{generation}"
        assert coord.entry.data[CONF_DEVICE_KEY] == "device"


@pytest.mark.asyncio
async def test_correction_window_refetches_completed_days():
    coord = _make_coordinator()
    completed = (today_local() - timedelta(days=1)).isoformat()
    coord._import_store.completed_local_dates = [completed]

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(1)),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
    ):
        data = await coord._async_update_data()

    # Window is 2 days → at least yesterday + today (+ maybe day before)
    assert coord.async_get_usage_with_auth_retry.await_count >= 2
    # Completed yesterday must still be requested
    requested_starts = [call.args[0] for call in coord.async_get_usage_with_auth_retry.await_args_list]
    assert any(
        s.astimezone(local_day_bounds(today_local())[0].tzinfo).date().isoformat() == completed
        for s in requested_starts
    )
    assert "intervals" in data


@pytest.mark.asyncio
async def test_401_renew_retry_once():
    coord = _make_coordinator(auth_mode="credential")
    coord.client.get_usage = AsyncMock(
        side_effect=[
            PGEAuthenticationError("401"),
            UsageResponse(
                resolution=UsageResolution.HOURLY,
                intervals=[],
                total_kwh=None,
                total_cost=None,
                is_tod=None,
                acct_type=None,
            ),
        ]
    )
    resp = await coord.async_get_usage_with_auth_retry(
        datetime.now(UTC) - timedelta(hours=1),
        datetime.now(UTC),
    )
    assert resp.intervals == []
    coord.auth_manager.force_renew.assert_awaited_once()


@pytest.mark.asyncio
async def test_all_days_failed_raises_update_failed_without_retained_state():
    coord = _make_coordinator()
    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=PGESchemaError("bad"))
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()
    assert coord._last_successful_update is None


@pytest.mark.asyncio
async def test_all_days_failed_keeps_recent_intervals():
    """A failed correction poll must not wipe tip intervals already downloaded."""
    coord = _make_coordinator()
    yesterday = today_local() - timedelta(days=1)
    prior = _full_day_intervals(yesterday)
    coord._recent_intervals = list(prior)
    coord.data = {"intervals": list(prior), "failed_days": []}
    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=PGESchemaError("bad"))
    with patch(
        "custom_components.pge_energy.coordinator.async_save_import_state",
        AsyncMock(),
    ):
        data = await coord._async_update_data()
    assert data["stale"] is True
    assert coord.recent_intervals == prior
    assert coord._last_api_error


@pytest.mark.asyncio
async def test_partial_correction_merges_tip_intervals():
    """Successful older days must not drop retained tip hours for a failed newer day."""
    coord = _make_coordinator()
    entry = coord.entry
    entry.data = {**entry.data, "correction_window": 2}
    older = today_local() - timedelta(days=2)
    newer = today_local() - timedelta(days=1)
    older_iv = _full_day_intervals(older)
    newer_iv = _full_day_intervals(newer)
    # Retained tip is the newer day (what sensors currently show).
    coord._recent_intervals = list(newer_iv)
    coord._import_store.completed_local_dates = [older.isoformat(), newer.isoformat()]
    coord.data = {"intervals": list(newer_iv), "failed_days": []}

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        if day == newer:
            raise PGESchemaError("newer day boom")
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(imported=24, cost_failed_days=())),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ),
        patch.object(coord, "async_refresh_lifetime_totals", AsyncMock()),
    ):
        await coord._async_update_data()

    tip_starts = {iv.start for iv in coord.recent_intervals}
    assert any(iv.start in tip_starts for iv in newer_iv)
    assert any(iv.start in tip_starts for iv in older_iv)
    assert max(iv.end for iv in coord.recent_intervals) == max(iv.end for iv in newer_iv)


@pytest.mark.asyncio
async def test_auth_fail_keeps_retained_data_and_requests_reauth():
    coord = _make_coordinator(auth_mode="credential")
    yesterday = today_local() - timedelta(days=1)
    prior = _full_day_intervals(yesterday)
    coord._recent_intervals = list(prior)
    coord._lifetime_energy_kwh = 123.0
    coord.data = {"intervals": list(prior), "failed_days": []}
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEAuthenticationError("bad pw"))
    coord.entry.async_start_reauth = MagicMock()

    data = await coord._async_update_data()
    assert data["stale"] is True
    assert coord.recent_intervals == prior
    assert coord.lifetime_energy_kwh == 123.0
    assert coord._reauth_requested is True
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)


@pytest.mark.asyncio
async def test_auth_fail_without_retained_state_raises():
    from homeassistant.exceptions import ConfigEntryAuthFailed

    empty = _make_coordinator(auth_mode="credential")
    empty.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEAuthenticationError("bad pw"))
    empty.entry.async_start_reauth = MagicMock()
    with pytest.raises(ConfigEntryAuthFailed):
        await empty._async_update_data()


@pytest.mark.asyncio
async def test_auth_connection_error_keeps_retained_data():
    coord = _make_coordinator(auth_mode="credential")
    yesterday = today_local() - timedelta(days=1)
    prior = _full_day_intervals(yesterday)
    coord._recent_intervals = list(prior)
    coord._lifetime_energy_kwh = 99.0
    coord.data = {"intervals": list(prior), "failed_days": []}
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEConnectionError("DNS timeout contacting Apigee"))

    data = await coord._async_update_data()
    assert data["stale"] is True
    assert coord.recent_intervals == prior
    assert coord.lifetime_energy_kwh == 99.0
    assert "DNS timeout" in (coord._last_api_error or "")


@pytest.mark.asyncio
async def test_cold_boot_connection_error_restores_sensor_snapshots():
    """Store tip/billing snapshots must keep sensors warm after a failed first poll."""
    from custom_components.pge_energy.billing_models import AccountSnapshot, BillDetails
    from custom_components.pge_energy.models import tip_intervals_to_store

    yesterday = today_local() - timedelta(days=1)
    prior = _full_day_intervals(yesterday)
    bill = BillDetails(
        amount_due=194.07,
        kwh=864.0,
        period_start=datetime(2026, 7, 6, tzinfo=UTC),
        period_end=datetime(2026, 8, 5, tzinfo=UTC),
    )
    account = AccountSnapshot(
        account_number="0000000000",
        amount_due=194.07,
        due_date=datetime(2026, 8, 31, tzinfo=UTC),
        last_payment_amount=300.13,
        last_payment_date=datetime(2026, 7, 30, tzinfo=UTC),
        bill=bill,
    )
    store = ImportStoreData(
        account_key="keykeykeykeykeyk",
        completed_local_dates=[yesterday.isoformat()],
        tip_intervals=tip_intervals_to_store(prior),
        account_snapshot=account.to_dict(),
        last_successful_update=datetime(2026, 8, 10, 8, 0, tzinfo=UTC).isoformat(),
        newest_interval=prior[-1].end.isoformat(),
        billing_last_success=datetime(2026, 8, 10, 8, 0, tzinfo=UTC).isoformat(),
    )
    coord = _make_coordinator(auth_mode="credential")
    # Cold boot: memory empty; only Store has tip/billing.
    coord.data = None
    coord._recent_intervals = []
    coord.account_snapshot = None
    coord._lifetime_energy_kwh = None
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_load_import_state",
            AsyncMock(return_value=store),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_refresh_lifetime_totals",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_refresh_billing_lifetime_totals",
            AsyncMock(return_value=(100.0, 200.0)),
        ),
    ):
        await coord.async_load_store()

    assert len(coord.recent_intervals) == len(prior)
    assert coord.account_snapshot is not None
    assert coord.account_snapshot.amount_due == 194.07
    assert coord.lifetime_payments_usd == 100.0
    assert coord.lifetime_billed_usd == 200.0
    assert coord.data is not None

    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEConnectionError("DNS timeout contacting Apigee"))
    data = await coord._async_update_data()
    assert data["stale"] is True
    assert len(coord.recent_intervals) == len(prior)
    assert coord.account_snapshot.amount_due == 194.07
    assert "DNS timeout" in (coord._last_api_error or "")


@pytest.mark.asyncio
async def test_load_store_accepts_a_store_with_the_removed_tod_snapshot_key():
    """A Store from before fork issue 57 still loads; the portal snapshot is ignored, not restored."""
    raw = ImportStoreData(account_key="keykeykeykeykeyk").to_dict()
    raw["tod_snapshot"] = {"rates": {"off_peak": 0.09}, "savings_total": 12.5}
    store = ImportStoreData.from_dict(raw)
    coord = _make_coordinator(auth_mode="credential")
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_load_import_state",
            AsyncMock(return_value=store),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_refresh_lifetime_totals",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_refresh_billing_lifetime_totals",
            AsyncMock(return_value=(None, None)),
        ),
    ):
        await coord.async_load_store()

    assert not hasattr(coord, "tod_snapshot")
    assert "tod_snapshot" not in coord.import_store.to_dict()
    # No PGE Time of Day comparison was stored either (fork issue 214).
    assert coord.tod_summary is None


@pytest.mark.asyncio
async def test_load_store_rehydrates_the_pge_tod_summary():
    """The last-good Time of Day vs Basic comparison is back before the first poll (fork issue 214)."""
    snapshot = TodSummarySnapshot(
        enrollment_status="Enrolled",
        summary=TodSavingsSummary(delta_basic_to_tod_amount=-3.25, number_of_calculated_bills=2),
    )
    store = ImportStoreData(account_key="keykeykeykeykeyk", tod_summary_snapshot=snapshot.to_dict())
    coord = _make_coordinator(auth_mode="credential")
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_load_import_state",
            AsyncMock(return_value=store),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_refresh_lifetime_totals",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_refresh_billing_lifetime_totals",
            AsyncMock(return_value=(None, None)),
        ),
    ):
        await coord.async_load_store()

    assert coord.tod_summary == snapshot


@pytest.mark.asyncio
async def test_import_soft_fail_persists_tip_intervals():
    """Recorder import failure must still leave tip intervals on the Store."""
    coord = _make_coordinator()
    saved_tip_lengths: list[int] = []

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    async def capture_save(hass, entry_id, store, critical=False):
        saved_tip_lengths.append(len(store.tip_intervals or []))

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(side_effect=RuntimeError("recorder import failed")),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(side_effect=capture_save),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ),
    ):
        data = await coord._async_update_data()

    assert data.get("stale") is True
    assert len(coord.recent_intervals) > 0
    assert any(n > 0 for n in saved_tip_lengths)
    assert coord._last_api_error


@pytest.mark.asyncio
async def test_correction_import_failure_leaves_days_incomplete():
    """A hard import failure soft-fails the poll; the hourly days stay incomplete, no marker is set."""
    coord = _make_coordinator()
    repair = AsyncMock()
    coord.async_repair_dirty_if_needed = repair

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(side_effect=RuntimeError("recorder exploded mid-import")),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ),
    ):
        data = await coord._async_update_data()

    # An hourly import sets no recovery marker (fork issue 52): the next poll
    # imports the same days again and that rewrites every sum.
    assert coord._import_store.dirty_from is None
    assert coord._import_store.completed_local_dates == []
    # The transaction still asks for a repair after the lock is released;
    # with no marker the real repair returns at once.
    repair.assert_awaited_once()
    assert data.get("stale") is True


@pytest.mark.asyncio
async def test_correction_skips_import_when_recovery_marker_pending():
    """Correction polls never import over another importer's pending boundary."""
    coord = _make_coordinator()
    pending_boundary = "2023-12-01T00:00:00+00:00"
    coord._import_store.dirty_from = pending_boundary
    repair = AsyncMock()
    coord.async_repair_dirty_if_needed = repair

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    record_import = AsyncMock(return_value=ImportBaselineResult(1))

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            record_import,
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ),
    ):
        data = await coord._async_update_data()

    record_import.assert_not_awaited()
    # The pending boundary was left untouched for its owner's repair.
    assert coord._import_store.dirty_from == pending_boundary
    repair.assert_awaited_once()
    assert data.get("stale") is True


@pytest.mark.asyncio
async def test_cognito_rate_limit_keeps_retained_data_without_reauth():
    from custom_components.pge_energy.exceptions import PGERateLimitError

    coord = _make_coordinator(auth_mode="credential")
    yesterday = today_local() - timedelta(days=1)
    prior = _full_day_intervals(yesterday)
    coord._recent_intervals = list(prior)
    coord._lifetime_energy_kwh = 50.0
    coord.data = {"intervals": list(prior), "failed_days": []}
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGERateLimitError("rate limited", retry_after=60))
    # Longer than any sync-clock-stretched polling interval so Cognito cooldown wins.
    coord.auth_manager.cognito_rate_limit_remaining_seconds = MagicMock(return_value=50_000.0)
    coord.entry.async_start_reauth = MagicMock()

    data = await coord._async_update_data()
    assert data["stale"] is True
    assert coord.recent_intervals == prior
    assert coord._reauth_requested is False
    coord.entry.async_start_reauth.assert_not_called()
    assert coord.update_interval == timedelta(seconds=50_000)


@pytest.mark.asyncio
async def test_try_reserve_backfill_rejects_overlap():
    coord = _make_coordinator()
    assert coord.try_reserve_backfill() is True
    assert coord.try_reserve_backfill() is False
    coord.release_backfill_reservation()
    assert coord.try_reserve_backfill() is True


@pytest.mark.asyncio
async def test_try_reserve_backfill_blocked_during_refresh_job():
    coord = _make_coordinator()

    def _fake_create_background_task(coro, name="", eager_start=False):
        coro.close()
        return MagicMock()

    coord.hass.async_create_background_task = MagicMock(side_effect=_fake_create_background_task)
    with patch(
        "custom_components.pge_energy.coordinator.async_save_import_state",
        AsyncMock(),
    ):
        await coord.async_start_refresh_job()
    assert coord.sync_job_in_progress is True
    assert coord.sync_progress.status == "refreshing"
    assert coord.try_reserve_backfill() is False
    coord.hass.async_create_background_task.assert_called_once()


@pytest.mark.asyncio
async def test_poll_invokes_billing_sync_after_usage_import():
    coord = _make_coordinator()

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(1)),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ) as billing,
    ):
        data = await coord._async_update_data()

    billing.assert_awaited_once()
    assert "intervals" in data


@pytest.mark.asyncio
async def test_billing_skipped_when_usage_hard_fails():
    coord = _make_coordinator()
    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=PGESchemaError("bad"))
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ) as billing,
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()
    billing.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_refresh_tracks_progress_and_completes():
    coord = _make_coordinator()
    coord._refresh_job_active = True
    coord.begin_sync_job(
        status="refreshing",
        phase="correction",
        total=2,
        message="Correction 0/2",
    )

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(1)),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
    ):
        await coord._async_update_data()

    assert coord.sync_progress.status == "complete"
    assert coord.sync_progress.percent == 100
    assert coord.sync_job_in_progress is False


@pytest.mark.asyncio
async def test_incomplete_yesterday_still_imports_and_demotes_completed():
    """Regression: 02:00 poll must not skip import when hourly is still gappy."""
    coord = _make_coordinator()
    yesterday = today_local() - timedelta(days=1)
    coord._import_store.completed_local_dates = [yesterday.isoformat()]
    imported: list[UsageInterval] = []

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        if day == yesterday:
            # Only 3 hours — validates as gap / incomplete closed day.
            day_start, _ = local_day_bounds(day)
            return UsageResponse(
                resolution=UsageResolution.HOURLY,
                intervals=_full_day_intervals(day)[:3],
                total_kwh=None,
                total_cost=None,
                is_tod=None,
                acct_type=None,
            )
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=[],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    async def capture_import(hass, account_key, intervals, include_cost=True, account_id=None, coarse_record=None):
        imported.extend(intervals)
        return ImportBaselineResult(len(intervals))

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(side_effect=capture_import),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ),
    ):
        await coord._async_update_data()

    assert len(imported) == 3
    assert yesterday.isoformat() not in coord._import_store.completed_local_dates
    assert yesterday.isoformat() in coord._import_store.failed_local_dates
    assert coord._catchup_retry is True
    assert coord.update_interval == timedelta(hours=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["empty", "prefix", "hole", "transport", "ack"])
async def test_only_unpublished_yesterday_is_waiting(failure):
    coord = _make_coordinator()
    today = today_local()
    yesterday = today - timedelta(days=1)
    iso = yesterday.isoformat()
    # Yesterday may have been waiting when a real failure occurred on a subsequent poll.
    coord.import_store.record_failure(iso, awaiting=True)
    coord.async_save_store = AsyncMock()
    coord.async_refresh_lifetime_totals = AsyncMock()
    coord._refresh_job_active = True
    last_ok = datetime.now(UTC) - timedelta(hours=5)
    coord._last_successful_update = last_ok

    async def fetch(start, end):
        day = start.date()
        intervals = _full_day_intervals(day) if day < today else []
        if day == yesterday:
            if failure == "transport":
                raise PGEConnectionError("timeout")
            if failure == "hole":
                del intervals[5]
            else:
                intervals = [] if failure == "empty" else intervals[:3]
        return UsageResponse(UsageResolution.HOURLY, intervals, None, None, None, None)

    coord.async_get_usage_with_auth_retry = fetch
    result = ImportBaselineResult(24, cost_failed_days=(iso,) if failure == "ack" else ())
    with (
        patch("custom_components.pge_energy.coordinator.async_import_with_baseline", AsyncMock(return_value=result)),
        patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
    ):
        data = await coord._async_update_data()

    waiting = failure in {"empty", "prefix"}
    assert coord.last_poll_at > last_ok
    assert coord.freshness.last_successful_update == last_ok
    assert coord.update_interval == timedelta(hours=2)
    assert coord.import_store.pending_publication == (iso if waiting else None)
    assert coord.sync_progress.status == ("complete" if waiting else "failed")
    assert data["failed_days"] == ([] if waiting else [iso])
    assert coord.freshness.last_api_error == (None if waiting else f"failed_days={iso}")
    assert coord.failed_ranges == ([] if waiting else [local_day_bounds(yesterday)])
    assert iso not in coord.import_store.completed_local_dates


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [PGEAuthenticationError("expired"), PGERateLimitError("slow down")])
async def test_failed_poll_does_not_claim_a_new_usage_check(error):
    coord = _make_coordinator()
    coord._recent_intervals = _full_day_intervals(today_local() - timedelta(days=1))
    checked = datetime.now(UTC) - timedelta(hours=4)
    coord.last_poll_at = checked
    coord.auth_manager.ensure_valid_token.side_effect = error

    result = await coord._async_update_data()

    assert result["stale"]
    assert coord.last_poll_at == checked
    coord.client.get_usage.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reauth"),
    [
        (PGEAuthenticationError("refresh refused"), True),
        (PGETokenRejectedError("fresh bearer refused"), False),
        (PGECaptchaUnsupportedError("captcha"), False),
        (PGERateLimitError("slow down"), False),
    ],
)
async def test_historical_retry_stop_uses_poll_policy_after_successful_import(error, reauth):
    coord = _make_coordinator()
    coord.entry.options = {"include_billing": False}
    coord.async_save_store = AsyncMock()
    coord.async_refresh_lifetime_totals = AsyncMock()
    today = today_local()
    old = today - timedelta(days=9)
    coord.import_store.failed_local_dates = [old.isoformat()]
    prior = datetime.now(UTC) - timedelta(hours=4)
    coord.last_poll_at = coord._last_successful_update = prior

    async def fetch(start, end, resolution=UsageResolution.HOURLY):
        if start.date() == old:
            raise error
        rows = _full_day_intervals(start.date()) if start.date() < today else []
        return UsageResponse(resolution, rows, None, None, None, None)

    coord.async_get_usage_with_auth_retry = fetch
    with patch(
        "custom_components.pge_energy.coordinator.async_import_with_baseline",
        AsyncMock(return_value=ImportBaselineResult(48)),
    ):
        result = await coord._async_update_data()

    assert result["stale"]
    assert coord.last_poll_at == coord.freshness.last_successful_update == prior
    assert coord.freshness.last_api_error
    assert coord.import_store.failed_local_dates == [old.isoformat()]
    assert (today - timedelta(days=1)).isoformat() in coord.import_store.completed_local_dates
    assert coord.import_store.alert_state.usage.count == 1
    assert coord.import_store.alert_state.auth.count == int(reauth)
    assert coord.entry.async_start_reauth.call_count == int(reauth)


@pytest.mark.asyncio
async def test_older_retries_rotate_without_overwriting_the_tip_or_dropping_unverified_days():
    coord = _make_coordinator()
    coord.entry.options = {"hourly_backfill_days": 10, "include_billing": False}
    # A billing error restored from the Store must not block retries after disabling billing.
    coord.billing_freshness = BillingFreshness(last_success=datetime.now(UTC), last_error="old billing outage")
    coord.async_save_store = AsyncMock()
    coord.async_refresh_lifetime_totals = AsyncMock()
    today = today_local()
    stale, good, too_old = (today - timedelta(days=n) for n in (10, 8, 11))
    coord.import_store.failed_local_dates = [day.isoformat() for day in (too_old, good, stale)]
    requested = []

    async def fetch(start, end, resolution=UsageResolution.HOURLY):
        day = start.date()
        requested.append(day)
        rows = _full_day_intervals(day)
        if day == stale:
            rows = rows[:3]
        elif day == today:
            rows = rows[:1]
        return UsageResponse(UsageResolution.HOURLY, rows, Decimal(day.day), None, None, None)

    coord.async_get_usage_with_auth_retry = fetch
    retry_import = AsyncMock(return_value=ImportBaselineResult(24))
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(49)),
        ),
        patch("custom_components.pge_energy.backfill.async_import_with_baseline", retry_import),
    ):
        for expected in (stale, good):
            clear_refresh_admission(coord.entry.entry_id)
            requested.clear()
            data = await coord._async_update_data()
            assert [d for d in requested if d in (stale, good, too_old)] == [expected]
            assert requested.count(today - timedelta(days=1)) == 1
            assert data["total_kwh"] == today.day
            assert all(iv.start.date() not in {good, stale} for iv in coord.recent_intervals)
            assert coord.freshness.last_successful_update is not None
            assert coord.freshness.last_api_error is None
            if expected == stale:
                retry_import.assert_not_awaited()

    retry_import.assert_awaited_once()
    assert retry_import.await_args.args[2] == _full_day_intervals(good)

    assert coord.import_store.failed_local_dates == [too_old.isoformat(), stale.isoformat()]
    assert good.isoformat() in coord.import_store.completed_local_dates
    assert coord.day_failure_counts() == (0, 2)
    assert coord.billing_freshness.last_error == "old billing outage"


@pytest.mark.asyncio
async def test_old_failure_survives_recorder_refusal_and_waits_while_backfill_runs():
    coord = _make_coordinator()
    coord.async_save_store = AsyncMock()
    coord.async_refresh_lifetime_totals = AsyncMock()
    old = today_local() - timedelta(days=8)
    iso = old.isoformat()
    coord.import_store.failed_local_dates = [iso]
    requested = []

    async def fetch(start, end, resolution=UsageResolution.HOURLY):
        requested.append(start.date())
        rows = _full_day_intervals(start.date()) if start.date() < today_local() else []
        return UsageResponse(UsageResolution.HOURLY, rows, None, None, None, None)

    coord.async_get_usage_with_auth_retry = fetch
    recorder = AsyncMock(return_value=ImportBaselineResult(48))
    retry_import = AsyncMock(return_value=ImportBaselineResult(24, cost_failed_days=(iso,)))
    with (
        patch("custom_components.pge_energy.coordinator.async_import_with_baseline", recorder),
        patch("custom_components.pge_energy.backfill.async_import_with_baseline", retry_import),
        patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
    ):
        coord._backfill_in_progress = True
        await coord._async_update_data()
        assert old not in requested
        coord._backfill_in_progress = False
        clear_refresh_admission(coord.entry.entry_id)
        data = await coord._async_update_data()
    assert requested.count(old) == 1
    assert coord.import_store.failed_local_dates == [iso]
    assert iso not in coord.import_store.completed_local_dates
    assert data["failed_days"] == []
    assert coord.import_store.unresolved_dates() == {iso}


def _capture_services(hass) -> dict:
    handlers: dict = {}
    with patch(
        "custom_components.pge_energy.async_register_admin_service",
        side_effect=lambda _hass, _domain, name, handler, _schema: handlers.setdefault(name, handler),
    ):
        pge._async_setup_services(hass)
    return handlers


@pytest.mark.asyncio
async def test_manual_retry_recorder_failure_on_waiting_yesterday_stays_a_failure():
    """PGE now serves the whole day but the import fails: the day is a failure, not waiting."""
    coord = _make_coordinator()
    coord.entry.options = {}
    coord.async_save_store = AsyncMock()
    yesterday = today_local() - timedelta(days=1)
    iso = yesterday.isoformat()
    # What a poll leaves while yesterday waits for PGE: a complete job and no error.
    coord.import_store.record_failure(iso, awaiting=True)
    coord._sync_progress = SyncProgressSnapshot(status="complete", message="Refresh done")
    assert coord.freshness.last_api_error is None

    async def fetch(start, end, resolution=UsageResolution.HOURLY):
        return UsageResponse(UsageResolution.HOURLY, _full_day_intervals(start.date()), None, None, None, None)

    coord.async_get_usage_with_auth_retry = fetch
    handlers = _capture_services(coord.hass)
    add_loaded_entry(coord.hass, coord)
    with patch(
        "custom_components.pge_energy.backfill.async_import_with_baseline",
        AsyncMock(side_effect=RuntimeError("recorder write failed")),
    ):
        await handlers["retry_failed_ranges"](SimpleNamespace(data={"entry_id": coord.entry.entry_id}))

    assert coord.import_store.pending_publication is None
    assert coord.import_store.unresolved_dates() == {iso}
    assert coord.day_failure_counts() == (1, 0)
    assert iso not in coord.import_store.completed_local_dates
    assert coord.sync_progress.status == "failed"
    assert coord.sync_progress.error == f"failed_days={iso}"
    assert coord.freshness.last_api_error == f"failed_days={iso}"

    # A later poll that completes the day clears the failure the retry reported.
    coord.import_store.failed_local_dates.clear()
    await coord.async_clear_resolved_day_errors()
    assert coord.sync_progress.status == "complete"
    assert coord.freshness.last_api_error is None


@pytest.mark.asyncio
async def test_manual_retry_keeps_a_login_error_and_another_jobs_failure():
    coord = _make_coordinator()
    coord.async_save_store = AsyncMock()
    iso = (today_local() - timedelta(days=1)).isoformat()
    coord.import_store.record_failure(iso)
    coord._sync_progress = SyncProgressSnapshot(status="failed", error="Backfill could not start: login failed")
    coord._last_api_error = "Authentication failed: refresh refused [PGEAuthenticationError]"
    await coord.async_settle_retry_day_errors()
    assert coord.freshness.last_api_error.startswith("Authentication failed")
    assert coord.sync_progress.error == "Backfill could not start: login failed"

    coord._last_api_error = None
    await coord.async_settle_retry_day_errors()
    assert coord.freshness.last_api_error == f"failed_days={iso}"
    assert coord.sync_progress.error == "Backfill could not start: login failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["gap", "transport", "gap_in_window"])
async def test_retry_of_a_completed_day_keeps_its_data(answer):
    """A day imported whole and failed by a later correction fetch leaves the list when PGE serves less."""
    coord = _make_coordinator()
    coord.entry.options = {}
    old = today_local() - timedelta(days=1 if answer == "gap_in_window" else 20)
    iso = old.isoformat()
    coord.import_store.completed_local_dates = [iso]
    coord.import_store.failed_local_dates = [iso]

    async def fetch(start, end, resolution=UsageResolution.HOURLY):
        if answer == "transport":
            raise PGEConnectionError("timeout")
        return UsageResponse(UsageResolution.HOURLY, _full_day_intervals(old)[:5], None, None, None, None)

    coord.async_get_usage_with_auth_retry = fetch
    recorder = AsyncMock(return_value=ImportBaselineResult(24))
    with patch("custom_components.pge_energy.backfill.async_import_with_baseline", recorder):
        await backfill_mod.async_retry_failed_ranges(coord.hass, coord)

    recorder.assert_not_awaited()
    assert coord.import_store.completed_local_dates == [iso]
    # A transport failure says nothing about the day: it stays on the list for a later retry.
    # Inside the correction window the next poll decides, so the record stays as well.
    assert coord.import_store.failed_local_dates == ([] if answer == "gap" else [iso])


@pytest.mark.asyncio
async def test_tracked_poll_marks_the_job_done_with_the_new_poll_time():
    """One message carries the finished job and the new poll time, so the panel redraws once."""
    coord = _make_coordinator()
    coord.async_save_store = AsyncMock()
    coord.async_refresh_lifetime_totals = AsyncMock()
    coord._refresh_job_active = True
    before = datetime.now(UTC) - timedelta(hours=4)
    coord.last_poll_at = before
    today = today_local()

    async def fetch(start, end, resolution=UsageResolution.HOURLY):
        rows = _full_day_intervals(start.date()) if start.date() < today else []
        return UsageResponse(UsageResolution.HOURLY, rows, None, None, None, None)

    coord.async_get_usage_with_auth_retry = fetch
    seen = []
    real_complete = coord.complete_sync_job

    def complete(**kwargs):
        seen.append(coord.last_poll_at)
        real_complete(**kwargs)

    coord.complete_sync_job = complete
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(48)),
        ),
        patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
    ):
        await coord._async_update_data()

    assert len(seen) == 1
    assert seen[0] > before
    assert coord.last_poll_at == seen[0]


@pytest.mark.asyncio
async def test_repaired_current_day_ends_its_failed_job_despite_older_gaps():
    coord = _make_coordinator()
    coord.async_save_store = AsyncMock()
    yesterday = (today_local() - timedelta(days=1)).isoformat()
    coord._sync_progress = SyncProgressSnapshot(status="failed", error=f"failed_days={yesterday}")
    coord.import_store.failed_local_dates = ["2022-03-01", yesterday]
    await coord.async_clear_resolved_day_errors()
    assert coord.sync_progress.status == "failed"  # yesterday still fails

    coord.import_store.failed_local_dates.remove(yesterday)  # a later poll repaired it
    await coord.async_clear_resolved_day_errors()
    assert coord.sync_progress.status == "complete"
    assert coord.sync_progress.error is None
    assert coord.day_failure_counts() == (0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", ["failed_days=2022-03-01", "Incomplete days=1 failed=1"])
async def test_repaired_last_historical_gap_does_not_reactivate_a_stale_failed_job(summary):
    coord = _make_coordinator()
    coord.async_save_store = AsyncMock()
    coord._sync_progress = SyncProgressSnapshot(status="failed", error=summary)
    coord.import_store.failed_local_dates = ["2022-03-01"]
    await coord.async_clear_resolved_day_errors()
    assert coord.sync_progress.status == "failed"  # preserve the actual job result while the gap remains

    coord.import_store.failed_local_dates.clear()
    await coord.async_clear_resolved_day_errors()
    assert coord.sync_progress.status == "complete"
    assert coord.sync_progress.error is None


def test_waiting_survives_reload_but_only_for_one_pacific_day():
    yesterday = (today_local() - timedelta(days=1)).isoformat()
    store = ImportStoreData.from_dict({"failed_local_dates": [yesterday]})
    assert store.unresolved_dates() == {yesterday}  # No proof of publication lag in a pre-upgrade Store.
    store.record_failure(yesterday, awaiting=True)
    loaded = ImportStoreData.from_dict(store.to_dict())
    assert loaded.pending_publication == yesterday
    assert not loaded.unresolved_dates()
    with patch.object(store_mod, "today_local", return_value=today_local() + timedelta(days=1)):
        assert loaded.pending_publication is None
        assert loaded.unresolved_dates() == {yesterday}


@pytest.mark.asyncio
async def test_complete_yesterday_clears_catchup_retry():
    coord = _make_coordinator()
    coord._catchup_retry = True

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(1)),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_run_billing_sync",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.resolve_polling_timedelta",
            return_value=timedelta(hours=22),
        ),
    ):
        await coord._async_update_data()

    assert coord._catchup_retry is False
    assert coord.update_interval == timedelta(hours=22)


@pytest.mark.asyncio
async def test_soft_fail_poll_contains_terminal_save_timeout():
    """A timed-out terminal write must not defeat the retained-data soft-fail."""
    coord = _make_coordinator()
    coord._import_store.completed_local_dates = ["2024-01-01"]

    async def _timeout_persist():
        raise TimeoutError

    coord.async_persist_sync_progress = _timeout_persist

    payload = await coord._async_soft_fail_poll("api down", tracking=True)
    assert payload["stale"] is True
    assert coord._last_api_error == "api down"


@pytest.mark.asyncio
async def test_correction_checkpoint_saves_hold_import_lock():
    """The hourly poll import makes no durable save; its clear-save is queued inside the import_lock."""
    coord = _make_coordinator()
    completed = (today_local() - timedelta(days=1)).isoformat()
    coord._import_store.completed_local_dates = [completed]

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)

    class _PriorOwnerClearsLock(asyncio.Lock):
        """A prior import_lock owner whose transaction cleared dirty_from."""

        def __init__(self, store: ImportStoreData) -> None:
            super().__init__()
            self._store = store

        async def acquire(self) -> None:
            await super().acquire()
            # Anything assigned BEFORE acquire is erased by the prior owner —
            # only a marker assigned INSIDE the locked section can survive.
            self._store.dirty_from = None

    coord.import_lock = _PriorOwnerClearsLock(coord._import_store)

    records: list[tuple[bool, bool, str | None]] = []  # (critical, locked, dirty_from)

    async def _rec_save(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        records.append((critical, coord.import_lock.locked(), data.dirty_from))

    async def _rec_import(*args, **kwargs):  # noqa: ARG002, ARG001
        records.append((True, coord.import_lock.locked(), "import"))
        return ImportBaselineResult(1)

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(side_effect=_rec_import),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(side_effect=_rec_save),
        ),
        # Billing saves through the coordinator too, after the import and
        # outside the import lock; it is not part of this transaction.
        patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
    ):
        await coord._async_update_data()

    # No durable save at all, and no save ever carried a marker (fork issue
    # 52: an all-HOURLY import has no write-ahead).
    assert [marker for critical, _locked, marker in records if critical] == ["import"], records
    assert all(marker in (None, "import") for _c, _l, marker in records), records
    # One save policy for every importer (fork issue 52): the clear-save is
    # enqueued, not inline, and still queued under the lock.
    after_import = records[records.index((True, True, "import")) + 1]
    assert after_import == (False, True, None)


@pytest.mark.asyncio
async def test_ten_polls_make_no_durable_store_write():
    """The hourly poll import makes no inline durable save (fork issue 52, step 5).

    Measured with the counting save below: before the change, 10 polls made
    10 critical saves (the pre-import marker) and 20 enqueued ones; now 0
    critical and 30 enqueued (the tip is now enqueued before the import),
    which the debounced writer coalesces.
    """
    coord = _make_coordinator()

    async def fake_usage(start, end, resolution=UsageResolution.HOURLY):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=fake_usage)
    saves: list[bool] = []

    async def _count_save(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        saves.append(critical)

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(1)),
        ),
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock(side_effect=_count_save)),
        patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
    ):
        for _ in range(10):
            data = await _poll(coord)
            assert not data.get("stale")

    assert coord._import_store.completed_local_dates
    # (critical, enqueued)
    assert (saves.count(True), saves.count(False)) == (0, 30)


@pytest.mark.asyncio
async def test_reset_checkpoint_waits_for_import_transaction():
    """Reset synchronizes on import_lock so it cannot erase a mid-import marker."""
    coord = _make_coordinator()
    clear_calls: list[bool] = []

    async def _rec_clear(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        clear_calls.append(coord.import_lock.locked())

    with patch(
        "custom_components.pge_energy.coordinator.async_save_import_state",
        AsyncMock(side_effect=_rec_clear),
    ):
        await coord.import_lock.acquire()  # an import transaction is active
        reset_task = asyncio.create_task(coord.async_reset_checkpoint())
        await asyncio.sleep(0.02)
        assert not reset_task.done()  # blocked behind the transaction
        coord.import_lock.release()
        await asyncio.wait_for(reset_task, 1)

    assert clear_calls == [True]  # the clear ran while holding import_lock


@pytest.mark.asyncio
async def test_reset_checkpoint_holds_backfill_reservation():
    """A new backfill cannot reserve the slot while a reset is in flight."""
    coord = _make_coordinator()

    async def _rec_clear(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        # Mid-reset (slow write): the slot must stay reserved.
        assert coord.try_reserve_backfill() is False

    with patch(
        "custom_components.pge_energy.coordinator.async_save_import_state",
        AsyncMock(side_effect=_rec_clear),
    ):
        await coord.async_reset_checkpoint()

    assert coord.backfill_in_progress is False  # released afterwards
    assert coord.try_reserve_backfill() is True


# Fork issue 87: a checkpoint reset clears usage import progress and keeps the
# rest of the Store. Every ImportStoreData field must be in exactly one set.
_RESET_FIELDS = {
    "target_start",
    "target_end",
    "completed_local_dates",
    "failed_local_dates",
    "pending_publication_date",
    "dirty_from",
    "last_commit",
    "last_imported_start",
    "last_imported_end",
    "sync_status",
    "sync_phase",
    "sync_done",
    "sync_total",
    "sync_percent",
    "sync_started_at",
    "sync_eta_seconds",
    "sync_message",
    "sync_error",
}
_KEPT_FIELDS = {
    "schema_version",
    "account_key",
    "billing_history_offset",
    "billing_history_total",
    "billing_history_complete",
    "billing_history_empty_runs",
    "billing_last_success",
    "billing_failed_pages",
    "billing_last_error",
    "billing_mirror_cleanup_done",
    "bill_avg_temp_mirror_cleanup_done",
    "signed_usage_split_migration_done",
    "coarse_kwh_dates",
    "coarse_cost_dates",
    "coarse_provenance_migration_done",
    "hourly_null_hours",
    "null_hours_migration_done",
    "bill_pdf_index",
    "bill_pdf_last_success",
    "bill_pdf_last_error",
    "bill_pdf_parse_cleanup_done",
    "net_metering_snapshot",
    "tod_summary_snapshot",
    "account_snapshot",
    "programs_snapshot",
    "tracker_estimates",
    "billing_statements",
    "billing_statements_known_for",
    "tip_intervals",
    "last_successful_update",
    "newest_interval",
    "api_host",
    "cognito_rate_limit_until",
    "ptr_scheduled_event",
    "ptr_seen_event_dates",
    "ptr_detected_event",
    "ptr_detection_initialized",
    "alert_state",
}


def _field_default(f: dataclasses.Field):
    return f.default_factory() if f.default_factory is not dataclasses.MISSING else f.default


def _filled_value(f: dataclasses.Field):
    default = _field_default(f)
    if isinstance(default, AlertState):
        return AlertState(
            usage=FailureStreak(count=7, since="2026-12-01T08:00:00+00:00", reason="connection", alerted=True),
            account_baseline={"bill_date": "2026-12-01"},
            programs_baseline={"time_of_day": True},
        )
    if isinstance(default, bool):
        return not default
    if isinstance(default, int):
        return default + 7
    if isinstance(default, list):
        return [f"{f.name}-item"]
    if isinstance(default, dict):
        return {f"{f.name}-key": "daily"}
    return f"{f.name}-value"


@pytest.mark.asyncio
async def test_reset_checkpoint_clears_import_progress_and_keeps_every_other_field():
    """Fill every Store field, reset, and check each one was cleared or kept."""
    fields = dataclasses.fields(ImportStoreData)
    names = {f.name for f in fields}
    assert not names - _RESET_FIELDS - _KEPT_FIELDS, "classify the new field as reset or kept"
    assert not _RESET_FIELDS & _KEPT_FIELDS
    assert names == _RESET_FIELDS | _KEPT_FIELDS
    assert set(store_mod.IMPORT_PROGRESS_FIELDS) == _RESET_FIELDS

    coord = _make_coordinator()
    store = coord._import_store
    filled = {}
    for f in fields:
        filled[f.name] = _filled_value(f)
        assert filled[f.name] != _field_default(f), f.name
        setattr(store, f.name, filled[f.name])
    coord._sync_progress = SyncProgressSnapshot(status="complete", phase="idle", done=3, total=3, percent=100)
    # The filled flag is False, so the reset would run the null-hour migration
    # first (fork issue 170); that path has its own tests.
    coord.async_null_hours_ready_locked = AsyncMock(return_value=True)
    saved: list[tuple[ImportStoreData, bool]] = []

    async def _rec_save(hass, entry_id, data, *, critical=True):  # noqa: ARG001
        saved.append((data, critical))

    with patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock(side_effect=_rec_save)):
        await coord.async_reset_checkpoint()

    assert coord.import_store is store  # reset in place, not replaced
    assert saved == [(store, True)]
    for f in fields:
        expected = _field_default(f) if f.name in _RESET_FIELDS else filled[f.name]
        assert getattr(store, f.name) == expected, f.name
    # In-memory mirrors of the reset fields follow.
    assert coord.checkpoint.last_imported_end is None
    assert coord.failed_ranges == []
    assert coord.sync_progress.status == "idle"
    assert coord.sync_progress.done == 0


@pytest.mark.asyncio
async def test_reset_save_lands_after_a_stalled_pre_reset_write(monkeypatch):
    """A pre-reset write stalls, the reset saves, the stall ends: disk holds the reset."""
    monkeypatch.setattr(store_mod, "IMPORT_STATE_SAVE_TIMEOUT", 0.05)
    release = asyncio.Event()
    disk: list[dict] = []

    class _StallFirstWrite:
        hass = None
        writes = 0

        async def async_save(self, payload):
            self.writes += 1
            if self.writes == 1:
                await release.wait()
            disk.append(payload)

    coord = _make_coordinator()
    coord.hass.async_create_background_task = lambda target, **_kw: asyncio.get_running_loop().create_task(target)
    store = coord._import_store
    store.completed_local_dates = ["2024-06-01"]
    store.target_start = "2024-06-01T00:00:00-07:00"
    store.target_end = "2024-06-02T00:00:00-07:00"
    store.ptr_scheduled_event = {"start": "2024-07-01T17:00:00-07:00"}
    try:
        with patch.object(store_mod, "_store_for_entry", return_value=_StallFirstWrite()):
            with pytest.raises(TimeoutError):
                await store_mod.async_save_import_state(coord.hass, "entry1", store, critical=True)
            with pytest.raises(TimeoutError):  # deferred behind the stalled write
                await coord.async_reset_checkpoint()
            assert disk == []
            release.set()
            state = store_mod._SAVE_STATES["entry1"]
            while state.running is not None or state.queued is not None:
                await asyncio.sleep(0)
    finally:
        store_mod._SAVE_STATES.pop("entry1", None)
        store_mod._STORES.pop("entry1", None)

    assert disk[0]["completed_local_dates"] == ["2024-06-01"]  # the stalled pre-reset write
    assert disk[-1]["completed_local_dates"] == []
    assert disk[-1]["target_start"] is None
    assert disk[-1]["ptr_scheduled_event"] == {"start": "2024-07-01T17:00:00-07:00"}


@pytest.mark.asyncio
async def test_repair_holds_import_lock_across_clear_and_save():
    """Repair, marker clear, and the durable clear-save share one import_lock."""
    coord = _make_coordinator()
    coord._import_store.dirty_from = "2024-05-01T00:00:00+00:00"
    events: list[tuple[str, bool]] = []
    marker_seen_by_save: list[str | None] = []

    async def fake_suffix_repair(hass, account_key, dirty, *, account_id=None):  # noqa: ARG001
        events.append(("repair", coord.import_lock.locked()))
        return None

    async def capture_save(hass, entry_id, store, critical=True):  # noqa: ARG001
        events.append(("save", coord.import_lock.locked()))
        marker_seen_by_save.append(store.dirty_from)
        return True

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_repair_suffix_sums",
            side_effect=fake_suffix_repair,
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            side_effect=capture_save,
        ),
    ):
        await coord.async_repair_dirty_if_needed()

    assert events == [("repair", True), ("save", True)]
    # The clear happens before the save while still holding the lock.
    assert marker_seen_by_save == [None]
    assert coord._import_store.dirty_from is None


@pytest.mark.asyncio
async def test_repair_contains_clear_save_timeout_and_restores_marker():
    """A timed-out clear-save never raises; the boundary stays in memory+disk."""
    coord = _make_coordinator()
    original_marker = "2024-06-01T00:00:00+00:00"
    coord._import_store.dirty_from = original_marker

    async def fail_save(hass, entry_id, store, critical=True):  # noqa: ARG001
        raise TimeoutError("storage stalled")

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_repair_suffix_sums",
            AsyncMock(),
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            side_effect=fail_save,
        ),
    ):
        # Must not propagate TimeoutError into poll/unload callers.
        await coord.async_repair_dirty_if_needed()

    # Memory matches the (stale) on-disk boundary so boot re-repairs harmlessly.
    assert coord._import_store.dirty_from == original_marker


@pytest.mark.asyncio
async def test_repair_rereads_marker_under_lock_and_clears_exactly_it():
    """A marker replaced while waiting on import_lock is repaired, not erased."""
    coord = _make_coordinator()
    stale_boundary = "2024-06-01T00:00:00+00:00"
    newer_boundary = "2024-07-01T00:00:00+00:00"
    coord._import_store.dirty_from = stale_boundary

    class _MutatingLock:
        """Simulates a newer boundary appearing before lock acquisition."""

        def __init__(self, inner, store):
            self._inner = inner
            self._store = store
            self.mutated = False

        async def __aenter__(self):
            if not self.mutated:
                self.mutated = True
                self._store.dirty_from = newer_boundary
            return await self._inner.__aenter__()

        async def __aexit__(self, *args):
            return await self._inner.__aexit__(*args)

    coord.import_lock = _MutatingLock(coord.import_lock, coord._import_store)

    repaired: list[str] = []

    async def fake_suffix_repair(hass, account_key, dirty, *, account_id=None):  # noqa: ARG001
        repaired.append(dirty.isoformat())
        return None

    with (
        patch(
            "custom_components.pge_energy.coordinator.async_repair_suffix_sums",
            side_effect=fake_suffix_repair,
        ),
        patch(
            "custom_components.pge_energy.coordinator.async_save_import_state",
            AsyncMock(return_value=True),
        ),
    ):
        await coord.async_repair_dirty_if_needed()

    # The NEWER boundary is what got repaired and cleared — not the stale one.
    assert repaired == [newer_boundary]
    assert coord._import_store.dirty_from is None


def _retain_usage(coord: PGECoordinator) -> list[UsageInterval]:
    yesterday = today_local() - timedelta(days=1)
    prior = _full_day_intervals(yesterday)
    coord._recent_intervals = list(prior)
    coord._lifetime_energy_kwh = 123.0
    coord.data = {"intervals": list(prior), "failed_days": []}
    return prior


def _bind_reauth(coord: PGECoordinator) -> list[object]:
    """Record each `entry.async_start_reauth(hass)` call the coordinator makes."""
    reauth_starts: list[object] = []
    coord.entry.async_start_reauth = MagicMock(side_effect=reauth_starts.append)
    return reauth_starts


async def _poll(coord: PGECoordinator) -> dict:
    """Run one scheduled poll.

    Reload admission admits one network refresh per entry per cooldown. A real
    scheduled poll arrives hours apart, so clear the window first; otherwise a
    second poll in the same test would be suppressed and test nothing.
    """
    clear_refresh_admission(coord.entry.entry_id)
    return await coord._async_update_data()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cause", "usage_error", "renew_error"),
    [
        (PGEAuthenticationError("PGE password reset required"), None, None),
        (PGEAuthenticationError("PGE login rejected (incorrect username or password)"), None, None),
        (PGEAuthenticationError("PGE Cognito login failed (HTTP 503)"), None, None),
        (None, PGEAuthenticationError("Token expired or invalid"), PGEAuthenticationError("Token expired or invalid")),
        (
            None,
            PGEAuthenticationError("Token expired or invalid"),
            PGEAuthenticationError("Token expired - reauthentication required"),
        ),
    ],
    ids=["password-reset", "incorrect-credentials", "cognito-http", "apigee-401", "legacy-expired-token"],
)
async def test_poll_auth_error_reports_reason_and_type(cause, usage_error, renew_error, caplog):
    """Initial login and failed renewals must keep the safe cause and class."""
    coord = _make_coordinator(auth_mode="credential")
    prior = _retain_usage(coord)
    coord._refresh_job_active = True
    coord.async_persist_sync_progress = AsyncMock()
    reauth_starts = _bind_reauth(coord)
    exposed = cause or renew_error
    assert exposed is not None
    if cause is not None:
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=cause)
    else:
        coord.client.get_usage = AsyncMock(side_effect=usage_error)
        coord.auth_manager.force_renew = AsyncMock(side_effect=renew_error)

    caplog.set_level(logging.ERROR, logger="custom_components.pge_energy.coordinator")
    data = await coord._async_update_data()

    assert data["stale"] is True
    assert coord.recent_intervals == prior
    detail = f"Authentication failed: {exposed} [{type(exposed).__name__}]"
    assert detail in (coord._last_api_error or "")
    assert detail in caplog.text
    assert "PGE poll failed (" in caplog.text
    assert "keeping previously downloaded data" in caplog.text
    assert "will retry" in caplog.text
    assert detail in (coord.sync_progress.error or "")
    assert coord.auth_manager.ensure_valid_token.await_args_list[0].kwargs.get("force") is True
    assert len(reauth_starts) == 1
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    if usage_error is not None:
        assert coord.client.get_usage.await_count == 1
        coord.auth_manager.force_renew.assert_awaited_once()


_SECRET_EMAIL = "user@example.com"
_SECRET_ACCOUNT = "123456789"
_SECRET_PERSON = "987654321"
_SECRET_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "dozjgNryP4J3jVmNHl0w5N_Z99UmkT1A1kK2kK2kK2k"
)
_SECRET_PASSWORD = "pw-SENTINEL-hunter2"
_SECRET_OPAQUE = "opaque-SENTINEL-token"
_SECRET_SENTINELS = (
    _SECRET_EMAIL,
    _SECRET_ACCOUNT,
    _SECRET_PERSON,
    _SECRET_JWT,
    _SECRET_PASSWORD,
    _SECRET_OPAQUE,
)


def _poisoned_graphql_auth_body() -> dict:
    message = (
        f"Unauthorized token for {_SECRET_EMAIL} account {_SECRET_ACCOUNT} "
        f"person {_SECRET_PERSON} jwt {_SECRET_JWT} password={_SECRET_PASSWORD} "
        f"bearer {_SECRET_OPAQUE}"
    )
    return {"errors": [{"message": message}]}


@pytest.mark.asyncio
async def test_poll_graphql_auth_error_does_not_expose_server_secrets(caplog):
    """Usage GraphQL auth text is classified, then the poll log stays free of secrets."""
    from custom_components.pge_energy.api import _parse_usage_response

    coord = _make_coordinator(auth_mode="credential")
    _retain_usage(coord)
    _bind_reauth(coord)

    async def _usage(*_args, **_kwargs):
        _parse_usage_response(_poisoned_graphql_auth_body(), UsageResolution.HOURLY, "key")

    coord.client.get_usage = AsyncMock(side_effect=_usage)
    caplog.set_level(logging.ERROR, logger="custom_components.pge_energy.coordinator")
    await coord._async_update_data()

    exposed = f"{coord._last_api_error or ''}\n{caplog.text}\n{coord.sync_progress.error or ''}"
    assert "unauthenticated" in (coord._last_api_error or "").lower()
    for sentinel in _SECRET_SENTINELS:
        assert sentinel not in exposed
    assert coord.client.get_usage.await_count == 2
    coord.auth_manager.force_renew.assert_awaited_once()


_CAPTCHA_REASON = "PGE login requires CAPTCHA/device challenge; unsupported"
_CAPTCHA_DETAIL = (
    "Automated login cannot complete this CAPTCHA/device challenge; "
    "re-entering the same password will not resolve it. "
    f"{_CAPTCHA_REASON} [PGECaptchaUnsupportedError]"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["initial", "proactive", "renew", "usage"])
async def test_poll_captcha_keeps_data_without_reauth(where):
    """CAPTCHA stops the attempt, keeps retained data, and does not ask for a password."""
    coord = _make_coordinator(auth_mode="credential")
    prior = _retain_usage(coord)
    reauth_starts = _bind_reauth(coord)
    challenge = PGECaptchaUnsupportedError(_CAPTCHA_REASON)
    if where == "initial":
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=challenge)
    elif where == "proactive":
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=["tok", challenge])
    elif where == "renew":
        coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
        coord.auth_manager.force_renew = AsyncMock(side_effect=challenge)
    else:
        coord.client.get_usage = AsyncMock(side_effect=challenge)

    data = await coord._async_update_data()

    assert data["stale"] is True
    assert data["intervals"] == prior
    assert coord.recent_intervals == prior
    assert coord.lifetime_energy_kwh == 123.0
    assert reauth_starts == []
    coord.entry.async_start_reauth.assert_not_called()
    assert _CAPTCHA_DETAIL in (coord._last_api_error or "")
    assert coord._reauth_requested is False
    if where == "initial":
        coord.client.get_usage.assert_not_called()
        coord.auth_manager.force_renew.assert_not_called()
    elif where == "proactive":
        assert coord.auth_manager.ensure_valid_token.await_count == 2
        coord.client.get_usage.assert_not_called()
        coord.auth_manager.force_renew.assert_not_called()
    elif where == "renew":
        assert coord.client.get_usage.await_count == 1
        coord.auth_manager.force_renew.assert_awaited_once()
    else:
        assert coord.client.get_usage.await_count == 1
        coord.auth_manager.force_renew.assert_not_called()


_TOKEN_REJECTED_REASON = "PGE rejected a token obtained 3s ago"
_TOKEN_REJECTED_DETAIL = f"Authentication failed: {_TOKEN_REJECTED_REASON} [PGETokenRejectedError]"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["initial", "proactive", "renew"])
async def test_poll_rejected_token_keeps_data_without_reauth(where):
    """The login budget stopping a poll is not a reason to ask for the password."""
    coord = _make_coordinator(auth_mode="credential")
    prior = _retain_usage(coord)
    reauth_starts = _bind_reauth(coord)
    rejected = PGETokenRejectedError(_TOKEN_REJECTED_REASON, retry_after=57.0)
    if where == "initial":
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=rejected)
    elif where == "proactive":
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=["tok", rejected])
    else:
        coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
        coord.auth_manager.force_renew = AsyncMock(side_effect=rejected)

    data = await coord._async_update_data()

    assert data["stale"] is True
    assert data["intervals"] == prior
    assert coord.recent_intervals == prior
    assert coord.lifetime_energy_kwh == 123.0
    assert reauth_starts == []
    coord.entry.async_start_reauth.assert_not_called()
    assert coord._reauth_requested is False
    assert coord._last_api_error == _TOKEN_REJECTED_DETAIL
    if where == "renew":
        assert coord.client.get_usage.await_count == 1
        coord.auth_manager.force_renew.assert_awaited_once()
    else:
        coord.client.get_usage.assert_not_called()
        coord.auth_manager.force_renew.assert_not_called()


@pytest.mark.asyncio
async def test_plain_auth_error_after_renewal_still_asks_for_the_password():
    """The contrast case: an auth error that is not a budget stop opens the prompt."""
    coord = _make_coordinator(auth_mode="credential")
    _retain_usage(coord)
    _bind_reauth(coord)
    coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    coord.auth_manager.force_renew = AsyncMock(side_effect=PGEAuthenticationError("PGE login not authorized"))

    data = await coord._async_update_data()

    assert data["stale"] is True
    coord.entry.async_start_reauth.assert_called_once_with(coord.hass)
    assert coord._reauth_requested is True


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["initial", "renew"])
async def test_rejected_token_without_retained_state_is_update_failure(where):
    """With nothing downloaded yet it is a failed update, not a reauthentication."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    coord = _make_coordinator(auth_mode="credential")
    reauth_starts = _bind_reauth(coord)
    coord.entry.async_start_reauth_if_available = MagicMock()
    rejected = PGETokenRejectedError(_TOKEN_REJECTED_REASON, retry_after=57.0)
    if where == "initial":
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=rejected)
    else:
        coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
        coord.auth_manager.force_renew = AsyncMock(side_effect=rejected)

    await coord._async_refresh(log_failures=False)

    assert isinstance(coord.last_exception, UpdateFailed)
    assert not isinstance(coord.last_exception, ConfigEntryAuthFailed)
    assert _TOKEN_REJECTED_DETAIL in str(coord.last_exception)
    assert reauth_starts == []
    coord.entry.async_start_reauth.assert_not_called()
    coord.entry.async_start_reauth_if_available.assert_not_called()
    assert coord.last_update_success is False


@pytest.mark.asyncio
async def test_monthly_captcha_does_not_force_renew():
    coord = _make_coordinator(auth_mode="credential")
    coord.client.get_monthly_usage_paged = AsyncMock(side_effect=PGECaptchaUnsupportedError(_CAPTCHA_REASON))
    with pytest.raises(PGECaptchaUnsupportedError):
        await coord.async_get_monthly_usage_with_auth_retry(datetime.now(UTC), datetime.now(UTC))
    assert coord.client.get_monthly_usage_paged.await_count == 1
    coord.auth_manager.force_renew.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("monthly", [False, True])
async def test_mfa_usage_does_not_force_renew(monthly):
    from custom_components.pge_energy.exceptions import PGEMfaUnsupportedError

    coord = _make_coordinator(auth_mode="credential")
    challenge = PGEMfaUnsupportedError("PGE login requires MFA")
    if monthly:
        coord.client.get_monthly_usage_paged = AsyncMock(side_effect=challenge)
        with pytest.raises(PGEMfaUnsupportedError):
            await coord.async_get_monthly_usage_with_auth_retry(datetime.now(UTC), datetime.now(UTC))
        assert coord.client.get_monthly_usage_paged.await_count == 1
    else:
        coord.client.get_usage = AsyncMock(side_effect=challenge)
        with pytest.raises(PGEMfaUnsupportedError):
            await coord.async_get_usage_with_auth_retry(datetime.now(UTC), datetime.now(UTC))
        assert coord.client.get_usage.await_count == 1
    coord.auth_manager.force_renew.assert_not_called()


@pytest.mark.asyncio
async def test_mfa_during_usage_renewal_raises_config_entry_auth_failed():
    """A 401 renewal that returns MFA must not open the password reauth flow."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.pge_energy.exceptions import PGEMfaUnsupportedError

    coord = _make_coordinator(auth_mode="credential")
    prior = _retain_usage(coord)
    coord._backfill_in_progress = True
    reauth_starts = _bind_reauth(coord)
    coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    coord.auth_manager.force_renew = AsyncMock(side_effect=PGEMfaUnsupportedError("PGE login requires MFA"))
    with pytest.raises(ConfigEntryAuthFailed, match="MFA"):
        await coord._async_update_data()
    assert reauth_starts == []
    coord.entry.async_start_reauth.assert_not_called()
    assert coord._reauth_requested is False
    assert coord.recent_intervals == prior
    assert coord.auth_manager.ensure_valid_token.await_args_list[0].kwargs.get("force") is False
    coord.auth_manager.force_renew.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["initial", "mid-fetch"])
async def test_captcha_without_retained_state_is_update_failure(where):
    """A challenge with nothing downloaded is an update failure, not a password prompt."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.pge_energy.sensor import PGEYesterdayEnergySensor

    coord = _make_coordinator(auth_mode="credential")
    reauth_starts = _bind_reauth(coord)
    coord.entry.async_start_reauth_if_available = MagicMock()
    challenge = PGECaptchaUnsupportedError(_CAPTCHA_REASON)
    if where == "initial":
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=challenge)
    else:
        coord.client.get_usage = AsyncMock(side_effect=challenge)

    await coord._async_refresh(log_failures=False)

    assert isinstance(coord.last_exception, UpdateFailed)
    assert not isinstance(coord.last_exception, ConfigEntryAuthFailed)
    assert _CAPTCHA_DETAIL in str(coord.last_exception)
    assert reauth_starts == []
    coord.entry.async_start_reauth.assert_not_called()
    coord.entry.async_start_reauth_if_available.assert_not_called()
    assert coord.last_update_success is False
    assert coord.recent_intervals == []
    assert coord.data is None
    sensor = PGEYesterdayEnergySensor(coord, coord.account_key)
    assert sensor.available is False
    assert sensor.native_value is None


@pytest.mark.asyncio
async def test_captcha_with_retained_usage_keeps_yesterday_sensor():
    from custom_components.pge_energy.sensor import PGEYesterdayEnergySensor

    coord = _make_coordinator(auth_mode="credential")
    prior = _retain_usage(coord)
    _bind_reauth(coord)
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGECaptchaUnsupportedError(_CAPTCHA_REASON))
    await coord._async_refresh(log_failures=False)
    sensor = PGEYesterdayEnergySensor(coord, coord.account_key)
    assert sensor.available is True
    assert sensor.native_value == float(len(prior))
    assert coord.recent_intervals == prior


@pytest.mark.asyncio
async def test_auth_reauth_debounce_resets_after_success():
    """One flow for repeated failures, reset only by a real token, then one more flow."""
    coord = _make_coordinator(auth_mode="credential")
    _retain_usage(coord)
    reauth_starts = _bind_reauth(coord)
    auth_error = PGEAuthenticationError("PGE login rejected (incorrect username or password)")
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=auth_error)

    await _poll(coord)
    await _poll(coord)
    assert len(reauth_starts) == 1
    assert coord._reauth_requested is True

    coord._reauth_requested = True
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGECaptchaUnsupportedError(_CAPTCHA_REASON))
    await _poll(coord)
    assert len(reauth_starts) == 1
    assert coord._reauth_requested is True

    coord.auth_manager.ensure_valid_token = AsyncMock(return_value="tok")

    async def _usage(_resolution, start, _end, _account_key):
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.client.get_usage = AsyncMock(side_effect=_usage)
    with (
        patch(
            "custom_components.pge_energy.coordinator.async_import_with_baseline",
            AsyncMock(return_value=ImportBaselineResult(1)),
        ),
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock(return_value=True)),
        patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
    ):
        await _poll(coord)
    assert coord._reauth_requested is False
    assert len(reauth_starts) == 1
    assert coord.auth_manager.ensure_valid_token.await_args_list[0].kwargs.get("force") is True

    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=auth_error)
    await _poll(coord)
    assert len(reauth_starts) == 2
    assert coord._reauth_requested is True
    assert coord.entry.async_start_reauth.call_count == 2


@pytest.mark.asyncio
async def test_auth_failure_preserves_retained_snapshots():
    """Auth failure may flag the poll. It must not rewrite downloaded history."""
    from custom_components.pge_energy.billing_models import (
        AccountSnapshot,
        EnergyTrackerEstimates,
        ProgramsSnapshot,
    )

    coord = _make_coordinator(auth_mode="credential")
    prior = _retain_usage(coord)
    coord._lifetime_return_kwh = 2.5
    coord._lifetime_cost_usd = 40.0
    coord._lifetime_compensation_usd = 1.25
    account = AccountSnapshot(account_number="123", amount_due=19.5)
    programs = ProgramsSnapshot(time_of_day_enrolled=False, peak_time_rebates_enrolled=True)
    tracker = EnergyTrackerEstimates(details_available=True, bill_to_date_amount=8.0)
    coord.account_snapshot = account
    coord.programs_snapshot = programs
    coord.tracker_estimates = tracker
    coord._import_store.completed_local_dates = ["2024-06-01"]
    coord._import_store.failed_local_dates = ["2024-05-01"]
    coord._import_store.last_imported_end = "2024-06-02T07:00:00+00:00"
    before = {
        "intervals": list(prior),
        "lifetimes": (123.0, 2.5, 40.0, 1.25),
        "account": account.to_dict(),
        "programs": programs.to_dict(),
        "tracker": tracker.to_dict(),
        "completed": ["2024-06-01"],
        "failed": ["2024-05-01"],
        "imported_end": "2024-06-02T07:00:00+00:00",
    }
    _bind_reauth(coord)
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEAuthenticationError("PGE password reset required"))
    coord._refresh_job_active = True

    async def _timeout_persist():
        raise TimeoutError

    coord.async_persist_sync_progress = _timeout_persist
    with (
        patch("custom_components.pge_energy.coordinator.async_import_with_baseline", AsyncMock()) as record_import,
        patch("custom_components.pge_energy.coordinator.reset_import_progress") as record_clear,
        patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()) as record_save,
    ):
        data = await _poll(coord)
        coord.auth_manager.ensure_valid_token = AsyncMock(return_value="tok")
        coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
        coord.auth_manager.force_renew = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
        coord._refresh_job_active = False
        await _poll(coord)

    assert data["stale"] is True
    assert coord.recent_intervals == before["intervals"]
    assert (
        coord.lifetime_energy_kwh,
        coord.lifetime_return_kwh,
        coord.lifetime_cost_usd,
        coord.lifetime_compensation_usd,
    ) == before["lifetimes"]
    assert coord.account_snapshot is account
    assert coord.programs_snapshot is programs
    assert coord.tracker_estimates is tracker
    assert account.to_dict() == before["account"]
    assert programs.to_dict() == before["programs"]
    assert tracker.to_dict() == before["tracker"]
    assert coord._import_store.completed_local_dates == before["completed"]
    assert coord._import_store.failed_local_dates == before["failed"]
    assert coord._import_store.last_imported_end == before["imported_end"]
    assert "PGE password reset required" in (coord.sync_progress.error or "")
    record_import.assert_not_awaited()
    record_clear.assert_not_called()
    # The only Store writes are the alert flushes, one per poll (fork issue
    # 202). The history fields above are unchanged.
    assert record_save.await_count == 2
    assert all(c.args[2] is coord.import_store for c in record_save.await_args_list)
    assert coord.import_store.alert_state.usage.count == 2
    assert coord.import_store.alert_state.auth.alerted is True


@pytest.mark.asyncio
async def test_mfa_poll_still_raises_config_entry_auth_failed():
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.pge_energy.exceptions import PGEMfaUnsupportedError

    coord = _make_coordinator(auth_mode="credential")
    _retain_usage(coord)
    reauth_starts = _bind_reauth(coord)
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEMfaUnsupportedError("PGE login requires MFA"))
    with pytest.raises(ConfigEntryAuthFailed, match="MFA"):
        await coord._async_update_data()
    assert reauth_starts == []


@pytest.mark.asyncio
async def test_backfill_poll_does_not_force_credential_login():
    coord = _make_coordinator(auth_mode="credential")
    _retain_usage(coord)
    coord._backfill_in_progress = True
    _bind_reauth(coord)
    coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    coord.auth_manager.force_renew = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    await coord._async_update_data()
    assert coord.auth_manager.ensure_valid_token.await_args_list[0].kwargs.get("force") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("password_mode", "forced"), [(True, True), (False, False)], ids=["password", "sms"])
async def test_poll_forces_a_login_only_for_a_password_entry(password_mode, forced):
    """A password entry logs in at every poll as before; an SMS entry reuses its bearer until due."""
    coord = _make_coordinator(auth_mode="credential")
    _retain_usage(coord)
    _bind_reauth(coord)
    coord.auth_manager.password_mode = password_mode
    coord.client.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    coord.auth_manager.force_renew = AsyncMock(side_effect=PGEAuthenticationError("Token expired or invalid"))
    await coord._async_update_data()
    assert coord.auth_manager.ensure_valid_token.await_args_list[0].kwargs.get("force") is forced


@pytest.mark.asyncio
async def test_retire_takes_back_unsent_alerts_before_marking_the_store():
    """Fork issue 202: unload's final write must not carry an alert state whose event was never sent."""
    coord = _make_coordinator()
    store = coord.import_store
    coord.alerts.note_auth_failed("password_rejected")
    assert store.alert_state.auth.alerted is True
    assert coord.alerts.pending_alert_types == ("auth_failed",)
    coord.retire()
    assert coord.alerts.pending_alert_types == ()
    assert coord.import_store is store
    assert store.retired is True
    assert store.alert_state == AlertState()
