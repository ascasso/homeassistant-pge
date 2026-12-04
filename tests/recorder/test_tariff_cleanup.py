"""Removal of the old tariff updater's Store file (fork issue 50).

Run:
  .venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.pge_energy.tariff_cleanup import (
    LEGACY_TARIFF_STORE_KEY,
    TARIFF_CLEANUP_DONE_KEY,
    async_remove_legacy_tariff_store,
)

LOGGER = "custom_components.pge_energy.tariff_cleanup"


def _tod(day: str, off: float, mid: float, on: float) -> dict[str, Any]:
    return {"type": "tod", "effective_from": day, "off_peak": off, "mid_peak": mid, "on_peak": on, "source": {}}


def _basic(day: str, rate: float) -> dict[str, Any]:
    return {"type": "basic", "effective_from": day, "base_rate": rate - 0.05, "schedule_125": 0.05, "rate": rate}


def _seed(hass_storage: dict[str, Any], data: Any) -> None:
    hass_storage[LEGACY_TARIFF_STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": LEGACY_TARIFF_STORE_KEY,
        "data": data,
    }


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]


async def test_present_file_is_removed_without_a_warning(
    hass: HomeAssistant, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    # What the updater stored in steady state: the bundled rows, nothing newer.
    _seed(
        hass_storage,
        {
            "tod_rows": [_tod("2026-04-01", 0.0901, 0.1689, 0.4365), _tod("2026-07-08", 0.0893, 0.167, 0.4313)],
            "basic_rows": [_basic("2026-07-08", 0.16908)],
            "etag_map": {},
        },
    )
    await async_remove_legacy_tariff_store(hass)
    assert LEGACY_TARIFF_STORE_KEY not in hass_storage
    assert _warnings(caplog) == []


async def test_absent_file_is_no_error(
    hass: HomeAssistant, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    await async_remove_legacy_tariff_store(hass)
    assert LEGACY_TARIFF_STORE_KEY not in hass_storage
    assert [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.INFO] == []


async def test_runs_once_per_start_with_two_entries(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    _seed(hass_storage, {"tod_rows": [], "basic_rows": []})
    await async_remove_legacy_tariff_store(hass)  # first entry
    assert LEGACY_TARIFF_STORE_KEY not in hass_storage
    assert hass.data[TARIFF_CLEANUP_DONE_KEY] is True
    # A file that appears later in the same start (say, a downgrade and
    # upgrade without a restart) is left for the next start.
    _seed(hass_storage, {"tod_rows": [], "basic_rows": []})
    await async_remove_legacy_tariff_store(hass)  # second entry
    assert LEGACY_TARIFF_STORE_KEY in hass_storage


async def test_a_stored_row_newer_than_the_bundled_ones_logs_one_warning(
    hass: HomeAssistant, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    _seed(
        hass_storage,
        {
            "tod_rows": [
                _tod("2026-07-08", 0.0893, 0.167, 0.4313),
                _tod("2026-11-15", 0.0911, 0.171, 0.441),
                _tod("2027-01-01", 0.0955, 0.1799, 0.4555),
            ],
            "basic_rows": [_basic("2026-07-08", 0.16908), _basic("2027-01-01", 0.1777)],
        },
    )
    await async_remove_legacy_tariff_store(hass)
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "Time of Day from 2027-01-01 (off_peak 0.0955, mid_peak 0.1799, on_peak 0.4555 USD/kWh)" in message
    assert "Basic from 2027-01-01 (rate 0.1777 USD/kWh)" in message
    assert "Configure" in message
    assert LEGACY_TARIFF_STORE_KEY not in hass_storage


async def test_only_a_newer_basic_row_is_reported(
    hass: HomeAssistant, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    _seed(
        hass_storage,
        {"tod_rows": [_tod("2026-07-08", 0.0893, 0.167, 0.4313)], "basic_rows": [_basic("2026-12-01", 0.18)]},
    )
    await async_remove_legacy_tariff_store(hass)
    (warning,) = _warnings(caplog)
    assert "Basic from 2026-12-01 (rate 0.18 USD/kWh)" in warning.getMessage()
    assert "Time of Day" not in warning.getMessage()


@pytest.mark.parametrize(
    "data",
    [
        "not a dict",
        {"tod_rows": "nope", "basic_rows": None},
        {"tod_rows": [{"effective_from": "not-a-date"}, 5, {"effective_from": 20270101}]},
    ],
    ids=["not_a_dict", "not_lists", "bad_rows"],
)
async def test_a_malformed_file_is_removed_quietly(
    hass: HomeAssistant, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture, data: Any
) -> None:
    _seed(hass_storage, data)
    await async_remove_legacy_tariff_store(hass)
    assert LEGACY_TARIFF_STORE_KEY not in hass_storage
    assert _warnings(caplog) == []
