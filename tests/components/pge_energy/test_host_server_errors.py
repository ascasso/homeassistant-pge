"""PGE and Cognito server errors during login are connection failures, not bad credentials (fork issue 102).

Only HTTP 401 is a refused credential. A 5xx during the Apigee token exchange
fails over to the next listed host; a server error during account discovery is
a connection error. When every host has failed, the error names the last real
failure, not an empty probe sweep. A poll that meets any of them keeps its data
and opens no reauth flow.

The tests run small local HTTP servers that stand in for the listed PGE hosts.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import bill_pdf, bill_pdf_sync, portal_auth
from custom_components.pge_energy.api import PGEApiClient
from custom_components.pge_energy.api_host import PREFERRED_RECHECK_SECONDS, PROBE_IDP_TOKEN, ApiHostResolver
from custom_components.pge_energy.auth import PGEAuthManager
from custom_components.pge_energy.bill_pdf_models import BillPdfForm
from custom_components.pge_energy.billing_api import PGEBillingApiClient
from custom_components.pge_energy.config_flow import PGEConfigFlow
from custom_components.pge_energy.const import (
    CONF_ACCOUNT_ID,
    CONF_EMAIL,
    CONF_PASSWORD,
    PGE_API_BILL_PDF_PATH,
    PGE_API_GRAPHQL_PATH,
    PGE_API_TOKEN_PATH,
)
from custom_components.pge_energy.exceptions import (
    RATE_LIMIT_COGNITO,
    PGEAuthenticationError,
    PGEConnectionError,
    PGERateLimitError,
    PGERedirectError,
)
from custom_components.pge_energy.models import UsageResolution

from .test_bill_pdf_sync import NEW, OLD
from .test_bill_pdf_sync import _coordinator as _pdf_coordinator
from .test_bill_pdf_sync import _hass as _pdf_hass
from .test_bill_pdf_sync import _index as _pdf_index
from .test_bill_pdf_sync import _on_disk as _pdf_on_disk
from .test_bill_pdf_sync import _retain as _pdf_retain
from .test_password_reject import (
    ACCOUNT_ID,
    EMAIL,
    REFRESH,
    _bind_flow_hass,
    _coordinator,
    _flow_entry,
    _manager,
    _options_flow,
    _poll,
    _reauth_flow,
    _retain,
    _submit,
)

ID_TOKEN = "synthetic-cognito-id-token"
BEARER = "synthetic-apigee-bearer"
PDF = b"%PDF-1.7 synthetic"
_EMPTY_SWEEP = "probes: none"

Responder = Callable[[web.Request], web.StreamResponse]


@dataclass
class _Host:
    """A local stand-in for one listed PGE host. The probe always finds it alive."""

    respond: Responder
    seen: list[str] = field(default_factory=list)
    server: TestServer | None = None

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        request["body"] = await request.read()
        if request.headers.get("idp_access_token") == PROBE_IDP_TOKEN:
            return web.Response(status=401, text="unauthorized")
        self.seen.append(request.path)
        return self.respond(request)

    @property
    def origin(self) -> str:
        assert self.server is not None
        return str(self.server.make_url("")).rstrip("/")

    @property
    def hostport(self) -> str:
        return self.origin.split("://", 1)[1]


@pytest.fixture
async def hosts() -> AsyncIterator[Callable[[Responder], Any]]:
    started: list[_Host] = []

    async def start(respond: Responder) -> _Host:
        host = _Host(respond)
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", host._handle)
        host.server = TestServer(app, host="127.0.0.1")
        await host.server.start_server()
        started.append(host)
        return host

    yield start
    for host in started:
        assert host.server is not None
        await host.server.close()


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as client:
        yield client


def _json(status: int, payload: dict[str, Any] | None = None) -> Responder:
    return lambda _request: web.json_response(payload or {"message": "upstream failure"}, status=status)


def _text(status: int) -> Responder:
    return lambda _request: web.Response(status=status, text="upstream connect error")


def _redirect(_request: web.Request) -> web.StreamResponse:
    return web.Response(status=307, headers={"Location": "https://elsewhere.example.test/token"})


def _token_ok(_request: web.Request) -> web.StreamResponse:
    return web.json_response({"access_token": BEARER, "expires_at": 4_102_444_800})


def _resolver(*origins: str) -> ApiHostResolver:
    return ApiHostResolver(origins=tuple(origins))


def _auth(resolver: ApiHostResolver) -> PGEAuthManager:
    auth = PGEAuthManager(
        token=BEARER,
        encrypted_person_id="enc-person",
        account_id="0000000000",
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    auth.host_resolver = resolver
    return auth


# -- Token exchange -------------------------------------------------------------


async def test_token_exchange_json_503_fails_over_to_the_next_listed_host(
    hosts: Any, session: aiohttp.ClientSession
) -> None:
    sick = await hosts(_json(503))
    healthy = await hosts(_token_ok)
    resolver = _resolver(sick.origin, healthy.origin)

    token, _expires = await portal_auth._apigee_exchange_id_token(session, ID_TOKEN, resolver)

    assert token == BEARER
    assert sick.seen == [PGE_API_TOKEN_PATH]
    assert healthy.seen == [PGE_API_TOKEN_PATH]
    assert resolver.sticky == healthy.origin


@pytest.mark.parametrize("respond", [_json(401), _text(401)], ids=["json", "text"])
async def test_token_exchange_401_on_a_listed_host_is_still_an_auth_error(
    hosts: Any, session: aiohttp.ClientSession, respond: Responder
) -> None:
    refusing = await hosts(respond)
    other = await hosts(_token_ok)

    with pytest.raises(PGEAuthenticationError, match="HTTP 401"):
        await portal_auth._apigee_exchange_id_token(session, ID_TOKEN, _resolver(refusing.origin, other.origin))

    assert other.seen == []


@pytest.mark.parametrize(
    ("respond", "error", "named"),
    [
        (_json(503), PGEConnectionError, "HTTP 503"),
        (_text(503), PGEConnectionError, "HTTP 503"),
        (_redirect, PGERedirectError, "HTTP 307 redirect"),
    ],
    ids=["json-503", "text-503", "redirect"],
)
async def test_token_exchange_with_no_host_left_names_the_last_failure(
    hosts: Any, session: aiohttp.ClientSession, respond: Responder, error: type[Exception], named: str
) -> None:
    only = await hosts(respond)

    with pytest.raises(error) as caught:
        await portal_auth._apigee_exchange_id_token(session, ID_TOKEN, _resolver(only.origin))

    assert not isinstance(caught.value, PGEAuthenticationError)
    message = str(caught.value)
    assert named in message
    assert only.hostport.split(":")[0] in message
    assert _EMPTY_SWEEP not in message


# -- Account discovery ----------------------------------------------------------


@pytest.mark.parametrize("status", [500, 502, 503, 504, 400, 403])
async def test_discovery_server_error_is_a_connection_error(
    hosts: Any, session: aiohttp.ClientSession, status: int
) -> None:
    pge = await hosts(_json(status))

    with pytest.raises(PGEConnectionError, match=f"HTTP {status}"):
        await portal_auth._discover_accounts(session, BEARER, pge.origin)

    assert pge.seen == [PGE_API_GRAPHQL_PATH]


async def test_discovery_401_is_still_an_auth_error(hosts: Any, session: aiohttp.ClientSession) -> None:
    pge = await hosts(_json(401))

    with pytest.raises(PGEAuthenticationError, match="HTTP 401"):
        await portal_auth._discover_accounts(session, BEARER, pge.origin)


async def test_detail_list_server_error_is_a_connection_error_and_discovery_keeps_defaults(
    hosts: Any, session: aiohttp.ClientSession
) -> None:
    info = {
        "data": {
            "getAccountInfo": {
                "encryptedPersonId": "enc-person",
                "accountMeta": {"totalAccounts": 2},
                "groups": [{"defaultAccount": {"accountNumber": "1111111111"}}],
            }
        }
    }

    def respond(request: web.Request) -> web.StreamResponse:
        if b"getAccountInfo" in request["body"]:
            return web.json_response(info)
        return web.json_response({"message": "upstream failure"}, status=503)

    pge = await hosts(respond)
    with pytest.raises(PGEConnectionError, match="HTTP 503"):
        await portal_auth._enumerate_accounts_via_detail_list(
            session, BEARER, headers={"Content-Type": "application/json"}, origin=pge.origin
        )

    pge.seen.clear()
    person, accounts = await portal_auth._discover_accounts(session, BEARER, pge.origin)
    assert (person, accounts) == ("enc-person", ["1111111111"])
    assert len(pge.seen) == 2


# -- Request loops: the error after a sweep --------------------------------------


async def _usage(session: aiohttp.ClientSession, resolver: ApiHostResolver) -> None:
    client = PGEApiClient(session, BEARER, "enc-person", "0000000000", host_resolver=resolver)
    now = datetime.now(UTC)
    await client.get_usage(UsageResolution.HOURLY, now - timedelta(days=1), now, "key")


async def _billing(session: aiohttp.ClientSession, resolver: ApiHostResolver) -> None:
    await PGEBillingApiClient(session, _auth(resolver))._post_graphql("query q { x }", {}, "q")


async def _bill_pdf(session: aiohttp.ClientSession, resolver: ApiHostResolver) -> bytes | None:
    hass = MagicMock(spec=HomeAssistant)
    with patch.object(bill_pdf.aiohttp_client, "async_get_clientsession", return_value=session):
        return await bill_pdf.async_download_bill_pdf(hass, _auth(resolver), "enc-bill-id", BillPdfForm.DETAILED)


@pytest.mark.parametrize("call", [_usage, _billing, _bill_pdf], ids=["usage", "billing", "bill-pdf"])
@pytest.mark.parametrize(
    ("respond", "named"),
    [(_text(503), "HTTP 503"), (_redirect, "HTTP 307 redirect")],
    ids=["503", "redirect"],
)
async def test_request_loop_with_no_host_left_names_the_last_failure(
    hosts: Any, session: aiohttp.ClientSession, call: Any, respond: Responder, named: str
) -> None:
    only = await hosts(respond)

    with pytest.raises(PGEConnectionError) as caught:
        await call(session, _resolver(only.origin))

    message = str(caught.value)
    assert named in message
    assert _EMPTY_SWEEP not in message
    assert len(only.seen) == 1


# -- Bill PDF -------------------------------------------------------------------


async def test_bill_pdf_501_without_json_fails_over(hosts: Any, session: aiohttp.ClientSession) -> None:
    sick = await hosts(_text(501))
    healthy = await hosts(lambda _request: web.Response(body=PDF, content_type="application/pdf"))
    resolver = _resolver(sick.origin, healthy.origin)

    assert await _bill_pdf(session, resolver) == PDF

    assert sick.seen == [PGE_API_BILL_PDF_PATH]
    assert healthy.seen == [PGE_API_BILL_PDF_PATH]
    assert resolver.sticky == healthy.origin


async def test_bill_pdf_json_501_stays_on_the_host(hosts: Any, session: aiohttp.ClientSession) -> None:
    sick = await hosts(_json(501))
    other = await hosts(lambda _request: web.Response(body=PDF, content_type="application/pdf"))

    with pytest.raises(PGEConnectionError, match="HTTP 501"):
        await _bill_pdf(session, _resolver(sick.origin, other.origin))

    assert other.seen == []


@pytest.mark.parametrize("respond", [_text(404), _json(404)], ids=["text", "json"])
async def test_bill_pdf_404_is_still_a_missing_bill(
    hosts: Any, session: aiohttp.ClientSession, respond: Responder
) -> None:
    missing = await hosts(respond)
    other = await hosts(lambda _request: web.Response(body=PDF, content_type="application/pdf"))
    resolver = _resolver(missing.origin, other.origin)

    assert await _bill_pdf(session, resolver) is None

    assert other.seen == []
    assert resolver.in_cooldown(missing.origin) is False


# -- Coordinator: one poll ------------------------------------------------------


def _discovery_fails(request: web.Request) -> web.StreamResponse:
    if request.path == PGE_API_TOKEN_PATH:
        return _token_ok(request)
    return web.json_response({"message": "upstream failure"}, status=503)


@pytest.mark.parametrize(
    ("respond", "seen_first", "seen_second"),
    [
        (_json(503), [PGE_API_TOKEN_PATH], [PGE_API_TOKEN_PATH]),
        (
            _discovery_fails,
            [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH],
            [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH],
        ),
    ],
    ids=["token-exchange", "discovery"],
)
async def test_server_errors_at_login_soft_fail_the_poll_without_reauth(
    hosts: Any,
    caplog: pytest.LogCaptureFixture,
    respond: Responder,
    seen_first: list[str],
    seen_second: list[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    a = await hosts(respond)
    b = await hosts(respond)
    mgr = _manager()
    mgr.host_resolver = _resolver(a.origin, b.origin)
    coord = _coordinator(mgr)
    prior = _retain(coord)

    cognito = AsyncMock(return_value={"IdToken": ID_TOKEN, "RefreshToken": "synthetic-refresh"})
    refresh = AsyncMock(side_effect=AssertionError("a server error must not fall back to the refresh credential"))
    with (
        patch.object(portal_auth, "_cognito_password_auth", cognito),
        patch.object(portal_auth, "_refresh_with_cognito_token", refresh),
    ):
        data = await _poll(coord)

    cognito.assert_awaited_once()
    refresh.assert_not_awaited()
    # Both listed hosts were tried; discovery ran only on the host that issued its bearer.
    assert a.seen == seen_first
    assert b.seen == seen_second
    # Soft-failed as a connection failure: data kept, no prompt, no auth message.
    assert data["stale"] is True
    assert data["intervals"] == prior
    coord.hass.config_entries.flow.async_init.assert_not_called()
    assert coord._reauth_requested is False
    assert mgr.password_rejected is False
    assert "Authentication failed" not in (coord._last_api_error or "")
    assert "HTTP 503" in (coord._last_api_error or "")
    assert "Authentication failed" not in caplog.text


# -- Cognito outage ---------------------------------------------------------------

_COGNITO_OUTAGES = [
    _json(500, {"__type": "InternalErrorException", "message": "srv-text-sentinel"}),
    _text(503),
]
_COGNITO_OUTAGE_IDS = ["internal-error", "text-503"]


@dataclass
class _Cognito:
    host: _Host
    flows: list[str]


@pytest.fixture
async def cognito(hosts: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[[Responder], Any]:
    """A local Cognito that records the AuthFlow of every InitiateAuth.

    One connection attempt per call, so a text 503 is not retried with real sleeps.
    """

    async def start(respond: Responder) -> _Cognito:
        flows: list[str] = []

        def record(request: web.Request) -> web.StreamResponse:
            flows.append(json.loads(request["body"])["AuthFlow"])
            return respond(request)

        host = await hosts(record)
        monkeypatch.setattr(portal_auth, "COGNITO_URL", f"{host.origin}/")
        monkeypatch.setattr(portal_auth, "_MAX_CONNECTION_RETRIES", 1)
        return _Cognito(host, flows)

    return start


@pytest.mark.parametrize("respond", _COGNITO_OUTAGES, ids=_COGNITO_OUTAGE_IDS)
async def test_cognito_outage_on_the_password_step_is_a_connection_error(
    cognito: Any, caplog: pytest.LogCaptureFixture, respond: Responder
) -> None:
    caplog.set_level(logging.DEBUG)
    idp = await cognito(respond)
    rejected = MagicMock()

    with pytest.raises(PGEConnectionError) as caught:
        await portal_auth.async_login_or_refresh(
            email=EMAIL, password="pw-SENTINEL", refresh_credential=REFRESH, on_password_rejected=rejected
        )

    assert not isinstance(caught.value, PGEAuthenticationError)
    # No refresh fallback: the outage would meet it too.
    assert idp.flows == ["USER_PASSWORD_AUTH"]
    rejected.assert_not_called()
    assert "refused the password login" not in caplog.text
    assert "srv-text-sentinel" not in str(caught.value)


@pytest.mark.parametrize("respond", _COGNITO_OUTAGES, ids=_COGNITO_OUTAGE_IDS)
async def test_cognito_outage_on_the_refresh_step_is_a_connection_error(cognito: Any, respond: Responder) -> None:
    idp = await cognito(respond)

    with pytest.raises(PGEConnectionError) as caught:
        await portal_auth.async_login_or_refresh(email=EMAIL, password=None, refresh_credential=REFRESH)

    assert not isinstance(caught.value, PGEAuthenticationError)
    assert idp.flows == ["REFRESH_TOKEN_AUTH"]


@pytest.mark.parametrize("respond", _COGNITO_OUTAGES, ids=_COGNITO_OUTAGE_IDS)
async def test_cognito_outage_soft_fails_the_poll_without_reauth(cognito: Any, respond: Responder) -> None:
    idp = await cognito(respond)
    mgr = _manager()
    coord = _coordinator(mgr)
    prior = _retain(coord)

    data = await _poll(coord)

    assert idp.flows == ["USER_PASSWORD_AUTH"]
    assert data["stale"] is True
    assert data["intervals"] == prior
    coord.hass.config_entries.flow.async_init.assert_not_called()
    assert coord._reauth_requested is False
    assert mgr.password_rejected is False
    assert coord.entry.data.get("password_rejected") is not True
    assert "Authentication failed" not in (coord._last_api_error or "")


# -- Config flows -----------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [PGEConnectionError("PGE API host unavailable"), PGERedirectError("HTTP 307 redirect to x not followed")],
    ids=["connection", "redirect"],
)
@pytest.mark.parametrize("kind", ["user", "reauth", "options"])
async def test_connection_error_in_a_flow_is_cannot_connect(
    kind: str, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    entry = _flow_entry()
    if kind == "reauth":
        flow, update = _reauth_flow(entry)
    elif kind == "options":
        flow, update = _options_flow(entry)
    else:
        flow = PGEConfigFlow()
        update = _bind_flow_hass(flow, entry)
    user_input = {CONF_ACCOUNT_ID: ACCOUNT_ID, CONF_EMAIL: EMAIL, CONF_PASSWORD: "pw-SENTINEL"}
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh", AsyncMock(side_effect=error)
        ),
    ):
        if kind == "user":
            result = await flow.async_step_credential(user_input)
        else:
            result = await _submit(kind, flow, user_input)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
    update.assert_not_called()
    assert "Traceback" not in caplog.text
    assert not [r for r in caplog.records if r.exc_info]


# -- Fork issue 113: 403 and 429 at login, discovery failover, bill PDF 429, flows --


def _status(status: int, *, as_json: bool, retry_after: str | None = None) -> Responder:
    headers = {"Retry-After": retry_after} if retry_after is not None else None

    def respond(_request: web.Request) -> web.StreamResponse:
        if as_json:
            return web.json_response({"message": "refused"}, status=status, headers=headers)
        return web.Response(status=status, text="<html>refused</html>", headers=headers)

    return respond


_REFUSALS = [
    (403, True),
    (403, False),
    (429, True),
    (429, False),
]
_REFUSAL_IDS = ["403-json", "403-text", "429-json", "429-text"]


def _assert_refusal(caught: pytest.ExceptionInfo[Exception], status: int) -> None:
    # Neither is a refused credential, so neither can open reauth.
    assert not isinstance(caught.value, PGEAuthenticationError)
    if status == 429:
        assert isinstance(caught.value, PGERateLimitError)
        assert caught.value.retry_after == 60.0
    else:
        assert isinstance(caught.value, PGEConnectionError)
    assert f"HTTP {status}" in str(caught.value)


def _account_info(_request: web.Request) -> web.StreamResponse:
    return web.json_response(
        {
            "data": {
                "getAccountInfo": {
                    "encryptedPersonId": "enc-person",
                    "accountMeta": {"totalAccounts": 1},
                    "groups": [{"defaultAccount": {"accountNumber": "1111111111"}}],
                }
            }
        }
    )


def _login_host(discovery: Responder) -> Responder:
    def respond(request: web.Request) -> web.StreamResponse:
        if request.path == PGE_API_TOKEN_PATH:
            return _token_ok(request)
        return discovery(request)

    return respond


async def _complete(session: aiohttp.ClientSession, resolver: ApiHostResolver) -> portal_auth.PortalAuthResult:
    return await portal_auth._complete_password_login(session, {"IdToken": ID_TOKEN}, host_resolver=resolver)


@pytest.mark.parametrize(("status", "as_json"), _REFUSALS, ids=_REFUSAL_IDS)
async def test_token_exchange_403_or_429_stays_on_the_host_whatever_the_body(
    hosts: Any, session: aiohttp.ClientSession, status: int, as_json: bool
) -> None:
    refusing = await hosts(_status(status, as_json=as_json))
    other = await hosts(_token_ok)
    resolver = _resolver(refusing.origin, other.origin)

    with pytest.raises(Exception) as caught:
        await portal_auth._apigee_exchange_id_token(session, ID_TOKEN, resolver)

    _assert_refusal(caught, status)
    assert other.seen == []
    # Not a host failure: the host keeps its place and opens no cooldown.
    assert resolver.sticky == refusing.origin
    assert resolver.in_cooldown(refusing.origin) is False


@pytest.mark.parametrize(
    ("header", "expected"),
    [("120", 120.0), ("999999", 300.0), ("not-a-date", 60.0)],
    ids=["seconds", "capped", "unparsable"],
)
async def test_token_exchange_429_carries_a_bounded_retry_after(
    hosts: Any, session: aiohttp.ClientSession, header: str, expected: float
) -> None:
    pge = await hosts(_status(429, as_json=False, retry_after=header))

    with pytest.raises(PGERateLimitError) as caught:
        await portal_auth._apigee_exchange_id_token(session, ID_TOKEN, _resolver(pge.origin))

    assert caught.value.retry_after == expected


@pytest.mark.parametrize(("status", "as_json"), _REFUSALS, ids=_REFUSAL_IDS)
async def test_discovery_403_or_429_stays_on_the_host_whatever_the_body(
    hosts: Any, session: aiohttp.ClientSession, status: int, as_json: bool
) -> None:
    refusing = await hosts(_login_host(_status(status, as_json=as_json)))
    other = await hosts(_login_host(_account_info))
    resolver = _resolver(refusing.origin, other.origin)

    with pytest.raises(Exception) as caught:
        await _complete(session, resolver)

    _assert_refusal(caught, status)
    assert refusing.seen == [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH]
    assert other.seen == []
    assert resolver.sticky == refusing.origin


@pytest.mark.parametrize(("status", "as_json"), _REFUSALS, ids=_REFUSAL_IDS)
async def test_login_403_or_429_soft_fails_the_poll_without_reauth(hosts: Any, status: int, as_json: bool) -> None:
    a = await hosts(_status(status, as_json=as_json))
    b = await hosts(_token_ok)
    mgr = _manager()
    mgr.host_resolver = _resolver(a.origin, b.origin)
    coord = _coordinator(mgr)
    prior = _retain(coord)

    cognito = AsyncMock(return_value={"IdToken": ID_TOKEN, "RefreshToken": "synthetic-refresh"})
    refresh = AsyncMock(side_effect=AssertionError("a refusal after the password step must not use the refresh"))
    with (
        patch.object(portal_auth, "_cognito_password_auth", cognito),
        patch.object(portal_auth, "_refresh_with_cognito_token", refresh),
    ):
        data = await _poll(coord)

    assert a.seen == [PGE_API_TOKEN_PATH]
    assert b.seen == []
    assert data["stale"] is True
    assert data["intervals"] == prior
    coord.hass.config_entries.flow.async_init.assert_not_called()
    assert coord._reauth_requested is False
    assert mgr.password_rejected is False
    assert "Authentication failed" not in (coord._last_api_error or "")
    remaining = mgr.cognito_rate_limit_remaining_seconds()
    if status == 429:
        # The caller backs off for the Retry-After default, not the 15-minute lockout.
        assert 0 < remaining <= 60
    else:
        assert remaining == 0


@pytest.mark.parametrize(
    "discovery",
    [_json(503), _text(503), _redirect],
    ids=["json-503", "text-503", "redirect"],
)
async def test_discovery_host_failure_marks_the_host_and_moves_to_the_next(
    hosts: Any, session: aiohttp.ClientSession, discovery: Responder
) -> None:
    sick = await hosts(_login_host(discovery))
    healthy = await hosts(_login_host(_account_info))
    resolver = _resolver(sick.origin, healthy.origin)

    result = await _complete(session, resolver)

    assert result.account_ids == ["1111111111"]
    # Each bearer went only to the host that issued it.
    assert sick.seen == [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH]
    assert healthy.seen == [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH]
    assert resolver._health[sick.origin].consecutive_failures == 1
    assert resolver.sticky == healthy.origin


async def test_discovery_host_failure_on_every_host_names_the_last_failure(
    hosts: Any, session: aiohttp.ClientSession
) -> None:
    only = await hosts(_login_host(_text(503)))
    resolver = _resolver(only.origin)

    with pytest.raises(PGEConnectionError) as caught:
        await _complete(session, resolver)

    assert not isinstance(caught.value, PGEAuthenticationError)
    assert "HTTP 503" in str(caught.value)
    assert _EMPTY_SWEEP not in str(caught.value)
    assert only.seen == [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH]
    assert resolver._health[only.origin].consecutive_failures == 1


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
async def test_bill_pdf_429_is_a_rate_limit_and_stays_on_the_host(
    hosts: Any, session: aiohttp.ClientSession, as_json: bool
) -> None:
    limited = await hosts(_status(429, as_json=as_json, retry_after="30"))
    other = await hosts(lambda _request: web.Response(body=PDF, content_type="application/pdf"))
    resolver = _resolver(limited.origin, other.origin)

    with pytest.raises(PGERateLimitError) as caught:
        await _bill_pdf(session, resolver)

    assert caught.value.retry_after == 30.0
    assert limited.seen == [PGE_API_BILL_PDF_PATH]
    assert other.seen == []
    assert resolver.sticky == limited.origin


async def test_bill_pdf_429_stops_the_sync_and_keeps_what_it_has(
    hosts: Any, session: aiohttp.ClientSession, tmp_path: Any
) -> None:
    limited = await hosts(_status(429, as_json=False))
    hass = _pdf_hass(tmp_path)
    coordinator = _pdf_coordinator(
        {"include_billing": True, "download_bill_pdfs": True, "bill_pdf_retention": "all_imported"}
    )
    _pdf_index(coordinator, OLD)
    await _pdf_retain(hass, coordinator, OLD)
    _pdf_index(coordinator, NEW, "2026-08-13")
    coordinator.auth_manager = _auth(_resolver(limited.origin))

    with patch.object(bill_pdf.aiohttp_client, "async_get_clientsession", return_value=session):
        stats = await bill_pdf_sync.async_sync_bill_pdfs(hass, coordinator)

    # One request, then the sync stopped: no sweep per remaining bill.
    assert limited.seen == [PGE_API_BILL_PDF_PATH]
    assert stats["failed"] == 1
    assert coordinator.import_store.bill_pdf_last_error == "rate_limited"
    # No retry wait was recorded, so the next sync tries again.
    assert all(not e.attempts_by_form for e in coordinator.import_store.bill_pdf_index.values())
    assert _pdf_on_disk(tmp_path) == [f"{OLD}_detailed.pdf"]


def _rate_limit() -> PGERateLimitError:
    return PGERateLimitError("PGE identity provider rate-limited the login", retry_after=60.0)


@pytest.mark.parametrize("kind", ["user", "reauth", "options"])
async def test_rate_limit_in_a_flow_is_rate_limited(kind: str, caplog: pytest.LogCaptureFixture) -> None:
    entry = _flow_entry()
    if kind == "reauth":
        flow, update = _reauth_flow(entry)
    elif kind == "options":
        flow, update = _options_flow(entry)
    else:
        flow = PGEConfigFlow()
        update = _bind_flow_hass(flow, entry)
    user_input = {CONF_ACCOUNT_ID: ACCOUNT_ID, CONF_EMAIL: EMAIL, CONF_PASSWORD: "pw-SENTINEL"}
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
            AsyncMock(side_effect=_rate_limit()),
        ),
    ):
        if kind == "user":
            result = await flow.async_step_credential(user_input)
        else:
            result = await _submit(kind, flow, user_input)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "rate_limited"}
    update.assert_not_called()
    assert not [r for r in caplog.records if r.exc_info]


async def test_rate_limit_while_setup_checks_the_account_is_rate_limited() -> None:
    flow = PGEConfigFlow()
    _bind_flow_hass(flow, _flow_entry())
    login = AsyncMock(
        return_value=portal_auth.PortalAuthResult(
            access_token=BEARER,
            encrypted_person_id="enc-person",
            account_ids=[ACCOUNT_ID],
            expires_at=None,
            refresh_credential=None,
        )
    )
    with (
        patch("custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh", login),
        patch(
            "custom_components.pge_energy.config_flow._validate_usage_for_account",
            AsyncMock(side_effect=_rate_limit()),
        ),
    ):
        result = await flow.async_step_credential(
            {CONF_ACCOUNT_ID: ACCOUNT_ID, CONF_EMAIL: EMAIL, CONF_PASSWORD: "pw-SENTINEL"}
        )

    assert result["errors"] == {"base": "rate_limited"}


def test_rate_limited_has_text_in_every_shipped_translation() -> None:
    folder = Path(portal_auth.__file__).parent / "translations"
    files = sorted(folder.glob("*.json"))
    assert files
    for path in files:
        strings = json.loads(path.read_text())
        assert strings["config"]["error"]["rate_limited"]
        assert strings["options"]["error"]["rate_limited"]


# -- Fork issue 125: after a discovery failover, the sick host is not tried again at once --


async def test_after_a_discovery_failover_the_next_login_stays_on_the_other_host(
    hosts: Any, session: aiohttp.ClientSession
) -> None:
    # The sick host's token route works (so its probe passes); its GraphQL fails.
    sick = await hosts(_login_host(_text(503)))
    healthy = await hosts(_login_host(_account_info))
    clock = {"now": 1_000_000.0}
    resolver = ApiHostResolver(origins=(sick.origin, healthy.origin), now=lambda: clock["now"])
    one_login = [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH]

    await _complete(session, resolver)
    assert sick.seen == one_login
    assert healthy.seen == one_login
    assert resolver.sticky == healthy.origin

    clock["now"] += 60
    result = await _complete(session, resolver)

    # Before the fix, the preferred-host recheck ran at once: its probe passed,
    # the login went back to the sick host and failed over again.
    assert result.account_ids == ["1111111111"]
    assert sick.seen == one_login
    assert healthy.seen == one_login * 2
    assert resolver.sticky == healthy.origin

    # The documented 24-hour recheck still returns to the preferred host.
    clock["now"] += PREFERRED_RECHECK_SECONDS
    await _complete(session, resolver)
    assert sick.seen == one_login * 2
    assert healthy.seen == one_login * 3
    assert resolver.sticky == healthy.origin


# -- Fork issue 125: a Cognito 403 or 429 is read by status and sends the password once --


def _forbidden_exception(_request: web.Request) -> web.StreamResponse:
    return web.json_response(
        {"__type": "ForbiddenException", "message": "Request not allowed due to WAF block."},
        status=403,
        content_type="application/x-amz-json-1.1",
    )


# (status, answer, expected retry_after of a 429)
_COGNITO_REFUSALS = [
    (403, _status(403, as_json=False), None),
    (403, _forbidden_exception, None),
    (429, _status(429, as_json=False, retry_after="30"), 30.0),
    (429, _status(429, as_json=True), 60.0),
]
_COGNITO_REFUSAL_IDS = ["403-text", "403-forbidden-exception", "429-text", "429-json"]


@pytest.fixture
async def cognito_retrying(hosts: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[[Responder], Any]:
    """A local Cognito with the connection retries left on (their sleeps are skipped).

    So a refusal that were still read as a connection error would be sent
    again, and the request count shows it.
    """

    async def start(respond: Responder) -> _Cognito:
        flows: list[str] = []

        def record(request: web.Request) -> web.StreamResponse:
            flows.append(json.loads(request["body"])["AuthFlow"])
            return respond(request)

        host = await hosts(record)
        monkeypatch.setattr(portal_auth, "COGNITO_URL", f"{host.origin}/")
        monkeypatch.setattr(portal_auth, "asyncio", SimpleNamespace(sleep=AsyncMock()))
        return _Cognito(host, flows)

    return start


def _assert_cognito_refusal(caught: pytest.ExceptionInfo[Exception], status: int, retry_after: float | None) -> None:
    # Neither proves the password wrong, so neither can open reauth.
    assert not isinstance(caught.value, PGEAuthenticationError)
    if status == 429:
        assert isinstance(caught.value, PGERateLimitError)
        assert caught.value.retry_after == retry_after
        assert caught.value.service == RATE_LIMIT_COGNITO
    else:
        assert isinstance(caught.value, PGEConnectionError)
    assert f"HTTP {status}" in str(caught.value)


@pytest.mark.parametrize(("status", "respond", "retry_after"), _COGNITO_REFUSALS, ids=_COGNITO_REFUSAL_IDS)
async def test_cognito_403_or_429_sends_the_password_once(
    cognito_retrying: Any,
    caplog: pytest.LogCaptureFixture,
    status: int,
    respond: Responder,
    retry_after: float | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    idp = await cognito_retrying(respond)
    rejected = MagicMock()

    with pytest.raises(Exception) as caught:
        await portal_auth.async_login_or_refresh(
            email=EMAIL, password="pw-SENTINEL", refresh_credential=REFRESH, on_password_rejected=rejected
        )

    _assert_cognito_refusal(caught, status, retry_after)
    # One password request: no retry, and no refresh behind the same firewall.
    assert idp.flows == ["USER_PASSWORD_AUTH"]
    rejected.assert_not_called()
    assert "refused the password login" not in caplog.text
    assert "pw-SENTINEL" not in caplog.text


@pytest.mark.parametrize(("status", "respond", "retry_after"), _COGNITO_REFUSALS, ids=_COGNITO_REFUSAL_IDS)
async def test_cognito_403_or_429_on_the_refresh_step_is_read_the_same_way(
    cognito_retrying: Any, status: int, respond: Responder, retry_after: float | None
) -> None:
    idp = await cognito_retrying(respond)

    with pytest.raises(Exception) as caught:
        await portal_auth.async_login_or_refresh(email=EMAIL, password=None, refresh_credential=REFRESH)

    _assert_cognito_refusal(caught, status, retry_after)
    assert idp.flows == ["REFRESH_TOKEN_AUTH"]


async def test_cognito_429_retry_after_is_capped(cognito_retrying: Any) -> None:
    await cognito_retrying(_status(429, as_json=False, retry_after="9999"))

    with pytest.raises(PGERateLimitError) as caught:
        await portal_auth.async_login_or_refresh(email=EMAIL, password="pw-SENTINEL", refresh_credential=None)

    assert caught.value.retry_after == 300.0


@pytest.mark.parametrize(("status", "respond", "retry_after"), _COGNITO_REFUSALS, ids=_COGNITO_REFUSAL_IDS)
async def test_cognito_403_or_429_soft_fails_the_poll_without_reauth(
    cognito_retrying: Any,
    caplog: pytest.LogCaptureFixture,
    status: int,
    respond: Responder,
    retry_after: float | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    idp = await cognito_retrying(respond)
    mgr = _manager()
    coord = _coordinator(mgr)
    prior = _retain(coord)

    data = await _poll(coord)

    assert idp.flows == ["USER_PASSWORD_AUTH"]
    assert data["stale"] is True
    assert data["intervals"] == prior
    coord.hass.config_entries.flow.async_init.assert_not_called()
    assert coord._reauth_requested is False
    assert mgr.password_rejected is False
    assert coord.entry.data.get("password_rejected") is not True
    assert "Authentication failed" not in (coord._last_api_error or "")
    assert EMAIL not in caplog.text
    if retry_after is not None:
        assert 0 < mgr.cognito_rate_limit_remaining_seconds() <= retry_after
        # Item 4: the log names the service that sent the 429.
        assert (coord._last_api_error or "").startswith("Cognito rate limited:")
        assert "after a Cognito rate limit" in caplog.text
        # The cooldown holds the next poll back without a Cognito request.
        await _poll(coord)
        assert idp.flows == ["USER_PASSWORD_AUTH"]
    else:
        assert mgr.cognito_rate_limit_remaining_seconds() == 0


# -- Fork issue 125: a bill PDF 403 stops the PDF sync like a 429 --


async def test_bill_pdf_403_stops_the_sync_and_keeps_what_it_has(
    hosts: Any, session: aiohttp.ClientSession, tmp_path: Any
) -> None:
    refusing = await hosts(_status(403, as_json=False))
    other = await hosts(lambda _request: web.Response(body=PDF, content_type="application/pdf"))
    hass = _pdf_hass(tmp_path)
    coordinator = _pdf_coordinator(
        {"include_billing": True, "download_bill_pdfs": True, "bill_pdf_retention": "all_imported"}
    )
    _pdf_index(coordinator, OLD)
    await _pdf_retain(hass, coordinator, OLD)
    _pdf_index(coordinator, NEW, "2026-08-13")
    coordinator.auth_manager = _auth(_resolver(refusing.origin, other.origin))

    with patch.object(bill_pdf.aiohttp_client, "async_get_clientsession", return_value=session):
        stats = await bill_pdf_sync.async_sync_bill_pdfs(hass, coordinator)

    # One request on the host that refused, then the sync stopped: no request
    # per remaining bill, and no failover.
    assert refusing.seen == [PGE_API_BILL_PDF_PATH]
    assert other.seen == []
    assert stats["failed"] == 1
    assert coordinator.import_store.bill_pdf_last_error == "forbidden"
    # No retry wait was recorded, so the next sync tries again.
    assert all(not e.attempts_by_form for e in coordinator.import_store.bill_pdf_index.values())
    assert _pdf_on_disk(tmp_path) == [f"{OLD}_detailed.pdf"]


# -- Fork issue 125: a PGE API 429 at login is not logged as a Cognito one --


async def test_pge_api_429_at_login_names_the_pge_api(hosts: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    limited = await hosts(_status(429, as_json=False))
    mgr = _manager()
    mgr.host_resolver = _resolver(limited.origin)
    coord = _coordinator(mgr)
    _retain(coord)

    cognito = AsyncMock(return_value={"IdToken": ID_TOKEN, "RefreshToken": "synthetic-refresh"})
    with patch.object(portal_auth, "_cognito_password_auth", cognito):
        await _poll(coord)

    assert (coord._last_api_error or "").startswith("PGE API rate limited:")
    assert "after a PGE API rate limit" in caplog.text
    assert "Cognito" not in caplog.text
    assert EMAIL not in caplog.text
