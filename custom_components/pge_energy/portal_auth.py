"""PGE portal email/password authentication (Cognito + Apigee hybrid).

Protocol derived from public portal assets and capped live capture.
Do not invent request fields beyond that discovery.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp

from .api_host import (
    MAX_AUTH_ATTEMPTS,
    ApiHostResolver,
    FailureClass,
    classify_http,
    get_resolver,
    graphql_url,
    host_detail,
    is_redirect,
    redirect_failure,
    token_exchange_url,
)
from .billing_api import _parse_retry_after, account_detail_list_params
from .const import (
    COGNITO_RATE_LIMIT_DEFAULT_SECONDS,
    COGNITO_RATE_LIMIT_LOCKOUT_SECONDS,
    PGE_PORTAL_ORIGIN,
    PGE_PORTAL_REFERER,
)
from .exceptions import (
    RATE_LIMIT_COGNITO,
    RATE_LIMIT_PGE_API,
    PGEAuthenticationError,
    PGECaptchaUnsupportedError,
    PGEConnectionError,
    PGEMfaUnsupportedError,
    PGEPasswordMfaRequiredError,
    PGEPasswordRejectedError,
    PGERateLimitError,
    PGERefreshRejectedError,
)

if TYPE_CHECKING:
    from pycognito.aws_srp import AWSSRP  # type: ignore[import-untyped]

_LOGGER = logging.getLogger(__name__)

# Observed production Cognito config from the portal app bundle (2026-07-23).
COGNITO_REGION = "us-west-2"
COGNITO_CLIENT_ID = "4q9nbgmi0gcks5t7d6fkhubfnm"
COGNITO_USER_POOL_ID = "us-west-2_rnEzd20tN"
COGNITO_URL = f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/"
COGNITO_AUTH_FLOW = "USER_PASSWORD_AUTH"
COGNITO_SRP_FLOW = "USER_SRP_AUTH"
COGNITO_REFRESH_FLOW = "REFRESH_TOKEN_AUTH"
_AUTH_TIMEOUT = aiohttp.ClientTimeout(total=45)
_SMS_MFA = "SMS_MFA"
_MFA_UNSUPPORTED = "PGE account requires an unsupported MFA challenge"

# Cap password InitiateAuth calls to avoid account lockout on credential rejects.
# Only a connection that could not be opened (DNS, refused, TLS, connect
# timeout) is retried, with exponential backoff: the password never left, so
# it cannot count against Cognito's password-attempt limit (fork issue 130).
MAX_LOGIN_ATTEMPTS = 2
_MAX_CONNECTION_RETRIES = 5

# Cognito challenges that must not be mistaken for a password refusal.
_MFA_CHALLENGE_NAMES = frozenset(
    {
        _SMS_MFA,
        "SMS_OTP",
        "EMAIL_MFA",
        "EMAIL_OTP",
        "SOFTWARE_TOKEN_MFA",
        "SELECT_MFA_TYPE",
        "MFA_SETUP",
    }
)

_GET_ACCOUNT_INFO = """
query getAccountInfo($params: GetAccountInfoParams) {
  getAccountInfo(params: $params) {
    encryptedPersonId
    accountMeta {
      totalAccounts
      hasInactiveAccounts
    }
    groups {
      groupId
      numberOfAccounts
      isDefault
      defaultAccount {
        accountNumber
        encryptedAccountNumber
        encryptedPersonId
      }
    }
  }
}
"""

# Minimal getAccountDetailList for account discovery. The full billing document
# (billInfo/autoPay/premise/temperature) is overfetch on the auth path and would
# pull billing data on every login/renewal. Keep the field selection one-line:
# multiline selections have been observed to trip Apigee/WAF 403s.
_GET_ACCOUNT_DETAIL_LIST_MINIMAL = """
query getAccountDetailList($params: AccountDetailListParams!) {
  getAccountDetailList(params: $params) { totalCount accounts { accountNumber encryptedPersonId } }
}
"""


@dataclass(frozen=True, slots=True)
class PortalAuthResult:
    access_token: str = field(repr=False)
    encrypted_person_id: str | None = field(repr=False)
    account_ids: list[str] = field(repr=False)
    expires_at: datetime | None
    refresh_credential: str | None = field(repr=False)
    # True when the stored password was definitely rejected and this token came
    # from the refresh credential instead. The caller must stop sending it.
    password_rejected: bool = False
    device_key: str | None = field(default=None, repr=False)


class DeviceConfirmationError(PGEAuthenticationError):
    """Cognito issued device-bound credentials but HA could not confirm the device."""


class SmsMfaRequiredError(PGEMfaUnsupportedError):
    """A password sign-in can continue with an SMS code supplied by the user."""

    __slots__ = ("_session", "_username")

    def __init__(self, *, username: str, session: str) -> None:
        super().__init__("PGE sign-in requires an SMS verification code")
        self._username = username
        self._session = session


class InvalidSmsCodeError(PGEAuthenticationError):
    """Cognito rejected the supplied verification code."""


class ExpiredSmsCodeError(PGEAuthenticationError):
    """The code or its Cognito challenge session can no longer be used."""


def classify_challenge(payload: dict[str, Any]) -> None:
    """Fail-closed challenge detection from observed + generic signals.

    Only an interactive Cognito password sign-in can handle SMS_MFA directly.
    Other callers reject challenge names, the Amplify MFA_REQUIRED status,
    and generic boolean-ish challenge flags.
    """
    challenge_name = payload.get("ChallengeName") or payload.get("challengeName")
    if isinstance(challenge_name, str) and challenge_name in _MFA_CHALLENGE_NAMES:
        raise PGEMfaUnsupportedError(_MFA_UNSUPPORTED)

    status = payload.get("status")
    if status == "MFA_REQUIRED":
        raise PGEMfaUnsupportedError(_MFA_UNSUPPORTED)

    for key, value in payload.items():
        key_l = str(key).lower()
        truthy = value in (True, "true", 1, "1", "yes")
        if not truthy:
            continue
        if any(token in key_l for token in ("mfa", "otp", "twofactor", "2fa")):
            raise PGEMfaUnsupportedError(_MFA_UNSUPPORTED)
        if any(token in key_l for token in ("captcha", "recaptcha")):
            raise PGECaptchaUnsupportedError("PGE login requires CAPTCHA/device challenge; unsupported")


def _cognito_headers(target: str) -> dict[str, str]:
    return {
        "Content-Type": "application/x-amz-json-1.1",
        "X-Amz-Target": target,
    }


def _parse_expires_at(raw: Any) -> datetime | None:
    if raw is None:
        return None
    try:
        # Observed Apigee field expires_at is unix seconds.
        return datetime.fromtimestamp(int(raw), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class _CognitoServerError(PGEConnectionError):
    """Cognito answered with a server failure (HTTP 5xx or ``InternalErrorException``).

    An outage, not a refusal: the password was not judged, and the refresh
    credential would meet the same outage (fork issue 102). Not retried,
    because the request reached Cognito.
    """


class _NotSentError(PGEConnectionError):
    """The connection to the host could not be opened, so nothing was sent.

    DNS failure, connection refused, TLS handshake failure or a connect
    timeout. The only failure the Cognito password step retries: a timeout or
    a dropped connection after the request went out may have reached Cognito,
    and an answer of any status is an answer (fork issue 130).
    """


class _CognitoForbiddenError(PGEConnectionError):
    """Cognito, or a firewall in front of it, answered HTTP 403 (fork issue 125).

    Read by status, whatever the body: an AWS WAF block (Cognito's
    ``ForbiddenException`` or a text page), not a judgment on the password. So
    it opens no reauth and is no password reject. Not retried in the same
    login, and the refresh credential is not tried either: both would go to
    the same firewall.
    """


def _refresh_refusal_category(message: str) -> str:
    """Return only fixed labels. Cognito error text may contain account or device identifiers."""
    text = message.casefold()
    if "device" in text:
        return "device"
    if "secret_hash" in text or "secret hash" in text:
        return "client_secret"
    if "revoked" in text:
        return "revoked"
    if "expired" in text:
        return "expired"
    if "invalid refresh token" in text:
        return "invalid_refresh"
    return "other"


def _classify_cognito_error(
    payload: dict[str, Any], *, auth_flow: str, status: int | None = None, responding_to_sms: bool = False
) -> None:
    """Map observed Cognito error/challenge payloads to typed exceptions.

    Cognito reuses error types across password, refresh and challenge requests.
    Only the initial password request can raise ``PGEPasswordRejectedError``.
    """
    classify_challenge(payload)

    err_type = str(payload.get("__type") or payload.get("code") or "")
    message = str(payload.get("message") or payload.get("Message") or "")
    combined = f"{err_type} {message}".lower()
    password_flow = auth_flow in (COGNITO_AUTH_FLOW, COGNITO_SRP_FLOW) and not responding_to_sms
    # The password error is used only when Cognito definitely refused the password.
    rejected = PGEPasswordRejectedError if password_flow else PGEAuthenticationError

    if responding_to_sms:
        error_name = err_type.rsplit("#", 1)[-1]
        if error_name == "CodeMismatchException":
            raise InvalidSmsCodeError("PGE SMS verification code is incorrect")
        message_l = message.lower()
        if error_name == "ExpiredCodeException" or (
            error_name in {"NotAuthorizedException", "InvalidParameterException"}
            and ("invalid session" in message_l or ("session" in message_l and "expired" in message_l))
        ):
            raise ExpiredSmsCodeError("PGE SMS code or sign-in session expired")
    if "captcha" in combined or "recaptcha" in combined:
        raise PGECaptchaUnsupportedError("PGE login requires CAPTCHA/device challenge; unsupported")
    if "passwordresetrequired" in combined:
        raise rejected("PGE password reset required")
    # A pre-authentication hook that locks the account runs regardless of the
    # password, so it is not proof that the password is wrong.
    if "userlambda" in combined and "lock" in combined:
        raise PGEAuthenticationError("PGE account appears locked")
    # Must run before NotAuthorizedException — lockout uses that __type with this message.
    if "password attempts exceeded" in combined:
        raise PGERateLimitError(
            "PGE identity provider locked password attempts",
            retry_after=COGNITO_RATE_LIMIT_LOCKOUT_SECONDS,
            service=RATE_LIMIT_COGNITO,
        )
    if "toomanyrequests" in combined or "limitexceeded" in combined:
        raise PGERateLimitError(
            "PGE identity provider rate-limited the login",
            retry_after=COGNITO_RATE_LIMIT_DEFAULT_SECONDS,
            service=RATE_LIMIT_COGNITO,
        )
    if (status is not None and status >= 500) or "internalerror" in err_type.lower():
        raise _CognitoServerError(host_detail(f"PGE Cognito login failed (HTTP {status})", COGNITO_URL))
    if "usernotfound" in combined:
        raise rejected("PGE login rejected (incorrect username or password)")
    if "notauthorized" in combined:
        if auth_flow == COGNITO_REFRESH_FLOW:
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "PGE auth trace: refresh refused http=%s category=%s",
                    status,
                    _refresh_refusal_category(message),
                )
            raise PGERefreshRejectedError("PGE refresh credential rejected")
        if responding_to_sms:
            raise PGEAuthenticationError("PGE SMS verification not authorized")
        if "incorrect username or password" in combined:
            raise rejected("PGE login rejected (incorrect username or password)")
        # NotAuthorizedException also covers a disabled user and a sign-in
        # blocked by Cognito's risk checks. Neither proves the password wrong.
        if "disabled" in combined:
            raise PGEAuthenticationError("PGE account appears disabled")
        raise PGEAuthenticationError("PGE login not authorized")


# Answers whose meaning does not depend on the body. A 429 from either
# service and a Cognito 403 are read by status before these (fork issues 113
# and 125); Apigee adds 403.
_BODY_OPTIONAL = frozenset({401})
_APIGEE_BODY_OPTIONAL = frozenset({401, 403})


async def _post_json(
    session: aiohttp.ClientSession,
    url: str,
    *,
    headers: dict[str, str],
    body: dict[str, Any] | None,
    apigee: bool = False,
) -> tuple[int, dict[str, Any]]:
    """POST and return the status and the JSON object.

    A non-JSON answer is a connection error, except a 401, and for an Apigee
    call (``apigee=True``) also a 403: those are returned with an empty
    payload when the body is not JSON. Whatever the body, a 429 raises
    ``PGERateLimitError`` here, so no caller fails over on it or retries it,
    a Cognito 403 (``apigee=False``) raises ``_CognitoForbiddenError``, and a
    Cognito answer of 500 or more raises ``_CognitoServerError`` (fork issue
    130). A connection that could not be opened raises ``_NotSentError``.
    """
    body_optional = _APIGEE_BODY_OPTIONAL if apigee else _BODY_OPTIONAL
    try:
        # Never follow a redirect: aiohttp would resend the body and the
        # ``idp_access_token`` header to whatever host ``Location`` names.
        request_kwargs: dict[str, Any] = {"headers": headers, "allow_redirects": False}
        if body is not None:
            request_kwargs["json"] = body
        async with session.post(url, **request_kwargs) as resp:
            if is_redirect(resp.status):
                raise redirect_failure(resp, url)
            if resp.status == 429:
                delay = _parse_retry_after(resp.headers.get("Retry-After"))
                service = RATE_LIMIT_PGE_API if apigee else RATE_LIMIT_COGNITO
                label = service if apigee else f"PGE {service}"
                raise PGERateLimitError(
                    host_detail(f"{label} rate-limited the login (HTTP 429, retry after {delay:.0f}s)", url),
                    retry_after=delay,
                    service=service,
                )
            if resp.status == 403 and not apigee:
                raise _CognitoForbiddenError(host_detail("PGE Cognito refused the login (HTTP 403)", url))
            if resp.status >= 500 and not apigee:
                # An outage, whatever the body (a JSON InternalErrorException or
                # a text page from a proxy). Apigee callers fail over on a 5xx.
                raise _CognitoServerError(host_detail(f"PGE Cognito login failed (HTTP {resp.status})", url))
            if resp.status in body_optional:
                # Return the body so Cognito can still map MFA, CAPTCHA, and lockout.
                try:
                    payload = await resp.json(content_type=None)
                except Exception:  # noqa: BLE001
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                return resp.status, payload
            try:
                payload = await resp.json(content_type=None)
            except Exception as exc:  # noqa: BLE001
                await resp.text()
                raise PGEConnectionError(host_detail(f"Non-JSON auth response (HTTP {resp.status})", url)) from exc
            if not isinstance(payload, dict):
                raise PGEConnectionError(f"Unexpected auth JSON type ({type(payload).__name__})")
            return resp.status, payload
    except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as exc:
        # Before TimeoutError: a connect timeout is one of its subclasses.
        raise _NotSentError(host_detail(f"PGE auth connection error ({type(exc).__name__})", url)) from exc
    except TimeoutError as exc:
        raise PGEConnectionError(host_detail("PGE auth request timed out", url)) from exc
    except aiohttp.ClientError as exc:
        raise PGEConnectionError(host_detail(f"PGE auth connection error ({type(exc).__name__})", url)) from exc


def _sms_username(parameters: object, sign_in_username: str) -> str:
    """Prefer the user pool identifier over the sign-in alias, as Amplify does."""
    if isinstance(parameters, dict):
        for key in ("USERNAME", "USER_ID_FOR_SRP"):
            value = parameters.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return sign_in_username


async def _cognito_initiate_auth(
    session: aiohttp.ClientSession,
    *,
    auth_flow: str,
    auth_parameters: dict[str, str],
    allow_sms_mfa: bool = False,
    srp: AWSSRP | None = None,
) -> dict[str, Any]:
    status, payload = await _post_json(
        session,
        COGNITO_URL,
        headers=_cognito_headers("AWSCognitoIdentityProviderService.InitiateAuth"),
        body={
            "AuthFlow": auth_flow,
            "ClientId": COGNITO_CLIENT_ID,
            "AuthParameters": auth_parameters,
        },
    )
    sign_in_username = auth_parameters.get("USERNAME")
    if srp is not None and status == 200:
        if payload.get("ChallengeName") != "PASSWORD_VERIFIER":
            _classify_cognito_error(payload, auth_flow=auth_flow, status=status)
            raise PGEAuthenticationError("PGE did not request the sign-in proof")
        answers = await asyncio.to_thread(_srp_answers, srp, payload.get("ChallengeParameters"))
        sign_in_username = answers["USERNAME"]
        body: dict[str, Any] = {
            "ChallengeName": "PASSWORD_VERIFIER",
            "ChallengeResponses": answers,
            "ClientId": COGNITO_CLIENT_ID,
        }
        if payload.get("Session"):
            body["Session"] = payload["Session"]
        status, payload = await _post_json(
            session,
            COGNITO_URL,
            headers=_cognito_headers("AWSCognitoIdentityProviderService.RespondToAuthChallenge"),
            body=body,
        )
    if (
        status == 200
        and allow_sms_mfa
        and auth_flow in (COGNITO_AUTH_FLOW, COGNITO_SRP_FLOW)
        and payload.get("ChallengeName") == _SMS_MFA
    ):
        challenge_session = payload.get("Session")
        if isinstance(challenge_session, str) and challenge_session.strip() and sign_in_username:
            raise SmsMfaRequiredError(
                username=_sms_username(payload.get("ChallengeParameters"), sign_in_username),
                session=challenge_session,
            )
    classify_challenge(payload)
    if status == 200 and isinstance(payload.get("AuthenticationResult"), dict):
        return payload["AuthenticationResult"]
    if status >= 400 or "__type" in payload or "ChallengeName" in payload:
        _classify_cognito_error(payload, auth_flow=auth_flow, status=status)
        challenge = payload.get("ChallengeName")
        if challenge == "NEW_PASSWORD_REQUIRED":
            if auth_flow in (COGNITO_AUTH_FLOW, COGNITO_SRP_FLOW):
                raise PGEPasswordRejectedError("PGE login requires a new password (unsupported)")
            raise PGEAuthenticationError("PGE login requires a new password (unsupported)")
        raise PGEAuthenticationError(f"PGE Cognito login failed (HTTP {status})")
    raise PGEAuthenticationError("PGE Cognito login returned no AuthenticationResult")


class _StayOnHostError(PGEConnectionError):
    """A PGE host answered, but with a refusal or an application error.

    Not a host failure: another host would give the same answer, so the
    caller neither marks the host failed nor fails over.
    """


async def _apigee_exchange_id_token(
    session: aiohttp.ClientSession,
    id_token: str,
    resolver: ApiHostResolver | None = None,
    *,
    exclude: set[str] | None = None,
    last_error: PGEConnectionError | None = None,
) -> tuple[str, datetime | None]:
    """Exchange the Cognito ID token for an Apigee bearer.

    ``exclude`` and ``last_error`` carry hosts that already failed in this
    login, and that failure, from an earlier round (account discovery).
    """
    resolver = resolver or get_resolver()
    exclude = set() if exclude is None else exclude
    for _attempt in range(MAX_AUTH_ATTEMPTS):
        try:
            origin = await resolver.acquire(session, exclude=exclude)
        except PGEConnectionError as exc:
            # No host left. The failure a host gave is more use than an empty sweep.
            if last_error is not None:
                raise last_error from exc
            raise
        url = token_exchange_url(origin)
        try:
            status, payload = await _post_json(
                session,
                url,
                headers={"idp_access_token": id_token},
                body=None,
                apigee=True,
            )
        except PGEConnectionError as exc:
            exclude.add(origin)
            resolver.mark_failure(origin, status=None)
            last_error = exc
            continue
        classify_challenge(payload)
        # _post_json returns a JSON body here, except on a 401 or a 403.
        kind = classify_http(status, content_type="application/json")
        if kind is FailureClass.AUTH:
            raise PGEAuthenticationError(host_detail("PGE auth rejected (HTTP 401)", url))
        if kind is FailureClass.FORBIDDEN:
            # A WAF or gateway refusal, not a refused credential and not a dead
            # host: stay on this host and never open reauth (fork issue 113).
            raise _StayOnHostError(host_detail("PGE Apigee token exchange refused (HTTP 403)", url))
        if status >= 500:
            # A JSON 5xx is the host failing, the same as a non-JSON one.
            exclude.add(origin)
            resolver.mark_failure(origin, status=status)
            last_error = PGEConnectionError(host_detail(f"PGE Apigee token exchange failed (HTTP {status})", url))
            continue
        if kind is FailureClass.APPLICATION:
            raise _StayOnHostError(host_detail(f"PGE Apigee token exchange failed (HTTP {status})", url))
        token = payload.get("access_token")
        if kind is not FailureClass.OK or not isinstance(token, str) or not token:
            raise PGEAuthenticationError(f"PGE Apigee token exchange failed (HTTP {status})")
        resolver.mark_success(origin, reason="token exchange succeeded")
        return token, _parse_expires_at(payload.get("expires_at"))
    raise last_error or PGEAuthenticationError("PGE Apigee token exchange failed")


def _discovery_status_error(status: int, what: str, url: str) -> PGEAuthenticationError | PGEConnectionError:
    """Error for a discovery answer of HTTP 400 or more (a 429 never gets here).

    Only a 401 says the bearer was refused. Any other status is PGE failing,
    so it is a connection error and never starts a reauth (fork issue 102).
    A 5xx is a host failure; a 403 or a JSON 4xx is an answer from a live
    host and keeps the login on it (fork issue 113).
    """
    if classify_http(status, content_type="application/json") is FailureClass.AUTH:
        return PGEAuthenticationError(f"{what} failed (HTTP {status})")
    if status >= 500:
        return PGEConnectionError(host_detail(f"{what} failed (HTTP {status})", url))
    return _StayOnHostError(host_detail(f"{what} failed (HTTP {status})", url))


def _account_number_last4(value: str) -> str:
    """Sanitized account fingerprint for diagnostics (never log full numbers)."""
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return "????"
    if len(digits) <= 4:
        return digits
    return digits[-4:]


def _merge_account_ids(*groups: list[str]) -> list[str]:
    """Union account numbers in encounter order (exact-string dedupe)."""
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for acct in group:
            if not isinstance(acct, str) or not acct or acct in seen:
                continue
            seen.add(acct)
            merged.append(acct)
    return merged


def _extract_accounts(account_info: dict[str, Any]) -> tuple[str | None, list[str]]:
    """Collect defaultAccount numbers from getAccountInfo groups.

    ``getAccountInfo`` only returns each group's defaultAccount — non-default
    accounts on the same login are invisible here (see getAccountDetailList).
    """
    person = account_info.get("encryptedPersonId")
    person_id = person if isinstance(person, str) and person else None
    account_ids: list[str] = []
    groups = account_info.get("groups") or []
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict):
                continue
            default = group.get("defaultAccount") or {}
            if not isinstance(default, dict):
                continue
            acct = default.get("accountNumber")
            if isinstance(acct, str) and acct and acct not in account_ids:
                account_ids.append(acct)
            enc_person = default.get("encryptedPersonId")
            if person_id is None and isinstance(enc_person, str) and enc_person:
                person_id = enc_person
    return person_id, account_ids


def _extract_detail_list_accounts(detail_list: dict[str, Any]) -> tuple[str | None, list[str]]:
    """Collect accountNumber values from getAccountDetailList.accounts[]."""
    person_id: str | None = None
    account_ids: list[str] = []
    accounts = detail_list.get("accounts") or []
    if not isinstance(accounts, list):
        return person_id, account_ids
    for row in accounts:
        if not isinstance(row, dict):
            continue
        acct = row.get("accountNumber")
        if isinstance(acct, str) and acct and acct not in account_ids:
            account_ids.append(acct)
        enc_person = row.get("encryptedPersonId")
        if person_id is None and isinstance(enc_person, str) and enc_person:
            person_id = enc_person
    return person_id, account_ids


def _total_accounts_from_meta(account_meta: dict[str, Any] | None) -> int | None:
    """accountMeta.totalAccounts as int; None when absent or non-numeric."""
    value = account_meta.get("totalAccounts") if isinstance(account_meta, dict) else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _log_discovery_summary(
    *,
    account_meta: dict[str, Any] | None,
    groups: list[Any] | None,
    default_ids: list[str],
    detail_ids: list[str] | None,
    merged_ids: list[str],
    detail_error: str | None,
) -> None:
    """Bounded sanitized discovery diagnostics (last-4 only; no ciphertexts)."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    meta = account_meta if isinstance(account_meta, dict) else {}
    group_rows = groups if isinstance(groups, list) else []
    group_summaries: list[str] = []
    for group in group_rows:
        if not isinstance(group, dict):
            continue
        n_declared = group.get("numberOfAccounts")
        default = group.get("defaultAccount") if isinstance(group.get("defaultAccount"), dict) else {}
        default_acct = default.get("accountNumber") if isinstance(default, dict) else None
        last4 = _account_number_last4(default_acct) if isinstance(default_acct, str) else "none"
        group_summaries.append(f"declared={n_declared!r}/default_last4={last4}")
    if detail_ids is not None:
        detail_last4 = [_account_number_last4(a) for a in detail_ids]
        detail_part = f"detail_count={len(detail_ids)} last4={detail_last4}"
    elif detail_error is None:
        detail_part = "detail_skipped=totalAccounts_covered_by_defaults"
    else:
        detail_part = f"detail_soft_fail={detail_error}"
    _LOGGER.debug(
        "PGE account discovery: totalAccounts=%r hasInactive=%r groups=%s defaults=%s %s merged=%s last4=%s",
        meta.get("totalAccounts"),
        meta.get("hasInactiveAccounts"),
        group_summaries or "[]",
        len(default_ids),
        detail_part,
        len(merged_ids),
        [_account_number_last4(a) for a in merged_ids],
    )


async def _enumerate_accounts_via_detail_list(
    session: aiohttp.ClientSession,
    access_token: str,
    *,
    headers: dict[str, str],
    origin: str | None = None,
) -> tuple[str | None, list[str]]:
    """Enumerate ACTIVE accounts via the portal account-switcher op."""
    body = {
        "operationName": "getAccountDetailList",
        "query": _GET_ACCOUNT_DETAIL_LIST_MINIMAL,
        "variables": {"params": account_detail_list_params()},
    }
    request_headers = {**headers, "Authorization": f"Bearer {access_token}"}
    url = graphql_url(origin)
    status, payload = await _post_json(session, url, headers=request_headers, body=body, apigee=True)
    classify_challenge(payload)
    if status >= 400:
        raise _discovery_status_error(status, "PGE account detail list", url)
    if payload.get("errors"):
        raise PGEAuthenticationError("PGE account detail list GraphQL errors")
    detail = (payload.get("data") or {}).get("getAccountDetailList")
    if not isinstance(detail, dict):
        raise PGEAuthenticationError("PGE account detail list returned no getAccountDetailList")
    return _extract_detail_list_accounts(detail)


async def _discover_accounts(
    session: aiohttp.ClientSession,
    access_token: str,
    origin: str | None = None,
) -> tuple[str | None, list[str]]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "aws_graphql_server": "graphql_server",
        "Content-Type": "application/json",
        "Origin": PGE_PORTAL_ORIGIN,
        "Referer": PGE_PORTAL_REFERER,
    }
    # Observed operation accepts GetAccountInfoParams; null params used by portal variants.
    body = {
        "operationName": "getAccountInfo",
        "query": _GET_ACCOUNT_INFO,
        "variables": {"params": None},
    }
    url = graphql_url(origin)
    status, payload = await _post_json(session, url, headers=headers, body=body, apigee=True)
    classify_challenge(payload)
    if status >= 400:
        # Never sent to another host here: the bearer came from ``origin``, and
        # a 401 from another host could read as a refused credential. A host
        # failure is retried by ``_exchange_and_discover`` with a new bearer.
        raise _discovery_status_error(status, "PGE account discovery", url)
    if payload.get("errors"):
        raise PGEAuthenticationError("PGE account discovery GraphQL errors")
    info = (payload.get("data") or {}).get("getAccountInfo")
    if not isinstance(info, dict):
        raise PGEAuthenticationError("PGE account discovery returned no getAccountInfo")
    person_id, default_ids = _extract_accounts(info)
    account_meta = info.get("accountMeta") if isinstance(info.get("accountMeta"), dict) else None
    total_accounts = _total_accounts_from_meta(account_meta)

    detail_ids: list[str] | None = None
    detail_error: str | None = None
    # Gate on accountMeta.totalAccounts: when the portal reports that the group defaults already
    # cover every account, skip the extra round-trip (common single-account case; tokens renew
    # often). Unknown totalAccounts stays conservative and still enumerates.
    if total_accounts is None or total_accounts > len(default_ids):
        try:
            detail_person, detail_ids = await _enumerate_accounts_via_detail_list(
                session, access_token, headers=headers, origin=origin
            )
            if person_id is None and detail_person:
                person_id = detail_person
        except (PGEMfaUnsupportedError, PGECaptchaUnsupportedError):
            raise  # MFA/CAPTCHA stay fail-closed; never soft-fail a challenge
        except Exception as exc:  # noqa: BLE001 - soft-fail; never regress single-account login
            detail_error = type(exc).__name__
            _LOGGER.debug(
                "PGE getAccountDetailList enumeration soft-failed; using getAccountInfo defaults only",
                exc_info=True,
            )

    merged = _merge_account_ids(default_ids, detail_ids or [])
    _log_discovery_summary(
        account_meta=account_meta,
        groups=info.get("groups") if isinstance(info.get("groups"), list) else None,
        default_ids=default_ids,
        detail_ids=detail_ids,
        merged_ids=merged,
        detail_error=detail_error,
    )
    return person_id, merged


async def _exchange_and_discover(
    session: aiohttp.ClientSession,
    id_token: str,
    resolver: ApiHostResolver,
) -> tuple[str, datetime | None, str | None, list[str]]:
    """Token exchange, then account discovery on the host that issued the bearer.

    A host failure in discovery (no answer, a redirect, a 5xx, a non-JSON
    body) marks that host failed and repeats the exchange on the next host,
    so the bearer is only ever sent to the host that issued it (fork issue
    113). A 401, 403, 429, or a JSON 4xx stays on the host and propagates.
    """
    exclude: set[str] = set()
    last_error: PGEConnectionError | None = None
    for _attempt in range(MAX_AUTH_ATTEMPTS):
        access_token, expires_at = await _apigee_exchange_id_token(
            session, id_token, resolver, exclude=exclude, last_error=last_error
        )
        origin = resolver.sticky
        try:
            person_id, account_ids = await _discover_accounts(session, access_token, origin)
        except _StayOnHostError:
            raise
        except PGEConnectionError as exc:
            if origin is None:
                raise
            exclude.add(origin)
            resolver.mark_failure(origin, status=None)
            last_error = exc
            continue
        return access_token, expires_at, person_id, account_ids
    raise last_error or PGEConnectionError("PGE account discovery failed")


def _start_srp(session: aiohttp.ClientSession, email: str, password: str) -> AWSSRP:
    """Run pycognito's CPU work and imports off the HA event loop."""
    from pycognito.aws_srp import AWSSRP

    # Only use the proof helpers. Supplying the transport prevents boto3 from
    # creating an AWS client and looking for AWS credentials on the host.
    return AWSSRP(email, password, COGNITO_USER_POOL_ID, COGNITO_CLIENT_ID, client=session)


def _srp_answers(srp: AWSSRP, params: Any) -> dict[str, str]:
    """Use the pool's canonical identity for both the proof and a subsequent SMS."""
    fields = ("USER_ID_FOR_SRP", "SALT", "SRP_B", "SECRET_BLOCK")
    if not isinstance(params, dict) or not all(isinstance(params.get(k), str) and params[k] for k in fields):
        raise PGEAuthenticationError("PGE sign-in challenge is incomplete")
    try:
        if not 0 < int(params["SRP_B"], 16) < srp.big_n:
            raise ValueError
        user = params["USER_ID_FOR_SRP"]
        return srp.process_challenge({**params, "USERNAME": user}, {"USERNAME": user})
    except ValueError:
        raise PGEAuthenticationError("PGE sign-in challenge is invalid") from None


async def _cognito_password_auth(
    session: aiohttp.ClientSession,
    *,
    email: str,
    password: str,
    allow_sms_mfa: bool = False,
    use_srp: bool = False,
) -> dict[str, Any]:
    """Cognito sign-in only; returns ``AuthenticationResult``.

    Kept apart from the token exchange so the caller can tell a refusal by
    Cognito (the refresh credential may still work) from a failure after
    Cognito accepted the password (a refresh would fail the same way).

    Only a connection that could not be opened (``_NotSentError``) is tried
    again: the password never left. Everything else propagates at once: an
    answer of any status (a refusal, a challenge, a throttle or lockout, a
    403, a 5xx, a redirect, a body that is not JSON), and a timeout or a
    dropped connection after the request went out, which may have reached
    Cognito. Each extra password attempt can count toward Cognito's lockout
    of the owner's account (fork issue 130).
    """
    last_connection_error: Exception | None = None
    for attempt in range(1, _MAX_CONNECTION_RETRIES + 1):
        try:
            srp = await asyncio.to_thread(_start_srp, session, email, password) if use_srp else None
            return await _cognito_initiate_auth(
                session,
                auth_flow=COGNITO_SRP_FLOW if srp else COGNITO_AUTH_FLOW,
                auth_parameters=srp.get_auth_params() if srp else {"USERNAME": email, "PASSWORD": password},
                allow_sms_mfa=allow_sms_mfa,
                srp=srp,
            )
        except _NotSentError as exc:
            last_connection_error = exc
            delay = min(2 ** (attempt - 1), 30)
            if attempt >= _MAX_CONNECTION_RETRIES:
                _LOGGER.warning(
                    "PGE Cognito connection failed after %s attempts: %s",
                    attempt,
                    exc,
                )
                raise
            _LOGGER.info(
                "PGE Cognito connection error on attempt %s of %s (%s); retrying in %ss",
                attempt,
                _MAX_CONNECTION_RETRIES,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    raise last_connection_error or PGEAuthenticationError("PGE login failed")


def _device_verifier(group_key: str, device_key: str) -> dict[str, str]:
    from pycognito.aws_srp import generate_hash_device

    # We only bind the refresh token. Discard the generated password: the next
    # interactive sign-in must still go through the user's normal MFA challenge.
    return generate_hash_device(group_key, device_key)[1]


async def _confirm_device(session: aiohttp.ClientSession, result: dict[str, Any]) -> str | None:
    """Bind this session to HA without opting in to remembered-device sign-in."""
    if "NewDeviceMetadata" not in result:
        return None
    device = result["NewDeviceMetadata"]
    if not isinstance(device, dict):
        raise DeviceConfirmationError("Invalid PGE device metadata")
    key, group = device.get("DeviceKey"), device.get("DeviceGroupKey")
    access = result.get("AccessToken")
    if not isinstance(key, str) or not key.strip() or not isinstance(group, str) or not group.strip():
        raise DeviceConfirmationError("Missing PGE device metadata")
    if not isinstance(access, str) or not access.strip():
        raise DeviceConfirmationError("Missing PGE device credentials")
    try:
        status, response = await _post_json(
            session,
            COGNITO_URL,
            headers=_cognito_headers("AWSCognitoIdentityProviderService.ConfirmDevice"),
            body={
                "AccessToken": access,
                "DeviceKey": key,
                "DeviceName": "Home Assistant",
                "DeviceSecretVerifierConfig": await asyncio.to_thread(_device_verifier, group, key),
            },
        )
    except _NotSentError as exc:
        # A completed SMS cannot be replayed even if this later request never left.
        raise PGEConnectionError("PGE device confirmation could not connect") from exc
    if status != 200 or "__type" in response or "ChallengeName" in response or "code" in response:
        _LOGGER.debug("PGE auth trace: device confirmation refused http=%s", status)
        try:
            _classify_cognito_error(response, auth_flow="ConfirmDevice", status=status)
        except PGEAuthenticationError:
            raise DeviceConfirmationError("PGE device confirmation refused") from None
        raise DeviceConfirmationError("PGE device confirmation refused")
    _LOGGER.debug("PGE auth trace: device confirmed")
    return key


async def _complete_password_login(
    session: aiohttp.ClientSession,
    auth_result: dict[str, Any],
    *,
    host_resolver: ApiHostResolver | None = None,
    confirm_device: bool = False,
) -> PortalAuthResult:
    """Turn a completed password sign-in into an Apigee bearer and account list."""
    if _LOGGER.isEnabledFor(logging.DEBUG):
        device = auth_result.get("NewDeviceMetadata")
        _LOGGER.debug(
            "PGE auth trace: sign-in device_metadata=%s device_key_present=%s refresh_present=%s",
            isinstance(device, dict),
            isinstance(device, dict) and bool(device.get("DeviceKey")),
            bool(auth_result.get("RefreshToken")),
        )
    id_token = auth_result.get("IdToken")
    refresh_token = auth_result.get("RefreshToken")
    if not isinstance(id_token, str) or not id_token:
        raise PGEAuthenticationError("PGE Cognito response missing IdToken")

    device_key = None
    if confirm_device and isinstance(refresh_token, str) and refresh_token.strip():
        device_key = await _confirm_device(session, auth_result)
    resolver = host_resolver or get_resolver()
    access_token, expires_at, person_id, account_ids = await _exchange_and_discover(session, id_token, resolver)
    return PortalAuthResult(
        access_token=access_token,
        encrypted_person_id=person_id,
        account_ids=account_ids,
        expires_at=expires_at,
        refresh_credential=refresh_token if isinstance(refresh_token, str) and refresh_token.strip() else None,
        device_key=device_key,
    )


async def async_submit_sms_code(challenge: SmsMfaRequiredError, code: str) -> PortalAuthResult:
    """Submit one user-supplied code, then exchange the Cognito ID token."""
    async with aiohttp.ClientSession(timeout=_AUTH_TIMEOUT) as session:
        status, payload = await _post_json(
            session,
            COGNITO_URL,
            headers=_cognito_headers("AWSCognitoIdentityProviderService.RespondToAuthChallenge"),
            body={
                "ChallengeName": _SMS_MFA,
                "ChallengeResponses": {"USERNAME": challenge._username, "SMS_MFA_CODE": code},
                "ClientId": COGNITO_CLIENT_ID,
                "Session": challenge._session,
            },
        )
        # Never retry the challenge request: Cognito may already have used the code.
        _classify_cognito_error(payload, auth_flow=COGNITO_AUTH_FLOW, status=status, responding_to_sms=True)
        if status >= 400:
            raise PGEAuthenticationError(f"PGE SMS verification failed (HTTP {status})")
        if "ChallengeName" in payload:
            raise PGEAuthenticationError("PGE sign-in requires an additional unsupported challenge")
        auth_result = payload.get("AuthenticationResult")
        if not isinstance(auth_result, dict):
            raise PGEAuthenticationError("PGE SMS verification returned no AuthenticationResult")
        try:
            return await _complete_password_login(session, auth_result, confirm_device=True)
        except _NotSentError as exc:
            # Cognito already used the code and its session. A later request
            # that never left (token exchange, account discovery) must not
            # make the form offer that challenge again: only a failure of the
            # RespondToAuthChallenge request above keeps it.
            raise PGEConnectionError(str(exc)) from exc


async def _refresh_with_cognito_token(
    session: aiohttp.ClientSession,
    *,
    refresh_credential: str,
    host_resolver: ApiHostResolver | None = None,
    device_key: str | None = None,
) -> PortalAuthResult:
    parameters = {"REFRESH_TOKEN": refresh_credential}
    if device_key:
        parameters["DEVICE_KEY"] = device_key
    _LOGGER.debug("PGE auth trace: refresh device_bound=%s", bool(device_key))
    auth_result = await _cognito_initiate_auth(session, auth_flow=COGNITO_REFRESH_FLOW, auth_parameters=parameters)
    id_token = auth_result.get("IdToken")
    if not isinstance(id_token, str) or not id_token:
        raise PGEAuthenticationError("PGE Cognito refresh missing IdToken")
    # RefreshToken is often omitted on REFRESH_TOKEN_AUTH; keep the prior credential.
    new_refresh = auth_result.get("RefreshToken")
    _LOGGER.debug("PGE auth trace: refresh accepted replacement_present=%s", bool(new_refresh))
    resolver = host_resolver or get_resolver()
    access_token, expires_at, person_id, account_ids = await _exchange_and_discover(session, id_token, resolver)
    return PortalAuthResult(
        access_token=access_token,
        encrypted_person_id=person_id,
        account_ids=account_ids,
        expires_at=expires_at,
        refresh_credential=new_refresh if isinstance(new_refresh, str) and new_refresh.strip() else refresh_credential,
        device_key=device_key,
    )


async def async_login_or_refresh(
    *,
    email: str,
    password: str | None,
    refresh_credential: str | None,
    host_resolver: ApiHostResolver | None = None,
    on_password_rejected: Callable[[], None] | None = None,
    device_key: str | None = None,
    use_srp: bool = False,
    allow_sms_mfa: bool = False,
) -> PortalAuthResult:
    """Obtain a fresh Apigee bearer token.

    PGE bearer tokens are short-lived. Prefer email/password login whenever a
    password is available (an account without MFA: the typical path for each
    sync). An entry that signed in with an SMS code has no password and renews
    with its refresh credential and confirmed ``device_key``.

    The config flow signs in with ``use_srp=True`` and ``allow_sms_mfa=True``:
    an SMS challenge then raises ``SmsMfaRequiredError`` so the flow can ask
    for the code (``async_submit_sms_code``). A password login without SMS
    does not confirm a device: that entry keeps renewing with its password.
    Background logins pass neither flag.

    How a failed password login is handled depends on where it failed:

    - Cognito definitely rejected the password (``PGEPasswordRejectedError``):
      use the refresh credential, and return ``password_rejected=True`` so the
      caller stops sending that password.
    - MFA/CAPTCHA (fail closed) and throttle or lockout (must not be
      amplified): propagate without a second Cognito call. With
      ``allow_sms_mfa`` an SMS challenge raises ``SmsMfaRequiredError``;
      without it an MFA challenge to the password raises
      ``PGEPasswordMfaRequiredError`` and the refresh credential is not tried
      in that call.
    - A Cognito outage (HTTP 5xx, ``InternalErrorException``, a non-JSON
      answer) or an HTTP 403 is a ``PGEConnectionError`` and propagates
      without a refresh; an HTTP 429 is a throttle (fork issue 125).
    - Any other refusal by the Cognito password step (a locked or disabled
      account, an unclassified Cognito error): log one warning and use the
      refresh credential, which such a refusal does not necessarily block. The
      result keeps ``password_rejected=False``, so the password is tried again
      at the next renewal.
    - A failure after Cognito accepted the password (missing IdToken, token
      exchange, account discovery): propagate, because a refresh would fail
      the same way.

    Without a refresh credential the password-step error propagates unchanged.
    When the refresh credential fails too, the error keeps both causes.

    ``on_password_rejected`` is called as soon as Cognito definitely rejects the
    password, before the refresh credential is tried. The refresh can end in a
    connection error, a throttle or a challenge, and each of those keeps its own
    type and meaning; without the call the reject would be lost with it and the
    caller would send the same password again at the next renewal.
    """
    if not email:
        raise PGEAuthenticationError("Email is required for PGE credential auth")

    async with aiohttp.ClientSession(timeout=_AUTH_TIMEOUT) as session:
        password_rejected = False
        refused: PGEAuthenticationError | None = None
        if password:
            try:
                auth_result = await _cognito_password_auth(
                    session, email=email, password=password, allow_sms_mfa=allow_sms_mfa, use_srp=use_srp
                )
            except PGEPasswordRejectedError:
                if on_password_rejected is not None:
                    on_password_rejected()
                if not refresh_credential:
                    raise
                password_rejected = True
                _LOGGER.info("PGE rejected the stored password; falling back to the refresh credential")
            except PGECaptchaUnsupportedError:
                raise
            except PGEMfaUnsupportedError as exc:
                if allow_sms_mfa:
                    raise
                # A background login: the challenge already texted the phone.
                # No refresh and no second login here (fail closed).
                raise PGEPasswordMfaRequiredError(
                    "PGE asked for a verification code on a background password login; sign in again"
                ) from exc
            except PGEAuthenticationError as exc:
                if not refresh_credential:
                    raise
                refused = exc
                # The message is integration-written, never Cognito's text.
                _LOGGER.warning("PGE refused the password login (%s); using the refresh credential", exc)
            else:
                return await _complete_password_login(session, auth_result, host_resolver=host_resolver)

        if refresh_credential:
            try:
                result = await _refresh_with_cognito_token(
                    session,
                    refresh_credential=refresh_credential,
                    host_resolver=host_resolver,
                    device_key=device_key,
                )
            except (PGEMfaUnsupportedError, PGECaptchaUnsupportedError):
                raise
            except PGEAuthenticationError as exc:
                if password_rejected:
                    # Keep the password reject visible to the caller, or it would
                    # send the rejected password again at the next renewal.
                    raise PGEPasswordRejectedError(
                        f"PGE rejected the stored password, and the refresh credential failed too: {exc}"
                    ) from exc
                if refused is not None:
                    raise PGEAuthenticationError(f"{refused}; the refresh credential failed too: {exc}") from exc
                raise
            if password_rejected:
                return replace(result, password_rejected=True)
            return result

        raise PGEAuthenticationError("Password or refresh credential required for PGE login")
