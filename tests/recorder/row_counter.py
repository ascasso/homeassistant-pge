"""Count recorder statistic rows that the import path writes and reads (fork issue 52).

``RecorderRowCounter.install(monkeypatch)`` wraps the recorder functions that
``custom_components.pge_energy.statistics`` calls and still runs the real ones,
so a test on the real recorder can assert how many rows one import writes and
reads. Every import path (poll, backfill, failed-day retry, repair) goes through
that module, so the counts cover them all; the billing ledger is not counted.

Counts are per statistic id. A write is one row passed to
``async_add_external_statistics`` (external ids) or to Home Assistant's
``async_import_statistics`` (the entity mirror). A read is one row returned by
``statistics_during_period`` or ``get_last_statistics``.

The ack retries are counted apart, in ``rewritten`` and ``retry_read``, because
they depend on timing: the recorder's ``async_block_till_done`` returns at once
when its queue is empty, also while the recorder thread is still running the
import it just took off the queue, so the first verify can miss rows that land
a moment later and the ack writes them again. ``written`` and ``read`` hold the
rest and do not change from run to run. The split assumes one import at a time.
"""

from __future__ import annotations

import contextvars
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

from custom_components.pge_energy import statistics as stats_mod

# Set while an ack runs: the number of verify attempts it has made so far.
_ACK_ATTEMPTS: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar("pge_ack_attempts", default=None)


@dataclass
class ReadCall:
    """One ``statistics_during_period`` call: the id, the requested range, and the rows it returned."""

    statistic_id: str
    start: datetime | None
    end: datetime | None
    rows: int


@dataclass
class RecorderRowCounter:
    written: Counter[str] = field(default_factory=Counter)
    write_calls: Counter[str] = field(default_factory=Counter)
    read: Counter[str] = field(default_factory=Counter)
    read_calls: Counter[str] = field(default_factory=Counter)
    period_reads: list[ReadCall] = field(default_factory=list)
    rewritten: Counter[str] = field(default_factory=Counter)
    retry_read: Counter[str] = field(default_factory=Counter)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def install(cls, monkeypatch: pytest.MonkeyPatch) -> RecorderRowCounter:
        counter = cls()
        real_add_external = stats_mod.async_add_external_statistics
        real_import = stats_mod.ha_async_import_statistics
        real_during_period = stats_mod.statistics_during_period
        real_last = stats_mod.get_last_statistics
        real_ack = stats_mod.async_ack_external_statistics
        real_verify = stats_mod.async_verify_statistic_states

        def add_external(hass: Any, metadata: Any, statistics: Any, *args: Any, **kwargs: Any) -> Any:
            if _ACK_ATTEMPTS.get() is not None:
                with counter._lock:
                    counter.rewritten[metadata["statistic_id"]] += len(statistics)
            else:
                counter._note_write(metadata["statistic_id"], len(statistics))
            return real_add_external(hass, metadata, statistics, *args, **kwargs)

        async def ack(*args: Any, **kwargs: Any) -> Any:
            token = _ACK_ATTEMPTS.set([0])
            try:
                return await real_ack(*args, **kwargs)
            finally:
                _ACK_ATTEMPTS.reset(token)

        async def verify(hass: Any, statistic_id: str, *args: Any, **kwargs: Any) -> Any:
            attempts = _ACK_ATTEMPTS.get()
            if attempts is None:
                return await real_verify(hass, statistic_id, *args, **kwargs)
            attempts[0] += 1
            if attempts[0] == 1:
                return await real_verify(hass, statistic_id, *args, **kwargs)
            # A retry: move its read rows out of ``read``.
            with counter._lock:
                before_rows, before_calls = counter.read[statistic_id], counter.read_calls[statistic_id]
                before_spans = len(counter.period_reads)
            try:
                return await real_verify(hass, statistic_id, *args, **kwargs)
            finally:
                with counter._lock:
                    rows = counter.read[statistic_id] - before_rows
                    counter.read[statistic_id] = before_rows
                    counter.read_calls[statistic_id] = before_calls
                    del counter.period_reads[before_spans:]
                    counter.retry_read[statistic_id] += rows

        def import_mirror(hass: Any, metadata: Any, statistics: Any, *args: Any, **kwargs: Any) -> Any:
            counter._note_write(metadata["statistic_id"], len(statistics))
            return real_import(hass, metadata, statistics, *args, **kwargs)

        # The two readers run in the recorder's executor thread.
        def during_period(
            hass: Any, start: datetime, end: datetime | None, statistic_ids: Any, *args: Any, **kwargs: Any
        ) -> Any:
            result = real_during_period(hass, start, end, statistic_ids, *args, **kwargs)
            for statistic_id in statistic_ids or ():
                rows = len(result.get(statistic_id) or [])
                counter._note_read(statistic_id, rows, ReadCall(statistic_id, start, end, rows))
            return result

        def last_statistics(hass: Any, number: int, statistic_id: str, *args: Any, **kwargs: Any) -> Any:
            result = real_last(hass, number, statistic_id, *args, **kwargs)
            counter._note_read(statistic_id, len(result.get(statistic_id) or []), None)
            return result

        monkeypatch.setattr(stats_mod, "async_add_external_statistics", add_external)
        monkeypatch.setattr(stats_mod, "ha_async_import_statistics", import_mirror)
        monkeypatch.setattr(stats_mod, "statistics_during_period", during_period)
        monkeypatch.setattr(stats_mod, "get_last_statistics", last_statistics)
        monkeypatch.setattr(stats_mod, "async_ack_external_statistics", ack)
        monkeypatch.setattr(stats_mod, "async_verify_statistic_states", verify)
        return counter

    def _note_write(self, statistic_id: str, rows: int) -> None:
        with self._lock:
            self.written[statistic_id] += rows
            self.write_calls[statistic_id] += 1

    def _note_read(self, statistic_id: str, rows: int, call: ReadCall | None) -> None:
        with self._lock:
            self.read[statistic_id] += rows
            self.read_calls[statistic_id] += 1
            if call is not None:
                self.period_reads.append(call)

    def reset(self) -> None:
        """Start a new count (for example before the import under test)."""
        with self._lock:
            self.written.clear()
            self.write_calls.clear()
            self.read.clear()
            self.read_calls.clear()
            self.period_reads.clear()
            self.rewritten.clear()
            self.retry_read.clear()

    @property
    def total_written(self) -> int:
        return sum(self.written.values())

    @property
    def total_read(self) -> int:
        return sum(self.read.values())
