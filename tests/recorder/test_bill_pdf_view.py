"""Access control of the bill PDF view and its signing command (fork issue 2).

Real Home Assistant HTTP, auth, and websocket stack; no recorder involved.

Run:
  .venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from yarl import URL

from custom_components.pge_energy.bill_pdf import async_write_bill_pdf
from custom_components.pge_energy.bill_pdf_models import BillPdfForm
from custom_components.pge_energy.bill_pdf_store import set_bill_pdf_file, upsert_bill_pdf_identity
from custom_components.pge_energy.bill_pdf_sync import build_bill_pdf_summary
from custom_components.pge_energy.bill_pdf_view import async_setup_bill_pdf_view
from custom_components.pge_energy.const import BILL_PDF_URL_BASE, DOMAIN, LOGIN_BUDGET_DATA_KEY
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.websocket import async_setup_websocket
from tests.loaded_entries import add_config_entry

ENTRY_A = "01ENTRYAAAAAAAAAAAAAAAAAAA"
ENTRY_B = "01ENTRYBBBBBBBBBBBBBBBBBBB"
KEY_A = "aaaaaaaaaaaaaaaa"
KEY_B = "bbbbbbbbbbbbbbbb"
SHARED = "2026-07-13_detailed.pdf"
ONLY_B = "2026-06-12_detailed.pdf"
PDF_A = b"%PDF-1.4\nstatement of account A\n%%EOF\n"
PDF_B = b"%PDF-1.4\nstatement of account B\n%%EOF\n"
PDF_B_OLDER = b"%PDF-1.4\nolder statement of account B\n%%EOF\n"
SECRET = "synthetic_secret_value"


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Keep every file this module writes in a temporary config directory."""
    return hass_tmp_config_dir


async def _add_entry(hass: HomeAssistant, entry_id: str, account_key: str, files: dict[str, bytes]) -> MagicMock:
    coordinator = MagicMock(spec=PGECoordinator)
    coordinator.account_key = account_key
    coordinator.import_store = ImportStoreData(account_key=account_key)
    for filename, data in files.items():
        bill_date = filename.split("_", 1)[0]
        record = await async_write_bill_pdf(hass, account_key, bill_date, BillPdfForm.DETAILED, data)
        bill = upsert_bill_pdf_identity(coordinator.import_store, bill_date=bill_date, encrypted_bill_id="enc")
        set_bill_pdf_file(bill, record)
    coordinator.bill_pdf_summary = build_bill_pdf_summary(coordinator.import_store, "detailed", entry_id=entry_id)
    add_config_entry(hass, entry_id, coordinator)
    return coordinator


@pytest.fixture
async def bills(hass: HomeAssistant) -> HomeAssistant:
    """Two loaded entries with retained PDFs, plus the view and websocket commands."""
    (Path(hass.config.config_dir) / "secrets.yaml").write_text(f"api_password: {SECRET}\n")
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "websocket_api", {})
    async_setup_bill_pdf_view(hass)
    async_setup_bill_pdf_view(hass)  # idempotent: a second entry must not register twice
    async_setup_websocket(hass)
    await _add_entry(hass, ENTRY_A, KEY_A, {SHARED: PDF_A})
    await _add_entry(hass, ENTRY_B, KEY_B, {SHARED: PDF_B, ONLY_B: PDF_B_OLDER})
    return hass


def _url(entry_id: str, filename: str) -> str:
    return f"{BILL_PDF_URL_BASE}/{entry_id}/{filename}"


async def test_unauthenticated_request_is_refused(bills: HomeAssistant, hass_client_no_auth) -> None:
    client = await hass_client_no_auth()

    resp = await client.get(_url(ENTRY_A, SHARED))

    assert resp.status == 401
    assert PDF_A not in await resp.read()


async def test_admin_gets_the_file(bills: HomeAssistant, hass_client) -> None:
    client = await hass_client()

    resp = await client.get(_url(ENTRY_A, SHARED))

    assert resp.status == 200
    assert await resp.read() == PDF_A
    assert resp.headers["Content-Type"] == "application/pdf"
    assert resp.headers["Cache-Control"] == "private, no-store"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Content-Disposition"] == f'inline; filename="{SHARED}"'


async def test_non_admin_user_is_refused(bills: HomeAssistant, hass_client, hass_read_only_access_token: str) -> None:
    client = await hass_client(hass_read_only_access_token)

    resp = await client.get(_url(ENTRY_A, SHARED))

    assert resp.status == 401
    assert PDF_A not in await resp.read()


async def test_an_entry_serves_only_its_own_files(bills: HomeAssistant, hass_client) -> None:
    client = await hass_client()

    # Same file name in both entries: each URL returns its own entry's bytes.
    assert await (await client.get(_url(ENTRY_A, SHARED))).read() == PDF_A
    assert await (await client.get(_url(ENTRY_B, SHARED))).read() == PDF_B

    # A file only entry B holds is not reachable through entry A.
    foreign = await client.get(_url(ENTRY_A, ONLY_B))
    assert foreign.status == 404
    assert PDF_B_OLDER not in await foreign.read()
    assert (await client.get(_url(ENTRY_B, ONLY_B))).status == 200

    # The URL takes a config entry id. An account key, an unknown id, or a
    # non-entry key of the integration's data does not select a folder.
    for entry_id in (KEY_B, "01ENTRYCCCCCCCCCCCCCCCCCCC", LOGIN_BUDGET_DATA_KEY):
        assert (await client.get(_url(entry_id, SHARED))).status == 404, entry_id


@pytest.mark.parametrize(
    "raw_path",
    [
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/..%2F..%2F..%2Fsecrets.yaml",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/%2e%2e%2f%2e%2e%2f%2e%2e%2fsecrets.yaml",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/..%2F..%2F{KEY_B}%2Fbills%2F{ONLY_B}",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/..%5C..%5C{KEY_B}%5Cbills%5C{ONLY_B}",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}%2F..%2F{ENTRY_B}/{ONLY_B}",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/secrets.yaml",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/{SHARED}%00.txt",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/.{SHARED}.tmp",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/{SHARED}/",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/{SHARED}/extra",
        f"{BILL_PDF_URL_BASE}/{ENTRY_A}/",
    ],
)
async def test_traversal_is_refused(bills: HomeAssistant, hass_client, raw_path: str) -> None:
    client = await hass_client()

    resp = await client.get(URL(raw_path, encoded=True))

    assert resp.status in (400, 404)
    body = await resp.read()
    assert SECRET.encode() not in body
    assert not body.startswith(b"%PDF")


async def test_indexed_file_missing_on_disk_is_404(bills: HomeAssistant, hass_client) -> None:
    (Path(bills.config.config_dir) / "pge_energy" / KEY_A / "bills" / SHARED).unlink()
    client = await hass_client()

    assert (await client.get(_url(ENTRY_A, SHARED))).status == 404


@pytest.mark.parametrize(
    "state",
    [ConfigEntryState.NOT_LOADED, ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.SETUP_RETRY],
)
async def test_unloaded_entry_is_404(bills: HomeAssistant, hass_client, state: ConfigEntryState) -> None:
    # The entry keeps its coordinator in runtime_data while it unloads, and
    # after a failed set-up; only a loaded entry serves files.
    entry = bills.config_entries.async_get_entry(ENTRY_A)
    entry.mock_state(bills, state)
    assert entry.runtime_data is not None
    client = await hass_client()

    assert (await client.get(_url(ENTRY_A, SHARED))).status == 404
    assert (await client.get(_url(ENTRY_B, SHARED))).status == 200


async def test_signed_url_opens_the_pdf_without_a_token(
    bills: HomeAssistant, hass_ws_client, hass_client_no_auth
) -> None:
    ws = await hass_ws_client(bills)
    await ws.send_json_auto_id({"type": f"{DOMAIN}/bill_pdf/sign", "entry_id": ENTRY_B})
    msg = await ws.receive_json()

    assert msg["success"], msg
    signed = msg["result"]["url"]
    assert msg["result"]["expires_in"] == 60
    # Without a file name the newest retained PDF of that entry is signed.
    assert signed.startswith(f"{_url(ENTRY_B, SHARED)}?authSig=")

    client = await hass_client_no_auth()
    resp = await client.get(signed)
    assert resp.status == 200
    assert await resp.read() == PDF_B

    # The signature covers one exact path: it opens no other file or entry.
    signature = signed.split("?", 1)[1]
    assert (await client.get(f"{_url(ENTRY_B, ONLY_B)}?{signature}")).status == 401
    assert (await client.get(f"{_url(ENTRY_A, SHARED)}?{signature}")).status == 401


async def test_sign_command_takes_a_file_name_of_the_same_entry(bills: HomeAssistant, hass_ws_client) -> None:
    ws = await hass_ws_client(bills)

    await ws.send_json_auto_id({"type": f"{DOMAIN}/bill_pdf/sign", "entry_id": ENTRY_B, "filename": ONLY_B})
    msg = await ws.receive_json()
    assert msg["success"], msg
    assert msg["result"]["url"].startswith(f"{_url(ENTRY_B, ONLY_B)}?authSig=")

    # Entry A cannot be asked to sign entry B's file.
    await ws.send_json_auto_id({"type": f"{DOMAIN}/bill_pdf/sign", "entry_id": ENTRY_A, "filename": ONLY_B})
    msg = await ws.receive_json()
    assert not msg["success"]
    assert msg["error"]["code"] == "not_found"


async def test_sign_command_is_admin_only(
    bills: HomeAssistant, hass_ws_client, hass_read_only_access_token: str
) -> None:
    ws = await hass_ws_client(bills, hass_read_only_access_token)

    await ws.send_json_auto_id({"type": f"{DOMAIN}/bill_pdf/sign", "entry_id": ENTRY_A, "filename": SHARED})
    msg = await ws.receive_json()

    assert not msg["success"]
    assert msg["error"]["code"] == "unauthorized"
    assert "result" not in msg or not msg["result"]


async def test_a_path_signed_by_a_non_admin_is_refused(
    bills: HomeAssistant, hass_client_no_auth, hass_read_only_user
) -> None:
    """Home Assistant lets any user sign any path (``auth/sign_path``); the view still checks admin."""
    read_only_token = await bills.auth.async_create_refresh_token(hass_read_only_user, "https://example.test/")
    by_read_only_user = async_sign_path(
        bills, _url(ENTRY_A, SHARED), timedelta(seconds=60), refresh_token_id=read_only_token.id
    )
    by_content_user = async_sign_path(bills, _url(ENTRY_A, SHARED), timedelta(seconds=60), use_content_user=True)
    client = await hass_client_no_auth()

    for signed in (by_read_only_user, by_content_user):
        resp = await client.get(signed)
        assert resp.status == 401
        assert PDF_A not in await resp.read()


async def test_expired_signature_is_refused(bills: HomeAssistant, hass_client_no_auth, hass_admin_user) -> None:
    admin_token = await bills.auth.async_create_refresh_token(hass_admin_user, "https://example.test/")
    expired = async_sign_path(bills, _url(ENTRY_A, SHARED), timedelta(seconds=-5), refresh_token_id=admin_token.id)
    live = async_sign_path(bills, _url(ENTRY_A, SHARED), timedelta(seconds=60), refresh_token_id=admin_token.id)
    client = await hass_client_no_auth()

    assert (await client.get(expired)).status == 401
    assert (await client.get(live)).status == 200
