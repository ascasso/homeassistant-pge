"""Peak Time Rebate event coordinator — manual schedule + GraphQL detection.

PGE announces PTR events the day before via email/text; there is no public
upcoming-event API. This module gives HA a ``ptr_event_active`` binary sensor
that flips at user-entered Pacific start/end times (from the day-before
notice), plus a one-shot ``ptr_event_detected`` when GraphQL gains a new
historical ``eventDate``.

The coordinator mirrors :class:`TodPricingCoordinator`: ``update_interval=None``
with ``async_track_point_in_utc_time`` at the window's UTC instants so sensors
flip between 4-hour polls. Wall-clock delays are wrong across a Pacific
daylight-saving change. Home Assistant arms those timers on the event loop's
monotonic clock, so a wall-clock step forward or a host suspend makes them
late; a 5-minute recheck (fork issue 157) delivers what a late timer has not
and arms the timers again from the wall clock.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .alerts import async_fire_pge_alert
from .const import (
    ALERT_PTR_EVENT_ACTIVE,
    ALERT_PTR_EVENT_DETECTED,
    ALERT_PTR_EVENT_ENDED,
    ALERT_PTR_EVENT_STARTING,
    DOMAIN,
    PTR_EVENT_MAX_DURATION_HOURS,
    PTR_EVENT_MAX_PAST_DAYS,
    PTR_EVENT_MIN_DURATION_HOURS,
    PTR_EVENT_STARTING_WARN_MINUTES,
)
from .time_util import PGE_TZ

if TYPE_CHECKING:
    from .coordinator import PGECoordinator

_LOGGER = logging.getLogger(__name__)

PTR_RECHECK_INTERVAL = timedelta(minutes=5)
# A window alert delivered more than this long after its instant logs a WARNING.
PTR_LATE_ALERT_TOLERANCE = timedelta(seconds=10)

# The three window alerts in the order their instants fall.
_WINDOW_ALERTS = (ALERT_PTR_EVENT_STARTING, ALERT_PTR_EVENT_ACTIVE, ALERT_PTR_EVENT_ENDED)


def _parse_iso(value: str) -> datetime | None:
    """Parse an ISO datetime string; return None on failure."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PGE_TZ)
        return dt.astimezone(PGE_TZ)
    except (ValueError, TypeError):
        return None


def validate_ptr_event_window(
    start_raw: str,
    end_raw: str,
    *,
    now: datetime | None = None,
) -> tuple[datetime, datetime] | tuple[None, None]:
    """Validate a PTR event window from ISO strings.

    Returns ``(start, end)`` on success, ``(None, None)`` on failure.
    Rules:
    - Both must parse as timezone-aware datetimes.
    - end > start.
    - Duration between 1 and 8 hours.
    - Start not more than 7 days in the past.
    """
    start = _parse_iso(start_raw)
    end = _parse_iso(end_raw)
    if start is None or end is None:
        return (None, None)
    # Compare in UTC. Aware subtraction inside America/Los_Angeles treats the
    # fall-back fold's two 01:30 occurrences as equal and overstates a
    # spring-forward span.
    start_utc = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    if end_utc <= start_utc:
        return (None, None)
    duration = (end_utc - start_utc).total_seconds() / 3600.0
    if duration < PTR_EVENT_MIN_DURATION_HOURS or duration > PTR_EVENT_MAX_DURATION_HOURS:
        return (None, None)
    if now is None:
        now = datetime.now(PGE_TZ)
    if start_utc < now.astimezone(UTC) - timedelta(days=PTR_EVENT_MAX_PAST_DAYS):
        return (None, None)
    return (start, end)


def ptr_alert_instants(
    start: datetime,
    end: datetime,
    *,
    warn_minutes: int,
) -> dict[str, datetime]:
    """UTC instant of each window alert: the starting warning, the start, the end.

    The instants are absolute UTC so a daylight-saving fold does not shorten a
    delay by an hour.
    """
    start_utc = start.astimezone(UTC)
    return {
        ALERT_PTR_EVENT_STARTING: start_utc - timedelta(minutes=warn_minutes),
        ALERT_PTR_EVENT_ACTIVE: start_utc,
        ALERT_PTR_EVENT_ENDED: end.astimezone(UTC),
    }


def _copy(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """A shallow copy, so a later in-place change still compares as a change."""
    return dict(value) if value else None


def diff_new_ptr_event_dates(seen: list[str], events: list[dict]) -> list[str]:
    """Return event dates in ``events`` not present in ``seen``.

    ``events`` entries must already be normalized with ``event_date`` keys.
    """
    current = {e["event_date"] for e in events if isinstance(e, dict) and e.get("event_date")}
    return sorted(current - set(seen))


class PtrEventCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manage a single manual PTR window + detection state.

    Sensors attach to the account :class:`PGECoordinator`; this coordinator
    pushes window-boundary wake-ups to it so ``ptr_event_active`` flips
    without waiting for the next usage poll. Soft-fail: any refresh error
    keeps last-known state.

    Window alerts (fork issue 157). Each of the starting warning, the start,
    and the end is sent at most once per window, and only when this
    coordinator armed a timer for it: after a restart inside a window nothing
    is sent for an instant already past. The timers and the 5-minute recheck
    only schedule a refresh; ``_async_update_data`` sends every armed alert
    whose instant has passed. A warning due after the start, or a start due
    after the end, is skipped instead, because it no longer describes the
    window. A window with another start or end starts the bookkeeping again.

    The timer callbacks must stay ``@callback``: Home Assistant runs any other
    plain function in a worker thread, where firing the alert raised and no
    window alert was ever sent (found with fork issue 157).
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
            name=f"{DOMAIN} PTR events",
            update_interval=None,
        )
        self._entry = entry
        self._parent = parent
        self._timers: dict[str, Callable[[], None]] = {}
        self._recheck_unsub: Callable[[], None] | None = None
        self._stopped = False
        # The window the alert bookkeeping belongs to, as UTC (start, end).
        self._window_key: tuple[datetime, datetime] | None = None
        self._armed: set[str] = set()
        # Alerts sent or skipped for ``_window_key``.
        self._done: set[str] = set()
        self._published: tuple[Any, ...] | None = None

    @property
    def scheduled_event(self) -> dict[str, Any] | None:
        return self._parent.import_store.ptr_scheduled_event

    @property
    def detected_event(self) -> dict[str, Any] | None:
        return self._parent.import_store.ptr_detected_event

    @property
    def event_active(self) -> bool:
        """True when now is inside the scheduled window."""
        window = self._window()
        if window is None:
            return False
        now_utc = datetime.now(PGE_TZ).astimezone(UTC)
        return window[0] <= now_utc < window[1]

    @property
    def event_detected(self) -> bool:
        """True when a new event date has been detected but not acknowledged."""
        return self.detected_event is not None

    def _window(self) -> tuple[datetime, datetime] | None:
        """The scheduled window as UTC (start, end), or None."""
        event = self.scheduled_event
        if not event:
            return None
        start = _parse_iso(str(event.get("start", "")))
        end = _parse_iso(str(event.get("end", "")))
        if start is None or end is None:
            return None
        return start.astimezone(UTC), end.astimezone(UTC)

    async def async_start(self) -> None:
        """Arm the recheck, then the initial refresh (which arms the timers).

        The recheck is armed first, so it runs even when the first refresh
        fails, and ``async_stop`` always finds it to cancel.
        """
        self._stopped = False
        self._published = None
        self._cancel_recheck()
        self._recheck_unsub = async_track_time_interval(
            self.hass,
            self._on_wake,
            PTR_RECHECK_INTERVAL,
            name=f"{DOMAIN} PTR recheck",
            cancel_on_shutdown=True,
        )
        await self.async_refresh()

    async def async_stop(self) -> None:
        self._stopped = True
        self._cancel_recheck()
        self._cancel_wake_timers()

    async def _async_update_data(self) -> dict[str, Any]:
        self._sync_window(datetime.now(UTC))
        active = self.event_active
        detected = self.event_detected
        published = (active, detected, _copy(self.scheduled_event), _copy(self.detected_event))
        if published != self._published:
            # Tell the account entities only on a change: the recheck runs every
            # 5 minutes, and most of them find nothing new.
            self._published = published
            self._parent.async_update_listeners()
        return {"event_active": active, "event_detected": detected}

    def _sync_window(self, now: datetime) -> None:
        """Send the window alerts that are due, then arm timers for the rest."""
        self._cancel_wake_timers()
        window = self._window()
        if window != self._window_key:
            self._window_key = window
            self._armed.clear()
            self._done.clear()
        if window is None or self._stopped:
            return
        instants = ptr_alert_instants(*window, warn_minutes=PTR_EVENT_STARTING_WARN_MINUTES)
        self._send_due(now, window, instants)
        for alert_type in _WINDOW_ALERTS:
            due = instants[alert_type]
            if alert_type in self._done or due <= now:
                continue
            self._armed.add(alert_type)
            self._timers[alert_type] = async_track_point_in_utc_time(self.hass, self._on_wake, due)

    def _send_due(self, now: datetime, window: tuple[datetime, datetime], instants: dict[str, datetime]) -> None:
        start, end = window
        for alert_type in _WINDOW_ALERTS:
            due = instants[alert_type]
            if alert_type not in self._armed or alert_type in self._done or due > now:
                continue
            self._done.add(alert_type)
            outdated = None
            if alert_type == ALERT_PTR_EVENT_STARTING and now >= start:
                outdated = "started"
            elif alert_type == ALERT_PTR_EVENT_ACTIVE and now >= end:
                outdated = "ended"
            if outdated is None:
                self._fire(alert_type)
            late = now - due
            if late <= PTR_LATE_ALERT_TOLERANCE:
                continue
            if outdated is None:
                _LOGGER.warning(
                    "Peak Time Rebate alert %s for %s was due at %s and was sent %d s late "
                    "(the wall clock moved forward or the host was suspended)",
                    alert_type,
                    self._parent.account_key[:8],
                    due.astimezone(PGE_TZ).isoformat(),
                    int(late.total_seconds()),
                )
            else:
                _LOGGER.warning(
                    "Peak Time Rebate alert %s for %s was due at %s and was skipped %d s late, "
                    "because the window had already %s "
                    "(the wall clock moved forward or the host was suspended)",
                    alert_type,
                    self._parent.account_key[:8],
                    due.astimezone(PGE_TZ).isoformat(),
                    int(late.total_seconds()),
                    outdated,
                )

    def _fire(self, alert_type: str) -> None:
        event = self.scheduled_event or {}
        async_fire_pge_alert(
            self.hass,
            alert_type,
            entry_id=self._entry.entry_id,
            account_key=self._parent.account_key,
            source="manual",
            label=event.get("label", ""),
            start=event.get("start", ""),
            end=event.get("end", ""),
        )

    def _cancel_wake_timers(self) -> None:
        for unsub in self._timers.values():
            unsub()
        self._timers.clear()

    def _cancel_recheck(self) -> None:
        if self._recheck_unsub is not None:
            self._recheck_unsub()
            self._recheck_unsub = None

    @callback
    def _on_wake(self, _now: datetime) -> None:
        """A window timer or the recheck: recompute on the event loop."""
        if self._stopped:
            return
        self.hass.async_create_task(self.async_refresh(), f"{DOMAIN} PTR wake")

    # -- detection (called by billing_sync after programs persist) -----------

    async def async_check_detection(self, events: list[dict]) -> None:
        """Diff GraphQL events against seen dates; set detected state if new.

        The first call seeds ``ptr_seen_event_dates`` without an alert, including
        when that call's event list is empty. Later new dates alert once.
        Every newly observed date is marked seen when the newest is recorded,
        so unacknowledged syncs do not rediscover the same dates.
        """
        store = self._parent.import_store
        if not store.ptr_detection_initialized:
            store.ptr_seen_event_dates = sorted(
                e["event_date"] for e in events if isinstance(e, dict) and e.get("event_date")
            )
            store.ptr_detection_initialized = True
            await self._parent.async_persist_sensor_snapshots()
            return
        seen = list(store.ptr_seen_event_dates)
        new_dates = diff_new_ptr_event_dates(seen, events)
        if not new_dates:
            return
        newest = new_dates[-1]
        credit = None
        for e in events:
            if isinstance(e, dict) and e.get("event_date") == newest:
                credit = e.get("event_earned_credit")
                break
        store.ptr_seen_event_dates = sorted(set(seen).union(new_dates))
        store.ptr_detected_event = {
            "event_date": newest,
            "event_earned_credit": credit,
            "acked": False,
        }
        await self._parent.async_persist_sensor_snapshots()
        async_fire_pge_alert(
            self.hass,
            ALERT_PTR_EVENT_DETECTED,
            entry_id=self._entry.entry_id,
            account_key=self._parent.account_key,
            source="graphql",
            event_date=newest,
            event_earned_credit=credit,
        )
        await self.async_refresh()

    async def async_acknowledge_detection(self) -> None:
        """Copy the detected event date into seen dates and clear detection."""
        store = self._parent.import_store
        detected = store.ptr_detected_event
        if not detected:
            return
        event_date = str(detected.get("event_date", ""))
        if event_date and event_date not in store.ptr_seen_event_dates:
            store.ptr_seen_event_dates = sorted([*store.ptr_seen_event_dates, event_date])
        store.ptr_detected_event = None
        await self._parent.async_persist_sensor_snapshots()
        await self.async_refresh()
