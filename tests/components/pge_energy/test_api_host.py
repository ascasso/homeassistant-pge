"""API host constants, failure class, and failover."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import aiohttp
import pytest

from custom_components.pge_energy.api import PGEApiClient
from custom_components.pge_energy.api_host import (
    FAILURES_BEFORE_OPEN,
    PREFERRED_RECHECK_SECONDS,
    PROBE_IDP_TOKEN,
    ApiHostResolver,
    FailureClass,
    HostOverrideError,
    apply_configured_host,
    bill_pdf_url,
    classify_http,
    forget_resolver,
    graphql_url,
    host_detail,
    parse_host_override,
    probe_is_alive,
    resolve_operator_override,
    token_exchange_url,
)
from custom_components.pge_energy.const import (
    APIGEE_CLIENT_ID,
    PGE_API_BILL_PDF_PATH,
    PGE_API_GRAPHQL_PATH,
    PGE_API_HOST_ENV,
    PGE_API_HOSTS,
    PGE_API_TOKEN_PATH,
)
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGEAuthorizationError,
    PGEConnectionError,
    PGEGraphQLError,
    PGERateLimitError,
)
from custom_components.pge_energy.models import UsageResolution
from custom_components.pge_energy.portal_auth import _apigee_exchange_id_token
from custom_components.pge_energy.store import ImportStoreData

_COMPONENT_ROOT = Path(__file__).resolve().parents[3] / "custom_components"
# The variable removed by fork issue 8. Spelled here only to prove it does nothing.
_REMOVED_ALLOW_FOREIGN_ENV = "PGE_API_HOST_ALLOW_FOREIGN"
# Labels that 0.13 and earlier guessed (fork issue 7).
_FORMER_GUESSED_LABELS = ("api-gw", "gw", "portal", "mobile", "edge")
_LISTED_HOSTNAMES = {origin.removeprefix("https://") for origin in PGE_API_HOSTS}


def test_urls_attach_paths_to_the_preferred_origin() -> None:
    origin = PGE_API_HOSTS[0]
    assert graphql_url() == f"{origin}{PGE_API_GRAPHQL_PATH}"
    assert bill_pdf_url() == f"{origin}{PGE_API_BILL_PDF_PATH}"
    token = token_exchange_url()
    assert token.startswith(f"{origin}{PGE_API_TOKEN_PATH}?")
    assert f"client_id={APIGEE_CLIENT_ID}" in token
    assert "response_type=token" in token


def test_explicit_origin_overrides_the_preferred_host() -> None:
    origin = PGE_API_HOSTS[1]
    assert graphql_url(origin) == f"{origin}{PGE_API_GRAPHQL_PATH}"


def test_portlandgeneral_host_strings_live_only_in_const() -> None:
    hits: list[str] = []
    for path in _COMPONENT_ROOT.rglob("*"):
        if path.suffix not in {".py", ".js", ".json", ".md"}:
            continue
        if path.name == "const.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "portlandgeneral.com" in text:
            hits.append(str(path.relative_to(_COMPONENT_ROOT)))
    assert hits == []


def test_classify_http_matches_the_failure_taxonomy() -> None:
    assert classify_http(200, content_type="application/json", body="{}") is FailureClass.OK
    assert classify_http(503, content_type="text/plain", body="upstream connect error") is FailureClass.HOST
    assert classify_http(502, content_type="text/html", body="<html></html>") is FailureClass.HOST
    assert classify_http(504) is FailureClass.HOST
    assert classify_http(400, content_type="text/plain", body="upstream connect error") is FailureClass.HOST
    assert classify_http(401, content_type="text/plain", body="") is FailureClass.AUTH
    assert classify_http(401, content_type="application/json", body='{"message":"no"}') is FailureClass.AUTH
    assert classify_http(403, content_type="text/html", body="<html>blocked</html>") is FailureClass.FORBIDDEN
    assert classify_http(429, content_type="text/plain", body="slow down") is FailureClass.RATE_LIMIT
    assert (
        classify_http(400, content_type="application/json", body='{"errors":[{"message":"bad"}]}')
        is FailureClass.APPLICATION
    )
    assert classify_http(500, content_type="application/json", body='{"message":"no"}') is FailureClass.APPLICATION
    assert classify_http(501, content_type="text/plain", body="nope") is FailureClass.HOST


def test_host_detail_keeps_the_query_string_out_of_the_message() -> None:
    message = host_detail("Non-JSON auth response (HTTP 503)", token_exchange_url())
    assert "host api.portlandgeneral.com" in message
    assert "client_id" not in message
    assert "Bearer" not in message


class _Resp:
    def __init__(
        self,
        status: int,
        body: bytes = b"",
        content_type: str = "text/plain",
        payload: dict | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self.headers = {"Content-Type": content_type}
        self._payload = payload or {}

    async def read(self) -> bytes:
        return self._body

    async def text(self) -> str:
        return self._body.decode()

    async def json(self, content_type: str | None = None) -> dict:
        del content_type
        return self._payload

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _Session:
    def __init__(self, handler) -> None:  # noqa: ANN001
        self.calls: list[tuple[str, dict]] = []
        self._handler = handler

    def post(self, url: str, **kwargs: object) -> _Resp:
        self.calls.append((url, kwargs))
        result = self._handler(url, kwargs)
        if isinstance(result, Exception):
            raise result
        return result


def test_probe_is_alive_matches_the_unauthenticated_checks() -> None:
    assert probe_is_alive(401, content_type="text/plain", body="") is True
    assert probe_is_alive(400, content_type="application/json", body='{"errors":[]}') is True
    assert probe_is_alive(403, content_type="text/html", body="<html>") is True
    assert probe_is_alive(501, content_type="text/plain", body="no") is True
    assert probe_is_alive(503, content_type="text/plain", body="upstream connect error") is False
    assert probe_is_alive(400, content_type="text/plain", body="upstream connect error") is False


@pytest.mark.asyncio
async def test_acquire_stops_at_the_first_live_probe() -> None:
    def handler(url: str, _kwargs: dict) -> _Resp:
        if url.startswith(PGE_API_HOSTS[0]):
            return _Resp(503, b"upstream connect error")
        return _Resp(401, b"")

    session = _Session(handler)
    resolver = ApiHostResolver()
    origin = await resolver.acquire(session)  # type: ignore[arg-type]
    assert origin == PGE_API_HOSTS[1]
    assert len(session.calls) == 2
    assert session.calls[0][1]["headers"]["idp_access_token"] == PROBE_IDP_TOKEN


def test_parse_host_override_accepts_a_utility_origin() -> None:
    assert parse_host_override("https://API.portlandgeneral.com/") == "https://api.portlandgeneral.com"
    assert parse_host_override("  ") is None
    assert parse_host_override(None) is None


@pytest.mark.parametrize(
    "raw",
    [
        "http://api.portlandgeneral.com",
        "https://user:secret@api.portlandgeneral.com",
        "https://api.portlandgeneral.com/pge-graphql",
        "https://api.portlandgeneral.com?client_id=secret",
        "https://evil.example",
        "https://api.portlandgeneral.com:8443",
    ],
)
def test_parse_host_override_rejects_unsafe_origins(raw: str) -> None:
    with pytest.raises(HostOverrideError):
        parse_host_override(raw)


@pytest.mark.parametrize("raw", ["https://gw.example", "https://api.portlandgeneral.com.evil.example"])
def test_foreign_host_is_rejected_even_with_the_removed_opt_in(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fork issue 8: nothing accepts a host outside the utility domain."""
    monkeypatch.setenv(_REMOVED_ALLOW_FOREIGN_ENV, "1")
    with pytest.raises(HostOverrideError):
        parse_host_override(raw)


def test_environment_override_wins_over_the_option(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PGE_API_HOST_ENV, "https://edge.portlandgeneral.com")
    assert resolve_operator_override("https://api.portlandgeneral.com") == "https://edge.portlandgeneral.com"


def test_invalid_environment_override_is_dropped_without_logging_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(PGE_API_HOST_ENV, "https://user:secret@evil.example/path?token=abc")
    with caplog.at_level(logging.WARNING, logger="custom_components.pge_energy.api_host"):
        assert resolve_operator_override("https://api.portlandgeneral.com") is None
    assert "secret" not in caplog.text
    assert "token=abc" not in caplog.text


@pytest.mark.asyncio
async def test_dead_override_is_probed_then_skipped(caplog: pytest.LogCaptureFixture) -> None:
    resolver = ApiHostResolver()
    override = "https://gw.portlandgeneral.com"

    def handler(url: str, _kwargs: dict) -> _Resp:
        if url.startswith(override):
            return _Resp(503, b"upstream connect error")
        return _Resp(401, b"")

    session = _Session(handler)
    with caplog.at_level(logging.INFO, logger="custom_components.pge_energy.api_host"):
        resolver.set_override(override)
        origin = await resolver.acquire(session)  # type: ignore[arg-type]
    assert origin == PGE_API_HOSTS[0]
    assert "PGE API host override: gw.portlandgeneral.com" in caplog.text
    before = len(caplog.records)
    resolver.set_override(override)
    assert len(caplog.records) == before


def test_api_host_snapshot_round_trips_without_tokens() -> None:
    resolver = ApiHostResolver(now=lambda: 1_000.0)
    resolver.mark_verified_for_tests(PGE_API_HOSTS[0])
    resolver.mark_failure(PGE_API_HOSTS[1], status=503)
    resolver.mark_failure(PGE_API_HOSTS[1], status=503)
    raw = resolver.snapshot()
    assert "Bearer" not in str(raw)
    loaded = ImportStoreData.from_dict(ImportStoreData(account_key="k", api_host=raw).to_dict())
    assert loaded.api_host is not None
    assert loaded.api_host["sticky"] == PGE_API_HOSTS[0]
    assert ImportStoreData.from_dict({"account_key": "k"}).api_host is None
    other = ApiHostResolver()
    other.restore({"sticky": "https://evil.example"})
    assert other.sticky is None


def _hostname(url: str) -> str:
    return url.split("/", 3)[2]


def _everything_else_is_alive(url: str, _kwargs: dict) -> _Resp:
    """Listed hosts are dead. Any other host answers like a live Apigee token route."""
    if _hostname(url) in _LISTED_HOSTNAMES:
        return _Resp(503, b"upstream connect error")
    return _Resp(401, b"{}", "application/json")


def test_candidates_are_only_the_listed_hosts() -> None:
    assert ApiHostResolver().candidates() == list(PGE_API_HOSTS)


@pytest.mark.asyncio
async def test_both_listed_hosts_down_contacts_no_other_host() -> None:
    """Fork issue 7: no sweep past ``api`` and ``apix``; the poll soft-fails as a host failure."""
    resolver = ApiHostResolver()
    session = _Session(_everything_else_is_alive)
    with pytest.raises(PGEConnectionError, match="PGE API host unavailable"):
        await resolver.acquire(cast(aiohttp.ClientSession, session))
    assert [_hostname(url) for url, _kwargs in session.calls] == [
        "api.portlandgeneral.com",
        "apix.portlandgeneral.com",
    ]
    assert resolver.sticky is None


@pytest.mark.asyncio
async def test_token_exchange_with_both_listed_hosts_down_sends_no_credential() -> None:
    resolver = ApiHostResolver()
    session = _Session(_everything_else_is_alive)
    with pytest.raises(PGEConnectionError):
        await _apigee_exchange_id_token(cast(aiohttp.ClientSession, session), "id-token", resolver)
    assert {_hostname(url) for url, _kwargs in session.calls} == _LISTED_HOSTNAMES
    assert all(kwargs["headers"]["idp_access_token"] == PROBE_IDP_TOKEN for _url, kwargs in session.calls)


@pytest.mark.asyncio
async def test_cooled_listed_hosts_still_contact_no_other_host() -> None:
    resolver = ApiHostResolver()
    for origin in PGE_API_HOSTS:
        for _ in range(FAILURES_BEFORE_OPEN):
            resolver.mark_failure(origin, status=503)
    session = _Session(_everything_else_is_alive)
    with pytest.raises(PGEConnectionError):
        await resolver.acquire(cast(aiohttp.ClientSession, session))
    # Only the preferred host is probed once while both listed hosts cool down.
    assert [_hostname(url) for url, _kwargs in session.calls] == ["api.portlandgeneral.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["env", "option"])
@pytest.mark.parametrize("raw", ["https://gw.example", "not a url", "https://api.portlandgeneral.com/path"])
async def test_invalid_override_is_ignored_and_the_listed_hosts_are_used(
    source: str,
    raw: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A foreign or malformed pin (only possible before fork issue 8) does not fail setup."""
    monkeypatch.setenv(_REMOVED_ALLOW_FOREIGN_ENV, "1")
    if source == "env":
        monkeypatch.setenv(PGE_API_HOST_ENV, raw)
        option = None
    else:
        monkeypatch.delenv(PGE_API_HOST_ENV, raising=False)
        option = raw
    try:
        with caplog.at_level(logging.WARNING, logger="custom_components.pge_energy.api_host"):
            resolver = apply_configured_host(option, "entry-invalid-pin")
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "Ignoring invalid PGE API host override" in warnings[0].getMessage()
        assert resolver.candidates() == list(PGE_API_HOSTS)
        session = _Session(lambda _url, _kwargs: _Resp(401, b""))
        origin = await resolver.acquire(cast(aiohttp.ClientSession, session))
        assert origin == PGE_API_HOSTS[0]
        assert [_hostname(url) for url, _kwargs in session.calls] == ["api.portlandgeneral.com"]
    finally:
        forget_resolver("entry-invalid-pin")


@pytest.mark.asyncio
@pytest.mark.parametrize("label", _FORMER_GUESSED_LABELS)
async def test_pin_on_a_former_guessed_label_is_honoured(label: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PGE_API_HOST_ENV, raising=False)
    pin = f"https://{label}.portlandgeneral.com"
    try:
        resolver = apply_configured_host(pin, "entry-pin")
        assert resolver.candidates() == [pin, *PGE_API_HOSTS]
        session = _Session(lambda _url, _kwargs: _Resp(401, b""))
        assert await resolver.acquire(cast(aiohttp.ClientSession, session)) == pin
        assert [_hostname(url) for url, _kwargs in session.calls] == [f"{label}.portlandgeneral.com"]
    finally:
        forget_resolver("entry-pin")


def _store_from_an_older_version() -> dict:
    """What 0.13 could persist after a switch to a guessed label."""
    return {
        "sticky": "https://gw.portlandgeneral.com",
        "last_known_good": "https://gw.portlandgeneral.com",
        "last_switch_at": 900.0,
        "last_switch_reason": "credential-free probe succeeded",
        "health": {
            "https://api.portlandgeneral.com": {
                "consecutive_failures": 1,
                "cooldown_until": 0,
                "cooldown_step": 0,
            },
            "https://api-gw.portlandgeneral.com": {
                "consecutive_failures": 0,
                "cooldown_until": 5_000.0,
                "cooldown_step": 1,
            },
            "https://gw.portlandgeneral.com": {
                "consecutive_failures": 1,
                "cooldown_until": 0,
                "cooldown_step": 0,
            },
        },
    }


@pytest.mark.asyncio
async def test_saved_guessed_host_state_is_dropped_on_load(caplog: pytest.LogCaptureFixture) -> None:
    stored = ImportStoreData.from_dict(
        ImportStoreData(account_key="k", api_host=_store_from_an_older_version()).to_dict()
    )
    resolver = ApiHostResolver(now=lambda: 1_000.0)
    with caplog.at_level(logging.INFO, logger="custom_components.pge_energy.api_host"):
        resolver.restore(stored.api_host)
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    assert "api-gw.portlandgeneral.com, gw.portlandgeneral.com" in infos[0].getMessage()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert resolver.sticky is None
    assert resolver.last_switch_reason is None
    assert resolver.last_switch_at is None
    snapshot = resolver.snapshot()
    assert snapshot["last_known_good"] is None
    assert set(snapshot["health"]) == {"https://api.portlandgeneral.com"}
    assert "gw.portlandgeneral.com" not in str(snapshot)
    assert resolver.candidates() == list(PGE_API_HOSTS)
    session = _Session(lambda _url, _kwargs: _Resp(401, b""))
    assert await resolver.acquire(cast(aiohttp.ClientSession, session)) == PGE_API_HOSTS[0]
    assert [_hostname(url) for url, _kwargs in session.calls] == ["api.portlandgeneral.com"]


def test_saved_state_for_the_current_pin_is_kept(caplog: pytest.LogCaptureFixture) -> None:
    resolver = ApiHostResolver(now=lambda: 1_000.0)
    resolver.set_override("https://gw.portlandgeneral.com")
    with caplog.at_level(logging.INFO, logger="custom_components.pge_energy.api_host"):
        resolver.restore(_store_from_an_older_version())
    assert resolver.sticky == "https://gw.portlandgeneral.com"
    assert resolver.last_switch_reason == "credential-free probe succeeded"
    assert set(resolver.snapshot()["health"]) == {
        "https://api.portlandgeneral.com",
        "https://gw.portlandgeneral.com",
    }
    assert "api-gw.portlandgeneral.com" in caplog.text
    assert resolver.candidates()[0] == "https://gw.portlandgeneral.com"


def test_restore_of_a_clean_snapshot_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    source = ApiHostResolver(now=lambda: 1_000.0)
    source.mark_verified_for_tests(PGE_API_HOSTS[1])
    source.mark_failure(PGE_API_HOSTS[0], status=503)
    resolver = ApiHostResolver(now=lambda: 1_000.0)
    with caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.api_host"):
        resolver.restore(source.snapshot())
    assert caplog.records == []
    assert resolver.sticky == PGE_API_HOSTS[1]


def test_circuit_breaker_still_probes_a_cooled_preferred_host() -> None:
    resolver = ApiHostResolver(now=lambda: 1_000.0)
    host = PGE_API_HOSTS[0]
    other = PGE_API_HOSTS[1]
    for _ in range(FAILURES_BEFORE_OPEN):
        resolver.mark_failure(host, status=503)
    assert host in resolver.candidates()
    for _ in range(FAILURES_BEFORE_OPEN):
        resolver.mark_failure(other, status=503)
    chosen = resolver.candidates()
    assert host in chosen
    assert other not in chosen
    resolver.mark_success(host, reason="recovered")
    assert resolver.sticky == host


def test_clearing_the_override_leaves_the_old_pin() -> None:
    resolver = ApiHostResolver()
    pin = "https://gw.portlandgeneral.com"
    resolver.set_override(pin)
    resolver.mark_success(pin, reason="operator override passed the credential-free probe")
    resolver.set_override(None)
    assert resolver.sticky is None
    assert resolver.candidates()[0] == PGE_API_HOSTS[0]


def test_each_entry_keeps_its_own_override() -> None:
    try:
        first = apply_configured_host("https://apix.portlandgeneral.com", "entry-a")
        second = apply_configured_host(None, "entry-b")
        assert first is not second
        assert first.candidates()[0] == "https://apix.portlandgeneral.com"
        assert second.candidates()[0] == PGE_API_HOSTS[0]
    finally:
        forget_resolver("entry-a")
        forget_resolver("entry-b")


@pytest.mark.asyncio
async def test_return_to_preferred_when_the_higher_host_recovers(caplog: pytest.LogCaptureFixture) -> None:
    clock = {"now": 0.0}
    resolver = ApiHostResolver(now=lambda: clock["now"])
    resolver.mark_verified_for_tests(PGE_API_HOSTS[1])
    clock["now"] = PREFERRED_RECHECK_SECONDS
    session = _Session(lambda _url, _kwargs: _Resp(401, b""))
    with caplog.at_level(logging.INFO, logger="custom_components.pge_energy.api_host"):
        origin = await resolver.acquire(session)  # type: ignore[arg-type]
    assert origin == PGE_API_HOSTS[0]
    assert len(session.calls) == 1
    assert "PGE API host changed:" in caplog.text
    clock["now"] += 10
    session.calls.clear()
    again = await resolver.acquire(session)  # type: ignore[arg-type]
    assert again == PGE_API_HOSTS[0]
    assert session.calls == []


@pytest.mark.asyncio
async def test_listed_host_text_plain_401_stays_an_auth_error() -> None:
    resolver = ApiHostResolver()
    resolver.mark_verified_for_tests(PGE_API_HOSTS[0])
    session = _Session(lambda _url, _kwargs: _Resp(401, b"denied"))
    with pytest.raises(PGEAuthenticationError):
        await _apigee_exchange_id_token(session, "id-token", resolver)  # type: ignore[arg-type]
    assert len(session.calls) == 1
    assert session.calls[0][0].startswith(PGE_API_HOSTS[0])
    assert resolver.sticky == PGE_API_HOSTS[0]


@pytest.mark.asyncio
async def test_operator_pin_401_stays_an_auth_error() -> None:
    resolver = ApiHostResolver()
    pin = "https://gw.portlandgeneral.com"
    resolver.set_override(pin)
    resolver.mark_verified_for_tests(pin)

    def handler(url: str, kwargs: dict) -> _Resp:
        del url
        token = kwargs["headers"]["idp_access_token"]
        if token == PROBE_IDP_TOKEN:
            return _Resp(503, b"down")
        return _Resp(401, b"denied")

    session = _Session(handler)
    with pytest.raises(PGEAuthenticationError):
        await _apigee_exchange_id_token(session, "id-token", resolver)  # type: ignore[arg-type]
    credential_hosts = [
        url.split("/", 3)[2]
        for url, kwargs in session.calls
        if kwargs["headers"]["idp_access_token"] != PROBE_IDP_TOKEN
    ]
    assert credential_hosts == ["gw.portlandgeneral.com"]
    assert resolver.sticky == pin


@pytest.mark.asyncio
async def test_usage_401_does_not_probe_a_second_host() -> None:
    resolver = ApiHostResolver()
    resolver.mark_verified_for_tests(PGE_API_HOSTS[0])
    session = _Session(lambda _url, _kwargs: _Resp(401, b"no"))
    client = PGEApiClient(session, "secret-token", "enc", "acct", host_resolver=resolver)  # type: ignore[arg-type]
    with pytest.raises(PGEAuthenticationError):
        await client.get_usage(UsageResolution.HOURLY, datetime.now(UTC), datetime.now(UTC), "key")
    assert len(session.calls) == 1
    assert session.calls[0][0].startswith(PGE_API_HOSTS[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (403, PGEAuthorizationError),
        (429, PGERateLimitError),
    ],
)
async def test_auth_and_rate_limit_do_not_fail_over(status: int, expected: type[Exception]) -> None:
    resolver = ApiHostResolver()
    resolver.mark_verified_for_tests(PGE_API_HOSTS[0])
    session = _Session(lambda _url, _kwargs: _Resp(status, b"no"))
    client = PGEApiClient(session, "secret-token", "enc", "acct", host_resolver=resolver)  # type: ignore[arg-type]
    with pytest.raises(expected):
        await client.get_usage(UsageResolution.HOURLY, datetime.now(UTC), datetime.now(UTC), "key")
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_graphql_errors_stay_on_the_host_that_answered() -> None:
    resolver = ApiHostResolver()
    resolver.mark_verified_for_tests(PGE_API_HOSTS[0])
    payload = {"errors": [{"message": "Something unexpected happened"}]}
    session = _Session(lambda _url, _kwargs: _Resp(200, b"{}", "application/json", payload))
    client = PGEApiClient(session, "secret-token", "enc", "acct", host_resolver=resolver)  # type: ignore[arg-type]
    with pytest.raises(PGEGraphQLError):
        await client.get_usage(UsageResolution.HOURLY, datetime.now(UTC), datetime.now(UTC), "key")
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_usage_timeout_fails_over_once_and_hides_the_bearer(caplog: pytest.LogCaptureFixture) -> None:
    resolver = ApiHostResolver()
    resolver.mark_verified_for_tests(PGE_API_HOSTS[0])

    def handler(url: str, kwargs: dict) -> _Resp | Exception:
        headers = kwargs.get("headers") or {}
        if headers.get("idp_access_token") == PROBE_IDP_TOKEN:
            return _Resp(401, b"")
        del url
        return aiohttp.ClientConnectionError("down")

    session = _Session(handler)
    client = PGEApiClient(session, "secret-token", "enc", "acct", host_resolver=resolver)  # type: ignore[arg-type]
    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.pge_energy.api_host"),
        pytest.raises(PGEConnectionError) as excinfo,
    ):
        await client.get_usage(UsageResolution.HOURLY, datetime.now(UTC), datetime.now(UTC), "key")
    assert "secret-token" not in str(excinfo.value)
    credential_calls = [url for url, kwargs in session.calls if "idp_access_token" not in (kwargs.get("headers") or {})]
    assert len(credential_calls) == 2


@pytest.mark.asyncio
async def test_acquire_reports_each_probed_host() -> None:
    def handler(url: str, _kwargs: dict) -> _Resp:
        return _Resp(503, b"upstream connect error")

    resolver = ApiHostResolver()
    with pytest.raises(PGEConnectionError) as excinfo:
        await resolver.acquire(_Session(handler))  # type: ignore[arg-type]

    message = str(excinfo.value)
    assert message.startswith("PGE API host unavailable (probes: ")
    assert "api.portlandgeneral.com=503" in message
    assert "apix.portlandgeneral.com=503" in message


@pytest.mark.asyncio
async def test_acquire_reports_no_response_on_connect_error() -> None:
    def handler(url: str, _kwargs: dict) -> _Resp | Exception:
        return aiohttp.ClientConnectionError("down")

    resolver = ApiHostResolver()
    with pytest.raises(PGEConnectionError) as excinfo:
        await resolver.acquire(_Session(handler))  # type: ignore[arg-type]

    message = str(excinfo.value)
    assert message.startswith("PGE API host unavailable (probes: ")
    assert "api.portlandgeneral.com=no-response" in message
    assert "apix.portlandgeneral.com=no-response" in message


@pytest.mark.asyncio
async def test_acquire_probe_status_is_isolated_per_sweep() -> None:
    """Each failed acquire() sweep reports only its own probes, no stale data."""

    def fail_handler(url: str, _kwargs: dict) -> _Resp:
        return _Resp(503, b"upstream connect error")

    # First failed sweep
    resolver1 = ApiHostResolver()
    with pytest.raises(PGEConnectionError) as excinfo:
        await resolver1.acquire(_Session(fail_handler))  # type: ignore[arg-type]
    message1 = str(excinfo.value)
    assert message1.startswith("PGE API host unavailable (probes: ")
    assert "api.portlandgeneral.com=503" in message1
    assert "apix.portlandgeneral.com=503" in message1
    assert message1 == "PGE API host unavailable (probes: api.portlandgeneral.com=503, apix.portlandgeneral.com=503)"

    # Successful acquire on a new resolver
    def success_handler(url: str, _kwargs: dict) -> _Resp:
        return _Resp(401, b"")

    resolver2 = ApiHostResolver()
    origin = await resolver2.acquire(_Session(success_handler))  # type: ignore[arg-type]
    assert origin == PGE_API_HOSTS[0]

    # Second failed sweep on another new resolver - should report same probes
    resolver3 = ApiHostResolver()
    with pytest.raises(PGEConnectionError) as excinfo:
        await resolver3.acquire(_Session(fail_handler))  # type: ignore[arg-type]
    message2 = str(excinfo.value)
    assert message2.startswith("PGE API host unavailable (probes: ")
    assert "api.portlandgeneral.com=503" in message2
    assert "apix.portlandgeneral.com=503" in message2
    # Messages should be identical (same probes, same statuses)
    assert message1 == message2
