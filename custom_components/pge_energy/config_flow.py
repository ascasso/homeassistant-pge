from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)

from . import portal_auth
from .api import PGEApiClient
from .api_host import HostOverrideError, parse_host_override
from .auth import PGEAuthManager, clear_shared_password_mfa_required, generate_stable_account_key, get_login_budget
from .billing_api import PGEBillingApiClient
from .const import (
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
    CONF_ENCRYPTED_ACCOUNT_NUMBER,
    CONF_ENCRYPTED_PERSON_ID,
    CONF_ENCRYPTED_PREMISE_ID,
    CONF_ENCRYPTED_SA_ID,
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
    CONF_TOKEN_EXPIRES_AT,
    DEFAULT_AUTO_BACKFILL,
    DEFAULT_BACKFILL_CONCURRENCY,
    DEFAULT_BILL_PDF_FORM,
    DEFAULT_BILL_PDF_RETENTION,
    DEFAULT_BILL_PDF_ROLLING_COUNT,
    DEFAULT_CAPTURE_GRAPHQL_DIAGNOSTICS,
    DEFAULT_CORRECTION_WINDOW,
    DEFAULT_DOWNLOAD_BILL_PDFS,
    DEFAULT_HISTORY_FLOOR_ISO,
    DEFAULT_HISTORY_MODE,
    DEFAULT_HOURLY_BACKFILL_DAYS,
    DEFAULT_INCLUDE_BILLING,
    DEFAULT_INCLUDE_COST,
    DEFAULT_INCLUDE_DIAGNOSTICS,
    DEFAULT_SYNC_LOCAL_TIME,
    DOMAIN,
    MANUAL_SYNC_ACTION_BACKFILL,
    MANUAL_SYNC_ACTION_REFRESH,
    MAX_BACKFILL_CONCURRENCY,
    MAX_CORRECTION_WINDOW,
    MIN_CORRECTION_WINDOW,
    HistoryMode,
    PollingIntervalUnit,
)
from .exceptions import (
    PGEAuthenticationError,
    PGEAuthorizationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGEMfaUnsupportedError,
    PGERateLimitError,
)
from .models import UsageResolution
from .options import (
    get_entry_option,
    parse_sync_local_time,
    pge_display_name,
    polling_interval_to_minutes,
    resolve_polling_interval_form_defaults,
    resolve_sync_local_time,
)
from .panel import async_apply_panel
from .panel_settings import (
    CONF_DEFAULT_SECTION,
    CONF_REQUIRE_ADMIN,
    CONF_SHOW_SIDEBAR,
    CONF_SIDEBAR_ICON,
    CONF_SIDEBAR_TITLE,
    PANEL_DEFAULT_SECTIONS,
    PANEL_SECTION_LABELS,
    PanelSettings,
    PanelSettingsValidationError,
    async_load_panel_settings,
    async_save_panel_settings,
    normalize_panel_settings,
)
from .time_util import local_day_bounds, today_local

_LOGGER = logging.getLogger(__name__)


def _yesterday_hourly_window() -> tuple[datetime, datetime]:
    """Closed-day HOURLY window used for live connection validation.

    DAILY ranges under ~31 days hard-error on the live API; yesterday HOURLY
    is the reliable smoke-test shape.
    """
    day = today_local() - timedelta(days=1)
    day_start, day_end = local_day_bounds(day)
    return day_start, day_end - timedelta(milliseconds=1)


_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
        vol.Required(CONF_ACCOUNT_ID): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
    }
)

STEP_REAUTH_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
    }
)


_SMS_CODE = "code"
_USE_DIFFERENT_CREDENTIALS = "use_different_credentials"
_SMS_CODE_SCHEMA = vol.Schema(
    {
        vol.Optional(_SMS_CODE): _PASSWORD_SELECTOR,
        vol.Optional(_USE_DIFFERENT_CREDENTIALS, default=False): BooleanSelector(),
    }
)


def _form_errors(error: str | None) -> dict[str, str]:
    return {"base": error} if error else {}


def _login_error(err: Exception) -> str:
    if isinstance(err, PGEMfaUnsupportedError):
        return "mfa_unsupported"
    if isinstance(err, PGECaptchaUnsupportedError):
        return "captcha_unsupported"
    if isinstance(err, portal_auth.DeviceConfirmationError):
        return "device_confirmation_failed"
    if isinstance(err, PGEAuthenticationError):
        return "invalid_auth"
    if isinstance(err, PGEConnectionError):
        return "cannot_connect"
    if isinstance(err, PGERateLimitError):
        return "rate_limited"
    # Provider errors can include credentials. Never log their content or traceback.
    _LOGGER.error("Unexpected error during PGE sign-in")
    return "unknown"


@dataclass(frozen=True)
class _PendingSmsLogin:
    email: str
    account_id: str | None
    challenge: portal_auth.SmsMfaRequiredError = field(repr=False)


class _InteractiveSignIn:
    """Keep only the pending challenge and account context between forms."""

    def __init__(self) -> None:
        self.pending: _PendingSmsLogin | None = None
        self._signing_in = False

    async def async_login(
        self, *, email: str, password: str, account_id: str | None = None
    ) -> portal_auth.PortalAuthResult | str | None:
        if self._signing_in:
            return "sign_in_pending"
        if self.pending is not None:
            return None
        self._signing_in = True
        try:
            return await portal_auth.async_login_or_refresh(
                email=email, password=password, refresh_credential=None, use_srp=True, allow_sms_mfa=True
            )
        except portal_auth.SmsMfaRequiredError as challenge:
            # The traceback can retain the initiating password via frame locals.
            challenge.__traceback__ = None
            challenge.__context__ = None
            challenge.__cause__ = None
            self.pending = _PendingSmsLogin(email, account_id, challenge)
            return None
        except Exception as err:
            return _login_error(err)
        finally:
            self._signing_in = False

    async def async_submit_code(self, user_input: dict[str, Any] | None) -> portal_auth.PortalAuthResult | str | None:
        pending = self.pending
        if pending is None:
            return "sms_code_expired"
        if user_input is None:
            return None
        if user_input.get(_USE_DIFFERENT_CREDENTIALS):
            self.pending = None
            return None
        code = user_input.get(_SMS_CODE)
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
            return "invalid_sms_code_format"

        self.pending = None
        try:
            return await portal_auth.async_submit_sms_code(pending.challenge, code)
        except portal_auth.InvalidSmsCodeError:
            self.pending = pending
            return "invalid_sms_code"
        except portal_auth._NotSentError:
            self.pending = pending
            return "cannot_connect"
        except portal_auth.ExpiredSmsCodeError:
            return "sms_code_expired"
        except Exception as err:
            return _login_error(err)


def _normalize_account_id(value: str) -> str:
    return value.strip()


def _account_digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _resolve_discovered_account_id(provided: str, discovered: list[str]) -> str | None:
    """Map a user-entered account number onto a discovered id.

    When discovery returned accounts, require a match (exact or digits-only).
    When discovery returned none, accept the provided value for usage validation.
    """
    normalized = _normalize_account_id(provided)
    if not normalized:
        return None
    if not discovered:
        return normalized
    if normalized in discovered:
        return normalized
    provided_digits = _account_digits(normalized)
    if not provided_digits:
        return None
    for candidate in discovered:
        if _account_digits(candidate) == provided_digits:
            return candidate
    return None


def _account_unique_id(account_id: str) -> str:
    """Stable unique id keyed by PGE account number (not email)."""
    return f"pge_account_{_normalize_account_id(account_id)}"


def _credential_unique_id(email: str, account_id: str) -> str:
    """Legacy unique-id helper retained for older tests/callers."""
    digest = hashlib.sha256(f"{email.lower().strip()}:{account_id}".encode()).hexdigest()[:32]
    return f"pge_cred_{digest}"


async def _validate_usage_for_account(
    hass: HomeAssistant,
    *,
    token: str,
    encrypted_person_id: str,
    account_id: str,
    account_key: str,
) -> bool:
    session = aiohttp_client.async_get_clientsession(hass)
    auth = PGEAuthManager(
        token=token,
        encrypted_person_id=encrypted_person_id,
        account_id=account_id,
        account_key=account_key,
    )
    client = PGEApiClient(session, auth_manager=auth)
    start, end = _yesterday_hourly_window()
    response = await client.get_usage(UsageResolution.HOURLY, start, end, account_key)
    return any(interval.kwh is not None for interval in response.intervals)


async def _async_discover_billing_ids(
    hass: HomeAssistant,
    *,
    token: str,
    encrypted_person_id: str,
    account_id: str,
    account_key: str,
    token_expires_at: datetime | None = None,
) -> dict[str, str]:
    """Best-effort AccountDetail discovery for encrypted billing identity ids.

    Failures are swallowed: usage setup must not depend on billing discovery.
    Prefer AccountDetail ciphertexts over getAccountInfo group defaults.
    """
    try:
        session = aiohttp_client.async_get_clientsession(hass)
        auth = PGEAuthManager(
            token=token,
            encrypted_person_id=encrypted_person_id,
            account_id=account_id,
            account_key=account_key,
            token_expires_at=token_expires_at,
        )
        client = PGEBillingApiClient(session, auth)
        snapshot = await client.get_account_detail(account_id)
    except Exception:  # noqa: BLE001 - soft-fail discovery
        _LOGGER.debug("Billing identity discovery skipped", exc_info=True)
        return {}
    out: dict[str, str] = {}
    if snapshot.encrypted_account_number:
        out[CONF_ENCRYPTED_ACCOUNT_NUMBER] = snapshot.encrypted_account_number
    if snapshot.encrypted_person_id:
        out[CONF_ENCRYPTED_PERSON_ID] = snapshot.encrypted_person_id
    if snapshot.encrypted_premise_id:
        out[CONF_ENCRYPTED_PREMISE_ID] = snapshot.encrypted_premise_id
    if snapshot.encrypted_sa_id:
        out[CONF_ENCRYPTED_SA_ID] = snapshot.encrypted_sa_id
    return out


async def _async_check_account_usage(
    hass: HomeAssistant,
    *,
    result: portal_auth.PortalAuthResult,
    encrypted_person_id: str,
    account_id: str,
    account_key: str,
    require_usage: bool,
) -> str | None:
    """Check the login can read the account's usage.

    ``require_usage``: discovery did not list the account (an empty list, or
    a reauth whose list lacks it), so only usage data proves access. An
    answer with no usage then means ``account_not_found``.
    """
    try:
        has_usage = await _validate_usage_for_account(
            hass,
            token=result.access_token,
            encrypted_person_id=encrypted_person_id,
            account_id=account_id,
            account_key=account_key,
        )
        if require_usage and not has_usage:
            return "account_not_found"
    except PGEAuthorizationError:
        return "account_not_found"
    except ValueError:
        return "cannot_connect"
    except Exception as err:
        return _login_error(err)
    return None


def _note_interactive_login(hass: HomeAssistant, email: str, result: portal_auth.PortalAuthResult) -> None:
    # Preserve the normal short/unknown-expiry grace window across the immediate entry reload.
    # Never infer freshness from merely restoring a token from disk.
    if budget := get_login_budget(hass, email):
        budget.note_issued(result.access_token)


async def _async_prepare_credential_update(
    hass: HomeAssistant,
    entry: config_entries.ConfigEntry,
    *,
    email: str,
    result: portal_auth.PortalAuthResult,
    password: str | None,
) -> dict[str, Any] | str:
    """Entry data after a successful sign-in in reauth or Update credentials.

    ``password`` is the typed password when the sign-in needed no SMS code
    (password mode, as before SMS sign-in existed); it is None after an SMS
    code, and the entry then keeps only the device-bound session.
    """
    account_id = str(entry.data.get(CONF_ACCOUNT_ID, ""))
    if not _normalize_account_id(account_id):
        return "account_not_found"
    if password is None and not result.refresh_credential:
        return "no_refresh_credential"

    if password is None:
        _note_interactive_login(hass, email, result)
    account_key = str(entry.data.get(CONF_ACCOUNT_KEY, ""))
    encrypted_person_id = result.encrypted_person_id or str(entry.data.get(CONF_ENCRYPTED_PERSON_ID, ""))
    if _resolve_discovered_account_id(account_id, result.account_ids) is None or not result.account_ids:
        # Discovery can be partial: when getAccountDetailList soft-fails it
        # returns only getAccountInfo's group defaults, which can lack a
        # secondary account, or nothing at all. Verify access with the usage
        # check instead, without changing the entry's identity.
        error = await _async_check_account_usage(
            hass,
            result=result,
            encrypted_person_id=encrypted_person_id,
            account_id=account_id,
            account_key=account_key,
            require_usage=True,
        )
        if error:
            return error

    update_data = {
        **entry.data,
        CONF_EMAIL: email,
        CONF_BEARER_TOKEN: result.access_token,
        CONF_AUTH_MODE: AUTH_MODE_CREDENTIAL,
        # PGE just accepted these credentials, so a remembered reject or MFA
        # challenge no longer applies. Explicit False: the entry copy above carries it.
        CONF_PASSWORD_REJECTED: False,
        CONF_PASSWORD_MFA_REQUIRED: False,
    }
    if result.refresh_credential:
        update_data[CONF_REFRESH_CREDENTIAL] = result.refresh_credential
    else:
        update_data.pop(CONF_REFRESH_CREDENTIAL, None)
    if password is not None:
        # No SMS code was needed: keep the password so renewal stays unattended.
        update_data[CONF_PASSWORD] = password
        # The login works without a code again. Another entry of the login
        # keeps its own flag until it is signed in again itself.
        clear_shared_password_mfa_required(hass, email)
    else:
        # Signed in with an SMS code: never keep a password a background login could send.
        update_data.pop(CONF_PASSWORD, None)
    if result.device_key and password is None:
        update_data[CONF_DEVICE_KEY] = result.device_key
    else:
        update_data.pop(CONF_DEVICE_KEY, None)
    if result.encrypted_person_id:
        update_data[CONF_ENCRYPTED_PERSON_ID] = result.encrypted_person_id
    if result.expires_at is not None:
        update_data[CONF_TOKEN_EXPIRES_AT] = result.expires_at.isoformat()
    else:
        update_data.pop(CONF_TOKEN_EXPIRES_AT, None)
    update_data.update(
        await _async_discover_billing_ids(
            hass,
            token=result.access_token,
            encrypted_person_id=encrypted_person_id,
            account_id=account_id,
            account_key=account_key,
            token_expires_at=result.expires_at,
        )
    )
    return update_data


class PGEConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._sign_in = _InteractiveSignIn()

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        return PGEOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_credential(user_input)

    async def async_step_credential(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._credential_form(reauth=False)

        email = user_input[CONF_EMAIL]
        account_id = _normalize_account_id(str(user_input.get(CONF_ACCOUNT_ID, "")))
        result = await self._sign_in.async_login(email=email, password=user_input[CONF_PASSWORD], account_id=account_id)
        if result is None:
            return await self.async_step_sms_code()
        if isinstance(result, str):
            return self._credential_form(reauth=False, error=result)
        return await self._async_finish_setup(email, account_id, result, password=user_input[CONF_PASSWORD])

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_credential()

    async def async_step_reauth_credential(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._credential_form(reauth=True)

        email = user_input[CONF_EMAIL]
        result = await self._sign_in.async_login(email=email, password=user_input[CONF_PASSWORD])
        if result is None:
            return await self.async_step_sms_code()
        if isinstance(result, str):
            return self._credential_form(reauth=True, error=result)
        return await self._async_finish_reauth(email, result, password=user_input[CONF_PASSWORD])

    async def async_step_sms_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        pending = self._sign_in.pending
        result = await self._sign_in.async_submit_code(user_input)
        if self._sign_in.pending is not None:
            return self.async_show_form(
                step_id="sms_code",
                data_schema=_SMS_CODE_SCHEMA,
                errors=_form_errors(result if isinstance(result, str) else None),
            )

        if pending is None:
            return self._credential_form(reauth=self.context.get("source") == "reauth", error="sms_code_expired")
        if result is None or isinstance(result, str):
            return self._credential_form(reauth=pending.account_id is None, error=result)
        # Signed in with an SMS code: the entry keeps the device-bound session, no password.
        if pending.account_id is None:
            return await self._async_finish_reauth(pending.email, result, password=None)
        return await self._async_finish_setup(pending.email, pending.account_id, result, password=None)

    def _credential_form(self, *, reauth: bool, error: str | None = None) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="reauth_credential" if reauth else "credential",
            data_schema=STEP_REAUTH_DATA_SCHEMA if reauth else STEP_USER_DATA_SCHEMA,
            errors=_form_errors(error),
        )

    async def _async_finish_setup(
        self, email: str, provided_account: str, result: portal_auth.PortalAuthResult, *, password: str | None
    ) -> ConfigFlowResult:
        account_id = _resolve_discovered_account_id(provided_account, result.account_ids)
        if account_id is None:
            return self._credential_form(
                reauth=False, error="account_not_found" if result.account_ids else "no_accounts"
            )
        if password is None and not result.refresh_credential:
            return self._credential_form(reauth=False, error="no_refresh_credential")

        if password is None:
            _note_interactive_login(self.hass, email, result)
        account_key = generate_stable_account_key(account_id)
        encrypted_person_id = result.encrypted_person_id or ""
        error = await _async_check_account_usage(
            self.hass,
            result=result,
            encrypted_person_id=encrypted_person_id,
            account_id=account_id,
            account_key=account_key,
            require_usage=not result.account_ids,
        )
        if error:
            return self._credential_form(reauth=False, error=error)

        await self.async_set_unique_id(_account_unique_id(account_id))
        self._abort_if_unique_id_configured()
        billing_ids = await _async_discover_billing_ids(
            self.hass,
            token=result.access_token,
            encrypted_person_id=encrypted_person_id,
            account_id=account_id,
            account_key=account_key,
            token_expires_at=result.expires_at,
        )
        data: dict[str, Any] = {
            CONF_AUTH_MODE: AUTH_MODE_CREDENTIAL,
            CONF_ACCOUNT_ID: account_id,
            CONF_ACCOUNT_KEY: account_key,
            CONF_ENCRYPTED_PERSON_ID: encrypted_person_id,
            CONF_BEARER_TOKEN: result.access_token,
            CONF_EMAIL: email,
            CONF_PASSWORD_REJECTED: False,
            CONF_PASSWORD_MFA_REQUIRED: False,
            **billing_ids,
        }
        if result.refresh_credential:
            data[CONF_REFRESH_CREDENTIAL] = result.refresh_credential
        if password is not None:
            # No SMS code was needed (an account without MFA): keep the password
            # so the entry renews unattended, as before SMS sign-in existed.
            data[CONF_PASSWORD] = password
            clear_shared_password_mfa_required(self.hass, email)
        elif result.device_key:
            data[CONF_DEVICE_KEY] = result.device_key
        if result.expires_at is not None:
            data[CONF_TOKEN_EXPIRES_AT] = result.expires_at.isoformat()

        return self.async_create_entry(title=pge_display_name(account_id), data=data)

    async def _async_finish_reauth(
        self, email: str, result: portal_auth.PortalAuthResult, *, password: str | None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        update_data = await _async_prepare_credential_update(
            self.hass, entry, email=email, result=result, password=password
        )
        if isinstance(update_data, str):
            return self._credential_form(reauth=True, error=update_data)
        self.hass.config_entries.async_update_entry(entry, data=update_data)
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason="reauth_successful")


class OptionalNumberSelector(NumberSelector):
    """Number selector that treats blank/None as unset (returns None).

    Bare ``NumberSelector`` raises ``expected float`` for empty OptionsFlow
    boxes. Sync settings had four optional TOD rate fields that blocked Submit
    whenever those boxes were left blank (the common case).
    """

    def __call__(self, data: Any) -> float | None:
        if data is None:
            return None
        if isinstance(data, str) and not data.strip():
            return None
        return super().__call__(data)


def _clean_tod_rate(raw: Any) -> float | None:
    """Coerce an optional TOD rate override; empty/unset/None → None."""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
        try:
            raw = float(raw)
        except ValueError:
            return None
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    return None


def _optional_tod_rate_selector() -> OptionalNumberSelector:
    """TOD rate override number box; blank keeps the bundled catalog rate."""
    return OptionalNumberSelector(
        NumberSelectorConfig(
            min=0.01,
            max=10.0,
            step="any",
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="USD/kWh",
        )
    )


def _optional_tod_rate_schema_item(entry: config_entries.ConfigEntry, key: str) -> tuple[Any, OptionalNumberSelector]:
    """Optional USD/kWh override. Omit ``default=None`` so HA still renders the box."""
    current = _clean_tod_rate(get_entry_option(entry, key, None))
    selector = _optional_tod_rate_selector()
    if current is not None:
        return vol.Optional(key, default=current), selector
    return vol.Optional(key), selector


def _api_host_field(entry: config_entries.ConfigEntry) -> dict[Any, Any]:
    """Optional API origin. Omit the default when unset so a blank box stays blank.

    A stored value that ``parse_host_override`` rejects (a foreign host kept
    from before fork issue 8, or a malformed one) is not prefilled: setup
    already ignores it, and prefilling it would make saving fail until the
    user cleared the box.
    """
    current = get_entry_option(entry, CONF_API_HOST, None)
    selector = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
    try:
        valid = parse_host_override(current) if isinstance(current, str) else None
    except HostOverrideError:
        valid = None
    if valid:
        return {vol.Optional(CONF_API_HOST, default=current.strip()): selector}
    return {vol.Optional(CONF_API_HOST): selector}


def _options_schema(entry: config_entries.ConfigEntry) -> vol.Schema:
    history_mode = get_entry_option(entry, CONF_HISTORY_MODE, DEFAULT_HISTORY_MODE)
    history_mode_value = history_mode.value if isinstance(history_mode, HistoryMode) else str(history_mode)
    polling_value, polling_unit = resolve_polling_interval_form_defaults(entry)
    return vol.Schema(
        {
            vol.Required(
                CONF_POLLING_INTERVAL,
                default=polling_value,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=365,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_POLLING_INTERVAL_UNIT,
                default=polling_unit,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=PollingIntervalUnit.MINUTES.value, label="minutes"),
                        SelectOptionDict(value=PollingIntervalUnit.HOURS.value, label="hours"),
                        SelectOptionDict(value=PollingIntervalUnit.DAYS.value, label="days"),
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_SYNC_LOCAL_TIME,
                default=resolve_sync_local_time(entry),
            ): TimeSelector(),
            vol.Required(
                CONF_CORRECTION_WINDOW,
                default=int(get_entry_option(entry, CONF_CORRECTION_WINDOW, DEFAULT_CORRECTION_WINDOW)),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_CORRECTION_WINDOW,
                    max=MAX_CORRECTION_WINDOW,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="days",
                )
            ),
            vol.Required(
                CONF_HISTORY_MODE,
                default=history_mode_value,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=HistoryMode.FULL.value, label="Full history"),
                        SelectOptionDict(value=HistoryMode.START_DATE.value, label="From start date"),
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_HISTORY_START_DATE,
                default=get_entry_option(entry, CONF_HISTORY_START_DATE, DEFAULT_HISTORY_FLOOR_ISO)
                or DEFAULT_HISTORY_FLOOR_ISO,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.DATE)),
            vol.Required(
                CONF_HOURLY_BACKFILL_DAYS,
                default=int(get_entry_option(entry, CONF_HOURLY_BACKFILL_DAYS, DEFAULT_HOURLY_BACKFILL_DAYS)),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=3650,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="days",
                )
            ),
            vol.Required(
                CONF_AUTO_BACKFILL,
                default=bool(get_entry_option(entry, CONF_AUTO_BACKFILL, DEFAULT_AUTO_BACKFILL)),
            ): BooleanSelector(),
            vol.Required(
                CONF_INCLUDE_COST,
                default=bool(get_entry_option(entry, CONF_INCLUDE_COST, DEFAULT_INCLUDE_COST)),
            ): BooleanSelector(),
            vol.Required(
                CONF_INCLUDE_DIAGNOSTICS,
                default=bool(get_entry_option(entry, CONF_INCLUDE_DIAGNOSTICS, DEFAULT_INCLUDE_DIAGNOSTICS)),
            ): BooleanSelector(),
            vol.Required(
                CONF_CAPTURE_GRAPHQL_DIAGNOSTICS,
                default=bool(
                    get_entry_option(
                        entry,
                        CONF_CAPTURE_GRAPHQL_DIAGNOSTICS,
                        DEFAULT_CAPTURE_GRAPHQL_DIAGNOSTICS,
                    )
                ),
            ): BooleanSelector(),
            vol.Required(
                CONF_INCLUDE_BILLING,
                default=bool(get_entry_option(entry, CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING)),
            ): BooleanSelector(),
            vol.Required(
                CONF_DOWNLOAD_BILL_PDFS,
                default=bool(get_entry_option(entry, CONF_DOWNLOAD_BILL_PDFS, DEFAULT_DOWNLOAD_BILL_PDFS)),
            ): BooleanSelector(),
            vol.Required(
                CONF_BILL_PDF_FORM,
                default=str(get_entry_option(entry, CONF_BILL_PDF_FORM, DEFAULT_BILL_PDF_FORM)),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value="detailed", label="Detailed"),
                        SelectOptionDict(value="simplified", label="Simplified"),
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_BILL_PDF_RETENTION,
                default=str(get_entry_option(entry, CONF_BILL_PDF_RETENTION, DEFAULT_BILL_PDF_RETENTION)),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value="latest", label="Latest statement only"),
                        SelectOptionDict(value="all_imported", label="All imported bills"),
                        SelectOptionDict(value="rolling_n", label="Rolling count"),
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_BILL_PDF_ROLLING_COUNT,
                default=int(get_entry_option(entry, CONF_BILL_PDF_ROLLING_COUNT, DEFAULT_BILL_PDF_ROLLING_COUNT)),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=120,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            **_api_host_field(entry),
            vol.Required(
                CONF_BACKFILL_CONCURRENCY,
                default=int(get_entry_option(entry, CONF_BACKFILL_CONCURRENCY, DEFAULT_BACKFILL_CONCURRENCY)),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=MAX_BACKFILL_CONCURRENCY,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            # Optional Time of Day manual rate overrides. Blank = the bundled
            # rate catalog shipped with the release (never a hidden 10¢ Basic
            # default). Omit default=None so HA still renders empty number boxes.
            **dict(
                [
                    _optional_tod_rate_schema_item(entry, CONF_TOD_RATE_OFF_PEAK),
                    _optional_tod_rate_schema_item(entry, CONF_TOD_RATE_MID_PEAK),
                    _optional_tod_rate_schema_item(entry, CONF_TOD_RATE_ON_PEAK),
                    _optional_tod_rate_schema_item(entry, CONF_TOD_RATE_BASIC_SERVICE),
                ]
            ),
        }
    )


def _panel_options_schema(settings: PanelSettings) -> vol.Schema:
    """Build the Panel settings form schema from current Store values."""
    return vol.Schema(
        {
            vol.Required(CONF_SHOW_SIDEBAR, default=settings.show_sidebar): BooleanSelector(),
            vol.Required(
                CONF_SIDEBAR_TITLE,
                default=settings.sidebar_title,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required(
                CONF_SIDEBAR_ICON,
                default=settings.sidebar_icon,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required(CONF_REQUIRE_ADMIN, default=settings.require_admin): BooleanSelector(),
            vol.Required(
                CONF_DEFAULT_SECTION,
                default=settings.default_section,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=value, label=PANEL_SECTION_LABELS[value])
                        for value in PANEL_DEFAULT_SECTIONS
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }
    )


class PGEOptionsFlow(config_entries.OptionsFlow):
    """Configure sync settings and optionally update credentials."""

    def __init__(self) -> None:
        self._sign_in = _InteractiveSignIn()

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=["settings", "panel", "credentials", "manual_sync"],
        )

    async def async_step_panel(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Integration-wide panel chrome (domain Store; does not touch entry options)."""
        errors: dict[str, str] = {}
        previous = await async_load_panel_settings(self.hass)

        if user_input is not None:
            try:
                candidate = normalize_panel_settings(user_input, strict=True)
            except PanelSettingsValidationError as err:
                errors.update(err.errors)
            else:
                try:
                    await async_save_panel_settings(self.hass, candidate)
                    await async_apply_panel(self.hass, candidate)
                except Exception:
                    _LOGGER.exception("Failed to update PGE panel settings")
                    try:
                        await async_save_panel_settings(self.hass, previous)
                        await async_apply_panel(self.hass, previous)
                    except Exception:
                        _LOGGER.exception("Failed to restore previous PGE panel settings")
                    errors["base"] = "panel_update_failed"
                else:
                    return self.async_abort(reason="panel_updated")

        if user_input is not None and errors:
            current = normalize_panel_settings(
                {**previous.as_dict(), **user_input},
                strict=False,
            )
        else:
            current = previous

        return self.async_show_form(
            step_id="panel",
            data_schema=_panel_options_schema(current),
            errors=errors,
        )

    async def async_step_manual_sync(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # Imported here only to break package↔config_flow import cycles at module load.
        import custom_components.pge_energy as pge_pkg

        from .coordinator import loaded_coordinator

        entry = self.config_entry
        # The options flow can open for an entry that is not loaded: only a
        # loaded entry's coordinator is live.
        coordinator = loaded_coordinator(self.hass, entry.entry_id)
        path = None
        if coordinator is not None:
            path = pge_pkg.async_device_progress_path(self.hass, entry.entry_id, coordinator.account_key)
        link = f"[View progress]({path})" if path else "Open the PGE device page to view progress."

        if coordinator is not None and coordinator.sync_job_in_progress:
            snap = coordinator.sync_progress
            return self.async_abort(
                reason="sync_busy",
                description_placeholders={
                    "status": snap.status,
                    "detail": snap.message or snap.status,
                    "link": link,
                },
            )

        errors: dict[str, str] = {}
        if user_input is not None:
            action = str(user_input[CONF_MANUAL_SYNC_ACTION])
            if action == MANUAL_SYNC_ACTION_REFRESH:
                err = await pge_pkg.async_start_manual_refresh(self.hass, entry.entry_id)
            elif action == MANUAL_SYNC_ACTION_BACKFILL:
                err = await pge_pkg.async_start_history_backfill(self.hass, entry.entry_id)
            else:
                err = "unknown"
            if err == "busy":
                errors["base"] = "sync_busy"
            elif err:
                errors["base"] = "sync_start_failed"
            else:
                # Abort (do not create_entry) so OptionsFlow does not reload the entry
                # and cancel the background sync job.
                return self.async_abort(
                    reason="sync_started",
                    description_placeholders={"link": link},
                )

        return self.async_show_form(
            step_id="manual_sync",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_MANUAL_SYNC_ACTION,
                        default=MANUAL_SYNC_ACTION_REFRESH,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=MANUAL_SYNC_ACTION_REFRESH,
                                    label="Refresh now",
                                ),
                                SelectOptionDict(
                                    value=MANUAL_SYNC_ACTION_BACKFILL,
                                    label="Backfill missing history",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"link": link},
        )

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            mode = str(user_input[CONF_HISTORY_MODE])
            start_date = user_input.get(CONF_HISTORY_START_DATE)
            if mode == HistoryMode.START_DATE.value:
                if not start_date:
                    errors["base"] = "history_start_required"
                else:
                    try:
                        datetime.fromisoformat(str(start_date))
                    except ValueError:
                        errors["base"] = "invalid_history_start"
            api_host: str | None = None
            if not errors:
                try:
                    api_host = parse_host_override(user_input.get(CONF_API_HOST))
                except HostOverrideError:
                    errors["base"] = "api_host_invalid"
            if not errors:
                unit = str(user_input[CONF_POLLING_INTERVAL_UNIT])
                # Validate conversion (also clamps to MIN_POLLING_INTERVAL minutes).
                polling_interval_to_minutes(user_input[CONF_POLLING_INTERVAL], unit)
                sync_raw = str(user_input.get(CONF_SYNC_LOCAL_TIME, DEFAULT_SYNC_LOCAL_TIME))
                sync_hour, sync_minute = parse_sync_local_time(sync_raw)
                options = {
                    CONF_POLLING_INTERVAL: int(user_input[CONF_POLLING_INTERVAL]),
                    CONF_POLLING_INTERVAL_UNIT: unit,
                    CONF_SYNC_LOCAL_TIME: f"{sync_hour:02d}:{sync_minute:02d}:00",
                    CONF_CORRECTION_WINDOW: int(user_input[CONF_CORRECTION_WINDOW]),
                    CONF_HISTORY_MODE: mode,
                    CONF_HISTORY_START_DATE: str(start_date) if start_date else None,
                    CONF_HOURLY_BACKFILL_DAYS: int(user_input[CONF_HOURLY_BACKFILL_DAYS]),
                    CONF_AUTO_BACKFILL: bool(user_input[CONF_AUTO_BACKFILL]),
                    CONF_INCLUDE_COST: bool(user_input[CONF_INCLUDE_COST]),
                    CONF_INCLUDE_DIAGNOSTICS: bool(user_input[CONF_INCLUDE_DIAGNOSTICS]),
                    CONF_CAPTURE_GRAPHQL_DIAGNOSTICS: bool(
                        user_input.get(
                            CONF_CAPTURE_GRAPHQL_DIAGNOSTICS,
                            DEFAULT_CAPTURE_GRAPHQL_DIAGNOSTICS,
                        )
                    ),
                    CONF_INCLUDE_BILLING: bool(user_input.get(CONF_INCLUDE_BILLING, DEFAULT_INCLUDE_BILLING)),
                    CONF_DOWNLOAD_BILL_PDFS: bool(user_input.get(CONF_DOWNLOAD_BILL_PDFS, DEFAULT_DOWNLOAD_BILL_PDFS)),
                    CONF_BILL_PDF_FORM: str(user_input.get(CONF_BILL_PDF_FORM, DEFAULT_BILL_PDF_FORM)),
                    CONF_BILL_PDF_RETENTION: str(user_input.get(CONF_BILL_PDF_RETENTION, DEFAULT_BILL_PDF_RETENTION)),
                    CONF_BILL_PDF_ROLLING_COUNT: int(
                        user_input.get(CONF_BILL_PDF_ROLLING_COUNT, DEFAULT_BILL_PDF_ROLLING_COUNT)
                    ),
                    CONF_API_HOST: api_host,
                    CONF_BACKFILL_CONCURRENCY: int(user_input[CONF_BACKFILL_CONCURRENCY]),
                    CONF_TOD_RATE_OFF_PEAK: _clean_tod_rate(user_input.get(CONF_TOD_RATE_OFF_PEAK)),
                    CONF_TOD_RATE_MID_PEAK: _clean_tod_rate(user_input.get(CONF_TOD_RATE_MID_PEAK)),
                    CONF_TOD_RATE_ON_PEAK: _clean_tod_rate(user_input.get(CONF_TOD_RATE_ON_PEAK)),
                    CONF_TOD_RATE_BASIC_SERVICE: _clean_tod_rate(user_input.get(CONF_TOD_RATE_BASIC_SERVICE)),
                }
                return self.async_create_entry(title="", data=options)

        return self.async_show_form(
            step_id="settings",
            data_schema=_options_schema(self.config_entry),
            errors=errors,
        )

    async def async_step_credentials(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._credentials_form()

        email = user_input[CONF_EMAIL]
        result = await self._sign_in.async_login(email=email, password=user_input[CONF_PASSWORD])
        if result is None:
            return await self.async_step_sms_code()
        if isinstance(result, str):
            return self._credentials_form(error=result)
        return await self._async_finish_credentials(email, result, password=user_input[CONF_PASSWORD])

    async def async_step_sms_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        pending = self._sign_in.pending
        result = await self._sign_in.async_submit_code(user_input)
        if self._sign_in.pending is not None:
            return self.async_show_form(
                step_id="sms_code",
                data_schema=_SMS_CODE_SCHEMA,
                errors=_form_errors(result if isinstance(result, str) else None),
            )
        if pending is None:
            return self._credentials_form(error="sms_code_expired")
        if result is None or isinstance(result, str):
            return self._credentials_form(error=result)
        return await self._async_finish_credentials(pending.email, result, password=None)

    async def _async_finish_credentials(
        self, email: str, result: portal_auth.PortalAuthResult, *, password: str | None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        update_data = await _async_prepare_credential_update(
            self.hass, entry, email=email, result=result, password=password
        )
        if isinstance(update_data, str):
            return self._credentials_form(error=update_data)

        account_id = str(entry.data.get(CONF_ACCOUNT_ID, ""))
        self.hass.config_entries.async_update_entry(entry, data=update_data, title=pge_display_name(account_id))
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason="credentials_updated")

    def _credentials_form(self, *, error: str | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        account_id = str(entry.data.get(CONF_ACCOUNT_ID, ""))
        email_default = str(entry.data.get(CONF_EMAIL) or "")
        password_default = str(entry.data.get(CONF_PASSWORD) or "")
        if password_default:
            password_status = "Password is saved and pre-filled below (masked). Use the eye icon to reveal or edit it."
            # Prefill stored password so the field shows dots and the reveal
            # control can show the saved value when toggled.
            password_field = vol.Required(CONF_PASSWORD, default=password_default)
        else:
            password_status = (
                "No password is saved for this entry. If PGE texts you a sign-in code, "
                "the password is not saved; otherwise it is saved and pre-filled next time."
            )
            password_field = vol.Required(CONF_PASSWORD)
        return self.async_show_form(
            step_id="credentials",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT_ID, default=account_id): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT, read_only=True)
                    ),
                    vol.Required(CONF_EMAIL, default=email_default): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL)
                    ),
                    password_field: _PASSWORD_SELECTOR,
                }
            ),
            description_placeholders={"account_id": account_id, "password_status": password_status},
            errors=_form_errors(error),
        )
