"""Bill PDF download sync: existence check, retry wait, retention, summary (fork issue 51).

The filesystem is real (a temp config dir); only the portal call and the Store
save are replaced.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.core_config import Config

from custom_components.pge_energy import bill_pdf as bill_pdf_mod
from custom_components.pge_energy import bill_pdf_sync
from custom_components.pge_energy.bill_pdf import async_write_bill_pdf
from custom_components.pge_energy.bill_pdf_models import BillPdfForm
from custom_components.pge_energy.bill_pdf_store import set_bill_pdf_file, upsert_bill_pdf_identity
from custom_components.pge_energy.bill_pdf_sync import (
    async_sync_bill_pdfs,
    bill_pdf_summary_at_load,
    build_bill_pdf_summary,
)
from custom_components.pge_energy.exceptions import PGEAuthenticationError, PGEConnectionError
from custom_components.pge_energy.store import ImportStoreData

ACCOUNT_KEY = "abcdabcdabcdabcd"
ENTRY_ID = "01ENTRYAAAAAAAAAAAAAAAAAAA"
OLD = "2026-06-12"
NEW = "2026-07-13"
PDF_BYTES = b"%PDF-1.4\nsynthetic statement\n%%EOF\n"
ON = {"include_billing": True, "download_bill_pdfs": True}


def _hass(config_dir: Path) -> MagicMock:
    # Spec the double so a read of an attribute Home Assistant does not have
    # fails here as it would on a real instance (issue 61).
    hass = MagicMock(spec=HomeAssistant)
    hass.config = MagicMock(spec=Config)
    hass.config.path = lambda *parts: os.path.join(str(config_dir), *parts)

    async def _run(func, *args):
        return func(*args)

    hass.async_add_executor_job = _run
    return hass


def _coordinator(options: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        entry=SimpleNamespace(entry_id=ENTRY_ID, options=dict(ON if options is None else options), data={}),
        import_store=ImportStoreData(account_key=ACCOUNT_KEY),
        account_key=ACCOUNT_KEY,
        auth_manager=MagicMock(),
        sync_job_in_progress=False,
        bill_pdf_summary={},
    )


def _bills_dir(config_dir: Path) -> Path:
    return config_dir / "pge_energy" / ACCOUNT_KEY / "bills"


def _on_disk(config_dir: Path) -> list[str]:
    bills = _bills_dir(config_dir)
    return sorted(p.name for p in bills.iterdir()) if bills.is_dir() else []


class _Portal:
    """Stands in for ``async_download_bill_pdf``: one queued outcome per call, PDF bytes by default."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.outcomes: list[Any] = []

    async def __call__(self, hass, auth, encrypted_bill_id: str, form: BillPdfForm) -> bytes | None:
        self.calls.append(encrypted_bill_id)
        outcome = self.outcomes.pop(0) if self.outcomes else PDF_BYTES
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def portal() -> Any:
    fake = _Portal()
    save = AsyncMock()
    with (
        patch.object(bill_pdf_sync, "async_download_bill_pdf", fake),
        patch.object(bill_pdf_sync, "async_save_import_state", save),
    ):
        fake.save = save
        yield fake


async def _sync(hass, coordinator, *, at: datetime | None = None, **kwargs) -> dict[str, Any]:
    if at is None:
        return await async_sync_bill_pdfs(hass, coordinator, **kwargs)
    with patch.object(bill_pdf_sync, "datetime", wraps=datetime) as clock:
        clock.now.return_value = at
        return await async_sync_bill_pdfs(hass, coordinator, **kwargs)


def _index(coordinator, *dates: str) -> None:
    for day in dates:
        upsert_bill_pdf_identity(coordinator.import_store, bill_date=day, encrypted_bill_id=f"enc-{day}")


async def _retain(hass, coordinator, day: str) -> None:
    record = await async_write_bill_pdf(hass, ACCOUNT_KEY, day, BillPdfForm.DETAILED, PDF_BYTES)
    set_bill_pdf_file(coordinator.import_store.bill_pdf_index[day], record)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"include_billing": True, "download_bill_pdfs": False},
        {"include_billing": False, "download_bill_pdfs": True},
    ],
)
async def test_skipped_unless_billing_and_downloads_are_on(tmp_path: Path, portal, options) -> None:
    coordinator = _coordinator(options)
    _index(coordinator, NEW)
    assert await _sync(_hass(tmp_path), coordinator) == {"skipped": True}
    assert portal.calls == []
    portal.save.assert_not_awaited()


async def test_downloads_writes_and_indexes(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator()
    _index(coordinator, NEW)

    stats = await _sync(hass, coordinator)

    assert stats["downloaded"] == 1
    assert portal.calls == [f"enc-{NEW}"]
    assert (_bills_dir(tmp_path) / f"{NEW}_detailed.pdf").read_bytes() == PDF_BYTES
    record = coordinator.import_store.bill_pdf_index[NEW].files["detailed"]
    assert record.relpath == f"pge_energy/{ACCOUNT_KEY}/bills/{NEW}_detailed.pdf"
    assert record.byte_size == len(PDF_BYTES)
    assert len(record.source_sha256) == 64
    assert coordinator.import_store.bill_pdf_last_success is not None
    assert coordinator.import_store.bill_pdf_last_error is None
    portal.save.assert_awaited_once()


async def test_existing_file_is_kept_without_a_download_or_a_read(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator()
    _index(coordinator, NEW)
    await _retain(hass, coordinator, NEW)

    with patch.object(bill_pdf_mod, "_read_bill_pdf_sync", side_effect=AssertionError("file was read")):
        stats = await _sync(hass, coordinator)

    assert stats["kept"] == 1
    assert portal.calls == []
    assert _on_disk(tmp_path) == [f"{NEW}_detailed.pdf"]


async def test_a_file_missing_from_disk_is_downloaded_again(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator()
    _index(coordinator, NEW)
    await _retain(hass, coordinator, NEW)
    (_bills_dir(tmp_path) / f"{NEW}_detailed.pdf").unlink()

    await _sync(hass, coordinator)

    assert portal.calls == [f"enc-{NEW}"]
    assert _on_disk(tmp_path) == [f"{NEW}_detailed.pdf"]


async def test_not_found_waits_before_the_next_try(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator()
    _index(coordinator, NEW)
    start = datetime(2026, 7, 14, 12, tzinfo=UTC)

    portal.outcomes = [None]
    await _sync(hass, coordinator, at=start)
    assert portal.calls == [f"enc-{NEW}"]
    attempt = coordinator.import_store.bill_pdf_index[NEW].attempts_by_form["detailed"]
    assert (attempt.status, attempt.count) == ("not_found", 1)
    assert coordinator.import_store.bill_pdf_last_error == "not_found"

    # Polls every 4 hours inside the 12-hour wait send nothing.
    for hours in (4, 8, 11):
        stats = await _sync(hass, coordinator, at=start + timedelta(hours=hours))
        assert stats["waiting"] == 1
    assert len(portal.calls) == 1
    # A sync where the bill only waited does not clear the error.
    assert coordinator.import_store.bill_pdf_last_error == "not_found"

    # Once the wait is over: one request. A second failure doubles the wait.
    portal.outcomes = [PGEConnectionError("HTTP 500")]
    await _sync(hass, coordinator, at=start + timedelta(hours=12))
    assert len(portal.calls) == 2
    attempt = coordinator.import_store.bill_pdf_index[NEW].attempts_by_form["detailed"]
    assert (attempt.status, attempt.count) == ("download_failed", 2)
    await _sync(hass, coordinator, at=start + timedelta(hours=12 + 23))
    assert len(portal.calls) == 2

    # The third try succeeds: the failures are forgotten and the error clears.
    await _sync(hass, coordinator, at=start + timedelta(hours=12 + 24))
    assert len(portal.calls) == 3
    assert coordinator.import_store.bill_pdf_index[NEW].attempts_by_form == {}
    assert coordinator.import_store.bill_pdf_last_error is None


async def test_force_skips_the_wait_and_a_new_bill_id_resets_it(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator()
    _index(coordinator, NEW)
    start = datetime(2026, 7, 14, 12, tzinfo=UTC)
    portal.outcomes = [None]
    await _sync(hass, coordinator, at=start)

    portal.outcomes = [None]
    await _sync(hass, coordinator, at=start + timedelta(hours=1), extra_bill_dates={NEW}, force_bill_dates={NEW})
    assert len(portal.calls) == 2
    assert coordinator.import_store.bill_pdf_index[NEW].attempts_by_form["detailed"].count == 2

    # PGE lists the statement under a new id: tried at once.
    upsert_bill_pdf_identity(coordinator.import_store, bill_date=NEW, encrypted_bill_id="enc-reissued")
    await _sync(hass, coordinator, at=start + timedelta(hours=2))
    assert portal.calls[-1] == "enc-reissued"
    assert _on_disk(tmp_path) == [f"{NEW}_detailed.pdf"]


async def test_force_downloads_a_retained_file_again(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator()
    _index(coordinator, NEW)
    await _retain(hass, coordinator, NEW)

    await _sync(hass, coordinator, extra_bill_dates={NEW}, force_bill_dates={NEW})

    assert portal.calls == [f"enc-{NEW}"]
    assert _on_disk(tmp_path) == [f"{NEW}_detailed.pdf"]


async def test_write_failure_starts_the_wait(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator()
    _index(coordinator, NEW)
    portal.outcomes = [b"not a pdf"]

    await _sync(hass, coordinator)

    attempt = coordinator.import_store.bill_pdf_index[NEW].attempts_by_form["detailed"]
    assert attempt.status == "write_failed"
    assert coordinator.import_store.bill_pdf_last_error == "write_failed"
    assert _on_disk(tmp_path) == []


async def test_an_auth_failure_stops_the_sync_without_a_wait(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator({**ON, "bill_pdf_retention": "all_imported"})
    _index(coordinator, NEW, OLD)
    portal.outcomes = [PGEAuthenticationError("Token expired or invalid")]

    stats = await _sync(hass, coordinator)

    assert portal.calls == [f"enc-{NEW}"]
    assert stats["failed"] == 1
    assert all(not e.attempts_by_form for e in coordinator.import_store.bill_pdf_index.values())
    assert coordinator.import_store.bill_pdf_last_error == "auth_failed"


async def test_a_failed_new_download_keeps_the_previous_file_under_latest(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator({**ON, "bill_pdf_retention": "latest"})
    _index(coordinator, OLD)
    await _sync(hass, coordinator)
    assert _on_disk(tmp_path) == [f"{OLD}_detailed.pdf"]

    # A new statement is listed before its PDF is ready.
    _index(coordinator, NEW)
    portal.outcomes = [None]
    await _sync(hass, coordinator)

    assert _on_disk(tmp_path) == [f"{OLD}_detailed.pdf"]
    assert "detailed" in coordinator.import_store.bill_pdf_index[OLD].files
    assert coordinator.bill_pdf_summary["bill_date"] == OLD
    assert coordinator.bill_pdf_summary["url"] == f"/api/pge_energy/bill_pdf/{ENTRY_ID}/{OLD}_detailed.pdf"

    # Once the new PDF arrives, it replaces the old one, and the old file leaves the index.
    await _sync(hass, coordinator, at=datetime.now(UTC) + timedelta(hours=13))
    assert _on_disk(tmp_path) == [f"{NEW}_detailed.pdf"]
    assert coordinator.import_store.bill_pdf_index[OLD].files == {}
    assert coordinator.bill_pdf_summary["bill_date"] == NEW


async def test_a_deleted_file_loses_its_index_record(tmp_path: Path, portal) -> None:
    hass, coordinator = (
        _hass(tmp_path),
        _coordinator({**ON, "bill_pdf_retention": "rolling_n", "bill_pdf_rolling_count": 1}),
    )
    _index(coordinator, NEW, OLD)
    await _retain(hass, coordinator, NEW)
    await _retain(hass, coordinator, OLD)
    # A file of the other form, from before the form option changed.
    simplified = await async_write_bill_pdf(hass, ACCOUNT_KEY, NEW, BillPdfForm.SIMPLIFIED, PDF_BYTES)
    set_bill_pdf_file(coordinator.import_store.bill_pdf_index[NEW], simplified)

    stats = await _sync(hass, coordinator)

    assert portal.calls == []
    assert stats["removed"] == 2
    assert _on_disk(tmp_path) == [f"{NEW}_detailed.pdf"]
    assert coordinator.import_store.bill_pdf_index[OLD].files == {}
    assert list(coordinator.import_store.bill_pdf_index[NEW].files) == ["detailed"]


async def test_a_bill_fetched_by_the_service_stays_until_the_next_sync(tmp_path: Path, portal) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator({**ON, "bill_pdf_retention": "latest"})
    _index(coordinator, NEW, OLD)
    await _retain(hass, coordinator, NEW)

    await _sync(hass, coordinator, extra_bill_dates={OLD})
    assert portal.calls == [f"enc-{OLD}"]
    assert _on_disk(tmp_path) == [f"{OLD}_detailed.pdf", f"{NEW}_detailed.pdf"]

    await _sync(hass, coordinator)
    assert _on_disk(tmp_path) == [f"{NEW}_detailed.pdf"]


async def test_summary_is_the_newest_bill_with_a_file_in_the_configured_form(tmp_path: Path) -> None:
    hass = _hass(tmp_path)
    coordinator = _coordinator()
    _index(coordinator, "2026-08-12", NEW, OLD)
    await _retain(hass, coordinator, NEW)
    await _retain(hass, coordinator, OLD)

    summary = build_bill_pdf_summary(coordinator.import_store, "detailed", entry_id=ENTRY_ID)
    assert summary == {
        "bill_date": NEW,
        "form": "detailed",
        "path": f"pge_energy/{ACCOUNT_KEY}/bills/{NEW}_detailed.pdf",
        "url": f"/api/pge_energy/bill_pdf/{ENTRY_ID}/{NEW}_detailed.pdf",
    }
    assert build_bill_pdf_summary(coordinator.import_store, "simplified", entry_id=ENTRY_ID) == {}
    assert build_bill_pdf_summary(ImportStoreData(), "detailed", entry_id=ENTRY_ID) == {}


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (ON, NEW),
        ({**ON, "download_bill_pdfs": False}, None),
        ({**ON, "include_billing": False}, None),
    ],
)
async def test_summary_is_rebuilt_at_load(tmp_path: Path, options, expected) -> None:
    hass, coordinator = _hass(tmp_path), _coordinator(options)
    _index(coordinator, NEW)
    await _retain(hass, coordinator, NEW)

    summary = bill_pdf_summary_at_load(coordinator.entry, coordinator.import_store)

    assert summary.get("bill_date") == expected
