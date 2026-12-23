from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.pge_energy import portal_auth
from custom_components.pge_energy.auth import PGEAuthManager, get_login_budget
from custom_components.pge_energy.config_flow import (
    STEP_USER_DATA_SCHEMA,
    PGEConfigFlow,
    PGEOptionsFlow,
    _account_unique_id,
    _normalize_account_id,
    _options_schema,
    _resolve_discovered_account_id,
    _validate_usage_for_account,
)
from custom_components.pge_energy.const import (
    AUTH_MODE_CREDENTIAL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_API_HOST,
    CONF_AUTH_MODE,
    CONF_AUTO_BACKFILL,
    CONF_BACKFILL_CONCURRENCY,
    CONF_BEARER_TOKEN,
    CONF_BILL_PDF_FORM,
    CONF_BILL_PDF_RETENTION,
    CONF_BILL_PDF_ROLLING_COUNT,
    CONF_CAPTURE_GRAPHQL_DIAGNOSTICS,
    CONF_CORRECTION_WINDOW,
    CONF_DEVICE_KEY,
    CONF_DOWNLOAD_BILL_PDFS,
    CONF_EMAIL,
    CONF_ENCRYPTED_PERSON_ID,
    CONF_HISTORY_MODE,
    CONF_HISTORY_START_DATE,
    CONF_HOURLY_BACKFILL_DAYS,
    CONF_INCLUDE_BILLING,
    CONF_INCLUDE_COST,
    CONF_INCLUDE_DIAGNOSTICS,
    CONF_MANUAL_SYNC_ACTION,
    CONF_PASSWORD,
    CONF_PASSWORD_MFA_REQUIRED,
    CONF_PASSWORD_REJECTED,
    CONF_POLLING_INTERVAL,
    CONF_POLLING_INTERVAL_UNIT,
    CONF_REFRESH_CREDENTIAL,
    CONF_SYNC_LOCAL_TIME,
    CONF_TOD_RATE_BASIC_SERVICE,
    CONF_TOD_RATE_MID_PEAK,
    CONF_TOD_RATE_OFF_PEAK,
    CONF_TOD_RATE_ON_PEAK,
    DEFAULT_SYNC_LOCAL_TIME,
    MANUAL_SYNC_ACTION_REFRESH,
    HistoryMode,
    PollingIntervalUnit,
)
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGEAuthorizationError,
    PGEConnectionError,
    PGERateLimitError,
)
from custom_components.pge_energy.portal_auth import (
    ExpiredSmsCodeError,
    InvalidSmsCodeError,
    PortalAuthResult,
    SmsMfaRequiredError,
)
from tests.loaded_entries import add_loaded_entry


class TestPGEConfigFlow:
    @pytest.mark.asyncio
    async def test_validate_usage_success(self):
        mock_hass = MagicMock()
        mock_session = AsyncMock()

        with (
            patch(
                "custom_components.pge_energy.config_flow.aiohttp_client.async_get_clientsession",
                return_value=mock_session,
            ),
            patch("custom_components.pge_energy.config_flow.PGEApiClient") as mock_client,
        ):
            mock_client.return_value.get_usage = AsyncMock()
            await _validate_usage_for_account(
                mock_hass,
                token="token",
                encrypted_person_id="enc",
                account_id="acct",
                account_key="key1234567890ab",
            )

    @pytest.mark.asyncio
    async def test_validate_usage_auth_error(self):
        mock_hass = MagicMock()
        with (
            patch(
                "custom_components.pge_energy.config_flow.aiohttp_client.async_get_clientsession",
                return_value=AsyncMock(),
            ),
            patch("custom_components.pge_energy.config_flow.PGEApiClient") as mock_client,
        ):
            mock_client.return_value.get_usage = AsyncMock(side_effect=PGEAuthenticationError("Invalid token"))
            with pytest.raises(PGEAuthenticationError):
                await _validate_usage_for_account(
                    mock_hass,
                    token="bad_token",
                    encrypted_person_id="enc",
                    account_id="acct",
                    account_key="key1234567890ab",
                )

    def test_credential_schema(self):
        assert CONF_EMAIL in STEP_USER_DATA_SCHEMA.schema
        assert CONF_PASSWORD in STEP_USER_DATA_SCHEMA.schema
        assert CONF_ACCOUNT_ID in STEP_USER_DATA_SCHEMA.schema

    def test_normalize_and_resolve_account_id(self):
        assert _normalize_account_id("  1122334455  ") == "1122334455"
        assert _resolve_discovered_account_id("1122334455", ["1122334455", "999"]) == "1122334455"
        assert _resolve_discovered_account_id("112-233-4455", ["1122334455"]) == "1122334455"
        assert _resolve_discovered_account_id("111", ["222"]) is None
        assert _resolve_discovered_account_id("111", []) == "111"

    def test_account_unique_id_is_account_scoped(self):
        assert _account_unique_id("1122334455") == "pge_account_1122334455"
        # Same account under different emails must collide (one entry per account).
        assert _account_unique_id("A") == _account_unique_id(" A ")

    @pytest.mark.asyncio
    async def test_user_step_delegates_to_credential(self):
        flow = PGEConfigFlow()
        flow.hass = MagicMock()
        with patch.object(
            flow,
            "async_step_credential",
            AsyncMock(return_value={"type": "form", "step_id": "credential"}),
        ) as credential_step:
            result = await flow.async_step_user()
        credential_step.assert_awaited_once_with(None)
        assert result["step_id"] == "credential"

    @pytest.mark.asyncio
    async def test_credential_setup_rejects_unknown_account_number(self):
        flow = PGEConfigFlow()
        flow.hass = MagicMock()
        login = PortalAuthResult(
            access_token="tok",
            encrypted_person_id="enc",
            account_ids=["1122334455"],
            expires_at=None,
            refresh_credential=None,
        )
        with patch(
            "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
            AsyncMock(return_value=login),
        ):
            result = await flow.async_step_credential(
                {
                    CONF_EMAIL: "user@example.com",
                    CONF_PASSWORD: "secret",
                    CONF_ACCOUNT_ID: "0000000000",
                }
            )
        assert result["type"] == "form"
        assert result["errors"]["base"] == "account_not_found"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("device_key", [None, "new-device"])
    async def test_non_mfa_setup_saves_the_password_for_the_selected_account(self, fake_account_io, device_key):
        """Issue #20: a non-default account resolves; with no SMS code the entry keeps its password."""
        flow, step, _, form_input = _interactive_flow("setup")
        with patch(
            "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
            AsyncMock(return_value=_successful_login(device_key=device_key)),
        ):
            result = await step(form_input)

        assert result["type"] == "create_entry"
        assert result["data"][CONF_ACCOUNT_ID] == "1071234567"
        assert result["data"][CONF_AUTH_MODE] == AUTH_MODE_CREDENTIAL
        assert result["data"][CONF_EMAIL] == form_input[CONF_EMAIL]
        assert result["data"][CONF_BEARER_TOKEN] == "new-token"
        assert result["data"][CONF_REFRESH_CREDENTIAL] == "durable-refresh"
        # Password mode, as before SMS sign-in existed: renew with the password, no device.
        assert result["data"][CONF_PASSWORD] == form_input[CONF_PASSWORD]
        assert result["data"][CONF_PASSWORD_REJECTED] is False
        assert CONF_DEVICE_KEY not in result["data"]
        flow.async_set_unique_id.assert_awaited_once_with("pge_account_1071234567")


class TestPGEOptionsFlow:
    def test_async_get_options_flow_returns_handler(self):
        entry = MagicMock()
        flow = PGEConfigFlow.async_get_options_flow(entry)
        assert isinstance(flow, PGEOptionsFlow)

    def test_options_schema_includes_settings_keys(self):
        entry = MagicMock()
        entry.options = {}
        entry.data = {}
        schema = _options_schema(entry)
        flat_keys = {getattr(field, "schema", field) for field in schema.schema}
        assert CONF_POLLING_INTERVAL in flat_keys
        assert CONF_POLLING_INTERVAL_UNIT in flat_keys
        assert CONF_SYNC_LOCAL_TIME in flat_keys
        assert CONF_CORRECTION_WINDOW in flat_keys
        assert CONF_HISTORY_MODE in flat_keys
        assert CONF_HISTORY_START_DATE in flat_keys
        assert CONF_HOURLY_BACKFILL_DAYS in flat_keys
        assert CONF_AUTO_BACKFILL in flat_keys
        assert CONF_INCLUDE_COST in flat_keys
        assert CONF_INCLUDE_DIAGNOSTICS in flat_keys
        assert CONF_CAPTURE_GRAPHQL_DIAGNOSTICS in flat_keys
        assert CONF_INCLUDE_BILLING in flat_keys
        assert CONF_BACKFILL_CONCURRENCY in flat_keys
        assert CONF_TOD_RATE_OFF_PEAK in flat_keys
        assert CONF_TOD_RATE_MID_PEAK in flat_keys
        assert CONF_TOD_RATE_ON_PEAK in flat_keys
        assert CONF_TOD_RATE_BASIC_SERVICE in flat_keys
        capture_field = next(
            field for field in schema.schema if getattr(field, "schema", field) == CONF_CAPTURE_GRAPHQL_DIAGNOSTICS
        )
        assert capture_field.default() is False

    def test_options_schema_accepts_blank_tod_rate_overrides(self):
        """Blank optional TOD NumberSelectors must not raise 'expected float'.

        HA OptionsFlow submits empty number boxes as None (or sometimes ""), and
        vol.Optional(..., default=None) also inserts None when the key is omitted.
        Sync settings Submit must succeed so diagnostic capture and other options
        can be saved (#5 comment).
        """
        entry = MagicMock()
        entry.options = {}
        entry.data = {}
        schema = _options_schema(entry)
        base = {
            CONF_POLLING_INTERVAL: 4,
            CONF_POLLING_INTERVAL_UNIT: PollingIntervalUnit.HOURS.value,
            CONF_SYNC_LOCAL_TIME: DEFAULT_SYNC_LOCAL_TIME,
            CONF_CORRECTION_WINDOW: 7,
            CONF_HISTORY_MODE: HistoryMode.FULL.value,
            CONF_HISTORY_START_DATE: "2019-01-01",
            CONF_HOURLY_BACKFILL_DAYS: 90,
            CONF_AUTO_BACKFILL: True,
            CONF_INCLUDE_COST: True,
            CONF_INCLUDE_DIAGNOSTICS: True,
            CONF_CAPTURE_GRAPHQL_DIAGNOSTICS: True,
            CONF_INCLUDE_BILLING: True,
            CONF_DOWNLOAD_BILL_PDFS: False,
            CONF_BILL_PDF_FORM: "detailed",
            CONF_BILL_PDF_RETENTION: "latest",
            CONF_BILL_PDF_ROLLING_COUNT: 12,
            CONF_BACKFILL_CONCURRENCY: 2,
        }

        # Omitted keys (Optional defaults fill None, then must validate).
        assert schema(dict(base))

        for blank in (None, ""):
            payload = dict(base)
            payload.update(
                {
                    CONF_TOD_RATE_OFF_PEAK: blank,
                    CONF_TOD_RATE_MID_PEAK: blank,
                    CONF_TOD_RATE_ON_PEAK: blank,
                    CONF_TOD_RATE_BASIC_SERVICE: blank,
                }
            )
            validated = schema(payload)
            assert validated[CONF_CAPTURE_GRAPHQL_DIAGNOSTICS] is True
            assert validated[CONF_TOD_RATE_OFF_PEAK] in (None, "")
            assert validated[CONF_TOD_RATE_MID_PEAK] in (None, "")
            assert validated[CONF_TOD_RATE_ON_PEAK] in (None, "")
            assert validated[CONF_TOD_RATE_BASIC_SERVICE] in (None, "")

        with_rates = dict(base)
        with_rates.update(
            {
                CONF_TOD_RATE_OFF_PEAK: 0.0893,
                CONF_TOD_RATE_MID_PEAK: 0.167,
                CONF_TOD_RATE_ON_PEAK: 0.4313,
                CONF_TOD_RATE_BASIC_SERVICE: 0.12,
            }
        )
        validated_rates = schema(with_rates)
        assert validated_rates[CONF_TOD_RATE_OFF_PEAK] == pytest.approx(0.0893)
        assert validated_rates[CONF_TOD_RATE_ON_PEAK] == pytest.approx(0.4313)

    @pytest.mark.asyncio
    async def test_options_settings_saves_with_blank_tod_rates(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_settings(
            {
                CONF_POLLING_INTERVAL: 4,
                CONF_POLLING_INTERVAL_UNIT: PollingIntervalUnit.HOURS.value,
                CONF_SYNC_LOCAL_TIME: DEFAULT_SYNC_LOCAL_TIME,
                CONF_CORRECTION_WINDOW: 7,
                CONF_HISTORY_MODE: HistoryMode.FULL.value,
                CONF_HISTORY_START_DATE: "2019-01-01",
                CONF_HOURLY_BACKFILL_DAYS: 90,
                CONF_AUTO_BACKFILL: True,
                CONF_INCLUDE_COST: True,
                CONF_INCLUDE_DIAGNOSTICS: True,
                CONF_CAPTURE_GRAPHQL_DIAGNOSTICS: True,
                CONF_INCLUDE_BILLING: True,
                CONF_DOWNLOAD_BILL_PDFS: False,
                CONF_BILL_PDF_FORM: "detailed",
                CONF_BILL_PDF_RETENTION: "latest",
                CONF_BILL_PDF_ROLLING_COUNT: 12,
                CONF_BACKFILL_CONCURRENCY: 2,
                CONF_TOD_RATE_OFF_PEAK: None,
                CONF_TOD_RATE_MID_PEAK: "",
                CONF_TOD_RATE_ON_PEAK: None,
                CONF_TOD_RATE_BASIC_SERVICE: "",
            }
        )
        assert result["type"] == "create_entry"
        assert result["data"][CONF_CAPTURE_GRAPHQL_DIAGNOSTICS] is True
        assert result["data"][CONF_TOD_RATE_OFF_PEAK] is None
        assert result["data"][CONF_TOD_RATE_MID_PEAK] is None
        assert result["data"][CONF_TOD_RATE_ON_PEAK] is None
        assert result["data"][CONF_TOD_RATE_BASIC_SERVICE] is None

    @pytest.mark.asyncio
    async def test_options_init_shows_menu(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {}
        # OptionsFlow resolves config_entry via hass; stub properties used by step.
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_init()
        assert result["type"] == "menu"
        assert result["menu_options"] == ["settings", "panel", "credentials", "manual_sync"]

    @pytest.mark.asyncio
    async def test_options_panel_form_uses_domain_store(self):
        from custom_components.pge_energy.panel_settings import (
            CONF_DEFAULT_SECTION,
            CONF_REQUIRE_ADMIN,
            CONF_SHOW_SIDEBAR,
            CONF_SIDEBAR_ICON,
            CONF_SIDEBAR_TITLE,
            PanelSettings,
        )

        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {CONF_POLLING_INTERVAL: 4}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)
        stored = PanelSettings(
            show_sidebar=False,
            sidebar_title="Custom",
            sidebar_icon="mdi:flash",
            require_admin=False,
            default_section="billing",
        )

        with patch(
            "custom_components.pge_energy.config_flow.async_load_panel_settings",
            new_callable=AsyncMock,
            return_value=stored,
        ):
            result = await flow.async_step_panel()

        assert result["type"] == "form"
        assert result["step_id"] == "panel"
        schema_keys = {getattr(field, "schema", field) for field in result["data_schema"].schema}
        assert CONF_SHOW_SIDEBAR in schema_keys
        assert CONF_SIDEBAR_TITLE in schema_keys
        assert CONF_SIDEBAR_ICON in schema_keys
        assert CONF_REQUIRE_ADMIN in schema_keys
        assert CONF_DEFAULT_SECTION in schema_keys

    @pytest.mark.asyncio
    async def test_options_panel_save_aborts_without_touching_entry_options(self):
        from custom_components.pge_energy.panel_settings import PanelSettings

        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        original_options = {
            CONF_POLLING_INTERVAL: 4,
            CONF_INCLUDE_BILLING: True,
        }
        entry.options = dict(original_options)
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)
        previous = PanelSettings()
        candidate_input = {
            "show_sidebar": False,
            "sidebar_title": "PGE",
            "sidebar_icon": "mdi:transmission-tower",
            "require_admin": True,
            "default_section": "usage",
        }

        with (
            patch(
                "custom_components.pge_energy.config_flow.async_load_panel_settings",
                new_callable=AsyncMock,
                return_value=previous,
            ),
            patch(
                "custom_components.pge_energy.config_flow.async_save_panel_settings",
                new_callable=AsyncMock,
            ) as save,
            patch(
                "custom_components.pge_energy.config_flow.async_apply_panel",
                new_callable=AsyncMock,
            ) as apply,
        ):
            result = await flow.async_step_panel(candidate_input)

        assert result["type"] == "abort"
        assert result["reason"] == "panel_updated"
        save.assert_awaited_once()
        apply.assert_awaited_once()
        assert entry.options == original_options
        flow.hass.config_entries.async_update_entry.assert_not_called()
        flow.hass.config_entries.async_reload.assert_not_called()

    @pytest.mark.asyncio
    async def test_options_panel_validation_error_keeps_form(self):
        from custom_components.pge_energy.panel_settings import PanelSettings

        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        with (
            patch(
                "custom_components.pge_energy.config_flow.async_load_panel_settings",
                new_callable=AsyncMock,
                return_value=PanelSettings(),
            ),
            patch(
                "custom_components.pge_energy.config_flow.async_save_panel_settings",
                new_callable=AsyncMock,
            ) as save,
            patch(
                "custom_components.pge_energy.config_flow.async_apply_panel",
                new_callable=AsyncMock,
            ) as apply,
        ):
            result = await flow.async_step_panel(
                {
                    "show_sidebar": True,
                    "sidebar_title": "",
                    "sidebar_icon": "bad",
                    "require_admin": True,
                    "default_section": "glance",
                }
            )

        assert result["type"] == "form"
        assert result["errors"]["sidebar_title"] == "invalid_sidebar_title"
        assert result["errors"]["sidebar_icon"] == "invalid_sidebar_icon"
        save.assert_not_awaited()
        apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_options_panel_apply_failure_restores_previous(self):
        from custom_components.pge_energy.panel_settings import PanelSettings

        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {CONF_POLLING_INTERVAL: 4}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)
        previous = PanelSettings(sidebar_title="Old")

        with (
            patch(
                "custom_components.pge_energy.config_flow.async_load_panel_settings",
                new_callable=AsyncMock,
                return_value=previous,
            ),
            patch(
                "custom_components.pge_energy.config_flow.async_save_panel_settings",
                new_callable=AsyncMock,
            ) as save,
            patch(
                "custom_components.pge_energy.config_flow.async_apply_panel",
                new_callable=AsyncMock,
                side_effect=RuntimeError("apply failed"),
            ),
        ):
            result = await flow.async_step_panel(
                {
                    "show_sidebar": True,
                    "sidebar_title": "New",
                    "sidebar_icon": "mdi:flash",
                    "require_admin": True,
                    "default_section": "glance",
                }
            )

        assert result["type"] == "form"
        assert result["errors"]["base"] == "panel_update_failed"
        assert save.await_count == 2
        assert save.await_args_list[1].args[1] == previous
        assert entry.options == {CONF_POLLING_INTERVAL: 4}

    @pytest.mark.asyncio
    async def test_options_settings_creates_entry(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_settings(
            {
                CONF_POLLING_INTERVAL: 6,
                CONF_POLLING_INTERVAL_UNIT: PollingIntervalUnit.HOURS.value,
                CONF_SYNC_LOCAL_TIME: "03:30:00",
                CONF_CORRECTION_WINDOW: 7,
                CONF_HISTORY_MODE: HistoryMode.FULL.value,
                CONF_HISTORY_START_DATE: "2019-01-01",
                CONF_HOURLY_BACKFILL_DAYS: 90,
                CONF_AUTO_BACKFILL: True,
                CONF_INCLUDE_COST: True,
                CONF_INCLUDE_DIAGNOSTICS: False,
                CONF_CAPTURE_GRAPHQL_DIAGNOSTICS: True,
                CONF_INCLUDE_BILLING: True,
                CONF_BACKFILL_CONCURRENCY: 2,
            }
        )
        assert result["type"] == "create_entry"
        assert result["data"][CONF_POLLING_INTERVAL] == 6
        assert result["data"][CONF_POLLING_INTERVAL_UNIT] == PollingIntervalUnit.HOURS.value
        assert result["data"][CONF_SYNC_LOCAL_TIME] == "03:30:00"
        assert result["data"][CONF_HISTORY_MODE] == HistoryMode.FULL.value
        assert result["data"][CONF_HOURLY_BACKFILL_DAYS] == 90
        assert result["data"][CONF_INCLUDE_DIAGNOSTICS] is False
        assert result["data"][CONF_CAPTURE_GRAPHQL_DIAGNOSTICS] is True
        assert result["data"][CONF_INCLUDE_BILLING] is True
        assert result["data"][CONF_API_HOST] is None

    @pytest.mark.asyncio
    async def test_options_settings_rejects_a_foreign_api_host(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_settings(
            {
                CONF_POLLING_INTERVAL: 6,
                CONF_POLLING_INTERVAL_UNIT: PollingIntervalUnit.HOURS.value,
                CONF_SYNC_LOCAL_TIME: "03:30:00",
                CONF_CORRECTION_WINDOW: 7,
                CONF_HISTORY_MODE: HistoryMode.FULL.value,
                CONF_HISTORY_START_DATE: "2019-01-01",
                CONF_HOURLY_BACKFILL_DAYS: 90,
                CONF_AUTO_BACKFILL: True,
                CONF_INCLUDE_COST: True,
                CONF_INCLUDE_DIAGNOSTICS: False,
                CONF_BACKFILL_CONCURRENCY: 2,
                CONF_API_HOST: "https://evil.example",
            }
        )
        assert result["type"] == "form"
        assert result["errors"]["base"] == "api_host_invalid"

    @pytest.mark.asyncio
    async def test_options_settings_stores_a_normalized_api_host(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_settings(
            {
                CONF_POLLING_INTERVAL: 6,
                CONF_POLLING_INTERVAL_UNIT: PollingIntervalUnit.HOURS.value,
                CONF_SYNC_LOCAL_TIME: "03:30:00",
                CONF_CORRECTION_WINDOW: 7,
                CONF_HISTORY_MODE: HistoryMode.FULL.value,
                CONF_HISTORY_START_DATE: "2019-01-01",
                CONF_HOURLY_BACKFILL_DAYS: 90,
                CONF_AUTO_BACKFILL: True,
                CONF_INCLUDE_COST: True,
                CONF_INCLUDE_DIAGNOSTICS: False,
                CONF_BACKFILL_CONCURRENCY: 2,
                CONF_API_HOST: "https://API.portlandgeneral.com/",
            }
        )
        assert result["type"] == "create_entry"
        assert result["data"][CONF_API_HOST] == "https://api.portlandgeneral.com"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored", "shown", "saved"),
        [
            ("https://evil.example", None, None),
            ("not a url", None, None),
            ("https://gw.portlandgeneral.com/pge-graphql", None, None),
            ("https://gw.portlandgeneral.com", "https://gw.portlandgeneral.com", "https://gw.portlandgeneral.com"),
        ],
    )
    async def test_options_settings_prefills_only_a_valid_api_host(self, stored, shown, saved):
        """A stored host that setup ignores (fork issue 8) is not prefilled, so saving works."""
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {CONF_API_HOST: stored}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        form = await flow.async_step_settings()
        assert form["type"] == "form"
        field = next(f for f in form["data_schema"].schema if getattr(f, "schema", f) == CONF_API_HOST)
        default = field.default() if callable(field.default) else None
        assert default == shown

        # Submit the form untouched: the schema fills the defaults, as the frontend would.
        submitted = form["data_schema"]({})
        result = await flow.async_step_settings(submitted)
        assert result["type"] == "create_entry"
        assert result["data"][CONF_API_HOST] == saved

    @pytest.mark.asyncio
    async def test_options_settings_requires_start_date(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {}
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_settings(
            {
                CONF_POLLING_INTERVAL: 6,
                CONF_POLLING_INTERVAL_UNIT: PollingIntervalUnit.HOURS.value,
                CONF_SYNC_LOCAL_TIME: DEFAULT_SYNC_LOCAL_TIME,
                CONF_CORRECTION_WINDOW: 7,
                CONF_HISTORY_MODE: HistoryMode.START_DATE.value,
                CONF_HISTORY_START_DATE: "",
                CONF_HOURLY_BACKFILL_DAYS: 90,
                CONF_AUTO_BACKFILL: True,
                CONF_INCLUDE_COST: True,
                CONF_INCLUDE_DIAGNOSTICS: True,
                CONF_BACKFILL_CONCURRENCY: 2,
            }
        )
        assert result["type"] == "form"
        assert result["errors"]["base"] == "history_start_required"

    @pytest.mark.asyncio
    async def test_options_manual_sync_busy_aborts(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {CONF_ACCOUNT_ID: "1071234567"}
        coordinator = MagicMock(spec=PGECoordinator)
        coordinator.sync_job_in_progress = True
        coordinator.account_key = "abc"
        coordinator.sync_progress.status = "backfilling"
        coordinator.sync_progress.message = "Hourly 1/10"
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)
        flow.hass.data = {}
        add_loaded_entry(flow.hass, coordinator, entry=entry)

        with patch(
            "custom_components.pge_energy.async_device_progress_path",
            return_value="/config/devices/device/dev1",
        ):
            result = await flow.async_step_manual_sync()
        assert result["type"] == "abort"
        assert result["reason"] == "sync_busy"

    @pytest.mark.asyncio
    async def test_options_manual_sync_starts_refresh(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {CONF_ACCOUNT_ID: "1071234567"}
        coordinator = MagicMock(spec=PGECoordinator)
        coordinator.sync_job_in_progress = False
        coordinator.account_key = "abc"
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)
        flow.hass.data = {}
        add_loaded_entry(flow.hass, coordinator, entry=entry)

        with (
            patch(
                "custom_components.pge_energy.async_device_progress_path",
                return_value="/config/devices/device/dev1",
            ),
            patch(
                "custom_components.pge_energy.async_start_manual_refresh",
                new=AsyncMock(return_value=None),
            ) as start,
        ):
            result = await flow.async_step_manual_sync({CONF_MANUAL_SYNC_ACTION: MANUAL_SYNC_ACTION_REFRESH})
        assert result["type"] == "abort"
        assert result["reason"] == "sync_started"
        start.assert_awaited_once_with(flow.hass, "entry1")

    @pytest.mark.asyncio
    async def test_options_credentials_shows_account_number(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {
            CONF_ACCOUNT_ID: "1071234567",
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "saved-secret",
        }
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_credentials()
        assert result["type"] == "form"
        assert result["step_id"] == "credentials"
        assert result["description_placeholders"]["account_id"] == "1071234567"
        assert "saved and pre-filled" in result["description_placeholders"]["password_status"]
        flat_keys = {getattr(field, "schema", field) for field in result["data_schema"].schema}
        assert CONF_ACCOUNT_ID in flat_keys
        assert CONF_EMAIL in flat_keys
        assert CONF_PASSWORD in flat_keys
        account_marker = next(field for field in result["data_schema"].schema if field == CONF_ACCOUNT_ID)
        assert result["data_schema"].schema[account_marker].config["read_only"]
        # Stored password is the form default so the UI can mask/reveal it.
        password_marker = next(
            field for field in result["data_schema"].schema if getattr(field, "schema", field) == CONF_PASSWORD
        )
        assert password_marker.default() == "saved-secret"

    @pytest.mark.asyncio
    async def test_options_credentials_of_an_sms_entry_has_no_saved_password(self):
        flow = PGEOptionsFlow()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {}
        entry.data = {
            CONF_ACCOUNT_ID: "1071234567",
            CONF_EMAIL: "user@example.com",
            CONF_REFRESH_CREDENTIAL: "bound-refresh",
            CONF_DEVICE_KEY: "bound-device",
        }
        flow.hass = MagicMock()
        flow.handler = "entry1"
        flow.hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)

        result = await flow.async_step_credentials()
        assert "No password is saved" in result["description_placeholders"]["password_status"]
        password_marker = next(field for field in result["data_schema"].schema if field == CONF_PASSWORD)
        assert not callable(password_marker.default)
        assert "bound-refresh" not in repr(result)


def _interactive_flow(kind):
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.options = {CONF_POLLING_INTERVAL: 4}
    entry.data = {
        CONF_ACCOUNT_ID: "1071234567",
        CONF_ACCOUNT_KEY: "abcd1234abcd1234",
        CONF_EMAIL: "old@example.com",
        CONF_PASSWORD: "old-password",
        CONF_PASSWORD_REJECTED: True,
        # PGE turned on SMS MFA: a background login met a challenge.
        CONF_PASSWORD_MFA_REQUIRED: True,
        CONF_REFRESH_CREDENTIAL: "old-refresh",
        CONF_DEVICE_KEY: "old-device",
    }
    form_input = {CONF_EMAIL: "user@example.com", CONF_PASSWORD: "typed-password"}
    if kind == "options":
        flow = PGEOptionsFlow()
        flow.handler = entry.entry_id
        credentials = flow.async_step_credentials
        # Even submitted account numbers that differ from the read-only form cannot switch entries.
        form_input[CONF_ACCOUNT_ID] = "5551234567"
    else:
        flow = PGEConfigFlow()
        flow.context = {"source": "user"}
        if kind == "reauth":
            flow.context = {"source": "reauth", "entry_id": entry.entry_id}
            credentials = flow.async_step_reauth_credential
        else:
            flow.async_set_unique_id = AsyncMock()
            flow._abort_if_unique_id_configured = MagicMock()
            credentials = flow.async_step_credential
            form_input[CONF_ACCOUNT_ID] = "107-123-4567"

    flow.flow_id = "credential-flow"
    flow.hass = MagicMock()
    flow.hass.data = {}
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow.hass.config_entries.async_reload = AsyncMock()
    return flow, credentials, entry, form_input


def _successful_login(*, refresh_credential="durable-refresh", account_ids=None, device_key=None):
    return PortalAuthResult(
        access_token="new-token",
        encrypted_person_id="enc",
        account_ids=["5551234567", "1071234567"] if account_ids is None else account_ids,
        expires_at=None,
        refresh_credential=refresh_credential,
        device_key=device_key,
    )


@pytest.fixture
def fake_account_io():
    with (
        patch("custom_components.pge_energy.config_flow._validate_usage_for_account", AsyncMock()) as validate_usage,
        patch("custom_components.pge_energy.config_flow._async_discover_billing_ids", AsyncMock(return_value={})),
    ):
        yield validate_usage


async def test_overlapping_sign_ins_send_one_text():
    flow, step, _, form_input = _interactive_flow("setup")
    started, resume = asyncio.Event(), asyncio.Event()

    async def login_once(**kwargs):
        started.set()
        await resume.wait()
        raise SmsMfaRequiredError(username="user", session="pending")

    with patch.object(portal_auth, "async_login_or_refresh", side_effect=login_once) as login:
        first = asyncio.create_task(step(form_input))
        await started.wait()
        try:
            assert (await step(form_input))["errors"] == {"base": "sign_in_pending"}
        finally:
            resume.set()
        assert (await first)["step_id"] == "sms_code"
        login.assert_awaited_once()


async def test_unsent_code_can_be_resubmitted_without_another_text(fake_account_io):
    flow, step, _, form_input = _interactive_flow("setup")
    challenge = SmsMfaRequiredError(username="user", session="pending")
    with (
        patch.object(portal_auth, "async_login_or_refresh", side_effect=challenge) as login,
        patch.object(
            portal_auth,
            "async_submit_sms_code",
            side_effect=[portal_auth._NotSentError("offline"), _successful_login()],
        ),
    ):
        await step(form_input)
        retry = await flow.async_step_sms_code({"code": "012345"})
        assert retry["step_id"] == "sms_code"
        assert retry["errors"] == {"base": "cannot_connect"}
        assert (await flow.async_step_sms_code({"code": "012345"}))["type"] == "create_entry"
        login.assert_awaited_once()


async def test_connection_error_after_the_code_was_accepted_discards_the_challenge(fake_account_io):
    """Cognito used the code; a later exchange failure must not offer the same challenge again."""
    flow, step, _, form_input = _interactive_flow("setup")
    challenge = SmsMfaRequiredError(username="user", session="pending")
    with (
        patch.object(portal_auth, "async_login_or_refresh", side_effect=challenge),
        patch.object(
            portal_auth, "async_submit_sms_code", side_effect=PGEConnectionError("PGE account discovery failed")
        ) as submit,
    ):
        await step(form_input)
        failed = await flow.async_step_sms_code({"code": "012345"})
        assert failed["step_id"] == "credential"
        assert failed["errors"] == {"base": "cannot_connect"}
        replay = await flow.async_step_sms_code({"code": "012345"})
        assert replay["errors"] == {"base": "sms_code_expired"}
    submit.assert_awaited_once()


@pytest.mark.parametrize("kind", ["setup", "reauth", "options"])
async def test_empty_discovery_and_empty_usage_do_not_prove_account_access(kind, fake_account_io):
    flow, step, _, form_input = _interactive_flow(kind)
    fake_account_io.return_value = False
    with patch.object(portal_auth, "async_login_or_refresh", return_value=_successful_login(account_ids=[])):
        result = await step(form_input)
    assert result["errors"] == {"base": "account_not_found"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["setup", "reauth", "options"])
async def test_sms_sign_in_retries_mismatch_then_saves_bound_refresh(kind, fake_account_io):
    flow, step, entry, form_input = _interactive_flow(kind)
    challenge = SmsMfaRequiredError(username="test-username", session="private-session")
    login = AsyncMock(side_effect=challenge)
    submit = AsyncMock(side_effect=[InvalidSmsCodeError("mismatch"), _successful_login(device_key="new-device")])
    with (
        patch("custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh", login),
        patch("custom_components.pge_energy.config_flow.portal_auth.async_submit_sms_code", submit),
    ):
        form = await step(form_input)
        assert form["type"] == "form"
        assert form["step_id"] == "sms_code"
        assert "private-session" not in repr(form)
        assert "typed-password" not in repr(form)
        assert challenge.__traceback__ is None
        assert challenge.__context__ is None

        for invalid_code in (123456, "12345", "１２３４５６", "123456\n"):
            invalid = await flow.async_step_sms_code({"code": invalid_code})
            assert invalid["step_id"] == "sms_code"
            assert invalid["errors"] == {"base": "invalid_sms_code_format"}
        submit.assert_not_awaited()

        wrong = await flow.async_step_sms_code({"code": "999999"})
        assert wrong["step_id"] == "sms_code"
        assert wrong["errors"] == {"base": "invalid_sms_code"}
        flow.hass.config_entries.async_update_entry.assert_not_called()

        leading_zero_code = form["data_schema"]({"code": "012345"})
        result = await flow.async_step_sms_code(leading_zero_code)

    login.assert_awaited_once_with(
        email=form_input[CONF_EMAIL],
        password=form_input[CONF_PASSWORD],
        refresh_credential=None,
        use_srp=True,
        allow_sms_mfa=True,
    )
    assert submit.await_args_list == [call(challenge, "999999"), call(challenge, "012345")]
    if kind == "setup":
        assert result["type"] == "create_entry"
        saved = result["data"]
    else:
        assert result["type"] == "abort"
        assert result["reason"] == ("credentials_updated" if kind == "options" else "reauth_successful")
        update = flow.hass.config_entries.async_update_entry
        update.assert_called_once()
        assert update.call_args.args == (entry,)
        assert "options" not in update.call_args.kwargs
        assert "unique_id" not in update.call_args.kwargs
        saved = update.call_args.kwargs["data"]
        assert saved[CONF_ACCOUNT_KEY] == entry.data[CONF_ACCOUNT_KEY]
        assert saved[CONF_PASSWORD_REJECTED] is False
        assert saved[CONF_PASSWORD_MFA_REQUIRED] is False
        flow.hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)
    assert saved[CONF_ACCOUNT_ID] == "1071234567"
    assert saved[CONF_EMAIL] == "user@example.com"
    assert saved[CONF_REFRESH_CREDENTIAL] == "durable-refresh"
    assert saved[CONF_DEVICE_KEY] == "new-device"
    # Even if the exchange omitted expiry, the newly built manager must use the
    # interactive bearer rather than require a second login before reading usage.
    manager = PGEAuthManager(
        token=saved[CONF_BEARER_TOKEN],
        email=saved[CONF_EMAIL],
        encrypted_person_id=saved[CONF_ENCRYPTED_PERSON_ID],
        account_id=saved[CONF_ACCOUNT_ID],
        hass=flow.hass,
    )
    assert await manager.ensure_valid_token() == "new-token"
    assert CONF_PASSWORD not in saved
    assert "code" not in saved
    assert "session" not in saved
    assert not any(secret in repr(saved) for secret in ("typed-password", "private-session", "test-username", "012345"))


@pytest.mark.parametrize("kind", ["reauth", "options"])
async def test_unbound_sign_in_replaces_both_parts_of_old_binding(kind, fake_account_io):
    flow, step, _, form_input = _interactive_flow(kind)
    with patch.object(portal_auth, "async_login_or_refresh", return_value=_successful_login()):
        result = await step(form_input)

    assert result["type"] == "abort"
    saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved[CONF_REFRESH_CREDENTIAL] == "durable-refresh"
    assert CONF_DEVICE_KEY not in saved
    # No SMS code was needed: the entry is in password mode again.
    assert saved[CONF_PASSWORD] == form_input[CONF_PASSWORD]
    assert saved[CONF_PASSWORD_REJECTED] is False
    assert saved[CONF_PASSWORD_MFA_REQUIRED] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "credential_step"),
    [("setup", "credential"), ("reauth", "reauth_credential"), ("options", "credentials")],
)
@pytest.mark.parametrize(
    ("input_data", "provider_error", "form_error"),
    [
        ({"use_different_credentials": True}, None, None),
        ({"code": "012345"}, ExpiredSmsCodeError("expired"), "sms_code_expired"),
        ({"code": "012345"}, PGERateLimitError("throttled"), "rate_limited"),
        ({"code": "012345"}, portal_auth.DeviceConfirmationError("private-session"), "device_confirmation_failed"),
        ({"code": "012345"}, RuntimeError("echoing secret 012345 and private-session"), "unknown"),
    ],
    ids=["back", "expired", "throttled", "device-confirmation", "unexpected"],
)
async def test_sms_failure_or_back_discards_challenge(
    kind, credential_step, input_data, provider_error, form_error, caplog
):
    flow, step, _, form_input = _interactive_flow(kind)
    challenge = SmsMfaRequiredError(username="test-username", session="private-session")
    login = AsyncMock(side_effect=challenge)
    submit = AsyncMock(side_effect=provider_error)
    with (
        patch("custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh", login),
        patch("custom_components.pge_energy.config_flow.portal_auth.async_submit_sms_code", submit),
    ):
        await step(form_input)
        back = await flow.async_step_sms_code(input_data)
        assert back["step_id"] == credential_step
        assert back["errors"] == ({"base": form_error} if form_error else {})
        replay = await flow.async_step_sms_code({"code": "012345"})
        assert replay["step_id"] == credential_step
        assert replay["errors"] == {"base": "sms_code_expired"}

    login.assert_awaited_once()
    if provider_error is None:
        submit.assert_not_awaited()
    else:
        submit.assert_awaited_once_with(challenge, "012345")
    flow.hass.config_entries.async_update_entry.assert_not_called()
    flow.hass.config_entries.async_reload.assert_not_awaited()
    assert "012345" not in caplog.text
    assert "private-session" not in caplog.text
    assert not [record for record in caplog.records if record.exc_info]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "credential_step"),
    [("setup", "credential"), ("reauth", "reauth_credential"), ("options", "credentials")],
)
async def test_sms_sign_in_requires_a_refresh_credential(kind, credential_step):
    flow, step, entry, form_input = _interactive_flow(kind)
    successful_login = _successful_login(refresh_credential=None)
    challenge = SmsMfaRequiredError(username="test-username", session="private-session")
    login = AsyncMock(side_effect=challenge)
    with (
        patch("custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh", login),
        patch(
            "custom_components.pge_energy.config_flow.portal_auth.async_submit_sms_code",
            AsyncMock(return_value=successful_login),
        ),
    ):
        result = await step(form_input)
        assert result["step_id"] == "sms_code"
        result = await flow.async_step_sms_code({"code": "012345"})

    assert result["step_id"] == credential_step
    assert result["errors"] == {"base": "no_refresh_credential"}
    flow.hass.config_entries.async_update_entry.assert_not_called()
    flow.hass.config_entries.async_reload.assert_not_awaited()
    assert entry.data[CONF_REFRESH_CREDENTIAL] == "old-refresh"
    assert entry.data[CONF_DEVICE_KEY] == "old-device"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["setup", "reauth", "options"])
async def test_password_sign_in_without_a_refresh_credential_keeps_the_password(kind, fake_account_io):
    """As before SMS sign-in existed: a password entry renews with its password, so no refresh is required."""
    flow, step, entry, form_input = _interactive_flow(kind)
    with patch(
        "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
        AsyncMock(return_value=_successful_login(refresh_credential=None)),
    ):
        result = await step(form_input)

    if kind == "setup":
        assert result["type"] == "create_entry"
        saved = result["data"]
    else:
        assert result["type"] == "abort"
        saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved[CONF_PASSWORD] == form_input[CONF_PASSWORD]
    assert saved[CONF_PASSWORD_REJECTED] is False
    assert CONF_REFRESH_CREDENTIAL not in saved
    assert CONF_DEVICE_KEY not in saved


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "credential_step"), [("reauth", "reauth_credential"), ("options", "credentials")])
@pytest.mark.parametrize("no_access", [False, PGEAuthorizationError("forbidden")], ids=["no-usage", "forbidden"])
async def test_credential_updates_reject_a_login_without_access_to_an_unlisted_account(
    kind, credential_step, no_access, fake_account_io
):
    """The entry's account is missing from a non-empty list and the usage check finds no access."""
    flow, step, entry, form_input = _interactive_flow(kind)
    if no_access is False:
        fake_account_io.return_value = False
    else:
        fake_account_io.side_effect = no_access
    with patch(
        "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
        AsyncMock(return_value=_successful_login(account_ids=["5551234567"])),
    ):
        result = await step(form_input)

    assert result["step_id"] == credential_step
    assert result["errors"] == {"base": "account_not_found"}
    fake_account_io.assert_awaited_once()
    assert fake_account_io.await_args.kwargs["account_id"] == entry.data[CONF_ACCOUNT_ID]
    flow.hass.config_entries.async_update_entry.assert_not_called()
    flow.hass.config_entries.async_reload.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reauth", "options"])
async def test_credential_updates_accept_a_secondary_account_missing_from_partial_discovery(kind, fake_account_io):
    """Review finding 2 on pull request 227: getAccountDetailList soft-failed, so discovery
    returned only the group default; the secondary account's usage proves access."""
    flow, step, entry, form_input = _interactive_flow(kind)
    fake_account_io.return_value = True
    with patch(
        "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
        AsyncMock(return_value=_successful_login(account_ids=["5551234567"])),
    ):
        result = await step(form_input)

    assert result["type"] == "abort"
    assert result["reason"] == ("credentials_updated" if kind == "options" else "reauth_successful")
    fake_account_io.assert_awaited_once()
    assert fake_account_io.await_args.kwargs["account_id"] == entry.data[CONF_ACCOUNT_ID]
    saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    # The entry keeps its own account and key.
    assert saved[CONF_ACCOUNT_ID] == "1071234567"
    assert saved[CONF_ACCOUNT_KEY] == entry.data[CONF_ACCOUNT_KEY]


@pytest.mark.asyncio
async def test_listed_account_needs_no_usage_check(fake_account_io):
    flow, step, _, form_input = _interactive_flow("reauth")
    with patch(
        "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
        AsyncMock(return_value=_successful_login()),
    ):
        result = await step(form_input)
    assert result["reason"] == "reauth_successful"
    fake_account_io.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reauth", "options"])
async def test_empty_discovery_does_not_allow_updating_an_inaccessible_account(kind, fake_account_io):
    flow, step, entry, form_input = _interactive_flow(kind)
    fake_account_io.side_effect = PGEAuthorizationError("forbidden")
    with patch(
        "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
        AsyncMock(return_value=_successful_login(account_ids=[])),
    ):
        result = await step(form_input)

    assert result["errors"] == {"base": "account_not_found"}
    fake_account_io.assert_awaited_once()
    assert fake_account_io.await_args.kwargs["account_id"] == entry.data[CONF_ACCOUNT_ID]
    flow.hass.config_entries.async_update_entry.assert_not_called()
    flow.hass.config_entries.async_reload.assert_not_awaited()


@pytest.mark.parametrize("kind", ["setup", "reauth", "options"])
@pytest.mark.parametrize("sms", [False, True], ids=["no-code", "sms-code"])
async def test_only_a_sign_in_without_a_code_clears_the_logins_mfa_challenge(kind, sms, fake_account_io):
    """A background login of this email met an SMS challenge (pull request 227 review).

    Signing in with no code shows the password works alone again; signing in
    with a code shows PGE still asks for one, so other entries keep refusing
    to send their password.
    """
    flow, step, _, form_input = _interactive_flow(kind)
    get_login_budget(flow.hass, form_input[CONF_EMAIL]).password_mfa_required = True
    if sms:
        challenge = SmsMfaRequiredError(username="user", session="pending")
        with (
            patch.object(portal_auth, "async_login_or_refresh", side_effect=challenge),
            patch.object(portal_auth, "async_submit_sms_code", return_value=_successful_login(device_key="dev")),
        ):
            await step(form_input)
            result = await flow.async_step_sms_code({"code": "012345"})
    else:
        with patch.object(portal_auth, "async_login_or_refresh", return_value=_successful_login()):
            result = await step(form_input)
    assert result["type"] in ("create_entry", "abort"), result
    assert get_login_budget(flow.hass, form_input[CONF_EMAIL]).password_mfa_required is sms
