"""One-time removal of what the bill PDF parser left behind (fork issue 51).

0.13 dropped bill PDF parsing. Before that, each billing-enabled entry had a
"Bill PDF parse status" sensor and 16 PDF line-item sensors, and each account
had 18 external ``pge_energy:<account_key>_bill_pdf_*`` statistics. Home
Assistant never flags an orphaned external statistic, and the registry would
keep the 17 entities as "no longer provided", so this removes both once per
entry. It cannot be undone. Temporary: delete it once no supported upgrade path
starts below 0.13.
"""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, LEGACY_BILL_PDF_ENTITY_UNIQUE_SUFFIXES, LEGACY_BILL_PDF_STATISTIC_SUFFIXES
from .statistics import _get_statistic_id
from .store import ImportStoreData, async_save_import_state

_LOGGER = logging.getLogger(__name__)

CLEAR_TIMEOUT_SECONDS = 60.0


def legacy_bill_pdf_unique_ids(account_key: str) -> list[str]:
    """The unique ids of the 17 removed sensors of one account."""
    return [f"{account_key}_{suffix}" for suffix in LEGACY_BILL_PDF_ENTITY_UNIQUE_SUFFIXES]


def legacy_bill_pdf_statistic_ids(account_key: str) -> list[str]:
    """The 18 removed external statistic ids of one account."""
    return [_get_statistic_id(account_key, suffix) for suffix in LEGACY_BILL_PDF_STATISTIC_SUFFIXES]


async def async_remove_bill_pdf_parse_artifacts(
    hass: HomeAssistant,
    *,
    entry_id: str,
    account_key: str,
    store: ImportStoreData,
) -> bool:
    """Remove the parser's 17 registry entities and 18 statistics once per entry.

    Runs whatever the entry's options are. Returns True when the clean-up ran
    or had already run. An exception leaves the Store flag unset, so the next
    start tries again; a recorder that does not answer within 60 seconds logs a
    warning and still sets it, so a stuck recorder is not asked on every start.
    """
    if store.bill_pdf_parse_cleanup_done:
        return True

    registry = er.async_get(hass)
    removed: list[str] = []
    try:
        for unique_id in legacy_bill_pdf_unique_ids(account_key):
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if entity_id is not None:
                registry.async_remove(entity_id)
                removed.append(entity_id)

        done = asyncio.Event()

        def _on_done() -> None:
            # The recorder calls this on its own thread; asyncio.Event is not
            # thread-safe, so hand the set back to the event loop (issue 65).
            hass.loop.call_soon_threadsafe(done.set)

        get_instance(hass).async_clear_statistics(legacy_bill_pdf_statistic_ids(account_key), on_done=_on_done)
        try:
            await asyncio.wait_for(done.wait(), timeout=CLEAR_TIMEOUT_SECONDS)
        except TimeoutError:
            _LOGGER.warning(
                "Timed out waiting for the recorder to clear the old bill PDF statistics for %s; "
                "they will not be cleared again",
                account_key[:8],
            )
    except Exception as exc:  # noqa: BLE001 - soft-fail; do not block setup, retry next start
        _LOGGER.warning(
            "Could not remove the old bill PDF entities and statistics for %s (%s); trying again at the next start",
            account_key[:8],
            exc.__class__.__name__,
        )
        return False

    _LOGGER.info(
        "Removed bill PDF parser leftovers for %s: %s entit%s and the bill PDF statistics",
        account_key[:8],
        len(removed),
        "y" if len(removed) == 1 else "ies",
    )
    store.bill_pdf_parse_cleanup_done = True
    await async_save_import_state(hass, entry_id, store)
    return True
