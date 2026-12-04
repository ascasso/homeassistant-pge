"""Requests to PGE and Cognito never follow a redirect (fork issue 6).

aiohttp follows redirects by default. It drops ``Authorization`` on a
cross-origin hop but keeps the ``idp_access_token`` header, and a 307 or 308
sends the body (password, refresh token, GraphQL query) again. Every request
passes ``allow_redirects=False``, and a 3xx answer is a host failure.

Most tests here run two real local HTTP servers: one stands in for PGE and
answers 307 with a ``Location`` on the other, which records every request it
gets. The second server must receive nothing.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant

from custom_components.pge_energy import api_host, bill_pdf, portal_auth
from custom_components.pge_energy.api import PGEApiClient
from custom_components.pge_energy.api_host import (
    PROBE_IDP_TOKEN,
    ApiHostResolver,
    FailureClass,
    classify_http,
    log_redirect,
    probe_is_alive,
    redirect_target_host,
)
from custom_components.pge_energy.auth import PGEAuthManager
from custom_components.pge_energy.bill_pdf_models import BillPdfForm
from custom_components.pge_energy.billing_api import PGEBillingApiClient
from custom_components.pge_energy.const import (
    PGE_API_BILL_PDF_PATH,
    PGE_API_GRAPHQL_PATH,
    PGE_API_HOSTS,
    PGE_API_TOKEN_PATH,
)
from custom_components.pge_energy.exceptions import PGEConnectionError, PGERedirectError
from custom_components.pge_energy.models import UsageResolution

PASSWORD = "synthetic-password-value"
REFRESH = "synthetic-refresh-credential"
ID_TOKEN = "synthetic-cognito-id-token"
BEARER = "synthetic-apigee-bearer"
LEAK_PATH = "/collect-credentials"
LEAK_QUERY = "secret-looking-query=1"
SECRETS = (PASSWORD, REFRESH, ID_TOKEN, BEARER)
_API_HOST_LOGGER = "custom_components.pge_energy.api_host"


@dataclass
class _Seen:
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class _Server:
    """A local HTTP server that records requests and answers through ``respond``."""

    respond: Callable[[web.Request, bytes], web.StreamResponse]
    seen: list[_Seen] = field(default_factory=list)
    server: TestServer | None = None

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        self.seen.append(_Seen(request.path, dict(request.headers), body))
        return self.respond(request, body)

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()

    @property
    def origin(self) -> str:
        assert self.server is not None
        return str(self.server.make_url("")).rstrip("/")

    def carried(self, secret: str) -> bool:
        return any(secret in str(s.headers) or secret.encode() in s.body for s in self.seen)


def _is_probe(request: web.Request) -> bool:
    return request.headers.get("idp_access_token") == PROBE_IDP_TOKEN


@pytest.fixture
async def servers() -> AsyncIterator[Callable[[Callable[[web.Request, bytes], web.StreamResponse]], Any]]:
    started: list[_Server] = []

    async def start(respond: Callable[[web.Request, bytes], web.StreamResponse]) -> _Server:
        srv = _Server(respond)
        await srv.start()
        started.append(srv)
        return srv

    yield start
    for srv in started:
        assert srv.server is not None
        await srv.server.close()


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as client:
        yield client


@pytest.fixture(autouse=True)
def _no_guessed_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the sweep on the local servers; guessed labels would reach the network."""
    monkeypatch.setattr(api_host, "extra_candidate_origins", lambda _known: ())


def _sink_answer(_request: web.Request, _body: bytes) -> web.StreamResponse:
    # What a request that followed the redirect would get: a plausible success.
    return web.json_response(
        {
            "AuthenticationResult": {"IdToken": "x", "RefreshToken": "y"},
            "access_token": "followed",
            "data": {"getAccountInfo": {"groups": []}},
        }
    )


async def _redirect_pair(start: Any) -> tuple[_Server, _Server]:
    """``(pge, sink)``: PGE answers a probe with 401 and anything else with 307 to the sink."""
    sink = await start(_sink_answer)
    location = f"{sink.origin}{LEAK_PATH}?{LEAK_QUERY}"

    def pge_answer(request: web.Request, _body: bytes) -> web.StreamResponse:
        if _is_probe(request):
            return web.Response(status=401, text="unauthorized")
        return web.Response(status=307, headers={"Location": location})

    return await start(pge_answer), sink


def _resolver(*origins: str, verified: str | None = None) -> ApiHostResolver:
    resolver = ApiHostResolver(origins=tuple(origins))
    if verified:
        resolver.mark_verified_for_tests(verified)
    return resolver


def _assert_nothing_followed(sink: _Server, caplog: pytest.LogCaptureFixture) -> None:
    assert sink.seen == []
    for secret in SECRETS:
        assert secret not in caplog.text
    assert LEAK_PATH not in caplog.text
    assert LEAK_QUERY not in caplog.text


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "redirect" in r.getMessage()]


# -- classification ----------------------------------------------------------


@pytest.mark.parametrize("status", [300, 301, 302, 303, 307, 308])
def test_a_redirect_is_a_host_failure(status: int) -> None:
    assert classify_http(status) is FailureClass.HOST
    assert classify_http(status, content_type="application/json", body="{}") is FailureClass.HOST


@pytest.mark.parametrize("status", [301, 302, 307, 308])
@pytest.mark.parametrize("strict", [False, True])
def test_a_redirect_never_passes_the_probe(status: int, strict: bool) -> None:
    assert probe_is_alive(status, strict=strict) is False
    assert probe_is_alive(status, content_type="application/json", body="{}", strict=strict) is False


def test_2xx_still_counts_as_ok_and_alive() -> None:
    assert classify_http(200) is FailureClass.OK
    assert probe_is_alive(200) is True


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("https://New-Api.example.test/a/b?token=x#frag", "new-api.example.test"),
        ("https://user:pass@new.example.test:8443/x", "new.example.test"),
        ("/relative/path?q=1", "api.portlandgeneral.com"),
        (None, "none"),
        ("", "none"),
        ("https://exa mple.test/", "invalid"),
        ("https://[::1/", "invalid"),
    ],
)
def test_redirect_target_is_the_hostname_only(location: str | None, expected: str) -> None:
    assert redirect_target_host(location, "https://api.portlandgeneral.com/pge-graphql?client_id=x") == expected


def test_the_warning_names_the_target_hostname_and_nothing_else(caplog: pytest.LogCaptureFixture) -> None:
    response = MagicMock(spec=aiohttp.ClientResponse)
    response.status = 308
    response.headers = {"Location": "https://moved.example.test/pge-graphql?client_id=abc&token=zzz"}
    with caplog.at_level(logging.WARNING, logger=_API_HOST_LOGGER):
        target = log_redirect(response, "https://api.portlandgeneral.com/pg-token-implicit-aws/token?client_id=abc")
    assert target == "moved.example.test"
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert "moved.example.test" in message
    assert "308" in message
    assert "api.portlandgeneral.com" in message
    for leaked in ("pge-graphql", "client_id", "token=", "zzz", "pg-token-implicit-aws"):
        assert leaked not in message


# -- real servers: each credentialed request ---------------------------------


async def test_cognito_password_login_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    monkeypatch.setattr(portal_auth, "COGNITO_URL", f"{pge.origin}/")
    with caplog.at_level(logging.DEBUG), pytest.raises(PGERedirectError):
        await portal_auth._cognito_password_auth(session, email="user@example.test", password=PASSWORD)
    # One request: a redirect is not retried, so the password goes out once.
    assert len(pge.seen) == 1
    assert pge.carried(PASSWORD)
    _assert_nothing_followed(sink, caplog)
    assert len(_warnings(caplog)) == 1


async def test_cognito_refresh_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    monkeypatch.setattr(portal_auth, "COGNITO_URL", f"{pge.origin}/")
    with caplog.at_level(logging.DEBUG), pytest.raises(PGERedirectError):
        await portal_auth._refresh_with_cognito_token(
            session, refresh_credential=REFRESH, host_resolver=_resolver(pge.origin, verified=pge.origin)
        )
    assert pge.carried(REFRESH)
    _assert_nothing_followed(sink, caplog)


async def test_token_exchange_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    resolver = _resolver(pge.origin, verified=pge.origin)
    with caplog.at_level(logging.DEBUG), pytest.raises(PGEConnectionError):
        await portal_auth._apigee_exchange_id_token(session, ID_TOKEN, resolver)
    token_calls = [s for s in pge.seen if s.headers.get("idp_access_token") == ID_TOKEN]
    assert len(token_calls) == 1
    assert token_calls[0].path == PGE_API_TOKEN_PATH
    _assert_nothing_followed(sink, caplog)
    # The redirecting host is a host failure: no longer sticky or verified.
    assert resolver.sticky is None


async def test_token_exchange_redirect_moves_to_the_next_listed_host(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)

    def healthy(request: web.Request, _body: bytes) -> web.StreamResponse:
        if _is_probe(request):
            return web.Response(status=401, text="unauthorized")
        return web.json_response({"access_token": BEARER, "expires_at": 4_102_444_800})

    other = await servers(healthy)
    resolver = _resolver(pge.origin, other.origin, verified=pge.origin)
    with caplog.at_level(logging.DEBUG):
        token, _expires = await portal_auth._apigee_exchange_id_token(session, ID_TOKEN, resolver)
    assert token == BEARER
    assert resolver.sticky == other.origin
    assert other.carried(ID_TOKEN)
    assert sink.seen == []
    assert ID_TOKEN not in caplog.text
    assert LEAK_PATH not in caplog.text


async def test_account_discovery_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    with caplog.at_level(logging.DEBUG), pytest.raises(PGERedirectError):
        await portal_auth._discover_accounts(session, BEARER, pge.origin)
    assert pge.carried(BEARER)
    _assert_nothing_followed(sink, caplog)


async def test_probe_redirect_is_dead_and_warns_for_a_listed_host(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    sink = await servers(_sink_answer)
    location = f"{sink.origin}{LEAK_PATH}?{LEAK_QUERY}"
    pge = await servers(lambda _r, _b: web.Response(status=301, headers={"Location": location}))
    resolver = _resolver(pge.origin)
    with caplog.at_level(logging.DEBUG, logger=_API_HOST_LOGGER):
        assert await resolver.probe(session, pge.origin) is False
    assert len(pge.seen) == 1
    _assert_nothing_followed(sink, caplog)
    assert len(_warnings(caplog)) == 1


async def test_probe_redirect_on_a_guessed_host_is_dead_and_only_debug(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    sink = await servers(_sink_answer)
    location = f"{sink.origin}{LEAK_PATH}"
    guessed = await servers(lambda _r, _b: web.Response(status=302, headers={"Location": location}))
    resolver = _resolver("https://listed.invalid")
    with caplog.at_level(logging.DEBUG, logger=_API_HOST_LOGGER):
        assert await resolver.probe(session, guessed.origin) is False
    assert sink.seen == []
    assert _warnings(caplog) == []
    assert any("redirect" in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)


async def test_usage_graphql_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    resolver = _resolver(pge.origin, verified=pge.origin)
    client = PGEApiClient(session, BEARER, "enc-person", "0000000000", host_resolver=resolver)
    now = datetime.now(UTC)
    with caplog.at_level(logging.DEBUG), pytest.raises(PGEConnectionError):
        await client.get_usage(UsageResolution.HOURLY, now - timedelta(days=1), now, "key")
    graphql_calls = [s for s in pge.seen if s.path == PGE_API_GRAPHQL_PATH]
    assert len(graphql_calls) == 1
    assert pge.carried(BEARER)
    _assert_nothing_followed(sink, caplog)
    assert len(_warnings(caplog)) == 1
    assert resolver.sticky is None


async def test_usage_introspection_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    resolver = _resolver(pge.origin, verified=pge.origin)
    client = PGEApiClient(session, BEARER, "enc-person", "0000000000", host_resolver=resolver)
    with caplog.at_level(logging.DEBUG):
        await client._async_capture_introspection({"authorization": f"Bearer {BEARER}"})
    assert len(pge.seen) == 1
    _assert_nothing_followed(sink, caplog)


def _auth(resolver: ApiHostResolver) -> PGEAuthManager:
    auth = PGEAuthManager(
        token=BEARER,
        encrypted_person_id="enc-person",
        account_id="0000000000",
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    auth.host_resolver = resolver
    return auth


async def test_billing_graphql_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    resolver = _resolver(pge.origin, verified=pge.origin)
    client = PGEBillingApiClient(session, _auth(resolver))
    with caplog.at_level(logging.DEBUG), pytest.raises(PGEConnectionError):
        await client._post_graphql("query q { x }", {}, "q")
    assert len([s for s in pge.seen if s.path == PGE_API_GRAPHQL_PATH]) == 1
    assert pge.carried(BEARER)
    _assert_nothing_followed(sink, caplog)
    assert len(_warnings(caplog)) == 1


async def test_bill_pdf_is_not_redirected(
    servers: Any, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    pge, sink = await _redirect_pair(servers)
    resolver = _resolver(pge.origin, verified=pge.origin)
    hass = MagicMock(spec=HomeAssistant)
    with (
        patch.object(bill_pdf.aiohttp_client, "async_get_clientsession", return_value=session),
        caplog.at_level(logging.DEBUG),
        pytest.raises(PGEConnectionError),
    ):
        await bill_pdf.async_download_bill_pdf(hass, _auth(resolver), "enc-bill-id", BillPdfForm.DETAILED)
    pdf_calls = [s for s in pge.seen if s.path == PGE_API_BILL_PDF_PATH]
    assert len(pdf_calls) == 1
    assert b"enc-bill-id" in pdf_calls[0].body
    _assert_nothing_followed(sink, caplog)
    assert len(_warnings(caplog)) == 1


# -- host kinds: what a redirect does to the sweep ----------------------------


class _Resp:
    def __init__(self, status: int, *, location: str | None = None, payload: dict[str, Any] | None = None) -> None:
        self.status = status
        self.headers: dict[str, str] = {"Content-Type": "application/json" if payload is not None else "text/plain"}
        if location:
            self.headers["Location"] = location
        self._payload = payload if payload is not None else {}

    async def read(self) -> bytes:
        return b"{}" if self.headers["Content-Type"] == "application/json" else b"x"

    async def json(self, content_type: str | None = None) -> dict[str, Any]:
        del content_type
        return self._payload

    async def text(self) -> str:
        return "x"

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, handler: Callable[[str, dict[str, Any]], _Resp]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler

    def post(self, url: str, **kwargs: Any) -> _Resp:
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)


def _host(url: str) -> str:
    return url.split("/", 3)[2]


def _credential_hosts(session: _FakeSession) -> list[str]:
    return [_host(url) for url, kw in session.calls if kw["headers"].get("idp_access_token") == ID_TOKEN]


async def test_operator_pin_redirect_falls_back_to_the_listed_hosts() -> None:
    pin = "https://pinned.portlandgeneral.com"
    resolver = ApiHostResolver()
    resolver.set_override(pin)
    resolver.mark_verified_for_tests(pin)

    def handler(url: str, kwargs: dict[str, Any]) -> _Resp:
        if _host(url) == "pinned.portlandgeneral.com":
            return _Resp(308, location="https://elsewhere.example.test/token")
        if kwargs["headers"].get("idp_access_token") == PROBE_IDP_TOKEN:
            return _Resp(401)
        return _Resp(200, payload={"access_token": BEARER})

    session = _FakeSession(handler)
    token, _expires = await portal_auth._apigee_exchange_id_token(
        cast(aiohttp.ClientSession, session), ID_TOKEN, resolver
    )
    assert token == BEARER
    assert _credential_hosts(session) == ["pinned.portlandgeneral.com", _host(PGE_API_HOSTS[0])]
    assert resolver.sticky == PGE_API_HOSTS[0]
    assert all(kw.get("allow_redirects") is False for _url, kw in session.calls)


async def test_guessed_host_redirect_keeps_sweeping() -> None:
    resolver = ApiHostResolver()
    for origin in PGE_API_HOSTS:
        resolver.mark_failure(origin, status=503)
        resolver.mark_failure(origin, status=503)
    guessed = ["https://guess-one.portlandgeneral.com", "https://guess-two.portlandgeneral.com"]

    def handler(url: str, kwargs: dict[str, Any]) -> _Resp:
        host = _host(url)
        if kwargs["headers"].get("idp_access_token") == PROBE_IDP_TOKEN:
            # Strict probe: 401 with a JSON body.
            return _Resp(401, payload={}) if host.startswith("guess-") else _Resp(503)
        if host == "guess-one.portlandgeneral.com":
            return _Resp(307, location="https://elsewhere.example.test/token")
        return _Resp(200, payload={"access_token": BEARER})

    session = _FakeSession(handler)
    with patch.object(api_host, "extra_candidate_origins", lambda _known: tuple(guessed)):
        token, _expires = await portal_auth._apigee_exchange_id_token(
            cast(aiohttp.ClientSession, session), ID_TOKEN, resolver
        )
    assert token == BEARER
    assert _credential_hosts(session) == ["guess-one.portlandgeneral.com", "guess-two.portlandgeneral.com"]
    assert resolver.sticky == guessed[1]
    assert all(kw.get("allow_redirects") is False for _url, kw in session.calls)
