"""Crash repair and ack checks on every cumulative series (fork issue 52, step 4a).

An interrupted import can leave rows whose ``state`` is right and whose ``sum``
is not: the rebase of the later rows did not land, or Home Assistant swallowed
a failed row update. The repair after a ``dirty_from`` marker must rebuild all
four cumulative series (consumption, return, cost, compensation) on the
external ids and on their mirrors, and the post-import ack must compare sums,
not only states.

Run:
  .venv/bin/python -m pytest tests/recorder/test_repair_sums.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from homeassistant.components.recorder.models.statistics import StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.pge_energy import statistics as stats_mod
from custom_components.pge_energy.const import (
    DOMAIN,
    ENTITY_UNIQUE_COMPENSATION,
    ENTITY_UNIQUE_COST,
    ENTITY_UNIQUE_ENERGY,
    ENTITY_UNIQUE_RETURN,
    STATISTIC_ID_SUFFIX_COMPENSATION,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_RETURN,
)
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import (
    _build_compensation_metadata,
    _build_consumption_metadata,
    _build_cost_metadata,
    _build_entity_compensation_metadata,
    _build_entity_consumption_metadata,
    _build_entity_cost_metadata,
    _build_entity_return_metadata,
    _build_return_metadata,
    _expected_from_stats,
    _get_statistic_id,
    _stat_row,
    async_ack_external_statistics,
    async_import_with_baseline,
    async_repair_suffix_sums,
    async_wait_recorder_queue,
)

DAY = datetime(2025, 7, 1, tzinfo=UTC)
# Signed hourly kWh and dollars: negative hours are export (return and compensation).
KWH = [1.0, -0.5, 2.0, -1.5, 3.0, -0.25, 0.75, -2.0]
AMOUNT = [0.1, -0.05, 0.2, -0.15, 0.3, -0.03, 0.08, -0.2]
# The interrupted import rewrote states from this hour but lost the later sums.
DIRTY_HOUR = 2
SUM_DRIFT = 100.0

SERIES: tuple[tuple[str, str, Callable[..., StatisticMetaData], Callable[..., StatisticMetaData]], ...] = (
    (
        STATISTIC_ID_SUFFIX_CONSUMPTION,
        ENTITY_UNIQUE_ENERGY,
        _build_consumption_metadata,
        _build_entity_consumption_metadata,
    ),
    (STATISTIC_ID_SUFFIX_RETURN, ENTITY_UNIQUE_RETURN, _build_return_metadata, _build_entity_return_metadata),
    (STATISTIC_ID_SUFFIX_COST, ENTITY_UNIQUE_COST, _build_cost_metadata, _build_entity_cost_metadata),
    (
        STATISTIC_ID_SUFFIX_COMPENSATION,
        ENTITY_UNIQUE_COMPENSATION,
        _build_compensation_metadata,
        _build_entity_compensation_metadata,
    ),
)


def _interval(account_key: str, hour: int, kwh: float, amount: float) -> UsageInterval:
    start = DAY + timedelta(hours=hour)
    return UsageInterval(
        account_key=account_key,
        resolution=UsageResolution.HOURLY,
        start=start,
        end=start + timedelta(hours=1),
        kwh=Decimal(str(kwh)),
        amount=Decimal(str(amount)),
        temperature=None,
        usage_status="kWh-Delivered",
        interval_size=900,
        source_timestamp=None,
    )


async def _rows(hass: HomeAssistant, statistic_id: str) -> list[dict[str, Any]]:
    result = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        DAY,
        DAY + timedelta(days=1),
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return list(result.get(statistic_id) or [])


async def _settled_rows(hass: HomeAssistant, statistic_id: str, *, expected: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for _ in range(50):
        await async_wait_recorder_queue(hass)
        rows = await _rows(hass, statistic_id)
        if len(rows) >= expected:
            return rows
        await asyncio.sleep(0.05)
    return rows


def _sum_errors(rows: list[dict[str, Any]]) -> list[float]:
    """Each row's sum minus the cumulative of the states (all zero when consistent)."""
    running = 0.0
    errors: list[float] = []
    for row in rows:
        running += float(row["state"])
        errors.append(float(row["sum"]) - running)
    return errors


def _drifted(rows: list[dict[str, Any]], dirty_from: datetime) -> list[dict]:
    """The rows from ``dirty_from`` with the right states and wrong sums."""
    out: list[dict] = []
    for row in rows:
        start = datetime.fromtimestamp(row["start"], tz=UTC)
        if start >= dirty_from:
            out.append(_stat_row(start, float(row["state"]), float(row["sum"]) + SUM_DRIFT))
    return out


async def _entity_id(hass: HomeAssistant, account_key: str, unique_suffix: str) -> str:
    entity_id = stats_mod.async_resolve_sensor_entity_id(hass, account_key, unique_suffix)
    assert entity_id is not None
    return entity_id


@pytest.mark.asyncio
async def test_repair_rebuilds_return_and_compensation_sums(recorder_mock, hass):
    """A crash between import and marker clear on an exporting account is repaired on all four series."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "repairexport0001"
    registry = er.async_get(hass)
    for _, unique_suffix, _, _ in SERIES:
        registry.async_get_or_create("sensor", DOMAIN, f"{account_key}_{unique_suffix}")

    intervals = [
        _interval(account_key, hour, kwh, amount) for hour, (kwh, amount) in enumerate(zip(KWH, AMOUNT, strict=True))
    ]
    assert await async_import_with_baseline(hass, account_key, intervals) == len(KWH)

    # The interrupted import: states landed from DIRTY_HOUR on, the rebased
    # sums of those rows did not (external ids and mirrors alike). The marker
    # was never cleared, so the next start repairs from DIRTY_HOUR.
    dirty_from = DAY + timedelta(hours=DIRTY_HOUR)
    # Compensation has a row only for an export hour; the other series have one per hour.
    row_counts: dict[str, int] = {}
    for suffix, unique_suffix, builder, entity_builder in SERIES:
        external_id = _get_statistic_id(account_key, suffix)
        expected = 4 if suffix == STATISTIC_ID_SUFFIX_COMPENSATION else len(KWH)
        rows = await _settled_rows(hass, external_id, expected=expected)
        assert len(rows) == expected, external_id
        assert all(abs(error) < 1e-9 for error in _sum_errors(rows)), external_id
        drift = _drifted(rows, dirty_from)
        async_add_external_statistics(hass, builder(account_key, None), drift)
        entity_id = await _entity_id(hass, account_key, unique_suffix)
        entity_meta = {**entity_builder(entity_id, "test"), "statistic_id": entity_id}
        async_import_statistics(hass, entity_meta, drift)
        row_counts[external_id] = expected
        # The mirror holds the same rows as the external id.
        row_counts[entity_id] = expected

    for statistic_id, expected in row_counts.items():
        await async_wait_recorder_queue(hass)
        rows = await _settled_rows(hass, statistic_id, expected=expected)
        assert len(rows) == expected, statistic_id
        assert max(abs(error) for error in _sum_errors(rows)) == pytest.approx(SUM_DRIFT), statistic_id

    await async_repair_suffix_sums(hass, account_key, dirty_from)
    await async_wait_recorder_queue(hass)

    for statistic_id, expected in row_counts.items():
        rows = await _rows(hass, statistic_id)
        assert len(rows) == expected, statistic_id
        assert _sum_errors(rows) == pytest.approx([0.0] * expected, abs=1e-9), statistic_id

    # Export hours really reached the export series.
    return_rows = await _rows(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_RETURN))
    assert float(return_rows[-1]["sum"]) == pytest.approx(4.25)
    comp_rows = await _rows(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COMPENSATION))
    assert float(comp_rows[-1]["sum"]) == pytest.approx(0.43)


@pytest.mark.asyncio
async def test_ack_rewrites_a_row_with_the_right_state_and_a_wrong_sum(recorder_mock, hass, monkeypatch):
    """A row whose sum update was lost fails the ack, and the ack's re-issued write fixes it."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()

    account_key = "acksum000000001"
    statistic_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_RETURN)
    metadata = _build_return_metadata(account_key, None)
    states = [0.5, 0.0, 1.5, 0.25]
    stats: list[dict] = []
    running = 0.0
    for hour, state in enumerate(states):
        running += state
        stats.append(_stat_row(DAY + timedelta(hours=hour), state, running))

    # What a lost sum update leaves: every state right, the last two sums stale.
    stale = [
        _stat_row(row["start"], row["state"], row["sum"] + (SUM_DRIFT if i >= 2 else 0.0))
        for i, row in enumerate(stats)
    ]
    async_add_external_statistics(hass, metadata, stale)
    rows = await _settled_rows(hass, statistic_id, expected=len(states))
    assert [float(row["state"]) for row in rows] == pytest.approx(states)
    assert float(rows[-1]["sum"]) == pytest.approx(running + SUM_DRIFT)

    rewrites: list[int] = []
    real_add = stats_mod.async_add_external_statistics

    def counting_add(hass_arg, meta, rows_arg):
        rewrites.append(len(rows_arg))
        real_add(hass_arg, meta, rows_arg)

    monkeypatch.setattr(stats_mod, "async_add_external_statistics", counting_add)

    await async_ack_external_statistics(
        hass,
        statistic_id=statistic_id,
        metadata=metadata,
        stats=stats,
        expected_states=_expected_from_stats(stats),
        start=DAY,
        end=DAY + timedelta(hours=len(states)),
    )

    assert rewrites == [len(states)]
    rows = await _rows(hass, statistic_id)
    assert [float(row["sum"]) for row in rows] == pytest.approx([row["sum"] for row in stats])
