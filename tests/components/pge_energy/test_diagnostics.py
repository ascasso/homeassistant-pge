from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import __version__ as ha_version
from homeassistant.core import HomeAssistant

from custom_components.pge_energy.alert_state import AlertState, FailureStreak
from custom_components.pge_energy.const import (
    CONF_CAPTURE_GRAPHQL_DIAGNOSTICS,
    CONF_DEVICE_KEY,
    CONF_REFRESH_CREDENTIAL,
    VERSION,
)
from custom_components.pge_energy.diagnostics import async_get_config_entry_diagnostics


@pytest.mark.asyncio
async def test_diagnostics_reports_safe_capture_status_and_current_version():
    coordinator = SimpleNamespace(
        freshness=SimpleNamespace(
            last_successful_update=None,
            newest_interval=None,
            last_api_error=None,
            data_age_seconds=None,
        ),
        checkpoint=SimpleNamespace(last_imported_end=None),
        auth_manager=SimpleNamespace(token_expires_at=None),
        account_key="safe-account-key",
        update_interval=None,
        correction_window_days=7,
        recent_intervals=[],
        failed_ranges=[],
        lifetime_energy_kwh=12.3,
        lifetime_cost_usd=4.5,
        client=SimpleNamespace(introspection_attempted=True, captured_response_count=3),
        import_store=SimpleNamespace(
            bill_pdf_index={},
            bill_pdf_last_success=None,
            bill_pdf_last_error=None,
            alert_state=AlertState(
                usage=FailureStreak(count=4, since="2026-12-01T08:00:00+00:00", reason="connection", alerted=True),
                account_baseline={
                    "bill_date": "2026-11-20",
                    "amount_due_cents": 31234,
                    "due_date": "2026-12-08",
                    "last_payment_date": None,
                    "autopay": True,
                },
            ),
        ),
        bill_pdf_summary={},
    )
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {
        "email": "private@example.com",
        "bearer_token": "secret",
        CONF_REFRESH_CREDENTIAL: "private-refresh",
        CONF_DEVICE_KEY: "private-device",
    }
    entry.options = {CONF_CAPTURE_GRAPHQL_DIAGNOSTICS: True}
    # A spec'd mock has only the attributes a real instance has. A bare
    # MagicMock accepted `hass.version`, which does not exist (fork issue 61).
    hass = MagicMock(spec=HomeAssistant)
    entry.runtime_data = coordinator
    hass.data = {}

    with patch(
        "custom_components.pge_energy.diagnostics.async_resolve_sensor_entity_id",
        return_value=None,
    ):
        result = await async_get_config_entry_diagnostics(hass, entry)

    diagnostics = result["diagnostics"]
    assert diagnostics["integration_version"] == VERSION
    assert diagnostics["ha_version"] == ha_version
    assert diagnostics["api_host"]
    assert diagnostics["last_host_switch"] is None
    assert "secret" not in str(diagnostics["api_host"])
    assert diagnostics["graphql_diagnostic_capture"] == {
        "enabled": True,
        "introspection_attempted": True,
        "captured_responses": 3,
    }
    alert_block = diagnostics["alerts"]
    assert alert_block["usage"] == {
        "count": 4,
        "since": "2026-12-01T08:00:00+00:00",
        "reason": "connection",
        "alerted": True,
    }
    assert alert_block["sync_problem_reasons"] == ["usage_sync"]
    assert alert_block["baseline_bill_date"] == "2026-11-20"
    # Amounts stay out of diagnostics, which users attach to public issues.
    assert "31234" not in str(alert_block)
    assert "312.34" not in str(alert_block)
    assert result["config_entry_data"]["email"] == "**REDACTED**"
    assert result["config_entry_data"]["bearer_token"] == "**REDACTED**"
    assert result["config_entry_data"][CONF_REFRESH_CREDENTIAL] == "**REDACTED**"
    assert result["config_entry_data"][CONF_DEVICE_KEY] == "**REDACTED**"
    assert "private-device" not in repr(result)
