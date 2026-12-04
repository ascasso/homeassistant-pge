"""Suite that needs the homeassistant pytest plugin, enabled via CLI:

`.venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q`

It holds the recorder-backed import tests and the bill PDF tests that need
Home Assistant's real HTTP, auth, and websocket stack.
"""

from __future__ import annotations

import asyncio
import threading

import pytest
from homeassistant.core import HomeAssistant

from tests.recorder.row_counter import RecorderRowCounter


@pytest.fixture
def off_loop_event_sets(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every ``asyncio.Event.set()`` made off the event-loop thread (fork issue 65).

    ``asyncio.Event`` is not thread-safe. On the test loop (asyncio debug mode)
    a cross-thread set with a parked waiter raises inside the calling thread and
    the waiter is never woken, so a test hangs instead of failing; on a
    production loop the wake-up can be lost. This spy records the call and
    delivers it through ``call_soon_threadsafe``, so a test can assert the list
    is empty and fail fast. It changes nothing for a set made on the loop thread.
    """
    original = asyncio.Event.set
    calls: list[str] = []

    def checked_set(event: asyncio.Event) -> None:
        if threading.get_ident() == hass.loop_thread_id:
            original(event)
            return
        calls.append(f"asyncio.Event.set() on thread {threading.current_thread().name}")
        hass.loop.call_soon_threadsafe(original, event)

    monkeypatch.setattr(asyncio.Event, "set", checked_set)
    return calls


@pytest.fixture
def recorder_rows(monkeypatch: pytest.MonkeyPatch) -> RecorderRowCounter:
    """Count statistic rows the import path writes and reads (see ``row_counter``)."""
    return RecorderRowCounter.install(monkeypatch)
