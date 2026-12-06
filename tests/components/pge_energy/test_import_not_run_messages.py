"""The poll's sync message when its correction import does not run (fork issue 140).

The poll imports HOURLY rows only, and an hourly import makes no durable
checkpoint save, so a deferred import never means "checkpoint not saved". It is
a retired coordinator, or a poll running in the context of a backfill run that
was replaced.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.pge_energy.coordinator import PGECoordinator, _backfill_run_generation, clear_refresh_admission
from custom_components.pge_energy.models import UsageResolution, UsageResponse
from custom_components.pge_energy.statistics import ImportBaselineResult
from custom_components.pge_energy.time_util import local_day_bounds, today_local
from tests.components.pge_energy.test_coordinator import _full_day_intervals, _make_coordinator

pytestmark = pytest.mark.asyncio


def _poll_coordinator() -> PGECoordinator:
    coord = _make_coordinator()

    async def _usage(start, end, resolution=UsageResolution.HOURLY):  # noqa: ARG001
        day = start.astimezone(local_day_bounds(today_local())[0].tzinfo).date()
        return UsageResponse(
            resolution=UsageResolution.HOURLY,
            intervals=_full_day_intervals(day) if day != today_local() else [],
            total_kwh=None,
            total_cost=None,
            is_tod=None,
            acct_type=None,
        )

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=_usage)
    coord.async_refresh_lifetime_totals = AsyncMock()
    return coord


async def _poll(coord: PGECoordinator, import_mock: AsyncMock) -> dict:
    clear_refresh_admission("entry1")
    try:
        with (
            patch("custom_components.pge_energy.coordinator.async_import_with_baseline", import_mock),
            patch("custom_components.pge_energy.coordinator.async_save_import_state", AsyncMock()),
            patch("custom_components.pge_energy.coordinator.async_run_billing_sync", AsyncMock()),
        ):
            return await coord._async_update_data()
    finally:
        clear_refresh_admission("entry1")


async def test_poll_imports_hourly_rows_only() -> None:
    """The reasoning behind the message: the poll never hands the transaction a DAILY or MONTHLY row."""
    coord = _poll_coordinator()
    import_mock = AsyncMock(return_value=ImportBaselineResult(1))

    await _poll(coord, import_mock)

    import_mock.assert_awaited_once()
    intervals = import_mock.await_args.args[2]
    assert intervals
    assert {iv.resolution for iv in intervals} == {UsageResolution.HOURLY}
    # No coarse row means no pre-import checkpoint save, hence no marker was staged.
    assert coord.import_store.dirty_from is None


async def test_unload_during_the_poll_defers_with_the_unload_message() -> None:
    """A poll that starts on a retired coordinator returns early; one that is retired mid-poll reaches the import."""
    coord = _poll_coordinator()
    fetch = coord.async_get_usage_with_auth_retry.side_effect

    async def _fetch_then_unload(*args, **kwargs):
        response = await fetch(*args, **kwargs)
        coord.retire()  # unload begins while the correction window is being fetched
        return response

    coord.async_get_usage_with_auth_retry = AsyncMock(side_effect=_fetch_then_unload)
    import_mock = AsyncMock(return_value=ImportBaselineResult(1))

    data = await _poll(coord, import_mock)

    import_mock.assert_not_awaited()
    assert data["stale"] is True
    assert coord._last_api_error is not None
    assert "unloading" in coord._last_api_error
    assert "checkpoint" not in coord._last_api_error


async def test_poll_with_an_old_backfill_generation_bound_still_imports() -> None:
    """Fork issue 178: a poll armed inside a finished run must not be taken for that run."""
    coord = _poll_coordinator()
    stale = coord.backfill_generation
    coord._backfill_generation = stale + 1  # a hard release or a successor run took over
    import_mock = AsyncMock(return_value=ImportBaselineResult(1))

    token = _backfill_run_generation.set(stale)
    try:
        data = await _poll(coord, import_mock)
        # A refresh awaited from inside a run gets the run's binding back.
        assert _backfill_run_generation.get() == stale
    finally:
        _backfill_run_generation.reset(token)

    import_mock.assert_awaited_once()
    assert data.get("stale") is not True
    assert coord._last_api_error is None
