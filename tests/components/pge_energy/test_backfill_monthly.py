"""Monthly backfill coverage — billing periods, before-service, fetch end."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pge_energy import backfill
from custom_components.pge_energy import coordinator as coordinator_mod
from custom_components.pge_energy import statistics as stats_mod
from custom_components.pge_energy.backfill import (
    _async_backfill_monthly,
    _calendar_month_has_completed,
    _merge_by_month_start,
)
from custom_components.pge_energy.const import CONF_ACCOUNT_ID, CONF_ACCOUNT_KEY, CONF_HOURLY_BACKFILL_DAYS
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.models import UsageInterval, UsageResolution, UsageResponse
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import PGE_TZ, local_day_bounds


def _period(start: datetime, end: datetime, kwh: str = "100") -> UsageInterval:
    return UsageInterval(
        account_key="key",
        resolution=UsageResolution.MONTHLY,
        start=start,
        end=end,
        kwh=Decimal(kwh),
        amount=Decimal("20"),
        temperature=None,
        usage_status=None,
        interval_size=None,
        source_timestamp=None,
    )


def _coordinator(store: ImportStoreData) -> MagicMock:
    coord = MagicMock()
    coord.import_store = store
    coord.auth_manager.auth_mode = "credential"
    coord.auth_manager.ensure_valid_token = AsyncMock()
    coord.persist_auth_to_entry = MagicMock()
    coord.async_save_store = AsyncMock(return_value=True)
    coord.sync_progress.done = 0
    coord.sync_progress.total = 100
    coord.update_sync_progress = MagicMock()
    coord.async_persist_sync_progress = AsyncMock()
    return coord


@pytest.mark.asyncio
async def test_monthly_fetches_through_yesterday_not_last_incomplete():
    """Regression: end=last-incomplete omitted the covering billing period."""
    store = ImportStoreData(account_key="key")
    # Gap: July 2021 only (matches live stuck state shape).
    incomplete_start = date(2021, 7, 1)
    incomplete_end = date(2021, 7, 31)
    coord = _coordinator(store)

    # Billing period that covers July 8–Aug 5 — only returned when fetch end
    # reaches into August (i.e. paging from "yesterday", not 2021-07-31).
    july_period = _period(
        datetime(2021, 7, 8, 7, tzinfo=UTC),
        datetime(2021, 8, 6, 7, tzinfo=UTC),
        "688",
    )
    june_period = _period(
        datetime(2021, 6, 8, 7, tzinfo=UTC),
        datetime(2021, 7, 8, 7, tzinfo=UTC),
        "778",
    )

    captured: dict[str, datetime] = {}

    async def fake_monthly(start: datetime, end: datetime) -> UsageResponse:
        captured["start"] = start
        captured["end"] = end
        return UsageResponse(
            resolution=UsageResolution.MONTHLY,
            intervals=[june_period, july_period],
            total_kwh=None,
            total_cost=None,
            is_tod=False,
            acct_type="RES",
        )

    coord.async_get_monthly_usage_with_auth_retry = AsyncMock(side_effect=fake_monthly)

    with (
        patch(
            "custom_components.pge_energy.backfill.today_local",
            return_value=date(2026, 7, 24),
        ),
        patch(
            "custom_components.pge_energy.backfill._async_import_batch",
            new=AsyncMock(return_value=True),
        ),
    ):
        await _async_backfill_monthly(MagicMock(), "entry1", coord, incomplete_start, incomplete_end)

    # Fetch end must be yesterday (2026-07-23), not 2021-07-31.
    assert captured["end"].date() >= date(2026, 7, 23)
    completed = set(store.completed_local_dates)
    assert date(2021, 7, 1).isoformat() in completed
    assert date(2021, 7, 15).isoformat() in completed
    assert date(2021, 7, 31).isoformat() in completed
    assert not store.failed_local_dates


@pytest.mark.asyncio
async def test_monthly_marks_days_before_oldest_period_complete():
    store = ImportStoreData(account_key="key")
    coord = _coordinator(store)
    oldest = _period(
        datetime(2019, 11, 1, 7, tzinfo=UTC),
        datetime(2019, 11, 6, 8, tzinfo=UTC),
        "183",
    )

    async def fake_monthly(start: datetime, end: datetime) -> UsageResponse:
        return UsageResponse(
            resolution=UsageResolution.MONTHLY,
            intervals=[oldest],
            total_kwh=None,
            total_cost=None,
            is_tod=False,
            acct_type="RES",
        )

    coord.async_get_monthly_usage_with_auth_retry = AsyncMock(side_effect=fake_monthly)

    with (
        patch(
            "custom_components.pge_energy.backfill.today_local",
            return_value=date(2026, 7, 24),
        ),
        patch(
            "custom_components.pge_energy.backfill._async_import_batch",
            new=AsyncMock(return_value=True),
        ),
    ):
        await _async_backfill_monthly(MagicMock(), "entry1", coord, date(2019, 1, 1), date(2019, 11, 5))

    completed = set(store.completed_local_dates)
    assert date(2019, 1, 1).isoformat() in completed
    assert date(2019, 10, 31).isoformat() in completed
    assert date(2019, 11, 1).isoformat() in completed
    assert date(2019, 11, 5).isoformat() in completed
    assert not store.failed_local_dates


@pytest.mark.asyncio
async def test_monthly_completes_covered_days_even_when_stats_import_conflicts():
    store = ImportStoreData(account_key="key")
    coord = _coordinator(store)
    period = _period(
        datetime(2021, 7, 8, 7, tzinfo=UTC),
        datetime(2021, 8, 6, 7, tzinfo=UTC),
    )
    coord.async_get_monthly_usage_with_auth_retry = AsyncMock(
        return_value=UsageResponse(
            resolution=UsageResolution.MONTHLY,
            intervals=[period],
            total_kwh=None,
            total_cost=None,
            is_tod=False,
            acct_type="RES",
        )
    )

    with (
        patch(
            "custom_components.pge_energy.backfill.today_local",
            return_value=date(2026, 7, 24),
        ),
        patch(
            "custom_components.pge_energy.backfill._async_import_batch",
            new=AsyncMock(return_value=False),
        ),
    ):
        await _async_backfill_monthly(MagicMock(), "entry1", coord, date(2021, 7, 8), date(2021, 7, 20))

    assert date(2021, 7, 8).isoformat() in store.completed_local_dates
    assert date(2021, 7, 20).isoformat() in store.completed_local_dates
    assert not store.failed_local_dates


def test_merge_by_month_start_sums_same_month_cycles():
    """Two cycles starting in one calendar month must sum, not clobber."""
    from custom_components.pge_energy.backfill import _normalize_monthly_interval

    short = _normalize_monthly_interval(
        _period(datetime(2021, 7, 2, 7, tzinfo=UTC), datetime(2021, 7, 31, 7, tzinfo=UTC), "300")
    )
    rest = _normalize_monthly_interval(
        _period(datetime(2021, 7, 31, 7, tzinfo=UTC), datetime(2021, 8, 30, 7, tzinfo=UTC), "400")
    )
    assert short.start == rest.start  # both normalize onto 2021-07-01

    merged = _merge_by_month_start([short, rest])
    assert len(merged) == 1
    assert merged[0].kwh == Decimal("700")
    assert merged[0].amount == Decimal("40")


def test_calendar_month_has_completed_detects_finer_days():
    store = ImportStoreData(account_key="key")
    store.completed_local_dates = ["2025-09-15"]
    assert _calendar_month_has_completed(store, date(2025, 9, 1))
    assert not _calendar_month_has_completed(store, date(2025, 8, 1))


@pytest.mark.asyncio
async def test_monthly_skips_stats_when_calendar_month_has_finer_data():
    """Regression: full-period lump on month-start must not land atop hourly days."""
    store = ImportStoreData(account_key="key")
    # September already has hourly history; only a late gap day remains.
    store.completed_local_dates = ["2025-09-01", "2025-09-15"]
    coord = _coordinator(store)
    period = _period(
        datetime(2025, 9, 5, 7, tzinfo=UTC),
        datetime(2025, 10, 6, 7, tzinfo=UTC),
        "648",
    )
    coord.async_get_monthly_usage_with_auth_retry = AsyncMock(
        return_value=UsageResponse(
            resolution=UsageResolution.MONTHLY,
            intervals=[period],
            total_kwh=None,
            total_cost=None,
            is_tod=False,
            acct_type="RES",
        )
    )
    import_batch = AsyncMock(return_value=True)

    with (
        patch(
            "custom_components.pge_energy.backfill.today_local",
            return_value=date(2026, 7, 24),
        ),
        patch(
            "custom_components.pge_energy.backfill._async_import_batch",
            new=import_batch,
        ),
    ):
        await _async_backfill_monthly(MagicMock(), "entry1", coord, date(2025, 10, 1), date(2025, 10, 5))

    import_batch.assert_not_called()
    assert date(2025, 10, 1).isoformat() in store.completed_local_dates
    assert date(2025, 10, 5).isoformat() in store.completed_local_dates


@pytest.mark.asyncio
async def test_backfill_range_keeps_failures_outside_job_range():
    """A narrow job must not erase failure records the retry service depends on."""
    from custom_components.pge_energy.backfill import async_backfill_range

    store = ImportStoreData(account_key="key")
    store.failed_local_dates = ["2019-03-04"]  # older failure, outside this job
    store.completed_local_dates = ["2019-03-04"]  # a later correction failed after a successful import
    coord = _coordinator(store)
    coord.sync_progress.status = "idle"
    coord.begin_sync_job = MagicMock()
    coord.complete_sync_job = MagicMock()
    coord.fail_sync_job = MagicMock()

    with (
        patch(
            "custom_components.pge_energy.backfill.today_local",
            return_value=date(2026, 7, 24),
        ),
        patch(
            "custom_components.pge_energy.backfill._async_backfill_hourly",
            new=AsyncMock(side_effect=lambda *a, **k: store.completed_local_dates.append("2026-07-23")),
        ),
    ):
        await async_backfill_range(
            MagicMock(),
            "entry1",
            coord,
            datetime(2026, 7, 23, 7, tzinfo=UTC),
            datetime(2026, 7, 24, 6, tzinfo=UTC),
        )

    assert store.failed_local_dates == ["2019-03-04"]
    coord.complete_sync_job.assert_called_once()


@pytest.mark.asyncio
async def test_backfill_range_keeps_failures_of_days_it_did_not_fetch():
    """A day complete before the job but failed by a later correction fetch is skipped, not cleared."""
    from custom_components.pge_energy.backfill import async_backfill_range

    store = ImportStoreData(account_key="key")
    # 07-21 was imported whole, then a correction fetch of it failed; 07-22 failed outright.
    store.completed_local_dates = ["2026-07-21"]
    store.failed_local_dates = ["2026-07-21", "2026-07-22"]
    coord = _coordinator(store)
    coord.sync_progress.status = "idle"
    coord.begin_sync_job = MagicMock()
    coord.complete_sync_job = MagicMock()
    coord.fail_sync_job = MagicMock()
    fetched: list[tuple[date, date]] = []

    async def hourly(_hass, _entry_id, _coordinator, start, end):
        fetched.append((start, end))
        store.completed_local_dates.extend(["2026-07-22", "2026-07-23"])

    with (
        patch("custom_components.pge_energy.backfill.today_local", return_value=date(2026, 7, 24)),
        patch("custom_components.pge_energy.backfill._async_backfill_hourly", new=hourly),
    ):
        await async_backfill_range(
            MagicMock(),
            "entry1",
            coord,
            datetime(2026, 7, 21, 7, tzinfo=UTC),
            datetime(2026, 7, 24, 6, tzinfo=UTC),
        )

    assert fetched
    assert store.failed_local_dates == ["2026-07-21"]
    coord.complete_sync_job.assert_called_once()


# --- A deferred DAILY batch keeps the monthly tier off its days (fork issue 170) --------

_KEY = "keykeykeykeykeyk"
_JAN = [date(2025, 1, 1) + timedelta(days=i) for i in range(31)]
_DONE = date(2025, 1, 10)  # completed hourly by an older version, with a null hour


def _real_coordinator(store: ImportStoreData) -> PGECoordinator:
    hass = MagicMock()
    hass.data = {}
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {CONF_ACCOUNT_ID: "acct", CONF_ACCOUNT_KEY: _KEY}
    entry.options = {CONF_HOURLY_BACKFILL_DAYS: 0}
    auth = MagicMock()
    auth.account_key = _KEY
    auth.auth_mode = "token"
    auth.ensure_valid_token = AsyncMock()
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = store
    coord.async_update_listeners = MagicMock()
    return coord


def _daily_iv(day: date) -> UsageInterval:
    start, end = local_day_bounds(day)
    return replace(_period(start, end, "30"), account_key=_KEY, resolution=UsageResolution.DAILY)


def _january_responses(coord: PGECoordinator) -> None:
    coord.async_get_usage_with_auth_retry = AsyncMock(
        return_value=UsageResponse(
            UsageResolution.DAILY, [_daily_iv(d) for d in _JAN if d != _DONE], None, None, None, None
        )
    )
    period_start, _ = local_day_bounds(date(2025, 1, 1))
    period_end, _ = local_day_bounds(date(2025, 2, 1))
    coord.async_get_monthly_usage_with_auth_retry = AsyncMock(
        return_value=UsageResponse(
            UsageResolution.MONTHLY,
            [replace(_period(period_start, period_end, "900"), account_key=_KEY)],
            None,
            None,
            None,
            None,
        )
    )


@pytest.mark.asyncio
async def test_a_daily_batch_deferred_for_the_null_hour_record_is_not_closed_by_the_monthly_tier(monkeypatch):
    """Review finding: the null-hour read fails, the DAILY batch is deferred (``RECORD_PENDING``).

    The days stay incomplete with no marker. Without the skip the monthly tier
    ran, skipped its period because January already has a completed day, and
    closed every covered day with no statistics.
    """
    monkeypatch.setattr(backfill, "BACKFILL_DELAY_BETWEEN_CHUNKS", 0)
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())

    async def _read(hass, statistic_id, start, end=None):  # noqa: ARG001
        raise RuntimeError("recorder down")  # every read of this job fails

    monkeypatch.setattr(stats_mod, "_async_get_stats_map", _read)
    store = ImportStoreData.from_dict(
        {
            "account_key": _KEY,
            "completed_local_dates": [_DONE.isoformat()],
            "coarse_provenance_migration_done": True,
        }
    )
    assert store.null_hours_migration_done is False
    coord = _real_coordinator(store)
    _january_responses(coord)

    start = datetime(2025, 1, 1, tzinfo=PGE_TZ)
    end = datetime(2025, 1, 31, 23, 59, tzinfo=PGE_TZ)
    await backfill.async_backfill_range(MagicMock(), "entry1", coord, start, end)

    assert store.null_hours_migration_done is False
    assert store.completed_local_dates == [_DONE.isoformat()]
    coord.async_get_monthly_usage_with_auth_retry.assert_not_awaited()
    assert coord.sync_progress.status == "failed"
    assert coord.sync_progress.error == "Incomplete days=30 failed=0; daily import deferred"


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.asyncio
async def test_the_monthly_tier_runs_unless_a_daily_batch_was_deferred(monkeypatch, deferred):
    store = ImportStoreData(account_key=_KEY, target_start="2025-01-01", target_end="2025-01-31")
    coord = _real_coordinator(store)
    monkeypatch.setattr(coordinator_mod, "async_save_import_state", AsyncMock())

    async def _daily(*args, report, **kwargs):  # noqa: ARG001
        report.deferred = deferred
        return False

    monthly = AsyncMock(return_value=None)
    monkeypatch.setattr(backfill, "_async_backfill_daily", _daily)
    monkeypatch.setattr(backfill, "_async_backfill_monthly", monthly)

    start = datetime(2025, 1, 1, tzinfo=PGE_TZ)
    end = datetime(2025, 1, 31, 23, 59, tzinfo=PGE_TZ)
    await backfill.async_backfill_range(MagicMock(), "entry1", coord, start, end)

    assert monthly.await_count == (0 if deferred else 1)
    assert coord.sync_progress.error == (
        "Incomplete days=31 failed=0" + ("; daily import deferred" if deferred else "")
    )
    # The days stay incomplete, so the targets stay set for the next run.
    assert (store.target_start, store.target_end) == ("2025-01-01", "2025-01-31")
