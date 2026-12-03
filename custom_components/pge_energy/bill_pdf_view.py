"""Authenticated HTTP access to retained PGE bill PDFs.

A bill PDF holds the customer name, service address, and account number, so it
is never placed under ``www/`` (served at ``/local/`` without login). This view
is the only way the integration hands one out, and it answers only an admin
user: a bearer token, or a short-lived signed URL made by the
``pge_energy/bill_pdf/sign`` websocket command for the panel.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView, require_admin
from homeassistant.core import HomeAssistant, callback

from .bill_pdf import async_read_bill_pdf, bill_pdf_authenticated_url, bill_pdf_filename, bill_pdf_full_relpath
from .const import BILL_PDF_URL_BASE, BILL_PDF_VIEW_SETUP_KEY, DOMAIN
from .coordinator import PGECoordinator

if TYPE_CHECKING:
    from .bill_pdf_models import BillPdfFileRecord

_LOGGER = logging.getLogger(__name__)


@callback
def async_setup_bill_pdf_view(hass: HomeAssistant) -> None:
    """Register the bill PDF view once per Home Assistant instance.

    aiohttp routes cannot be removed, so the view stays after the last entry
    unloads and then answers 404 for every request.
    """
    if hass.data.get(BILL_PDF_VIEW_SETUP_KEY):
        return
    hass.http.register_view(PGEBillPdfView())
    hass.data[BILL_PDF_VIEW_SETUP_KEY] = True
    _LOGGER.debug("Registered PGE Energy bill PDF view")


@callback
def loaded_coordinator(hass: HomeAssistant, entry_id: str) -> PGECoordinator | None:
    """Return the coordinator of a loaded PGE config entry, if any."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    return coordinator if isinstance(coordinator, PGECoordinator) else None


def retained_bill_pdf_record(coordinator: PGECoordinator, filename: str | None = None) -> BillPdfFileRecord | None:
    """Return the Store file record for ``filename``, or for the newest retained PDF.

    Only a file the entry's own index lists under its own account key matches,
    so one entry can never name another entry's file.
    """
    index = coordinator.import_store.bill_pdf_index
    if filename is None:
        relpath = (coordinator.bill_pdf_summary or {}).get("path")
        if not relpath:
            return None
        try:
            filename = bill_pdf_filename(str(relpath))
        except ValueError:
            return None
    try:
        validated = bill_pdf_filename(filename)
        bill_date, form = validated.removesuffix(".pdf").split("_", 1)
        expected_relpath = bill_pdf_full_relpath(coordinator.account_key, bill_date, form)
    except ValueError:
        return None
    if validated != filename:
        return None
    bill_entry = index.get(bill_date)
    record = bill_entry.files.get(form) if bill_entry is not None else None
    if record is None or record.relpath != expected_relpath:
        return None
    return record


def retained_bill_pdf_url(hass: HomeAssistant, entry_id: str, filename: str | None = None) -> str | None:
    """Return the authenticated API path for a retained bill PDF of a loaded entry."""
    coordinator = loaded_coordinator(hass, entry_id)
    if coordinator is None:
        return None
    record = retained_bill_pdf_record(coordinator, filename)
    if record is None:
        return None
    return bill_pdf_authenticated_url(entry_id, record.relpath)


class PGEBillPdfView(HomeAssistantView):
    """Serve one retained bill PDF of one config entry to an admin user."""

    url = f"{BILL_PDF_URL_BASE}/{{entry_id}}/{{filename}}"
    name = f"api:{DOMAIN}:bill_pdf"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request, entry_id: str, filename: str) -> web.Response:
        """Return the PDF bytes, or 404 for anything that is not this entry's retained file."""
        hass = request.app[KEY_HASS]
        coordinator = loaded_coordinator(hass, entry_id)
        if coordinator is None:
            raise web.HTTPNotFound
        # The account key comes from the entry, never from the URL. The file
        # name must be an indexed ``YYYY-MM-DD_<form>.pdf`` of that entry.
        record = retained_bill_pdf_record(coordinator, filename)
        if record is None:
            raise web.HTTPNotFound
        try:
            data = await async_read_bill_pdf(hass, coordinator.account_key, record.relpath)
        except (ValueError, OSError):
            raise web.HTTPNotFound from None
        return web.Response(
            body=data,
            content_type="application/pdf",
            headers={
                "Content-Disposition": f'inline; filename="{bill_pdf_filename(record.relpath)}"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
