"""A downloaded bill PDF must not be reachable at ``/local/`` (fork issue 2).

Real Home Assistant HTTP stack. This module imports only names that existed
while the files lived under ``www/``, so it also runs against that code and
fails there.

Run:
  .venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q
"""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.pge_energy.bill_pdf import async_write_bill_pdf
from custom_components.pge_energy.bill_pdf_models import BillPdfForm

ACCOUNT_KEY = "abcdabcdabcdabcd"
PDF_BYTES = b"%PDF-1.4\nsynthetic statement\n%%EOF\n"


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Keep every file this module writes in a temporary config directory."""
    return hass_tmp_config_dir


async def test_downloaded_bill_pdf_is_not_served_without_login(hass: HomeAssistant, hass_client_no_auth) -> None:
    www = Path(hass.config.config_dir) / "www"
    www.mkdir(exist_ok=True)
    (www / "probe.txt").write_text("public")
    assert await async_setup_component(hass, "http", {})
    # The frontend integration mounts <config>/www at /local exactly like this, with no login.
    await hass.http.async_register_static_paths([StaticPathConfig("/local", str(www), False)])

    record = await async_write_bill_pdf(hass, ACCOUNT_KEY, "2026-07-13", BillPdfForm.DETAILED, PDF_BYTES)

    client = await hass_client_no_auth()
    probe = await client.get("/local/probe.txt")
    assert probe.status == 200, "control: /local must be live and public for this test to mean anything"

    resp = await client.get(f"/local/{record.relpath}")
    assert resp.status == 404
    assert PDF_BYTES not in await resp.read()
