"""One-time removal of the bill PDF parser's entities and statistics (fork issue 51)."""

from __future__ import annotations

import asyncio
import logging
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import bill_pdf_cleanup
from custom_components.pge_energy import sensor as sensor_platform
from custom_components.pge_energy.bill_pdf_cleanup import async_remove_bill_pdf_parse_artifacts
from custom_components.pge_energy.const import (
    CONF_DOWNLOAD_BILL_PDFS,
    CONF_INCLUDE_BILLING,
    CONF_INCLUDE_DIAGNOSTICS,
    DOMAIN,
)
from custom_components.pge_energy.store import ImportStoreData

KEY = "abcdabcdabcdabcd"
OTHER_KEY = "1234123412341234"

LINE_ITEMS = (
    "payment_received",
    "balance_forward",
    "previous_amount_due",
    "energy_delivery_charges",
    "basic_charge",
    "energy_use_charge",
    "transmission_charge",
    "distribution_charge",
    "power_cost_adjustment",
    "regulatory_adjustments",
    "state_pass_throughs",
    "program_charges",
    "green_future_charge",
    "taxes_and_investments",
    "local_tax",
    "public_purpose_charge",
)
# Written out, not derived from the constants under test.
LEGACY_UNIQUE_IDS = [f"{KEY}_bill_pdf_parse_status", *(f"{KEY}_bill_pdf_{m}" for m in LINE_ITEMS)]
LEGACY_STATISTIC_IDS = [f"{DOMAIN}:{KEY}_bill_pdf_{m}" for m in ("amount_due", "total_kwh", *LINE_ITEMS)]


class FakeRegistry:
    """Just the two entity-registry calls the clean-up makes."""

    def __init__(self, unique_ids: list[tuple[str, str]]) -> None:
        # (platform domain, unique id) -> entity id
        self.entities = {(platform, uid): f"{platform}.e{i}" for i, (platform, uid) in enumerate(unique_ids)}
        self.removed: list[str] = []

    def async_get_entity_id(self, platform: str, integration: str, unique_id: str) -> str | None:
        assert integration == DOMAIN
        return self.entities.get((platform, unique_id))

    def async_remove(self, entity_id: str) -> None:
        self.removed.append(entity_id)
        self.entities = {k: v for k, v in self.entities.items() if v != entity_id}

    def unique_ids(self) -> set[str]:
        return {uid for (_platform, uid) in self.entities}


class RecorderOnItsOwnThread:
    """``async_clear_statistics`` that answers on another thread, as the recorder does (issue 65)."""

    def __init__(self, *, answer: bool = True, error: Exception | None = None) -> None:
        self.cleared: list[list[str]] = []
        self.answer = answer
        self.error = error

    def async_clear_statistics(self, statistic_ids: list[str], *, on_done=None) -> None:
        if self.error is not None:
            raise self.error
        self.cleared.append(list(statistic_ids))
        if self.answer and on_done is not None:
            worker = threading.Thread(target=on_done, name="Recorder")
            worker.start()
            worker.join()


class ThreadCheckedEvent(asyncio.Event):
    """Records the thread every ``set`` runs on; only the loop thread is safe."""

    set_threads: list[str] = []

    def set(self) -> None:
        ThreadCheckedEvent.set_threads.append(threading.current_thread().name)
        super().set()


def _registry_with_leftovers() -> FakeRegistry:
    return FakeRegistry(
        [
            *(("sensor", uid) for uid in LEGACY_UNIQUE_IDS),
            # Not the parser's: they must stay.
            ("sensor", f"{KEY}_current_bill_amount"),
            ("sensor", f"{KEY}_bill_pdf_something_new"),
            ("binary_sensor", f"{KEY}_bill_pdf_parse_status"),
            ("sensor", f"{OTHER_KEY}_bill_pdf_parse_status"),
            ("sensor", f"{OTHER_KEY}_bill_pdf_basic_charge"),
        ]
    )


async def _run(registry, recorder, store, **patches):
    # Spec the double so a read of an attribute Home Assistant does not have
    # fails here as it would on a real instance (issue 61).
    hass = MagicMock(spec=HomeAssistant)
    hass.loop = asyncio.get_running_loop()
    with (
        patch.object(bill_pdf_cleanup.er, "async_get", return_value=registry),
        patch.object(bill_pdf_cleanup, "get_instance", return_value=recorder),
        patch.object(bill_pdf_cleanup, "async_save_import_state", AsyncMock()) as save,
        patch.object(bill_pdf_cleanup.asyncio, "Event", ThreadCheckedEvent),
        patch.object(bill_pdf_cleanup, "CLEAR_TIMEOUT_SECONDS", patches.get("timeout", 5.0)),
    ):
        ok = await async_remove_bill_pdf_parse_artifacts(hass, entry_id="entry1", account_key=KEY, store=store)
    return ok, save


async def test_removes_exactly_the_17_entities_and_18_statistics_once() -> None:
    registry, recorder = _registry_with_leftovers(), RecorderOnItsOwnThread()
    store = ImportStoreData(account_key=KEY)
    assert store.bill_pdf_parse_cleanup_done is False

    ok, save = await _run(registry, recorder, store)

    assert ok is True
    assert len(registry.removed) == 17
    assert registry.unique_ids() == {
        f"{KEY}_current_bill_amount",
        f"{KEY}_bill_pdf_something_new",
        f"{KEY}_bill_pdf_parse_status",  # the binary_sensor one
        f"{OTHER_KEY}_bill_pdf_parse_status",
        f"{OTHER_KEY}_bill_pdf_basic_charge",
    }
    assert recorder.cleared == [LEGACY_STATISTIC_IDS]
    assert len(LEGACY_STATISTIC_IDS) == 18
    assert store.bill_pdf_parse_cleanup_done is True
    save.assert_awaited_once()

    # Second start: a no-op.
    again = _registry_with_leftovers()
    ok, save = await _run(again, recorder, store)
    assert ok is True
    assert again.removed == []
    assert len(recorder.cleared) == 1
    save.assert_not_awaited()


async def test_runs_when_nothing_is_registered() -> None:
    registry, recorder = FakeRegistry([]), RecorderOnItsOwnThread()
    store = ImportStoreData(account_key=KEY)

    ok, _save = await _run(registry, recorder, store)

    assert ok is True
    assert recorder.cleared == [LEGACY_STATISTIC_IDS]
    assert store.bill_pdf_parse_cleanup_done is True


async def test_on_done_from_the_recorder_thread_wakes_the_loop_safely() -> None:
    ThreadCheckedEvent.set_threads = []
    store = ImportStoreData(account_key=KEY)

    ok, _save = await _run(FakeRegistry([]), RecorderOnItsOwnThread(), store, timeout=2.0)

    assert ok is True
    # Set on the loop thread through call_soon_threadsafe, never on "Recorder".
    assert ThreadCheckedEvent.set_threads == [threading.current_thread().name]


async def test_an_exception_leaves_the_flag_unset(caplog: pytest.LogCaptureFixture) -> None:
    store = ImportStoreData(account_key=KEY)
    recorder = RecorderOnItsOwnThread(error=RuntimeError("recorder not running"))

    ok, save = await _run(_registry_with_leftovers(), recorder, store)

    assert ok is False
    assert store.bill_pdf_parse_cleanup_done is False
    save.assert_not_awaited()
    assert "trying again at the next start" in caplog.text


async def test_a_timeout_warns_and_sets_the_flag(caplog: pytest.LogCaptureFixture) -> None:
    store = ImportStoreData(account_key=KEY)
    registry = _registry_with_leftovers()

    with caplog.at_level(logging.WARNING):
        ok, save = await _run(registry, RecorderOnItsOwnThread(answer=False), store, timeout=0.01)

    assert ok is True
    assert store.bill_pdf_parse_cleanup_done is True
    assert len(registry.removed) == 17
    save.assert_awaited_once()
    assert "Timed out waiting for the recorder to clear the old bill PDF statistics" in caplog.text


@pytest.mark.parametrize("download_bill_pdfs", [True, False])
async def test_no_sensor_is_created_under_a_bill_pdf_unique_id(download_bill_pdfs: bool) -> None:
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "entry1"
    entry.options = {
        CONF_INCLUDE_BILLING: True,
        CONF_INCLUDE_DIAGNOSTICS: True,
        CONF_DOWNLOAD_BILL_PDFS: download_bill_pdfs,
    }
    entry.data = {}
    coordinator = MagicMock()
    coordinator.account_key = KEY
    coordinator.entry = entry
    hass = MagicMock(spec=HomeAssistant)
    entry.runtime_data = coordinator
    hass.data = {}
    added: list = []

    await sensor_platform.async_setup_entry(hass, entry, added.extend)

    unique_ids = [entity.unique_id for entity in added]
    assert len(unique_ids) > 30  # billing sensors were built
    assert not [uid for uid in unique_ids if "bill_pdf" in uid]
    assert not set(unique_ids) & set(LEGACY_UNIQUE_IDS)
