"""Transition coordinator + effective rate resolution for Time of Day pricing.

- :func:`resolve_rate_card` is the only rate resolver (fork issues 20 and 50):
  **manual override → bundled effective-dated catalog row at the Pacific date**
  per period (earliest row as ``default`` before the first row, so never blank),
  and **override → catalog → None** for the flat Basic comparison rate.
- :class:`TodPricingCoordinator` recomputes the current period/rate at Pacific
  now and wakes at the earlier of the next E-TOU transition and the next
  Pacific midnight, so sensors flip on time between usage polls and a catalog
  row (or a weekend/holiday flag) takes effect at the start of its day.
- It also rechecks every 5 minutes (fork issue 151). Home Assistant arms the
  wake on the event loop's monotonic clock, so a wall-clock step forward after
  arming, or a host suspend, makes the wake late by that amount. Each recheck
  recomputes from the wall clock and arms the wake again. The account
  coordinator's listeners are told only when an exposed value or the Pacific
  date changed. A recompute that finds the armed wake more than 10 seconds
  overdue logs one WARNING.

All rate values are USD/kWh.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_TOD_RATE_BASIC_SERVICE,
    CONF_TOD_RATE_MID_PEAK,
    CONF_TOD_RATE_OFF_PEAK,
    CONF_TOD_RATE_ON_PEAK,
    DOMAIN,
    E_TOU_PERIODS,
    RATE_SOURCE_CATALOG,
    RATE_SOURCE_DEFAULT,
    RATE_SOURCE_OVERRIDE,
    TodPeriod,
)
from .options import get_entry_option
from .time_util import PGE_TZ
from .tod_schedule import is_holiday, is_off_peak_day, next_transition, period_at
from .tod_tariff import (
    BasicComparisonRow,
    TodTariffRow,
    basic_comparison_rate_at,
    bundled_basic_rows,
    bundled_tod_rows,
    tod_rate_card_at,
)

if TYPE_CHECKING:
    from .coordinator import PGECoordinator

_LOGGER = logging.getLogger(__name__)

# Safety net next to the exact wake (fork issue 151). It runs on the loop's
# monotonic clock too, so a wall-clock step does not delay it, and after a
# host suspend it fires within one interval of the resume.
TOD_RECHECK_INTERVAL = timedelta(minutes=5)
# A recompute this long after the armed wake means the wake was missed or
# late: a wall-clock step or a suspend, not ordinary timer jitter.
TOD_MISSED_WAKE_TOLERANCE = timedelta(seconds=10)

# Period value → entry options CONF key for manual overrides.
_OVERRIDE_PERIOD_KEYS: dict[str, str] = {
    TodPeriod.OFF_PEAK.value: CONF_TOD_RATE_OFF_PEAK,
    TodPeriod.MID_PEAK.value: CONF_TOD_RATE_MID_PEAK,
    TodPeriod.ON_PEAK.value: CONF_TOD_RATE_ON_PEAK,
}


@dataclass(frozen=True, slots=True)
class TodRateCard:
    """Effective per-period rates plus the flat Basic counterfactual rate.

    ``sources`` mirrors ``rates`` per period so the panel can label each band
    (``override`` | ``catalog`` | ``default``) rather than one global source.
    ``tod_effective_from`` / ``basic_effective_from`` name the catalog row in
    use (``None`` for an override).
    """

    rates: dict[str, float]
    sources: dict[str, str]
    basic_rate: float | None
    basic_source: str | None
    basic_effective_from: str | None = None
    basic_component_basis: str | None = None
    basic_exclusions: str | None = None
    tod_effective_from: str | None = None
    tod_component_basis: str | None = None
    tod_exclusions: str | None = None


def tod_overrides_from_entry(entry: ConfigEntry) -> dict[str, float | None]:
    """Read the four optional manual rate overrides from entry options/data.

    Returns a dict keyed by E-TOU period value plus the special key
    ``"basic_service"`` for the flat Basic override. Unset values are ``None``.
    """
    overrides: dict[str, float | None] = {}
    for period, conf_key in _OVERRIDE_PERIOD_KEYS.items():
        raw = get_entry_option(entry, conf_key, None)
        overrides[period] = float(raw) if isinstance(raw, (int, float)) and raw > 0 else None
    raw_basic = get_entry_option(entry, CONF_TOD_RATE_BASIC_SERVICE, None)
    overrides["basic_service"] = float(raw_basic) if isinstance(raw_basic, (int, float)) and raw_basic > 0 else None
    return overrides


def _positive(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def resolve_rate_card(
    overrides: Mapping[str, float | None] | None,
    now: datetime,
    *,
    tod_rows: list[TodTariffRow] | None = None,
    basic_rows: list[BasicComparisonRow] | None = None,
) -> TodRateCard:
    """Resolve the effective rate card at ``now`` (the only rate resolver).

    Per TOD period: a positive manual override, then the catalog row effective
    on the Pacific date of ``now``. When no row covers that date (only before
    the first row, so a wrong clock) the earliest row is used with source
    ``default``, so the sensors are never blank. Basic: override, then the
    catalog row at that date, then ``None``. ``tod_rows`` / ``basic_rows``
    default to the bundled catalog; tests pass their own.
    """
    overrides = overrides or {}
    tod_catalog = bundled_tod_rows() if tod_rows is None else tod_rows
    basic_catalog = bundled_basic_rows() if basic_rows is None else basic_rows

    tod_row = tod_rate_card_at(now, tod_catalog)
    tod_row_source = RATE_SOURCE_CATALOG
    if tod_row is None and tod_catalog:
        tod_row = min(tod_catalog, key=lambda row: row.effective_from)
        tod_row_source = RATE_SOURCE_DEFAULT

    rates: dict[str, float] = {}
    sources: dict[str, str] = {}
    for period in E_TOU_PERIODS:
        override = _positive(overrides.get(period))
        if override is not None:
            rates[period] = override
            sources[period] = RATE_SOURCE_OVERRIDE
        elif tod_row is not None:
            rates[period] = float(getattr(tod_row, period))
            sources[period] = tod_row_source
        else:
            rates[period] = 0.0
            sources[period] = RATE_SOURCE_DEFAULT

    basic_override = _positive(overrides.get("basic_service"))
    basic_row = basic_comparison_rate_at(now, basic_catalog)
    basic_rate: float | None = None
    basic_source: str | None = None
    basic_effective_from: str | None = None
    basic_basis: str | None = None
    basic_exclusions: str | None = None
    if basic_override is not None:
        basic_rate = basic_override
        basic_source = RATE_SOURCE_OVERRIDE
    elif basic_row is not None:
        basic_rate = float(basic_row.rate)
        basic_source = RATE_SOURCE_CATALOG
        basic_effective_from = basic_row.effective_from
        basic_basis = basic_row.component_basis
        basic_exclusions = basic_row.exclusions

    # The row's date and basis describe the card only when a period uses it.
    row_used = tod_row if any(src != RATE_SOURCE_OVERRIDE for src in sources.values()) else None
    return TodRateCard(
        rates=rates,
        sources=sources,
        basic_rate=basic_rate,
        basic_source=basic_source,
        basic_effective_from=basic_effective_from,
        basic_component_basis=basic_basis,
        basic_exclusions=basic_exclusions,
        tod_effective_from=row_used.effective_from if row_used is not None else None,
        tod_component_basis=row_used.component_basis if row_used is not None else None,
        tod_exclusions=row_used.exclusions if row_used is not None else None,
    )


@dataclass(frozen=True, slots=True)
class _TodPublished:
    """What a recompute exposes; the account listeners are told when it changes.

    ``day`` is the Pacific date of the recompute. The Current day / Yesterday
    total sensors and the next PTR date sensor read the wall clock and are
    written only when the account coordinator notifies, so a new Pacific day
    counts as a change even when the TOD values stay the same.
    """

    period: TodPeriod
    is_holiday: bool
    is_weekend: bool
    rate_card: TodRateCard
    next_transition_at: datetime | None
    day: date


class TodPricingCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Recompute E-TOU period/rates at Pacific now and at each transition.

    Sensors attach to the account :class:`PGECoordinator`; this coordinator
    pushes a transition wake-up to it so period/price flip without waiting for
    the next usage poll. A 5-minute recheck (``async_track_time_interval``, not
    ``update_interval``: this coordinator has no listeners of its own, so
    Home Assistant would never arm that interval) corrects a wake that a
    wall-clock step or a suspend made late. Soft-fail: any refresh error keeps
    last-known state.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        parent: PGECoordinator,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} TOD",
            update_interval=None,
        )
        self._entry = entry
        self._parent = parent
        self._wake_unsub: Callable[[], None] | None = None
        self._recheck_unsub: Callable[[], None] | None = None
        # Set by async_stop: a refresh task still in flight must not arm a wake.
        self._stopped = False
        # None until the first compute, which always notifies.
        self._published: _TodPublished | None = None
        self._period: TodPeriod = TodPeriod.OFF_PEAK
        self._next_transition_at: datetime | None = None
        self._next_wake_at: datetime | None = None
        self._rate_card = resolve_rate_card(None, datetime.now(PGE_TZ))
        self._is_holiday = False
        self._is_weekend = False

    # -- public state -----------------------------------------------------

    @property
    def period(self) -> TodPeriod:
        return self._period

    @property
    def is_holiday(self) -> bool:
        return self._is_holiday

    @property
    def is_weekend(self) -> bool:
        return self._is_weekend

    @property
    def next_transition_at(self) -> datetime | None:
        return self._next_transition_at

    @property
    def next_wake_at(self) -> datetime | None:
        """UTC instant of the next scheduled recompute (transition or midnight)."""
        return self._next_wake_at

    @property
    def rate_card(self) -> TodRateCard:
        return self._rate_card

    @property
    def current_rate(self) -> float:
        return float(self._rate_card.rates.get(self._period.value, 0.0))

    @property
    def current_rate_source(self) -> str:
        return self._rate_card.sources.get(self._period.value, RATE_SOURCE_DEFAULT)

    # -- coordinator lifecycle --------------------------------------------

    async def async_start(self) -> None:
        """Arm the recheck, then the initial refresh (which arms the wake).

        The recheck is armed first, so it runs even when the first refresh
        fails or raises, and ``async_stop`` always finds it to cancel.
        """
        self._stopped = False
        self._published = None
        self._cancel_recheck()
        self._recheck_unsub = async_track_time_interval(
            self.hass,
            self._on_recheck,
            TOD_RECHECK_INTERVAL,
            name=f"{DOMAIN} TOD recheck",
            cancel_on_shutdown=True,
        )
        await self.async_refresh()

    async def async_stop(self) -> None:
        self._stopped = True
        self._cancel_recheck()
        self._cancel_wake()

    async def _async_update_data(self) -> dict[str, Any]:
        now = datetime.now(PGE_TZ)
        day = now.date()
        missed_wake = self._next_wake_at
        if missed_wake is not None and now - missed_wake <= TOD_MISSED_WAKE_TOLERANCE:
            missed_wake = None
        period_before = self._period
        period = period_at(day, now.time())
        _next, transition_at = next_transition(now)
        holiday = is_holiday(day)
        weekend = is_off_peak_day(day) and day.weekday() >= 5
        rate_card = resolve_rate_card(tod_overrides_from_entry(self._entry), now)
        self._period = period
        self._next_transition_at = transition_at
        self._is_holiday = holiday
        self._is_weekend = weekend
        self._rate_card = rate_card
        self._schedule_wake(now)
        if missed_wake is not None:
            # Logged after the wake is armed again, so the next recompute sees
            # a new wake and this one is reported once.
            _LOGGER.warning(
                "TOD recompute for %s was due at %s and ran %d s late "
                "(the wall clock moved forward or the host was suspended); period %s -> %s",
                self._parent.account_key[:8],
                missed_wake.astimezone(PGE_TZ).isoformat(),
                int((now - missed_wake).total_seconds()),
                period_before.value,
                period.value,
            )
        published = _TodPublished(period, holiday, weekend, rate_card, transition_at, day)
        if published != self._published:
            self._published = published
            self._parent.async_update_listeners()
        return {
            "period": period.value,
            "next_transition_at": transition_at.isoformat() if transition_at else None,
            "rates": self._rate_card.rates,
            "sources": self._rate_card.sources,
            "rate_source": self.current_rate_source,
        }

    def _cancel_wake(self) -> None:
        if self._wake_unsub is not None:
            self._wake_unsub()
            self._wake_unsub = None
        self._next_wake_at = None

    def _cancel_recheck(self) -> None:
        if self._recheck_unsub is not None:
            self._recheck_unsub()
            self._recheck_unsub = None

    def _schedule_wake(self, now: datetime) -> None:
        """Wake at the earlier of the next transition and the next Pacific midnight.

        Midnight starts a new catalog day (a row effective that date) and
        refreshes the weekend/holiday flags. The wake is tracked on the UTC
        instant: subtracting two Pacific datetimes works in wall time and would
        fire an hour off across a daylight-saving change.
        """
        self._cancel_wake()
        if self._stopped:
            return
        midnight = datetime.combine(now.date() + timedelta(days=1), time(0, 0), tzinfo=PGE_TZ)
        candidates = [midnight]
        if self._next_transition_at is not None:
            candidates.append(self._next_transition_at)
        wake_at = min(candidate.astimezone(UTC) for candidate in candidates)
        self._next_wake_at = wake_at
        self._wake_unsub = async_track_point_in_utc_time(self.hass, self._on_wake, wake_at)

    @callback
    def _on_wake(self, _now: datetime) -> None:
        self._wake_unsub = None
        self.hass.async_create_task(self.async_refresh())

    @callback
    def _on_recheck(self, _now: datetime) -> None:
        """Recompute from the wall clock; ``_async_update_data`` decides what to tell."""
        if self._stopped:
            return
        self.hass.async_create_task(self.async_refresh(), f"{DOMAIN} TOD recheck")
