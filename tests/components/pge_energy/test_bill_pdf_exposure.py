"""Bill PDFs must not be reachable without a Home Assistant login (fork issue 2).

Every name imported here already existed while the files lived under ``www/``,
so this module also runs against that code and fails there. The access checks
of the view that replaced ``/local/`` are in ``test_bill_pdf_storage.py`` and
``tests/recorder/test_bill_pdf_view.py``.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.pge_energy.bill_pdf import async_read_bill_pdf, async_write_bill_pdf
from custom_components.pge_energy.bill_pdf_models import BillPdfForm
from custom_components.pge_energy.bill_pdf_store import set_bill_pdf_file, upsert_bill_pdf_identity
from custom_components.pge_energy.bill_pdf_sync import async_reparse_bill_pdfs
from custom_components.pge_energy.const import CONF_ACCOUNT_ID, CONF_ACCOUNT_KEY
from custom_components.pge_energy.sensor import _bill_pdf_attrs
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.websocket import _account_payload

ACCOUNT_KEY = "abcdabcdabcdabcd"
ENTRY_ID = "01ENTRYAAAAAAAAAAAAAAAAAAA"
BILL_DATE = "2026-07-13"
FILENAME = f"{BILL_DATE}_detailed.pdf"
PDF_BYTES = b"%PDF-1.4\nsynthetic statement\n%%EOF\n"


def _hass(config_dir: Path) -> MagicMock:
    hass = MagicMock()
    hass.config.path = lambda *parts: os.path.join(str(config_dir), *parts)

    async def _run(func, *args):
        return func(*args)

    hass.async_add_executor_job = _run
    return hass


def _coordinator(hass: MagicMock) -> MagicMock:
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.entry.entry_id = ENTRY_ID
    coordinator.entry.title = "PGE 0000000000"
    coordinator.entry.options = {}
    coordinator.entry.data = {CONF_ACCOUNT_ID: "0000000000", CONF_ACCOUNT_KEY: ACCOUNT_KEY}
    coordinator.account_key = ACCOUNT_KEY
    coordinator.account_id = "0000000000"
    coordinator.import_store = ImportStoreData(account_key=ACCOUNT_KEY)
    coordinator.bill_pdf_summary = {}
    return coordinator


async def test_bill_pdf_is_written_outside_www(tmp_path: Path):
    hass = _hass(tmp_path)

    record = await async_write_bill_pdf(hass, ACCOUNT_KEY, BILL_DATE, BillPdfForm.DETAILED, PDF_BYTES)

    # Home Assistant serves everything under <config>/www at /local/ without login.
    assert not (tmp_path / "www").exists()
    assert (tmp_path / "pge_energy" / ACCOUNT_KEY / "bills" / FILENAME).read_bytes() == PDF_BYTES
    assert record.relpath == f"pge_energy/{ACCOUNT_KEY}/bills/{FILENAME}"
    assert await async_read_bill_pdf(hass, ACCOUNT_KEY, record.relpath) == PDF_BYTES


async def test_published_bill_pdf_links_are_not_local_urls(tmp_path: Path):
    hass = _hass(tmp_path)
    coordinator = _coordinator(hass)
    record = await async_write_bill_pdf(hass, ACCOUNT_KEY, BILL_DATE, BillPdfForm.DETAILED, PDF_BYTES)
    bill = upsert_bill_pdf_identity(coordinator.import_store, bill_date=BILL_DATE, encrypted_bill_id="enc-bill")
    set_bill_pdf_file(bill, record)

    with (
        patch(
            "custom_components.pge_energy.bill_pdf_sync.parse_bill_pdf_bytes",
            return_value=MagicMock(safe_to_publish=False),
        ),
        patch("custom_components.pge_energy.bill_pdf_sync.async_save_import_state", AsyncMock()),
    ):
        await async_reparse_bill_pdfs(hass, coordinator)

    expected = f"/api/pge_energy/bill_pdf/{ENTRY_ID}/{FILENAME}"
    summary_url = coordinator.bill_pdf_summary["url"]
    assert "/local/" not in summary_url
    assert summary_url == expected

    sensor_attrs = _bill_pdf_attrs(coordinator)
    assert "/local/" not in sensor_attrs["pdf_url"]
    assert sensor_attrs["pdf_url"] == expected

    with (
        patch("custom_components.pge_energy.websocket.async_device_for_entry", return_value=None),
        patch("custom_components.pge_energy.websocket._entity_ids", return_value={}),
        patch("custom_components.pge_energy.websocket._tod_payload", return_value={}),
    ):
        payload = _account_payload(hass, ENTRY_ID, coordinator)
    assert payload["bill_pdf"]["url"] == expected
    assert "/local/" not in str(payload)
