from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models.statistics import StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.const import UnitOfEnergy, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import (
    COARSE_TIER_DAILY,
    COARSE_TIER_MONTHLY,
    DEFAULT_HISTORY_FLOOR,
    DOMAIN,
    ENTITY_UNIQUE_COMPENSATION,
    ENTITY_UNIQUE_COST,
    ENTITY_UNIQUE_ENERGY,
    ENTITY_UNIQUE_RETURN,
    ENTITY_UNIQUE_TEMPERATURE,
    ENTRY_STATISTIC_SUFFIXES,
    LEGACY_BILL_PDF_STATISTIC_SUFFIXES,
    MONTHLY_LUMP_MIN_COST,
    MONTHLY_LUMP_MIN_KWH,
    STATISTIC_ID_SUFFIX_COMPENSATION,
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_TEMPERATURE,
    STATISTICS_ACK_WRITE_ATTEMPTS,
)
from .models import UsageInterval, UsageResolution
from .options import pge_display_name
from .store import ImportStoreData, SaveStore
from .time_util import PGE_TZ, is_second_repeated_hour, local_day_bounds, today_local
from .usage_direction import split_signed_usage

_LOGGER = logging.getLogger(__name__)

# Incoming rows say what they are; only these resolutions are coarse totals.
_COARSE_TIER_BY_RESOLUTION: dict[UsageResolution, str] = {
    UsageResolution.DAILY: COARSE_TIER_DAILY,
    UsageResolution.MONTHLY: COARSE_TIER_MONTHLY,
}


@dataclass(frozen=True)
class CoarseReconcile:
    """What coarse/fine reconciliation did to one series, by Pacific date (ISO).

    ``recorded`` holds (date, tier) for each non-zero total this import wrote.
    ``retired``: a recorded total left the day (a complete hourly day replaced
    it, a MONTHLY total retired, or a zero total overwrote it). ``rejected``:
    an incoming total was dropped because finer rows already own the day.
    ``stale``: the Store record listed the day, but the stored rows do not hold
    a total there, or the stored midnight row is the incoming hour 0. Every
    date in ``dropped`` leaves the Store record.

    ``kept``: an incoming MONTHLY total was dropped because another day of its
    calendar month already holds energy, and the stored rows of its day were
    left as they are. Those rows may be a parked DAILY total, so the entry is
    not dropped here: ``apply_to`` does nothing for it, and the caller puts the
    entry back to what it was before the write-ahead
    (``CoarseRecordStage.restore``).
    """

    recorded: tuple[tuple[str, str], ...] = ()
    retired: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    adjusted: int = 0

    @property
    def dropped(self) -> tuple[str, ...]:
        return tuple(sorted({*self.retired, *self.rejected, *self.stale}))

    def apply_to(self, record: dict[str, str]) -> None:
        """Bring one Store record map in line with what was just written."""
        for day, tier in self.recorded:
            record[day] = tier
        for day in self.dropped:
            record.pop(day, None)


@dataclass(frozen=True)
class CoarseRecordStage:
    """Store record entries as they were before ``stage_coarse_totals``."""

    prior_kwh: tuple[tuple[str, str | None], ...] = ()
    prior_cost: tuple[tuple[str, str | None], ...] = ()

    def undo(self, store: ImportStoreData) -> None:
        """Take back a write-ahead whose import never ran."""
        for record, prior in (
            (store.coarse_kwh_dates, self.prior_kwh),
            (store.coarse_cost_dates, self.prior_cost),
        ):
            for day, tier in prior:
                if tier is None:
                    record.pop(day, None)
                else:
                    record[day] = tier

    def restore(
        self,
        store: ImportStoreData,
        *,
        kwh_days: Iterable[str] = (),
        cost_days: Iterable[str] = (),
    ) -> None:
        """Put the entries of the given days back to what they were before the write-ahead.

        For days whose incoming total was kept out (``CoarseReconcile.kept``):
        the stored rows did not change, so the entry the write-ahead replaced
        still describes them. A day with no entry before is removed. Days this
        stage did not write ahead are left alone. kWh and cost are separate.
        """
        for record, prior, days in (
            (store.coarse_kwh_dates, self.prior_kwh, kwh_days),
            (store.coarse_cost_dates, self.prior_cost, cost_days),
        ):
            wanted = set(days)
            for day, tier in prior:
                if day not in wanted:
                    continue
                if tier is None:
                    record.pop(day, None)
                else:
                    record[day] = tier


@dataclass(frozen=True)
class ImportBaselineResult:
    """Result of ``async_import_with_baseline``.

    Compares equal to ``imported`` (int) so existing call sites/tests that check
    ``== N`` keep working. ``cost_failed_days`` lists Pacific local dates whose
    cost ack failed after consumption succeeded (non-fatal). ``coarse_kwh`` and
    ``coarse_cost`` are the coarse/fine outcomes applied to the Store record
    (empty for a series whose write was not confirmed).
    """

    imported: int
    cost_failed_days: tuple[str, ...] = field(default_factory=tuple)
    coarse_kwh: CoarseReconcile = field(default_factory=CoarseReconcile)
    coarse_cost: CoarseReconcile = field(default_factory=CoarseReconcile)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, int):
            return self.imported == other
        if isinstance(other, ImportBaselineResult):
            return self.imported == other.imported and self.cost_failed_days == other.cost_failed_days
        return NotImplemented

    def __int__(self) -> int:
        return self.imported


def _get_statistic_id(account_key: str, suffix: str) -> str:
    return f"{DOMAIN}:{account_key}{suffix}"


def entry_statistic_ids(account_key: str) -> list[str]:
    """Return every external statistic id owned by one config entry.

    Includes the bill PDF parser's statistics that 0.13 removed, so an entry
    removed before its upgrade clean-up ran leaves none of them behind.
    """
    return [
        _get_statistic_id(account_key, suffix)
        for suffix in (*ENTRY_STATISTIC_SUFFIXES, *LEGACY_BILL_PDF_STATISTIC_SUFFIXES)
    ]


async def async_clear_entry_statistics(hass: HomeAssistant, account_key: str) -> bool:
    """Clear external statistics for an entry (best-effort; used on remove)."""
    if not account_key:
        return False
    statistic_ids = entry_statistic_ids(account_key)
    done = asyncio.Event()

    def _on_done() -> None:
        # The recorder calls this on its own thread; asyncio.Event is not
        # thread-safe, so hand the set back to the event loop (issue 65).
        hass.loop.call_soon_threadsafe(done.set)

    try:
        get_instance(hass).async_clear_statistics(statistic_ids, on_done=_on_done)
        try:
            await asyncio.wait_for(done.wait(), timeout=60.0)
        except TimeoutError:
            _LOGGER.warning(
                "Timed out clearing entry statistics for %s",
                account_key[:8],
            )
            return False
    except Exception as exc:  # noqa: BLE001 — soft-fail; removal must still succeed
        _LOGGER.warning(
            "Failed to clear entry statistics for %s: %s",
            account_key[:8],
            exc,
        )
        return False
    _LOGGER.info(
        "Cleared %s external statistic id(s) for removed entry %s",
        len(statistic_ids),
        account_key[:8],
    )
    return True


def async_resolve_sensor_entity_id(
    hass: HomeAssistant,
    account_key: str,
    unique_suffix: str,
) -> str | None:
    """Return entity_id for a PGE sensor unique_id, if registered."""
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{account_key}_{unique_suffix}")


def _statistic_display_name(
    account_id: str | None,
    account_key: str,
    *,
    cost: bool = False,
    temperature: bool = False,
    return_energy: bool = False,
    compensation: bool = False,
) -> str:
    base = pge_display_name(account_id) if account_id else pge_display_name(account_key[:8])
    if cost:
        return f"{base} energy cost"
    if compensation:
        return f"{base} export compensation"
    if return_energy:
        return f"{base} return to grid"
    if temperature:
        return f"{base} temperature"
    return f"{base} grid consumption"


def _as_utc_datetime(value: Any) -> datetime | None:
    """Normalize recorder/API starts to aware UTC datetimes."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _build_consumption_metadata(account_key: str, account_id: str | None = None) -> StatisticMetaData:
    stat_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    return StatisticMetaData(
        has_mean=False,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=_statistic_display_name(account_id, account_key, cost=False),
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class="energy",
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )


def _build_cost_metadata(account_key: str, account_id: str | None = None) -> StatisticMetaData:
    stat_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    return StatisticMetaData(
        has_mean=False,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=_statistic_display_name(account_id, account_key, cost=True),
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class=None,
        unit_of_measurement="USD",
    )


def _build_return_metadata(account_key: str, account_id: str | None = None) -> StatisticMetaData:
    stat_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_RETURN)
    return StatisticMetaData(
        has_mean=False,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=_statistic_display_name(account_id, account_key, return_energy=True),
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class="energy",
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )


def _build_compensation_metadata(account_key: str, account_id: str | None = None) -> StatisticMetaData:
    stat_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COMPENSATION)
    return StatisticMetaData(
        has_mean=False,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=_statistic_display_name(account_id, account_key, compensation=True),
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class=None,
        unit_of_measurement="USD",
    )


def _build_temperature_metadata(account_key: str, account_id: str | None = None) -> StatisticMetaData:
    """PGE-reported outdoor temperature (°F) for each usage interval."""
    stat_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_TEMPERATURE)
    return StatisticMetaData(
        has_mean=True,
        mean_type=StatisticMeanType.ARITHMETIC,
        has_sum=False,
        name=_statistic_display_name(account_id, account_key, temperature=True),
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class="temperature",
        unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
    )


def _stat_row(
    start: datetime,
    state: float,
    running_sum: float,
) -> dict[str, Any]:
    return {
        "start": start,
        "state": state,
        "sum": running_sum,
        "last_reset": None,
        "min": None,
        "max": None,
        "mean": None,
        "mean_weight": None,
    }


def _mean_stat_row(start: datetime, value: float) -> dict[str, Any]:
    """Non-cumulative statistic row (temperature)."""
    return {
        "start": start,
        "state": value,
        "sum": None,
        "last_reset": None,
        "min": value,
        "max": value,
        "mean": value,
        "mean_weight": None,
    }


def _recalculate_sums(stats: list[dict]) -> None:
    running_sum = 0.0
    for stat in stats:
        running_sum += float(stat["state"])
        stat["sum"] = running_sum


def _build_statistics(intervals: list[UsageInterval]) -> list[dict]:
    """Build non-negative grid-import statistics from signed PGE intervals."""
    stats = []
    for iv in sorted(intervals, key=lambda x: x.start):
        if iv.kwh is None:
            continue
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        stats.append(
            {
                "start": iv.start,
                "state": float(split.consumption),
                "sum": 0.0,
                "last_reset": None,
                "min": None,
                "max": None,
                "mean": None,
                "mean_weight": None,
            }
        )
    _recalculate_sums(stats)
    return stats


def _build_return_statistics(intervals: list[UsageInterval]) -> list[dict]:
    """Build non-negative grid-export statistics from signed hourly intervals."""
    stats = []
    for iv in sorted(intervals, key=lambda x: x.start):
        if iv.kwh is None or iv.resolution != UsageResolution.HOURLY:
            continue
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        if split.return_kwh <= 0:
            continue
        stats.append(
            {
                "start": iv.start,
                "state": float(split.return_kwh),
                "sum": 0.0,
                "last_reset": None,
                "min": None,
                "max": None,
                "mean": None,
                "mean_weight": None,
            }
        )
    _recalculate_sums(stats)
    return stats


def _build_cost_statistics(intervals: list[UsageInterval]) -> list[dict]:
    stats = []
    for iv in sorted(intervals, key=lambda x: x.start):
        if iv.kwh is None or iv.amount is None:
            continue
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        if split.cost is None:
            continue
        stats.append(
            {
                "start": iv.start,
                "state": float(split.cost),
                "sum": 0.0,
                "last_reset": None,
                "min": None,
                "max": None,
                "mean": None,
                "mean_weight": None,
            }
        )
    _recalculate_sums(stats)
    return stats


def _build_compensation_statistics(intervals: list[UsageInterval]) -> list[dict]:
    stats = []
    for iv in sorted(intervals, key=lambda x: x.start):
        if iv.kwh is None or iv.amount is None or iv.resolution != UsageResolution.HOURLY:
            continue
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        if split.compensation is None or split.compensation <= 0:
            continue
        stats.append(
            {
                "start": iv.start,
                "state": float(split.compensation),
                "sum": 0.0,
                "last_reset": None,
                "min": None,
                "max": None,
                "mean": None,
                "mean_weight": None,
            }
        )
    _recalculate_sums(stats)
    return stats


def _build_temperature_statistics(intervals: list[UsageInterval]) -> list[dict]:
    stats = []
    for iv in sorted(intervals, key=lambda x: x.start):
        if iv.temperature is None:
            continue
        stats.append(_mean_stat_row(iv.start, float(iv.temperature)))
    return stats


def _build_incremental_statistics(
    intervals: list[UsageInterval],
    baseline_sum: float,
    use_cost: bool = False,
) -> list[dict]:
    stats = []
    running_sum = baseline_sum

    for iv in sorted(intervals, key=lambda x: x.start):
        if iv.kwh is None:
            continue
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        if use_cost:
            if split.cost is None:
                continue
            state = float(split.cost)
        else:
            state = float(split.consumption)
        running_sum += state
        stats.append(_stat_row(iv.start, state, running_sum))

    return stats


@dataclass
class _Overlays:
    """Non-negative per-series states by UTC start, plus which starts are totals."""

    consumption: dict[datetime, float] = field(default_factory=dict)
    returns: dict[datetime, float] = field(default_factory=dict)
    costs: dict[datetime, float] = field(default_factory=dict)
    comps: dict[datetime, float] = field(default_factory=dict)
    # Start -> tier for incoming DAILY/MONTHLY totals, taken from the row's
    # own resolution. Return and compensation never carry totals.
    coarse_consumption: dict[datetime, str] = field(default_factory=dict)
    coarse_costs: dict[datetime, str] = field(default_factory=dict)
    # UTC starts of HOURLY rows PGE returned with a null kWh (explicit gaps).
    # They carry no consumption and no cost, but they still occupy their hour
    # when deciding whether a day is complete.
    gap_starts: set[datetime] = field(default_factory=set)


def _directional_overlays(intervals: list[UsageInterval]) -> _Overlays:
    """Map UTC starts to non-negative consumption/return/cost/compensation states."""
    out = _Overlays()
    for iv in intervals:
        start = iv.start.astimezone(UTC)
        if iv.kwh is None:
            if iv.resolution == UsageResolution.HOURLY:
                out.gap_starts.add(start)
            continue
        tier = _COARSE_TIER_BY_RESOLUTION.get(iv.resolution)
        split = split_signed_usage(iv.kwh, iv.amount, resolution=iv.resolution)
        out.consumption[start] = float(split.consumption)
        if tier is not None:
            out.coarse_consumption[start] = tier
        if iv.resolution == UsageResolution.HOURLY:
            out.returns[start] = float(split.return_kwh)
            if split.compensation is not None:
                out.comps[start] = float(split.compensation)
        if split.cost is not None:
            out.costs[start] = float(split.cost)
            if tier is not None:
                out.coarse_costs[start] = tier
    return out


def _planned_coarse_dates(
    overlay: Mapping[datetime, float],
    coarse_starts: Mapping[datetime, str],
) -> dict[str, str]:
    """Local date -> tier for the non-zero totals an import is about to write.

    A zero total carries no energy, so the stored day can never show it as a
    total; recording it would only produce a stale entry.
    """
    return {
        start.astimezone(PGE_TZ).date().isoformat(): tier
        for start, tier in coarse_starts.items()
        if overlay.get(start, 0.0) > 0.0
    }


def stage_coarse_totals(
    store: ImportStoreData,
    intervals: list[UsageInterval],
    *,
    include_cost: bool,
) -> CoarseRecordStage:
    """Write-ahead: list the incoming DAILY/MONTHLY totals in the Store record.

    Call before the durable pre-import save, so a crash during the import still
    leaves the record naming every day that may now hold a total. An entry for
    a day that did not get its total (the import failed) is dropped at the next
    import of that day, unless the stored day happens to have a total's shape
    (one non-zero midnight row, for example a lone hour 0 PGE published
    first). Then it is dropped as soon as an import carries the midnight hour
    with the stored value plus another hour with energy, or a complete hourly
    day; until then incoming partial hours for that day are deferred to the
    midnight row and written as 0. Returns what ``undo`` and ``restore`` need.
    """
    overlays = _directional_overlays(_dedupe_intervals(intervals))
    kwh = _planned_coarse_dates(overlays.consumption, overlays.coarse_consumption)
    cost = _planned_coarse_dates(overlays.costs, overlays.coarse_costs) if include_cost else {}
    stage = CoarseRecordStage(
        prior_kwh=tuple((day, store.coarse_kwh_dates.get(day)) for day in sorted(kwh)),
        prior_cost=tuple((day, store.coarse_cost_dates.get(day)) for day in sorted(cost)),
    )
    store.coarse_kwh_dates.update(kwh)
    store.coarse_cost_dates.update(cost)
    return stage


def _dedupe_intervals(intervals: list[UsageInterval]) -> list[UsageInterval]:
    """Keep last interval for duplicate starts."""
    by_start: dict[datetime, UsageInterval] = {}
    for iv in intervals:
        by_start[iv.start.astimezone(UTC)] = iv
    return [by_start[k] for k in sorted(by_start)]


async def _async_get_last_stats(
    hass: HomeAssistant,
    statistic_id: str,
) -> tuple[float, datetime | None] | None:
    """Return (last_sum_or_value, last_start) for a statistic, or None if no data.

    Cumulative series use ``sum``. Mean-only series (temperature) fall back to
    ``state`` / ``mean`` so callers can still discover the latest start.
    """
    try:
        last_stats = await get_instance(hass).async_add_executor_job(
            get_last_statistics,
            hass,
            1,
            statistic_id,
            True,
            {"sum", "state", "mean"},
        )
    except Exception as exc:
        _LOGGER.error("get_last_statistics failed for %s: %s", statistic_id, exc)
        raise

    if not last_stats or statistic_id not in last_stats:
        return None

    rows = last_stats[statistic_id]
    if not rows:
        return None

    row = rows[0]
    last_start = _as_utc_datetime(row.get("start"))
    if last_start is None:
        return None
    if row.get("sum") is not None:
        return (float(row["sum"]), last_start)
    value = row.get("state")
    if value is None:
        value = row.get("mean")
    if value is None:
        return (0.0, last_start)
    return (float(value), last_start)


async def _async_get_stats_map(
    hass: HomeAssistant,
    statistic_id: str,
    start: datetime,
    end: datetime | None = None,
) -> dict[datetime, dict[str, Any]]:
    """Load hour-period statistic rows into a start→row map."""
    try:
        result = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            start,
            end,
            {statistic_id},
            "hour",
            None,
            {"state", "sum", "mean"},
        )
    except Exception as exc:
        _LOGGER.error("statistics_during_period failed for %s: %s", statistic_id, exc)
        raise

    rows = result.get(statistic_id) or []
    mapped: dict[datetime, dict[str, Any]] = {}
    for row in rows:
        row_start = _as_utc_datetime(row.get("start"))
        if row_start is None:
            continue
        state_raw = row.get("state")
        if state_raw is None:
            state_raw = row.get("mean")
        mapped[row_start] = {
            "start": row_start,
            "state": float(state_raw or 0.0),
            "sum": float(row.get("sum") or 0.0),
            "mean": float(row["mean"]) if row.get("mean") is not None else None,
        }
    return mapped


_ANCHOR_FLOOR = datetime(2019, 1, 1, tzinfo=UTC)
_ANCHOR_LOOKBACKS: tuple[timedelta | None, ...] = (timedelta(days=1), timedelta(days=40), None)


async def _async_anchor_sum(
    hass: HomeAssistant,
    statistic_id: str,
    changed_from: datetime,
) -> float:
    """Sum of the last recorder row strictly before changed_from."""
    # Prefer last overall row when it is before changed_from (exact, no year math).
    last = await _async_get_last_stats(hass, statistic_id)
    if last is None:
        return 0.0
    last_sum, last_start = last
    if last_start is None:
        return 0.0
    if last_start < changed_from:
        return last_sum

    # Otherwise look back in growing windows ending at changed_from, so a poll
    # does not read all stored history. 40 days covers a MONTHLY total on the
    # 1st followed by an empty month; the last window is the whole history.
    for lookback in _ANCHOR_LOOKBACKS:
        lookback_start = _ANCHOR_FLOOR if lookback is None else max(_ANCHOR_FLOOR, changed_from - lookback)
        existing = await _async_get_stats_map(hass, statistic_id, lookback_start, changed_from)
        predecessors = [s for s in existing if s < changed_from]
        if predecessors:
            return float(existing[max(predecessors)]["sum"])
        if lookback_start == _ANCHOR_FLOOR:
            break
    return 0.0


# How long to wait for the recorder to reach a marker queued behind our writes.
RECORDER_COMMIT_TIMEOUT = 60.0


async def async_wait_recorder_queue(hass: HomeAssistant, *, timeout: float = RECORDER_COMMIT_TIMEOUT) -> bool:
    """Wait until every recorder task queued so far, statistics imports included, has run and committed.

    Queues a ``SynchronizeTask`` marker and awaits it. The recorder's own
    ``async_block_till_done`` returns at once when its queue is empty, also
    while its thread is still running the import it just took off the queue
    (fork issue 106). The marker always queues, and the recorder runs tasks one
    at a time in order, so it resolves only after that import has committed.

    Returns False when the marker did not run within ``timeout`` (a stuck or
    stopped recorder), so a caller holding ``import_lock`` cannot wait forever.

    Only wait on the recorder instance — never ``hass.async_block_till_done()``.
    That helper waits for every tracked HA task and deadlocks when a scheduled
    poll holds ``import_lock`` while a long-lived backfill task is also tracked
    and waiting on the same lock.
    """
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    get_instance(hass).queue_task(SynchronizeTask(future))
    try:
        async with asyncio.timeout(timeout):
            await future
    except TimeoutError:
        _LOGGER.warning("Recorder did not reach the queued statistics writes within %.0f s", timeout)
        return False
    return True


async def async_verify_statistic_states(
    hass: HomeAssistant,
    statistic_id: str,
    expected_states: dict[datetime, float],
    *,
    start: datetime,
    end: datetime,
    expected_sums: Mapping[datetime, float] | None = None,
) -> None:
    """Re-read hour rows and require exact state matches for expected starts.

    Distinguishes a missing row (write never landed) from a present row with a
    stale ``state`` (dropped/partial update or infrastructure fault).
    ``expected_sums`` also checks ``sum`` (relative tolerance 1e-9): Home
    Assistant swallows a failed row update, and a rewrite that only moves the
    sum leaves the old state in place.
    """
    if not expected_states:
        return
    mapped = await _async_get_stats_map(hass, statistic_id, start, end)
    for row_start, expected in expected_states.items():
        key = row_start.astimezone(UTC)
        if key not in mapped:
            raise RuntimeError(
                f"Recorder row absent {statistic_id} @ {key.isoformat()} "
                f"(expected state={expected}; write did not land)"
            )
        raw_state = mapped[key].get("state")
        if raw_state is None:
            raise RuntimeError(
                f"Recorder row present but state is None {statistic_id} @ {key.isoformat()} (expected state={expected})"
            )
        actual = float(raw_state)
        if abs(actual - expected) > 1e-9:
            raise RuntimeError(
                f"Recorder state stale {statistic_id} @ {key.isoformat()}: expected={expected} actual={actual}"
            )
    for row_start, expected_sum in (expected_sums or {}).items():
        key = row_start.astimezone(UTC)
        row = mapped.get(key)
        if row is None:
            raise RuntimeError(f"Recorder row absent {statistic_id} @ {key.isoformat()} (expected sum={expected_sum})")
        actual_sum = float(row.get("sum") or 0.0)
        if abs(actual_sum - expected_sum) > 1e-9 * max(1.0, abs(expected_sum)):
            raise RuntimeError(
                f"Recorder sum stale {statistic_id} @ {key.isoformat()}: expected={expected_sum} actual={actual_sum}"
            )


async def _async_log_ack_failure_diagnostics(
    hass: HomeAssistant,
    statistic_id: str,
    expected_states: Mapping[datetime, float],
    last_error: BaseException,
) -> None:
    """Log mismatch samples + recorder metadata after the final failed ack."""
    samples: list[str] = []
    for start, expected in list(expected_states.items())[:5]:
        samples.append(f"{start.astimezone(UTC).isoformat()} expected={expected}")
    meta_summary = "unavailable"
    try:
        meta_map = await get_instance(hass).async_add_executor_job(
            partial(get_metadata, hass, statistic_ids={statistic_id})
        )
        entry = meta_map.get(statistic_id) if isinstance(meta_map, dict) else None
        # get_metadata returns {statistic_id: (id, StatisticMetaData-like)}
        meta = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else entry
        if isinstance(meta, dict):
            meta_summary = (
                f"unit={meta.get('unit_of_measurement')!r} "
                f"unit_class={meta.get('unit_class')!r} "
                f"has_sum={meta.get('has_sum')!r} "
                f"mean_type={meta.get('mean_type')!r}"
            )
        elif meta is not None:
            meta_summary = repr(meta)
    except Exception as meta_exc:  # noqa: BLE001 — diagnostics must not mask the ack error
        meta_summary = f"lookup failed: {meta_exc}"
    _LOGGER.error(
        "Statistics ack failed for %s after %s write attempt(s): %s; "
        "samples=%s; recorder_metadata=%s. "
        "Persistent mismatch usually means the recorder dropped the import "
        "(check for 'Cannot operate on a closed database' / 'Unexpected exception "
        "when updating statistics' and consider recorder.purge with repack).",
        statistic_id,
        STATISTICS_ACK_WRITE_ATTEMPTS,
        last_error,
        samples,
        meta_summary,
    )


async def async_ack_external_statistics(
    hass: HomeAssistant,
    *,
    statistic_id: str,
    metadata: StatisticMetaData | dict[str, Any],
    stats: list[dict],
    expected_states: dict[datetime, float],
    start: datetime,
    end: datetime,
) -> None:
    """Wait until the recorder has committed the write, verify states and sums, and re-issue it on mismatch.

    Re-reading alone cannot converge when ``import_statistics`` dropped the job
    (HA swallows SQLAlchemyError inside ``_update_statistics`` and still returns
    success). Each failed verify re-queues ``async_add_external_statistics``.
    When the recorder did not reach the write in time, the write is still
    queued, not dropped: the ack fails without queuing another copy.
    """
    if not expected_states:
        return
    expected_sums = {row["start"].astimezone(UTC): float(row["sum"]) for row in stats if row.get("sum") is not None}
    last_error: Exception | None = None
    for attempt in range(STATISTICS_ACK_WRITE_ATTEMPTS):
        committed = await async_wait_recorder_queue(hass)
        try:
            await async_verify_statistic_states(
                hass,
                statistic_id,
                expected_states,
                start=start,
                end=end,
                expected_sums=expected_sums,
            )
            return
        except RuntimeError as exc:
            last_error = exc
            if not committed:
                last_error = RuntimeError(f"{exc}; the recorder did not reach the write in time")
                break
            if attempt + 1 < STATISTICS_ACK_WRITE_ATTEMPTS:
                async_add_external_statistics(hass, metadata, stats)
    assert last_error is not None
    await _async_log_ack_failure_diagnostics(hass, statistic_id, expected_states, last_error)
    raise last_error


def _expected_from_stats(stats: list[dict]) -> dict[datetime, float]:
    return {row["start"].astimezone(UTC): float(row["state"]) for row in stats}


async def _async_repair_cumulative_suffix(
    hass: HomeAssistant,
    account_key: str,
    dirty_from: datetime,
    *,
    account_id: str | None,
    statistic_suffix: str,
    metadata_builder: Callable[[str, str | None], StatisticMetaData],
) -> None:
    """Rebuild one cumulative series' sums from ``dirty_from`` using stored states."""
    statistic_id = _get_statistic_id(account_key, statistic_suffix)
    last = await _async_get_last_stats(hass, statistic_id)
    if last is None or last[1] is None:
        return
    end = last[1] + timedelta(hours=1)
    existing = await _async_get_stats_map(hass, statistic_id, dirty_from, end)
    if not existing:
        return
    running = await _async_anchor_sum(hass, statistic_id, dirty_from)
    stats: list[dict] = []
    expected: dict[datetime, float] = {}
    for start in sorted(existing):
        if start < dirty_from:
            continue
        state = float(existing[start]["state"])
        running += state
        stats.append(_stat_row(start, state, running))
        expected[start] = state
    if not stats:
        return
    meta = metadata_builder(account_key, account_id)
    async_add_external_statistics(hass, meta, stats)
    await async_ack_external_statistics(
        hass,
        statistic_id=statistic_id,
        metadata=meta,
        stats=stats,
        expected_states=expected,
        start=dirty_from,
        end=end,
    )


async def async_repair_suffix_sums(
    hass: HomeAssistant,
    account_key: str,
    dirty_from: datetime,
    *,
    account_id: str | None = None,
) -> None:
    """Rebuild cumulative sums from dirty_from using stored states only.

    Every series with a sum is repaired on its own (an empty or failed series
    does not skip the others). The first ack failure is raised after all of them ran, so the marker stays.
    """
    first_error: RuntimeError | None = None
    for suffix, builder in (
        (STATISTIC_ID_SUFFIX_CONSUMPTION, _build_consumption_metadata),
        (STATISTIC_ID_SUFFIX_RETURN, _build_return_metadata),
        (STATISTIC_ID_SUFFIX_COST, _build_cost_metadata),
        (STATISTIC_ID_SUFFIX_COMPENSATION, _build_compensation_metadata),
    ):
        try:
            await _async_repair_cumulative_suffix(
                hass,
                account_key,
                dirty_from,
                account_id=account_id,
                statistic_suffix=suffix,
                metadata_builder=builder,
            )
        except RuntimeError as exc:
            if first_error is None:
                first_error = exc

    # Temperature is mean-only; rewrite dirty window from stored states (no sum rebuild).
    temp_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_TEMPERATURE)
    temp_last = await _async_get_last_stats(hass, temp_id)
    if temp_last is not None and temp_last[1] is not None:
        temp_existing = await _async_get_stats_map(hass, temp_id, dirty_from, temp_last[1] + timedelta(hours=1))
        temp_stats = [
            _mean_stat_row(start, float(temp_existing[start]["state"]))
            for start in sorted(temp_existing)
            if start >= dirty_from
        ]
        if temp_stats:
            temp_meta = _build_temperature_metadata(account_key, account_id)
            async_add_external_statistics(hass, temp_meta, temp_stats)
            await async_ack_external_statistics(
                hass,
                statistic_id=temp_id,
                metadata=temp_meta,
                stats=temp_stats,
                expected_states=_expected_from_stats(temp_stats),
                start=dirty_from,
                end=temp_last[1] + timedelta(hours=1),
            )
    if first_error is not None:
        raise first_error


def _hour_slots(day: date) -> list[datetime]:
    """UTC starts of every hour of a Pacific local day (23, 24 or 25 of them)."""
    day_start, day_end = local_day_bounds(day)
    hours = int((day_end - day_start).total_seconds() // 3600)
    return [day_start + timedelta(hours=hour) for hour in range(hours)]


def _holds_parked_total(stored: Mapping[datetime, float], day_start: datetime) -> bool:
    """True when the local-midnight row is the only non-zero row of the day.

    That is the shape a parked total leaves. It is necessary but not enough on
    its own: a day PGE is still publishing can have just its midnight hour, so
    the Store record must list the day as well.
    """
    if stored.get(day_start, 0.0) <= 0.0:
        return False
    return all(state == 0.0 for start, state in stored.items() if start != day_start)


def _is_complete_hourly_day(
    stored: Mapping[datetime, float],
    slots: list[datetime],
    null_hours: Collection[datetime] = frozenset(),
) -> bool:
    """Every hour of the day is stored and more than one of them carries energy.

    One non-zero row among zeros is the shape of a total with deferred hours,
    so it never counts as complete hourly detail. An hour PGE returned with a
    null kWh writes no row, so two kinds of missing hour still count:

    - ``null_hours``: the null hours the Store recorded when the day was last
      imported as a complete hourly day (fork issue 170).
    - The second 01:00 hour of the fall-back day: when PGE sends that hour
      once, the parser adds a null hour there (fork issue 19). It needs no
      record, so the null-hour migration leaves it out.
    """
    if not all(slot in stored or slot in null_hours or is_second_repeated_hour(slot) for slot in slots):
        return False
    return sum(1 for state in stored.values() if state != 0.0) >= 2


def _same_hour_value(incoming: float, stored: float) -> bool:
    """True when an incoming hourly value equals the stored one (float noise aside)."""
    return math.isclose(incoming, stored, rel_tol=1e-9, abs_tol=1e-9)


def _reconcile_coarse_fine_rows(
    existing_map: Mapping[datetime, Mapping[str, Any]],
    overlay: dict[datetime, float],
    *,
    coarse_starts: Mapping[datetime, str],
    record: Mapping[str, str],
    gap_starts: Collection[datetime] = frozenset(),
    null_hours: Collection[datetime] = frozenset(),
) -> CoarseReconcile:
    """Keep a coarse total and finer rows from counting the same energy twice.

    DAILY backfill parks a whole local day on its midnight row and MONTHLY a
    billing period on midnight of the 1st, in the same hourly series as real
    hourly values. Incoming rows are told apart by their own resolution
    (``coarse_starts``). A stored midnight row counts as a total only when the
    Store ``record`` lists its date AND it is the only non-zero row of that day;
    a recorded day without that shape is reported stale and treated as hourly.
    Nothing is zeroed and no incoming hourly value is dropped on weaker
    evidence, so a large real midnight hour is never mistaken for a total.

    Per local day of the overlay:

    - Incoming hourly rows covering every hour of the day always win and are
      written unchanged; a recorded total there is retired. An hour PGE
      returned with a null kWh (``gap_starts``) counts toward a complete day.
      When the midnight hour itself is such a gap, the retired total's
      midnight row is written as 0; this is the only place a null hour leads
      to a write, and only on a recorded day with a total's shape.
    - When the incoming midnight value equals the stored midnight row and
      another incoming hour carries energy, the stored row is that hour's own
      value, not a total (a total would be larger by the other hours): the
      record entry is stale and the incoming rows are written unchanged.
    - Otherwise partial hourly rows on a day holding a DAILY total defer to
      it: the incoming midnight value is dropped and the other hours are
      written as 0.
    - Partial hourly rows on a day holding a MONTHLY total retire it.
    - An incoming DAILY total over a complete stored hourly day is rejected.
      A stored hour may be missing when ``null_hours`` (the Store's record of
      hours PGE returned as null when the day was imported hourly) lists it.
      Otherwise the total is written and every other non-zero row of the day
      is set to 0, because the total already contains that energy.
    - An incoming MONTHLY total is rejected when finer rows already carry
      energy on that day (a total written there could never be recognized
      again, and its billing period starts later than the hours of the 1st).
    - An incoming MONTHLY total is also dropped when a stored row on another
      day of the same Pacific calendar month carries energy, because that
      energy is part of the period total. The stored rows of its day are left
      as they are and the date is reported in ``kept``.
    - Otherwise a MONTHLY total is written without touching other rows.
    - A zero total carries no energy: it is written without touching other
      rows and is not recorded.

    Mutates ``overlay`` and returns what changed, for the Store record.
    """
    if not overlay:
        return CoarseReconcile()
    overlay_days: dict[date, list[datetime]] = defaultdict(list)
    for start in overlay:
        overlay_days[start.astimezone(PGE_TZ).date()].append(start)
    # Calendar months (as their 1st) that receive a MONTHLY total, and for
    # each the local days whose stored rows carry energy. Built in the same
    # single pass over ``existing_map``, which can hold a long series.
    monthly_months = {
        start.astimezone(PGE_TZ).date().replace(day=1)
        for start, tier in coarse_starts.items()
        if tier == COARSE_TIER_MONTHLY and start in overlay
    }
    energy_days: dict[date, set[date]] = defaultdict(set)
    stored_days: dict[date, dict[datetime, float]] = defaultdict(dict)
    for start, row in existing_map.items():
        day = start.astimezone(PGE_TZ).date()
        in_overlay = day in overlay_days
        month = day.replace(day=1)
        watched = month in monthly_months
        if not in_overlay and not watched:
            continue
        try:
            state = float(row["state"])
        except (KeyError, TypeError, ValueError):
            continue
        if in_overlay:
            stored_days[day][start] = state
        if watched and state != 0.0:
            energy_days[month].add(day)

    recorded: dict[str, str] = {}
    retired: set[str] = set()
    rejected: set[str] = set()
    stale: set[str] = set()
    kept: set[str] = set()
    adjusted = 0

    def _defer(starts: list[datetime] | set[datetime], keep: datetime, stored: Mapping[datetime, float]) -> None:
        """Write 0 on every other row of the day that would still carry energy."""
        nonlocal adjusted
        for start in starts:
            if start == keep:
                continue
            current = overlay[start] if start in overlay else stored.get(start, 0.0)
            if current != 0.0:
                overlay[start] = 0.0
                adjusted += 1

    for day in sorted(overlay_days):
        iso = day.isoformat()
        slots = _hour_slots(day)
        day_start = slots[0]
        stored = stored_days.get(day, {})
        coarse = sorted(start for start in overlay_days[day] if start in coarse_starts)
        fine = sorted(start for start in overlay_days[day] if start not in coarse_starts)
        fine_set = set(fine)
        fine_complete = bool(fine) and all(slot in fine_set or slot in gap_starts for slot in slots)

        if coarse and fine_complete:
            # One batch carrying both: complete hourly detail beats any total.
            for start in coarse:
                overlay.pop(start, None)
                adjusted += 1
            rejected.add(iso)
            coarse = []

        if coarse:
            wrote_total = False
            kept_day = False
            for start in coarse:
                tier = coarse_starts[start]
                finer_energy = any(state != 0.0 for row_start, state in stored.items() if row_start != start) or any(
                    overlay[row_start] != 0.0 for row_start in fine if row_start != start
                )
                if (tier == COARSE_TIER_DAILY and _is_complete_hourly_day(stored, slots, null_hours)) or (
                    tier == COARSE_TIER_MONTHLY and finer_energy
                ):
                    overlay.pop(start)
                    adjusted += 1
                    rejected.add(iso)
                    continue
                if tier == COARSE_TIER_MONTHLY and any(
                    other != day for other in energy_days.get(day.replace(day=1), ())
                ):
                    # Other days of the month already hold energy that the
                    # period total contains. Leave the stored rows of this
                    # day (possibly a parked DAILY total) exactly as they are.
                    overlay.pop(start)
                    adjusted += 1
                    kept.add(iso)
                    kept_day = True
                    continue
                wrote_total = True
                if overlay[start] <= 0.0:
                    if iso in record:
                        retired.add(iso)
                    continue
                recorded[iso] = tier
                if tier == COARSE_TIER_DAILY:
                    _defer(set(stored) | set(fine), start, stored)
            if wrote_total or kept_day:
                continue

        if not fine:
            continue
        listed = record.get(iso)
        if listed is None:
            continue
        if not _holds_parked_total(stored, day_start):
            stale.add(iso)
            continue
        if fine_complete:
            if day_start not in overlay:
                # The midnight hour is an explicit gap. The stored midnight
                # row is the total, and left beside the other hours it would
                # count the day twice.
                overlay[day_start] = 0.0
                adjusted += 1
            retired.add(iso)
            continue
        incoming_midnight = overlay.get(day_start)
        if (
            incoming_midnight is not None
            and _same_hour_value(incoming_midnight, stored[day_start])
            and any(overlay[start] != 0.0 for start in fine if start != day_start)
        ):
            # The stored midnight row is this hour's own value: a total would
            # be larger by the energy of the other hours.
            stale.add(iso)
            continue
        if listed == COARSE_TIER_MONTHLY:
            # A billing-period total sitting on the 1st retires once finer
            # rows share that day.
            if day_start not in overlay:
                overlay[day_start] = 0.0
                adjusted += 1
            retired.add(iso)
            continue
        if day_start in overlay:
            overlay.pop(day_start)
            adjusted += 1
        _defer(fine, day_start, stored)
        # The stored total keeps the day, so its record entry must stay even
        # when an incoming total for the same day was rejected above.
        rejected.discard(iso)

    return CoarseReconcile(
        recorded=tuple(sorted(recorded.items())),
        retired=tuple(sorted(retired)),
        rejected=tuple(sorted(rejected)),
        stale=tuple(sorted(stale)),
        kept=tuple(sorted(kept)),
        adjusted=adjusted,
    )


def _coarse_days_from_stored_shapes(
    existing_map: Mapping[datetime, Mapping[str, Any]],
    *,
    completed: set[str],
    today: date,
    monthly_min: float,
) -> tuple[dict[str, str], set[str]]:
    """Rebuild the Store record from stored rows. Returns (totals, re-download).

    Looks at closed days only. A day whose single non-zero row is its
    local-midnight row holds a total when it also has zero rows beside it
    (deferred or zeroed hours), or when it is the only row and the day is
    completed; a lone midnight row on a day not completed can be a day PGE is
    still publishing. Days with zero rows beside the total are also returned
    for download again: this is the shape the old size rule left on a
    complete hourly day whose midnight hour was 12 kWh or more. A MONTHLY
    total is never downloaded again: the DAILY tier would replace a whole
    billing period with one day.
    """
    by_day: dict[date, dict[datetime, float]] = defaultdict(dict)
    for start, row in existing_map.items():
        try:
            by_day[start.astimezone(PGE_TZ).date()][start] = float(row["state"])
        except (KeyError, TypeError, ValueError):
            continue
    totals: dict[str, str] = {}
    redownload: set[str] = set()
    for day, rows in by_day.items():
        if day >= today:
            continue
        day_start, _ = local_day_bounds(day)
        if not _holds_parked_total(rows, day_start):
            continue
        iso = day.isoformat()
        has_zero_siblings = len(rows) > 1
        if not has_zero_siblings and iso not in completed:
            continue
        next_day = day + timedelta(days=1)
        # MONTHLY backfill parks a period on the 1st and writes nothing on the
        # other days it covers, so an empty closed 2nd also marks a period
        # total (a small account's month can stay under the size threshold).
        monthly = day.day == 1 and (rows[day_start] >= monthly_min or (next_day < today and not by_day.get(next_day)))
        totals[iso] = COARSE_TIER_MONTHLY if monthly else COARSE_TIER_DAILY
        if has_zero_siblings and not monthly:
            redownload.add(iso)
    return totals, redownload


async def async_migrate_coarse_provenance(
    hass: HomeAssistant,
    account_key: str,
    store: ImportStoreData,
    *,
    include_cost: bool = True,
    save_store: SaveStore | None = None,
) -> bool:
    """One-time build of the coarse-total record from stored rows.

    Replaces the old startup repair, which zeroed rows by size. Reads the
    recorder and updates the Store only; it writes no statistics. Days that
    look damaged by the old size rule leave ``completed_local_dates`` so the
    normal history sync downloads them again (idempotent for real totals).
    The cost record is built even with cost import off, so turning cost on
    later finds its parked totals; only then do cost shapes reopen days.

    Returns True when done (or already done). False means a read failed and
    the migration runs again at the next import (each one retries it under
    ``import_lock`` and is deferred until it succeeds) or start.
    """
    if store.coarse_provenance_migration_done:
        return True

    floor_start, _ = local_day_bounds(DEFAULT_HISTORY_FLOOR)
    consumption_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    try:
        kwh_map = await _async_get_stats_map(hass, consumption_id, floor_start.astimezone(UTC))
        cost_map = await _async_get_stats_map(hass, cost_id, floor_start.astimezone(UTC))
    except Exception as exc:  # noqa: BLE001 - soft-fail; retried by the next import
        _LOGGER.warning("Coarse-total record migration read failed for %s: %s", account_key[:8], exc)
        return False

    today = today_local()
    completed = set(store.completed_local_dates)
    kwh_totals, kwh_redownload = _coarse_days_from_stored_shapes(
        kwh_map, completed=completed, today=today, monthly_min=MONTHLY_LUMP_MIN_KWH
    )
    cost_totals, cost_redownload = _coarse_days_from_stored_shapes(
        cost_map, completed=completed, today=today, monthly_min=MONTHLY_LUMP_MIN_COST
    )
    for day, tier in kwh_totals.items():
        store.coarse_kwh_dates.setdefault(day, tier)
    for day, tier in cost_totals.items():
        store.coarse_cost_dates.setdefault(day, tier)

    redownload = kwh_redownload | (cost_redownload if include_cost else set())
    if redownload:
        store.completed_local_dates = [day for day in store.completed_local_dates if day not in redownload]
        _LOGGER.warning(
            "PGE history for %s: %s day(s) hold one midnight value with the other hours at zero "
            "(hourly history zeroed by an older version, or a daily total with deferred hours); "
            "marked incomplete so the next history sync downloads them again (%s .. %s)",
            account_key[:8],
            len(redownload),
            min(redownload),
            max(redownload),
        )
    _LOGGER.info(
        "Coarse-total record built for %s: %s kWh and %s cost day total(s)",
        account_key[:8],
        len(kwh_totals),
        len(cost_totals),
    )
    store.coarse_provenance_migration_done = True
    if save_store is not None:
        await save_store(critical=False)
    return True


# Days per recorder read of the null-hour migration (about 2,200 hourly rows).
NULL_HOURS_MIGRATION_READ_DAYS = 92


def _null_hour_migration_windows(days: list[date]) -> list[tuple[date, date]]:
    """Group sorted dates into read windows of at most ``NULL_HOURS_MIGRATION_READ_DAYS`` days."""
    windows: list[tuple[date, date]] = []
    for day in days:
        if windows and (day - windows[-1][0]).days < NULL_HOURS_MIGRATION_READ_DAYS:
            windows[-1] = (windows[-1][0], day)
        else:
            windows.append((day, day))
    return windows


def _inferred_null_hours(rows: Mapping[datetime, float], day: date) -> list[str]:
    """UTC ISO starts of the hours a completed hourly day has no row for, or [].

    [] when the day does not look like complete hourly detail: fewer than two
    non-zero rows (no rows, or the shape of a total with deferred hours), or a
    stored 0.0 on the midnight row (what a zero DAILY total writes over a
    partial day; such a total is not in the coarse record). The second 01:00
    hour of the fall-back day is left out: it is exempt without a record.
    """
    slots = _hour_slots(day)
    if sum(1 for state in rows.values() if state != 0.0) < 2:
        return []
    midnight = rows.get(slots[0])
    if midnight is not None and midnight == 0.0:
        return []
    return [
        slot.astimezone(UTC).isoformat() for slot in slots if slot not in rows and not is_second_repeated_hour(slot)
    ]


async def async_migrate_null_hours(
    hass: HomeAssistant,
    account_key: str,
    store: ImportStoreData,
    *,
    save_store: SaveStore | None = None,
) -> bool:
    """One-time build of ``hourly_null_hours`` for days completed before the record existed.

    Versions before fork issue 170 wrote no record, and a day older than the
    hourly window is never downloaded hourly again, so without this a DAILY
    total (after a checkpoint reset, for example) would zero its real hours.
    Reads the ``_consumption`` rows of each candidate (a closed date in
    ``completed_local_dates`` with no entry yet; days the coarse record lists
    are read too), in reads of up to ``NULL_HOURS_MIGRATION_READ_DAYS`` days;
    writes no statistics. The hours without a row become the day's null hours
    under the rules of ``_inferred_null_hours``.

    This is an inference. Hourly validation completes a day only when every
    hour has a row or an explicit null, so on a day completed hourly a missing
    row was a PGE null hour. A completed day can also lack rows PGE did
    publish:

    - the MONTHLY tier closed the days of a period it skipped (a deferred
      DAILY batch no longer lets it), or closed a day the DAILY response left
      out;
    - a DAILY row with a null kWh completed the day without a write;
    - versions before 0.10.6 (upstream commit a140bc1) could leave a DAILY
      total on the midnight row beside partial hours;
    - rows left the recorder outside the integration (a database restored
      from an older backup, rows deleted by hand).

    A wrong entry costs little: a later DAILY total for the day is rejected,
    so the day stays as it is instead of being repaired; nothing is zeroed,
    and a complete hourly download of the day replaces the entry. Days it
    misses: a real 0.0 midnight row (export at midnight, for example), days
    not completed, and every day of a lost or corrupt Store, which loads as a
    new object with no completed day.

    Returns True when done (or already done). False means a read failed; the
    flag stays unset and the next import with DAILY or MONTHLY rows, the next
    checkpoint reset, or the next start runs it again.
    """
    if store.null_hours_migration_done:
        return True

    today = today_local()
    # Days the coarse record lists are read too: a stale entry beside hourly
    # rows does not protect them (the reconcile decides on the stored rows),
    # and a real total's shape yields no entry anyway.
    candidates = sorted(
        date.fromisoformat(iso)
        for iso in set(store.completed_local_dates)
        if iso not in store.hourly_null_hours and _is_iso_date(iso)
    )
    candidates = [day for day in candidates if day < today]
    consumption_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    found: dict[str, list[str]] = {}
    wanted = set(candidates)
    try:
        for first, last in _null_hour_migration_windows(candidates):
            start, _ = local_day_bounds(first)
            _, end = local_day_bounds(last)
            stored = await _async_get_stats_map(hass, consumption_id, start.astimezone(UTC), end.astimezone(UTC))
            by_day: dict[date, dict[datetime, float]] = defaultdict(dict)
            for row_start, row in stored.items():
                day = row_start.astimezone(PGE_TZ).date()
                if day not in wanted:
                    continue
                try:
                    by_day[day][row_start] = float(row["state"])
                except (KeyError, TypeError, ValueError):
                    continue
            for day in sorted(by_day):
                nulls = _inferred_null_hours(by_day[day], day)
                if nulls:
                    found[day.isoformat()] = nulls
    except Exception as exc:  # noqa: BLE001 - soft-fail; retried by the next coarse import, reset or start
        _LOGGER.warning("Null-hour record migration read failed for %s: %s", account_key[:8], exc)
        return False

    for iso, nulls in found.items():
        store.hourly_null_hours.setdefault(iso, nulls)
    _LOGGER.info(
        "Null-hour record built from stored rows: %s of %s completed day(s) have hours PGE sent as null",
        len(found),
        len(candidates),
    )
    store.null_hours_migration_done = True
    if save_store is not None:
        await save_store(critical=False)
    return True


def _is_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return True


def record_hourly_null_hours(
    store: ImportStoreData,
    intervals: list[UsageInterval],
    days: Iterable[str],
) -> None:
    """Record the null hours of each day in ``days`` that ``intervals`` imported hourly.

    Call after a confirmed import, with the days that validated as complete
    (``complete`` or ``complete_with_gap``): their consumption rows landed, so
    every hour of the day now has a recorder row except the hours PGE returned
    with a null kWh. A day still being published is missing rows (validation
    reason ``gap``), is not complete, and is never recorded. Each listed day
    with HOURLY rows replaces its entry; a day with no null hour removes it,
    so only days with null hours stay in the record (fork issue 170).
    """
    wanted = set(days)
    if not wanted:
        return
    hourly_days: set[str] = set()
    nulls: dict[str, list[str]] = defaultdict(list)
    for iv in _dedupe_intervals(intervals):
        if iv.resolution != UsageResolution.HOURLY:
            continue
        start = iv.start.astimezone(UTC)
        iso = start.astimezone(PGE_TZ).date().isoformat()
        if iso not in wanted:
            continue
        hourly_days.add(iso)
        if iv.kwh is None:
            nulls[iso].append(start.isoformat())
    for iso in hourly_days:
        if iso in nulls:
            store.hourly_null_hours[iso] = sorted(nulls[iso])
        else:
            store.hourly_null_hours.pop(iso, None)


def _recorded_null_hours(store: ImportStoreData, overlays: _Overlays) -> frozenset[datetime]:
    """Recorded null hours of the days that receive a DAILY or MONTHLY total."""
    days = {
        start.astimezone(PGE_TZ).date().isoformat() for start in (*overlays.coarse_consumption, *overlays.coarse_costs)
    }
    out: set[datetime] = set()
    for iso in days:
        for raw in store.hourly_null_hours.get(iso, ()):
            try:
                start = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                continue
            if start.tzinfo is not None:
                out.add(start.astimezone(UTC))
    return frozenset(out)


def _local_dates_from_starts(starts: list[datetime] | set[datetime]) -> tuple[str, ...]:
    return tuple(sorted({start.astimezone(PGE_TZ).date().isoformat() for start in starts}))


@dataclass(frozen=True)
class _UpsertResult:
    failed_days: tuple[str, ...] = ()
    coarse: CoarseReconcile = field(default_factory=CoarseReconcile)


def _apply_coarse(record: dict[str, str] | None, coarse: CoarseReconcile) -> None:
    if record is not None:
        coarse.apply_to(record)


async def _async_upsert_cumulative_overlay(
    hass: HomeAssistant,
    *,
    account_key: str,
    account_id: str | None,
    statistic_suffix: str,
    overlay: dict[datetime, float],
    metadata_builder,
    coarse_starts: Mapping[datetime, str] | None,
    coarse_record: dict[str, str] | None,
    hard_ack: bool,
    gap_starts: Collection[datetime] = frozenset(),
    null_hours: Collection[datetime] = frozenset(),
) -> _UpsertResult:
    """Merge ``overlay`` into a cumulative external series.

    ``coarse_starts`` (None for series that never carry totals) switches on
    coarse/fine reconciliation against ``coarse_record``, the Store record map
    for this series; ``gap_starts`` are the hours PGE returned with a null kWh
    in this import, ``null_hours`` the ones the Store recorded for earlier
    complete hourly imports (``record_hourly_null_hours``). The record is
    brought in line only once the write is confirmed, so it keeps describing
    what the recorder holds. Returns local dates whose ack failed (empty when
    ``hard_ack`` raises) and the applied coarse outcome.
    """
    if not overlay:
        return _UpsertResult()

    statistic_id = _get_statistic_id(account_key, statistic_suffix)
    changed_from = min(overlay)
    changed_to = max(overlay)
    last = await _async_get_last_stats(hass, statistic_id)
    suffix_end = changed_to
    if last and last[1] is not None and last[1] > suffix_end:
        suffix_end = last[1]

    day_floor = min(start.astimezone(PGE_TZ).date() for start in overlay)
    day_start, _ = local_day_bounds(day_floor)
    read_from = min(changed_from, day_start.astimezone(UTC))
    existing_map = await _async_get_stats_map(hass, statistic_id, read_from, suffix_end + timedelta(hours=1))

    coarse = CoarseReconcile()
    if coarse_starts is not None:
        coarse = _reconcile_coarse_fine_rows(
            existing_map,
            overlay,
            coarse_starts=coarse_starts,
            record=coarse_record if coarse_record is not None else {},
            gap_starts=gap_starts,
            null_hours=null_hours,
        )
        series = statistic_suffix.lstrip("_")
        if coarse.adjusted:
            _LOGGER.info("Reconciled %s coarse/fine %s row(s) sharing a day", coarse.adjusted, series)
        if coarse.retired or coarse.rejected or coarse.stale or coarse.kept:
            _LOGGER.info(
                "Coarse %s totals: retired=%s rejected=%s stale record=%s kept out of a month with energy=%s",
                series,
                ",".join(coarse.retired) or "-",
                ",".join(coarse.rejected) or "-",
                ",".join(coarse.stale) or "-",
                ",".join(coarse.kept) or "-",
            )
        if not overlay:
            # Nothing to write (an incoming total was rejected): the outcome
            # still holds, because no recorder row changes.
            _apply_coarse(coarse_record, coarse)
            return _UpsertResult(coarse=coarse)
        changed_from = min([changed_from, *overlay.keys()])

    merged_starts = sorted(set(existing_map) | set(overlay))
    if not merged_starts:
        return _UpsertResult()

    anchor = await _async_anchor_sum(hass, statistic_id, changed_from)
    running = anchor
    stats: list[dict] = []
    for start in merged_starts:
        if start < changed_from:
            continue
        # Clamp legacy negative states when replaying through an existing series.
        state = max(0.0, float(overlay[start])) if start in overlay else max(0.0, float(existing_map[start]["state"]))
        running += state
        stats.append(_stat_row(start, state, running))

    if not stats:
        return _UpsertResult()

    meta = metadata_builder(account_key, account_id)
    async_add_external_statistics(hass, meta, stats)
    try:
        await async_ack_external_statistics(
            hass,
            statistic_id=statistic_id,
            metadata=meta,
            stats=stats,
            expected_states=_expected_from_stats(stats),
            start=changed_from,
            end=suffix_end + timedelta(hours=1),
        )
    except RuntimeError:
        if hard_ack:
            raise
        # Unknown what landed: keep the record as it was (with its write-ahead
        # entries). The next import of these days checks them again: an entry
        # whose total did not land is dropped then, except on a day whose
        # stored rows have a total's shape (one non-zero midnight row); there
        # it is dropped once an import carries that midnight value plus
        # another hour with energy, or a complete hourly day, and until then
        # incoming partial hours of the day are deferred.
        return _UpsertResult(failed_days=_local_dates_from_starts(list(overlay)))
    _apply_coarse(coarse_record, coarse)
    return _UpsertResult(coarse=coarse)


async def async_import_with_baseline(
    hass: HomeAssistant,
    account_key: str,
    intervals: list[UsageInterval],
    include_cost: bool = True,
    *,
    account_id: str | None = None,
    coarse_record: ImportStoreData | None = None,
) -> ImportBaselineResult:
    """Upsert intervals and rebuild the affected cumulative-sum suffix.

    Consumption ack failure propagates. Cost/return/compensation/temperature ack
    failures are soft: days are listed in ``cost_failed_days`` for retry, and the
    poll can clear ``dirty_from``. Coarse DAILY/MONTHLY rows never invent return
    or compensation — only HOURLY signed rows populate those series.

    ``coarse_record`` is the import Store whose ``coarse_kwh_dates`` /
    ``coarse_cost_dates`` tell which stored midnight rows hold a DAILY or
    MONTHLY total, and whose ``hourly_null_hours`` tell which missing hours of
    a stored hourly day PGE returned as null (read here; the transaction
    writes it). Each coarse map is updated in place once its series write is
    confirmed; the caller persists it with its post-import save. Without it no
    stored row is treated as a total. Callers that import DAILY or MONTHLY
    rows also call ``stage_coarse_totals`` before their durable pre-import save,
    and after a successful import put back the entries of the days each
    outcome lists in ``kept`` (``CoarseRecordStage.restore``).
    """
    if not intervals:
        return ImportBaselineResult(0)

    intervals = _dedupe_intervals(intervals)
    soft_failed: set[str] = set()
    overlays = _directional_overlays(intervals)
    null_hours = _recorded_null_hours(coarse_record, overlays) if coarse_record is not None else frozenset()
    coarse_kwh = CoarseReconcile()
    coarse_cost = CoarseReconcile()

    # Temperature is independent of cumulative kWh/cost sums — import even when
    # consumption/cost ack fails (dirty recorder / monthly vs daily collisions).
    try:
        if overlays.consumption:
            outcome = await _async_upsert_cumulative_overlay(
                hass,
                account_key=account_key,
                account_id=account_id,
                statistic_suffix=STATISTIC_ID_SUFFIX_CONSUMPTION,
                overlay=overlays.consumption,
                metadata_builder=_build_consumption_metadata,
                coarse_starts=overlays.coarse_consumption,
                coarse_record=coarse_record.coarse_kwh_dates if coarse_record is not None else None,
                hard_ack=True,
                gap_starts=overlays.gap_starts,
                null_hours=null_hours,
            )
            coarse_kwh = outcome.coarse

        if overlays.returns:
            failed = (
                await _async_upsert_cumulative_overlay(
                    hass,
                    account_key=account_key,
                    account_id=account_id,
                    statistic_suffix=STATISTIC_ID_SUFFIX_RETURN,
                    overlay=overlays.returns,
                    metadata_builder=_build_return_metadata,
                    coarse_starts=None,
                    coarse_record=None,
                    hard_ack=False,
                )
            ).failed_days
            if failed:
                soft_failed.update(failed)
                _LOGGER.error(
                    "Return statistics ack failed (non-fatal); marking days failed: %s",
                    ", ".join(failed) or "(none)",
                )

        if include_cost and overlays.costs:
            outcome = await _async_upsert_cumulative_overlay(
                hass,
                account_key=account_key,
                account_id=account_id,
                statistic_suffix=STATISTIC_ID_SUFFIX_COST,
                overlay=overlays.costs,
                metadata_builder=_build_cost_metadata,
                coarse_starts=overlays.coarse_costs,
                coarse_record=coarse_record.coarse_cost_dates if coarse_record is not None else None,
                hard_ack=False,
                # A null-kWh hour carries no cost either.
                gap_starts=overlays.gap_starts,
                null_hours=null_hours,
            )
            coarse_cost = outcome.coarse
            if outcome.failed_days:
                soft_failed.update(outcome.failed_days)
                _LOGGER.error(
                    "Cost statistics ack failed (non-fatal); marking days failed: %s",
                    ", ".join(outcome.failed_days) or "(none)",
                )

        if include_cost and overlays.comps:
            failed = (
                await _async_upsert_cumulative_overlay(
                    hass,
                    account_key=account_key,
                    account_id=account_id,
                    statistic_suffix=STATISTIC_ID_SUFFIX_COMPENSATION,
                    overlay=overlays.comps,
                    metadata_builder=_build_compensation_metadata,
                    coarse_starts=None,
                    coarse_record=None,
                    hard_ack=False,
                )
            ).failed_days
            if failed:
                soft_failed.update(failed)
                _LOGGER.error(
                    "Compensation statistics ack failed (non-fatal); marking days failed: %s",
                    ", ".join(failed) or "(none)",
                )
    finally:
        soft_failed.update(
            await _async_import_temperature_overlay(
                hass,
                account_key,
                intervals,
                account_id=account_id,
            )
        )

    return ImportBaselineResult(
        len(intervals),
        tuple(sorted(soft_failed)),
        coarse_kwh=coarse_kwh,
        coarse_cost=coarse_cost,
    )


async def _async_import_temperature_overlay(
    hass: HomeAssistant,
    account_key: str,
    intervals: list[UsageInterval],
    *,
    account_id: str | None = None,
) -> set[str]:
    """Upsert PGE outdoor temperature (°F). Mean-only; no cumulative sum.

    Only the incoming rows are written: no later row depends on them, so the
    stored rows after them are neither read nor rewritten.

    Returns Pacific local dates whose ack failed (empty on success / no data).
    """
    overlay = {iv.start.astimezone(UTC): float(iv.temperature) for iv in intervals if iv.temperature is not None}
    if not overlay:
        return set()

    temp_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_TEMPERATURE)
    changed_from = min(overlay)
    changed_to = max(overlay)
    stats = [_mean_stat_row(start, overlay[start]) for start in sorted(overlay)]
    temp_meta = _build_temperature_metadata(account_key, account_id)
    async_add_external_statistics(hass, temp_meta, stats)
    try:
        await async_ack_external_statistics(
            hass,
            statistic_id=temp_id,
            metadata=temp_meta,
            stats=stats,
            expected_states=_expected_from_stats(stats),
            start=changed_from,
            end=changed_to + timedelta(hours=1),
        )
    except RuntimeError as exc:
        failed = set(_local_dates_from_starts(list(overlay)))
        _LOGGER.error(
            "Temperature statistics ack failed (non-fatal); marking days failed: %s (%s)",
            ", ".join(sorted(failed)) or "(none)",
            exc,
        )
        return failed
    return set()


async def async_refresh_lifetime_totals(
    hass: HomeAssistant,
    account_key: str,
) -> tuple[float | None, float | None, float | None, float | None, float | None]:
    """Return (energy, cost, temp, return_kwh, compensation_usd) from recorder."""
    energy = await _async_get_last_stats(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION))
    cost = await _async_get_last_stats(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST))
    temp = await _async_get_last_stats(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_TEMPERATURE))
    returned = await _async_get_last_stats(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_RETURN))
    compensation = await _async_get_last_stats(hass, _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COMPENSATION))
    return (
        energy[0] if energy else None,
        cost[0] if cost else None,
        temp[0] if temp else None,
        returned[0] if returned else None,
        compensation[0] if compensation else None,
    )


def _looks_fine_grained(state: float) -> bool:
    """Heuristic: monthly lumps are huge; signed hourly export stays well below."""
    return abs(state) < MONTHLY_LUMP_MIN_KWH


async def async_migrate_signed_usage_split(
    hass: HomeAssistant,
    account_key: str,
    store: ImportStoreData,
    *,
    account_id: str | None = None,
    save_store: SaveStore | None = None,
) -> bool:
    """One-time split of negative fine-grained consumption/cost into return/compensation.

    Returns True when migration is complete (or already done). False means retry later.
    """
    if store.signed_usage_split_migration_done:
        return True

    floor_start, _ = local_day_bounds(DEFAULT_HISTORY_FLOOR)
    consumption_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    cost_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    try:
        consumption_map = await _async_get_stats_map(hass, consumption_id, floor_start.astimezone(UTC))
        cost_map = await _async_get_stats_map(hass, cost_id, floor_start.astimezone(UTC))
    except Exception as exc:
        _LOGGER.warning("Signed-usage migration read failed for %s: %s", account_key[:8], exc)
        return False

    cons_overlay: dict[datetime, float] = {}
    return_overlay: dict[datetime, float] = {}
    for start, row in consumption_map.items():
        state = float(row["state"])
        if state >= 0 or not _looks_fine_grained(state):
            continue
        cons_overlay[start] = 0.0
        return_overlay[start] = abs(state)

    cost_overlay: dict[datetime, float] = {}
    comp_overlay: dict[datetime, float] = {}
    for start, row in cost_map.items():
        state = float(row["state"])
        if state >= 0 or not _looks_fine_grained(state):
            continue
        cost_overlay[start] = 0.0
        comp_overlay[start] = abs(state)

    if not cons_overlay and not cost_overlay:
        store.signed_usage_split_migration_done = True
        if save_store is not None:
            await save_store(critical=False)
        return True

    try:
        if cons_overlay:
            await _async_upsert_cumulative_overlay(
                hass,
                account_key=account_key,
                account_id=account_id,
                statistic_suffix=STATISTIC_ID_SUFFIX_CONSUMPTION,
                overlay=cons_overlay,
                metadata_builder=_build_consumption_metadata,
                coarse_starts=None,
                coarse_record=None,
                hard_ack=True,
            )
        if return_overlay:
            failed = await _async_upsert_cumulative_overlay(
                hass,
                account_key=account_key,
                account_id=account_id,
                statistic_suffix=STATISTIC_ID_SUFFIX_RETURN,
                overlay=return_overlay,
                metadata_builder=_build_return_metadata,
                coarse_starts=None,
                coarse_record=None,
                hard_ack=False,
            )
            if failed.failed_days:
                _LOGGER.error("Signed-usage return migration ack failed for %s", account_key[:8])
                return False
        if cost_overlay:
            failed = await _async_upsert_cumulative_overlay(
                hass,
                account_key=account_key,
                account_id=account_id,
                statistic_suffix=STATISTIC_ID_SUFFIX_COST,
                overlay=cost_overlay,
                metadata_builder=_build_cost_metadata,
                coarse_starts=None,
                coarse_record=None,
                hard_ack=False,
            )
            if failed.failed_days:
                _LOGGER.error("Signed-usage cost migration ack failed for %s", account_key[:8])
                return False
        if comp_overlay:
            failed = await _async_upsert_cumulative_overlay(
                hass,
                account_key=account_key,
                account_id=account_id,
                statistic_suffix=STATISTIC_ID_SUFFIX_COMPENSATION,
                overlay=comp_overlay,
                metadata_builder=_build_compensation_metadata,
                coarse_starts=None,
                coarse_record=None,
                hard_ack=False,
            )
            if failed.failed_days:
                _LOGGER.error("Signed-usage compensation migration ack failed for %s", account_key[:8])
                return False
    except Exception as exc:
        _LOGGER.warning("Signed-usage migration write failed for %s: %s", account_key[:8], exc)
        return False

    store.signed_usage_split_migration_done = True
    if save_store is not None:
        await save_store(critical=False)
    _LOGGER.info(
        "Signed-usage migration complete for %s (%s consumption, %s cost rows)",
        account_key[:8],
        len(cons_overlay),
        len(cost_overlay),
    )
    return True


async def async_import_statistics(
    hass: HomeAssistant,
    account_key: str,
    intervals: list[UsageInterval],
    include_cost: bool = True,
    *,
    account_id: str | None = None,
    coarse_record: ImportStoreData | None = None,
) -> ImportBaselineResult:
    return await async_import_with_baseline(
        hass,
        account_key,
        intervals,
        include_cost=include_cost,
        account_id=account_id,
        coarse_record=coarse_record,
    )


def setup_statistics_sensors(
    hass: HomeAssistant,
    account_key: str,
) -> None:
    consumption_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_CONSUMPTION)
    return_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_RETURN)
    cost_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COST)
    compensation_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_COMPENSATION)
    temperature_id = _get_statistic_id(account_key, STATISTIC_ID_SUFFIX_TEMPERATURE)
    energy_entity = async_resolve_sensor_entity_id(hass, account_key, ENTITY_UNIQUE_ENERGY)
    return_entity = async_resolve_sensor_entity_id(hass, account_key, ENTITY_UNIQUE_RETURN)
    cost_entity = async_resolve_sensor_entity_id(hass, account_key, ENTITY_UNIQUE_COST)
    compensation_entity = async_resolve_sensor_entity_id(hass, account_key, ENTITY_UNIQUE_COMPENSATION)
    temp_entity = async_resolve_sensor_entity_id(hass, account_key, ENTITY_UNIQUE_TEMPERATURE)
    _LOGGER.debug(
        "Statistic IDs: consumption=%s, return=%s, cost=%s, compensation=%s, temperature=%s; "
        "sensor entities: energy=%s, return=%s, cost=%s, compensation=%s, temperature=%s",
        consumption_id,
        return_id,
        cost_id,
        compensation_id,
        temperature_id,
        energy_entity,
        return_entity,
        cost_entity,
        compensation_entity,
        temp_entity,
    )


# Backward-compatible name used by older call sites.
async_setup_statistics_sensors = setup_statistics_sensors
