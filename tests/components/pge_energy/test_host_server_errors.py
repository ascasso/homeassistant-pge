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
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import bill_pdf, portal_auth
from custom_components.pge_energy.api import PGEApiClient
from custom_components.pge_energy.api_host import PROBE_IDP_TOKEN, ApiHostResolver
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
    PGEAuthenticationError,
    PGEConnectionError,
    PGERedirectError,
)
from custom_components.pge_energy.models import UsageResolution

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


@pytest.mark.parametrize("status", [500, 502, 503, 504, 400, 403, 429])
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
        (_discovery_fails, [PGE_API_TOKEN_PATH, PGE_API_GRAPHQL_PATH], []),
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
    # Token exchange tried both listed hosts; discovery stayed on the host that issued the bearer.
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
