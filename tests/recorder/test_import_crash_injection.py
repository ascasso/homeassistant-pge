"""Crash after each series write, then re-import with no repair (fork issue 52, step 5 item 3).

The question: does an hourly import need the durable ``dirty_from`` marker?
One ``async_add_external_statistics`` call is one recorder commit, so a crash
leaves each series either written whole or untouched. If the next import of the
same days then rewrites every suffix, every sum is right again without a
repair. This test injects the crash right after each series write in turn (the
write lands, nothing after it runs) and checks every sum after the re-import.

Run:
  .venv/bin/python -m pytest tests/recorder/test_import_crash_injection.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.pge_energy import coordinator as coordinator_mod
from custom_components.pge_energy import statistics as stats_mod
from custom_components.pge_energy.const import (
    STATISTIC_ID_SUFFIX_COMPENSATION,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_TEMPERATURE,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.import_transaction import ImportOutcome, async_import_locked
from custom_components.pge_energy.models import UsageInterval, UsageResolution
from custom_components.pge_energy.statistics import (
    _get_statistic_id,
    async_import_with_baseline,
    async_wait_recorder_queue,
)
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import PGE_TZ

START = datetime(2025, 7, 1, 7, tzinfo=UTC)  # Pacific midnight
DAYS = 3
HOURS = DAYS * 24
REIMPORTED = 2 * 24  # the crashed import rewrites the first two days


class _CrashError(Exception):
    """The process stops here."""


def _hour_values(hour: int, scale: float) -> tuple[float, float, float]:
    """Signed kWh, signed dollars and temperature: every fourth hour exports."""
    kwh = (-0.5 - (hour % 3) * 0.25) if hour % 4 == 3 else (0.5 + (hour % 5) * 0.3)
    return kwh * scale, round(kwh * scale * 0.15, 4), 60.0 + (hour % 7) * scale


def _intervals(account_key: str, hours: range, scale: float) -> list[UsageInterval]:
    out: list[UsageInterval] = []
    for hour in hours:
        kwh, amount, temperature = _hour_values(hour, scale)
        start = START + timedelta(hours=hour)
        out.append(
            UsageInterval(
                account_key=account_key,
                resolution=UsageResolution.HOURLY,
                start=start,
                end=start + timedelta(hours=1),
                kwh=Decimal(str(kwh)),
                amount=Decimal(str(amount)),
                temperature=Decimal(str(temperature)),
                usage_status="kWh-Delivered",
                interval_size=900,
                source_timestamp=None,
            )
        )
    return out


def _expected_totals(scales: list[float]) -> dict[str, float]:
    totals = dict.fromkeys(
        (
            STATISTIC_ID_SUFFIX_CONSUMPTION,
            STATISTIC_ID_SUFFIX_RETURN,
            STATISTIC_ID_SUFFIX_COST,
            STATISTIC_ID_SUFFIX_COMPENSATION,
        ),
        0.0,
    )
    for hour, scale in enumerate(scales):
        kwh, amount, _ = _hour_values(hour, scale)
        totals[STATISTIC_ID_SUFFIX_CONSUMPTION] += max(kwh, 0.0)
        totals[STATISTIC_ID_SUFFIX_RETURN] += max(-kwh, 0.0)
        totals[STATISTIC_ID_SUFFIX_COST] += max(amount, 0.0)
        if kwh < 0 and amount < 0:
            totals[STATISTIC_ID_SUFFIX_COMPENSATION] -= amount
    return totals


async def _rows(hass: HomeAssistant, statistic_id: str, types: set[str] | None = None) -> list[dict[str, Any]]:
    await async_wait_recorder_queue(hass)
    result = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        START,
        START + timedelta(hours=HOURS),
        {statistic_id},
        "hour",
        None,
        types or {"state", "sum"},
    )
    return list(result.get(statistic_id) or [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash_after",
    [
        STATISTIC_ID_SUFFIX_CONSUMPTION,
        STATISTIC_ID_SUFFIX_RETURN,
        STATISTIC_ID_SUFFIX_COST,
        STATISTIC_ID_SUFFIX_COMPENSATION,
        STATISTIC_ID_SUFFIX_TEMPERATURE,
    ],
)
async def test_reimport_after_a_crash_fixes_every_sum_without_repair(
    recorder_mock, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, crash_after: str
) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()
    account_key = f"crash{crash_after.strip('_')}"[:16].ljust(16, "0")
    record = ImportStoreData(account_key=account_key, coarse_provenance_migration_done=True)

    # Three days on record, then a correction of the first two days that
    # crashes right after one series write: that write lands, nothing after it
    # runs (the import's own finally included).
    await async_import_with_baseline(
        hass, account_key, _intervals(account_key, range(HOURS), 1.0), coarse_record=record
    )
    corrected = _intervals(account_key, range(REIMPORTED), 2.0)
    real_add = stats_mod.async_add_external_statistics
    crashed: list[str] = []

    def crashing_add(hass_arg: HomeAssistant, metadata: Any, stats: list[dict[str, Any]]) -> None:
        if crashed:
            return
        real_add(hass_arg, metadata, stats)
        if metadata["statistic_id"] == _get_statistic_id(account_key, crash_after):
            crashed.append(metadata["statistic_id"])
            raise _CrashError

    monkeypatch.setattr(stats_mod, "async_add_external_statistics", crashing_add)
    with pytest.raises(_CrashError):
        await async_import_with_baseline(hass, account_key, corrected, coarse_record=record)
    assert crashed == [_get_statistic_id(account_key, crash_after)]
    monkeypatch.setattr(stats_mod, "async_add_external_statistics", real_add)

    # The next import of the same days, with no repair in between.
    repair_calls: list[object] = []
    monkeypatch.setattr(stats_mod, "async_repair_suffix_sums", lambda *a, **k: repair_calls.append(a))
    await async_import_with_baseline(hass, account_key, corrected, coarse_record=record)
    assert repair_calls == []

    scales = [2.0] * REIMPORTED + [1.0] * (HOURS - REIMPORTED)
    for suffix, total in _expected_totals(scales).items():
        rows = await _rows(hass, _get_statistic_id(account_key, suffix), {"state", "sum"})
        assert rows, suffix
        running = 0.0
        for row in rows:
            running += float(row["state"])
            assert float(row["sum"]) == pytest.approx(running, abs=1e-6), (suffix, row["start"])
        # The totals run on through the third day, which no import rewrote.
        assert rows[-1]["start"] == (START + timedelta(hours=HOURS - 1)).timestamp(), suffix
        assert running == pytest.approx(total, abs=1e-6), suffix

    temps = await _rows(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_TEMPERATURE), {"mean"})
    assert [float(row["mean"]) for row in temps] == pytest.approx(
        [_hour_values(hour, scale)[2] for hour, scale in enumerate(scales)]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash_after",
    [
        STATISTIC_ID_SUFFIX_CONSUMPTION,
        STATISTIC_ID_SUFFIX_RETURN,
        STATISTIC_ID_SUFFIX_COST,
        STATISTIC_ID_SUFFIX_COMPENSATION,
        STATISTIC_ID_SUFFIX_TEMPERATURE,
    ],
)
async def test_fatal_hourly_transaction_then_the_next_import_fixes_every_sum(
    recorder_mock, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, crash_after: str
) -> None:
    """The same crash through ``async_import_locked``, as the poll, backfill and retry run it.

    An all-HOURLY import sets no ``dirty_from`` and saves nothing durably
    before the recorder write. After the FATAL import its days stay
    incomplete and nothing is repaired; the next import of those days
    completes them and every sum is right.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.async_block_till_done()
    account_key = f"txn{crash_after.strip('_')}"[:16].ljust(16, "0")
    entry = MagicMock()
    entry.entry_id = f"entry-{account_key}"
    entry.data = {"account_id": "acct", "account_key": account_key}
    entry.options = {"include_cost": True}
    coord = PGECoordinator(hass, entry, MagicMock(account_key=account_key), MagicMock())
    store = coord.import_store
    store.coarse_provenance_migration_done = True
    saves: list[bool] = []

    async def count_save(_hass: HomeAssistant, _entry_id: str, _data: Any, *, critical: bool = True) -> None:
        saves.append(critical)

    repairs: list[object] = []

    async def record_repair(*args: Any, **kwargs: Any) -> None:
        repairs.append(args)

    monkeypatch.setattr(coordinator_mod, "async_save_import_state", count_save)
    monkeypatch.setattr(coordinator_mod, "async_repair_suffix_sums", record_repair)
    days = [(START + timedelta(days=offset)).astimezone(PGE_TZ).date().isoformat() for offset in range(DAYS)]

    async def run(intervals: list[UsageInterval], complete_days: list[str]) -> Any:
        return await async_import_locked(
            hass,
            entry.entry_id,
            coord,
            intervals,
            include_cost=True,
            import_statistics=async_import_with_baseline,
            complete_days=complete_days,
        )

    # Three days on record; only the third is complete (the first two are
    # still being corrected).
    first = await run(_intervals(account_key, range(HOURS), 1.0), days[2:])
    assert first.outcome is ImportOutcome.OK
    assert store.completed_local_dates == days[2:]

    corrected = _intervals(account_key, range(REIMPORTED), 2.0)
    real_add = stats_mod.async_add_external_statistics
    crashed: list[str] = []

    def crashing_add(hass_arg: HomeAssistant, metadata: Any, stats: list[dict[str, Any]]) -> None:
        if crashed:
            return
        real_add(hass_arg, metadata, stats)
        if metadata["statistic_id"] == _get_statistic_id(account_key, crash_after):
            crashed.append(metadata["statistic_id"])
            raise _CrashError

    monkeypatch.setattr(stats_mod, "async_add_external_statistics", crashing_add)
    fatal = await run(corrected, days[:2])
    monkeypatch.setattr(stats_mod, "async_add_external_statistics", real_add)

    assert fatal.outcome is ImportOutcome.FATAL
    assert isinstance(fatal.error, _CrashError)
    assert crashed == [_get_statistic_id(account_key, crash_after)]
    # No marker, no durable save, no repair, and the corrected days stay
    # incomplete so they are fetched and imported again.
    assert store.dirty_from is None
    assert True not in saves
    assert repairs == []
    assert store.completed_local_dates == days[2:]

    second = await run(corrected, days[:2])
    assert second.outcome is ImportOutcome.OK
    assert sorted(store.completed_local_dates) == days
    assert store.dirty_from is None
    assert True not in saves
    assert repairs == []

    scales = [2.0] * REIMPORTED + [1.0] * (HOURS - REIMPORTED)
    for suffix, total in _expected_totals(scales).items():
        rows = await _rows(hass, _get_statistic_id(account_key, suffix))
        assert rows, suffix
        running = 0.0
        for row in rows:
            running += float(row["state"])
            assert float(row["sum"]) == pytest.approx(running, abs=1e-6), (suffix, row["start"])
        assert rows[-1]["start"] == (START + timedelta(hours=HOURS - 1)).timestamp(), suffix
        assert running == pytest.approx(total, abs=1e-6), suffix

    temps = await _rows(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_TEMPERATURE), {"mean"})
    assert [float(row["mean"]) for row in temps] == pytest.approx(
        [_hour_values(hour, scale)[2] for hour, scale in enumerate(scales)]
    )
