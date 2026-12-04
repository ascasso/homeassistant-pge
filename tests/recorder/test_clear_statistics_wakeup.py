"""Recorder clean-ups that wait for ``on_done`` (fork issue 65).

``Recorder.async_clear_statistics(..., on_done=...)`` runs ``on_done`` on the
recorder thread. The three PGE clean-ups wait for it on an ``asyncio.Event``,
which may only be set from the event-loop thread, so ``on_done`` must hand the
set back to the loop.

Each test parks the clean-up on its Event first (the recorder is held for a
moment with ``async_block_recorder``), so the real recorder thread does the
wake-up. The ``off_loop_event_sets`` spy (``conftest.py``) records a set made
on the recorder thread and still delivers it safely: without it the asyncio
debug loop raises inside the recorder, the task is never woken, and the test
hangs in Home Assistant's shutdown instead of failing.

Run:
  .venv/bin/python -m pytest tests/recorder/test_clear_statistics_wakeup.py -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_block_recorder,
    async_wait_recording_done,
)

from custom_components.pge_energy.billing_statistics import (
    _MONETARY_MEAN_ENTITY_SUFFIXES,
    async_cleanup_orphaned_billing_entity_mirrors,
    async_clear_bill_avg_temp_entity_statistics,
)
from custom_components.pge_energy.const import DOMAIN, ENTITY_UNIQUE_BILL_AVG_TEMPERATURE
from custom_components.pge_energy.statistics import async_clear_entry_statistics
from custom_components.pge_energy.store import ImportStoreData, async_save_import_state

ACCOUNT_KEY = "wakeupkey0000000"
ENTRY_ID = "wakeup_entry"
# Far below the clean-ups' own 60-second timeout, far above a healthy run.
WAKE_DEADLINE = 5.0


def _register_sensor(hass: HomeAssistant, suffix: str) -> None:
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, f"{ACCOUNT_KEY}_{suffix}")


async def _entry_statistics(hass: HomeAssistant) -> bool:
    return await async_clear_entry_statistics(hass, ACCOUNT_KEY)


async def _billing_mirrors(hass: HomeAssistant) -> bool:
    for suffix in _MONETARY_MEAN_ENTITY_SUFFIXES:
        _register_sensor(hass, suffix)
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    result = await async_cleanup_orphaned_billing_entity_mirrors(
        hass, save_store=partial(async_save_import_state, hass, ENTRY_ID, store), account_key=ACCOUNT_KEY, store=store
    )
    assert store.billing_mirror_cleanup_done is True
    return result


async def _bill_avg_temperature(hass: HomeAssistant) -> bool:
    _register_sensor(hass, ENTITY_UNIQUE_BILL_AVG_TEMPERATURE)
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    result = await async_clear_bill_avg_temp_entity_statistics(
        hass, save_store=partial(async_save_import_state, hass, ENTRY_ID, store), account_key=ACCOUNT_KEY, store=store
    )
    assert store.bill_avg_temp_mirror_cleanup_done is True
    return result


@pytest.mark.parametrize(
    "clean_up",
    [_entry_statistics, _billing_mirrors, _bill_avg_temperature],
    ids=["entry_statistics", "billing_mirrors", "bill_avg_temperature"],
)
async def test_recorder_on_done_wakes_the_waiting_task(
    recorder_mock: Any,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    off_loop_event_sets: list[str],
    clean_up: Callable[[HomeAssistant], Awaitable[bool]],
) -> None:
    await async_wait_recording_done(hass)
    caplog.set_level(logging.WARNING)

    # Hold the recorder thread so the clean-up is parked on its Event before
    # the recorder runs the clear and calls on_done.
    await async_block_recorder(hass, 0.2)
    task = hass.async_create_task(clean_up(hass))
    done, _pending = await asyncio.wait({task}, timeout=WAKE_DEADLINE)

    assert task in done, "the clean-up was not woken after the recorder called on_done"
    assert off_loop_event_sets == []
    assert task.result() is True
    await async_wait_recording_done(hass)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text
