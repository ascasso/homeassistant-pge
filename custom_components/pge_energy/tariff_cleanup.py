"""Remove the Store file the old tariff updater wrote (fork issue 50).

Up to 0.13 a domain-global updater fetched Time of Day and Basic rates from
PGE's public pages and kept them in ``.storage/pge_energy.tariffs``. Rates now
ship only with releases in :mod:`custom_components.pge_energy.tod_tariff`, so
nothing reads that file any more. This removes it once per Home Assistant
start. When the file holds a rate dated after the newest bundled row, one
WARNING names that date and its rates so the owner can set them under
Configure until a release carries them.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .tod_tariff import bundled_basic_rows, bundled_tod_rows

_LOGGER = logging.getLogger(__name__)

LEGACY_TARIFF_STORE_KEY = f"{DOMAIN}.tariffs"
LEGACY_TARIFF_STORE_VERSION = 1
# Top-level hass.data key (not under hass.data[DOMAIN], which the last unload
# drops) so a reload does not run the clean-up again in the same start.
TARIFF_CLEANUP_DONE_KEY = f"{DOMAIN}_tariff_store_cleanup"


def _row_date(row: Any) -> date | None:
    if not isinstance(row, dict):
        return None
    raw = row.get("effective_from")
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _newest_after(rows: Any, newest_bundled: date) -> tuple[date, dict[str, Any]] | None:
    """The newest stored row dated after ``newest_bundled``, if any."""
    if not isinstance(rows, list):
        return None
    best: tuple[date, dict[str, Any]] | None = None
    for row in rows:
        day = _row_date(row)
        if day is None or day <= newest_bundled:
            continue
        if best is None or day > best[0]:
            best = (day, row)
    return best


def _rate_text(row: dict[str, Any], keys: tuple[str, ...]) -> str:
    parts = []
    for key in keys:
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parts.append(f"{key} {value}")
    return ", ".join(parts) or "no readable rate"


def _newer_rate_message(data: Any) -> str | None:
    """Describe stored rows newer than the bundled catalog, or ``None``."""
    if not isinstance(data, dict):
        return None
    newest_tod = max(date.fromisoformat(row.effective_from) for row in bundled_tod_rows())
    newest_basic = max(date.fromisoformat(row.effective_from) for row in bundled_basic_rows())
    found: list[str] = []
    tod = _newest_after(data.get("tod_rows"), newest_tod)
    if tod is not None:
        found.append(
            f"Time of Day from {tod[0].isoformat()} ({_rate_text(tod[1], ('off_peak', 'mid_peak', 'on_peak'))} USD/kWh)"
        )
    basic = _newest_after(data.get("basic_rows"), newest_basic)
    if basic is not None:
        found.append(f"Basic from {basic[0].isoformat()} ({_rate_text(basic[1], ('rate',))} USD/kWh)")
    if not found:
        return None
    return "; ".join(found)


async def async_remove_legacy_tariff_store(hass: HomeAssistant) -> None:
    """Delete ``.storage/pge_energy.tariffs`` once per start; never raises."""
    if hass.data.get(TARIFF_CLEANUP_DONE_KEY):
        return
    hass.data[TARIFF_CLEANUP_DONE_KEY] = True
    store: Store[dict[str, Any]] = Store(hass, LEGACY_TARIFF_STORE_VERSION, LEGACY_TARIFF_STORE_KEY)
    try:
        data = await store.async_load()
    except Exception as err:  # noqa: BLE001 - a corrupt old file is still removed
        _LOGGER.debug("Could not read the old tariff Store before removing it: %s", err)
        data = None
    try:
        message = _newer_rate_message(data)
    except Exception as err:  # noqa: BLE001 - the warning is best effort
        _LOGGER.debug("Could not compare the old tariff Store with the bundled rates: %s", err)
        message = None
    if message is not None:
        _LOGGER.warning(
            "The removed tariff updater had stored a rate newer than the rates bundled with this version: %s. "
            "It was parsed from PGE's pages and may be wrong: check it against PGE's published prices and, "
            "if it is right, set it under Configure, Sync settings until a release includes it",
            message,
        )
    try:
        await store.async_remove()
    except Exception as err:  # noqa: BLE001 - leftover file is harmless
        _LOGGER.debug("Could not remove the old tariff Store: %s", err)
