"""A fake PGE backend for end-to-end tests, faked at the HTTP layer.

Every request the integration makes goes through ``aiohttp.ClientSession._request``:
Home Assistant's shared session (usage, billing) and the private
session that ``portal_auth`` opens for each login (Cognito, Apigee, account
discovery). ``FakePgeBackend.patch()`` replaces that one method for the duration
of a test and answers like the live services do, so no integration function is
patched and no request reaches the network.

Requests the fake does not know are recorded in ``unmatched`` and raise
``UnmockedRequestError``. The integration catches most exceptions on purpose
(soft-fail), so a test must also assert ``backend.unmatched == []``; the
``e2e`` fixture in ``test_end_to_end.py`` does that at teardown. Loopback
requests (Home Assistant's own test client) pass through to the real method.

Extending it: add a branch to ``_route`` for a new host or path, or a handler
to ``_graphql_handlers`` for a new GraphQL ``operationName``. Response shapes
come from ``tests/fixtures`` and ``docs/DATA_CONTRACT.md``; keep every value
synthetic, because ``scripts/scan_secrets.py`` scans this file.

Usage is generated, not stored: ``hourly_kwh``/``hourly_amount``/``hourly_temp``
give one value per Pacific hour, and DAILY/MONTHLY rows are sums of those
hours, so a test can compute every expected number from the same functions.

Switches a test can flip between polls (fork issue 202, the alert test):
``account_detail`` is the ``getAccountDetailList`` answer (``issue_bill``
replaces its bill, ``autopay_enrolled`` its Auto Pay flag),
``time_of_day_enrolled`` sets Time of Day enrollment in the program list and
in its detail answer, ``usage_error_status`` makes every
``GetUsageCompare`` answer that HTTP status, and ``tod_summary`` is the
``timeOfDaySummaryInfo`` of the ``getAccountDetails`` answer (null by
default, fork issue 214), and ``sms_code`` turns SMS MFA on for the account:
every password sign-in, the config flow's SRP one and a background
``USER_PASSWORD_AUTH`` alike, then answers with an SMS_MFA challenge and
counts a text in ``sms_sent`` (fork pull request 227).
"""

from __future__ import annotations

import base64
import copy
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import aiohttp
from multidict import CIMultiDict
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse
from yarl import URL

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PACIFIC = ZoneInfo("America/Los_Angeles")

COGNITO_HOST = "cognito-idp.us-west-2.amazonaws.com"
COGNITO_CLIENT_ID = "4q9nbgmi0gcks5t7d6fkhubfnm"
COGNITO_DEVICE_KEY = "us-west-2_synthetic-device"
COGNITO_REFRESH = "SYNTHETIC_COGNITO_REFRESH"
COGNITO_TARGET = "AWSCognitoIdentityProviderService."
APIGEE_TOKEN_LIFETIME = timedelta(hours=1)
_SRP_USER = "synthetic-user-id"
_SRP_SESSION = "synthetic-srp-session"
_SMS_SESSION = "synthetic-sms-session"
_SECRET_BLOCK = base64.b64encode(b"synthetic-cognito-secret-block").decode("ascii")
APIGEE_CLIENT_ID = "rHuS10KrfsLwFAr2sZ7MHh7oHELGx6YK"
API_HOST = "api.portlandgeneral.com"
TOKEN_PATH = "/pg-token-implicit-aws/token"
GRAPHQL_PATH = "/pge-graphql"
BILL_PDF_PATH = "/pge-bill-api/pdf/bills"

_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class UnmockedRequestError(AssertionError):
    """The integration asked for something the fake backend does not serve."""


# ---------------------------------------------------------------------------
# Deterministic usage. One real hour is large on purpose: 19.50 kWh ($3.12) at
# local midnight of BIG_MIDNIGHT. The removed ``DAILY_LUMP_MIN_KWH=12`` rule
# (fork issue 45) took such an hour for a DAILY total and zeroed the other 23
# hours; a midnight value this size keeps the end-to-end test guarding that.
# ---------------------------------------------------------------------------

BIG_MIDNIGHT = date(2026, 7, 20)
BIG_MIDNIGHT_KWH = Decimal("19.50")


def hourly_kwh(local_start: datetime) -> Decimal:
    """kWh for the Pacific hour that starts at ``local_start`` (0.40 to 1.75, one 19.50)."""
    if local_start.date() == BIG_MIDNIGHT and local_start.hour == 0:
        return BIG_MIDNIGHT_KWH
    return Decimal("0.40") + Decimal("0.05") * local_start.hour + Decimal("0.10") * (local_start.day % 3)


def hourly_amount(local_start: datetime) -> Decimal:
    """PGE usage-estimate dollars for that hour, a flat 16 cents per kWh."""
    return (hourly_kwh(local_start) * Decimal("0.16")).quantize(Decimal("0.0001"))


def hourly_temp(local_start: datetime) -> int:
    """Outdoor temperature in whole degrees F, as PGE sends it for HOURLY."""
    return 58 + local_start.hour // 2


def local_hours(day: date) -> list[datetime]:
    """The Pacific hour starts of one local day (23, 24, or 25 of them)."""
    start = datetime(day.year, day.month, day.day, tzinfo=PACIFIC)
    end_day = day + timedelta(days=1)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=PACIFIC)
    hours: list[datetime] = []
    cursor = start.astimezone(UTC)
    while cursor < end.astimezone(UTC):
        hours.append(cursor.astimezone(PACIFIC))
        cursor += timedelta(hours=1)
    return hours


def day_kwh(day: date) -> Decimal:
    return sum((hourly_kwh(h) for h in local_hours(day)), Decimal(0))


def day_amount(day: date) -> Decimal:
    return sum((hourly_amount(h) for h in local_hours(day)), Decimal(0))


def day_temp(day: date) -> Decimal:
    """DAILY outdoor temperature: the day's hourly mean, two decimals."""
    temps = [hourly_temp(h) for h in local_hours(day)]
    return (Decimal(sum(temps)) / len(temps)).quantize(Decimal("0.01"))


def _utc_z(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _pacific_midnight_z(day: date) -> str:
    """A portal ``billDetails`` date: Pacific midnight as UTC (``2026-07-13T07:00:00.000Z``)."""
    return _utc_z(datetime(day.year, day.month, day.day, tzinfo=PACIFIC))


def _parse_params_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _hourly_row(local_start: datetime) -> dict[str, Any]:
    return {
        "efficientSimilarHomesKwh": None,
        # "21-JUL-2026 00:00:00", Pacific local time.
        "intervalTime": f"{local_start.day:02d}-{_MONTHS[local_start.month - 1]}-{local_start:%Y %H:%M:%S}",
        "kwh": str(hourly_kwh(local_start)),
        "intervalSize": 900,
        "usageStatus": "kWh-Delivered",
        "rank": None,
        "similarHomesKwh": None,
        "amount": float(hourly_amount(local_start)),
        "startDate": None,
        "endDate": None,
        "temperature": str(hourly_temp(local_start)),
    }


def _coarse_row(start_day: date, end_day: date, days: list[date], *, daily: bool) -> dict[str, Any]:
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=PACIFIC)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=PACIFIC)
    kwh = sum((day_kwh(d) for d in days), Decimal(0))
    amount = sum((day_amount(d) for d in days), Decimal(0))
    return {
        "efficientSimilarHomesKwh": None,
        "intervalTime": f"{start_day.isoformat()}-00.00.00",
        "kwh": str(kwh),
        "intervalSize": None,
        "usageStatus": None,
        "rank": None,
        "similarHomesKwh": None,
        # DAILY and MONTHLY amounts are whole dollars on the live API.
        "amount": int(amount.quantize(Decimal(1))),
        "startDate": _utc_z(start),
        "endDate": _utc_z(end),
        # One DAILY row is one day; MONTHLY rows carry no temperature.
        "temperature": str(day_temp(days[0])) if daily and days else None,
    }


def _load_fixture(relpath: str) -> Any:
    return json.loads((FIXTURES / relpath).read_text(encoding="utf-8"))


def _base64_bytes(value: Any) -> bytes:
    if not isinstance(value, str):
        return b""
    try:
        return base64.b64decode(value, validate=True)
    except ValueError:
        return b""


@dataclass
class RecordedRequest:
    method: str
    url: URL
    headers: CIMultiDict[str]
    json: Any
    operation: str | None = None


@dataclass
class FakePgeBackend:
    """Stateful fake of Cognito, Apigee, and PGE GraphQL.

    The integration fetches nothing from the public portlandgeneral.com pages
    (rates ship with releases, fork issue 50), so a request there is unmatched.
    """

    email: str
    account_id: str
    # Exclusive end of the newest published hour. PGE publishes overnight.
    published_end: datetime
    # First local day with usage (days before it have no PGE history).
    service_start: date
    requests: list[RecordedRequest] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    # Checked by ``USER_PASSWORD_AUTH`` (a background login of a password
    # entry). The SRP proof of the config flow is checked for format only.
    password: str = ""
    srp_logins: int = 0
    password_logins: int = 0
    refresh_logins: int = 0
    # Set: the account has SMS MFA on, so every password sign-in (SRP or
    # ``USER_PASSWORD_AUTH``) answers with an SMS_MFA challenge and texts the
    # phone (``sms_sent``). A test may set it after setup, as PGE turning MFA on.
    sms_code: str | None = None
    sms_sent: int = 0
    sms_verifications: int = 0
    device_confirmed: bool = False
    probes: int = 0
    ptr_events: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"eventDate": "2026-06-24", "eventEarnedCredit": 1.85},
            {"eventDate": "2026-07-08", "eventEarnedCredit": 1.85},
        ]
    )
    # The ``billInfo`` form of ``getAccountDetailList``; mutable between polls.
    account_detail: dict[str, Any] = field(
        default_factory=lambda: copy.deepcopy(_load_fixture("billing/get_account_detail_list.json"))
    )
    autopay_enrolled: bool = True
    # Time of Day enrollment, in the status list and in the detail answer
    # (the detail answer corrects the list, so both must agree).
    time_of_day_enrolled: bool = False
    # Set to answer every GetUsageCompare with this HTTP status and a JSON
    # error body. JSON makes it an application failure, not a dead host, so
    # the integration does not fail over to apix (which the fake does not serve).
    usage_error_status: int | None = None
    # ``timeOfDaySummaryInfo`` of the ``getAccountDetails`` answer (fork issue
    # 214). Null by default, as PGE answers an account with no comparison yet.
    tod_summary: dict[str, Any] | None = None
    _issued_id_tokens: set[str] = field(default_factory=set)
    _issued_access_tokens: dict[str, datetime] = field(default_factory=dict)
    _challenge_session: str | None = None
    _unconfirmed_device_access_token: str | None = None

    # -- switches -------------------------------------------------------------

    def issue_bill(
        self,
        *,
        bill_date: date,
        period_start: date,
        period_end: date,
        amount_due: float,
        due_date: date,
        kwh: int,
    ) -> None:
        """Replace the current bill and the amount due, as PGE does when a statement closes."""
        bill_info = self.account_detail["getAccountDetailList"]["accounts"][0]["billInfo"]
        bill_info["amountDue"] = amount_due
        # billInfo dates are date-only; billDetails dates are Pacific midnight.
        bill_info["dueDate"] = due_date.strftime("%m/%d/%Y")
        details = bill_info["billDetails"]
        details.update(
            {
                "amountDue": amount_due,
                "totalCurrentCharges": amount_due,
                "kwh": kwh,
                "billDate": _pacific_midnight_z(bill_date),
                "dueDate": _pacific_midnight_z(due_date),
                "billingPeriodStartDate": _pacific_midnight_z(period_start),
                "billingPeriodEndDate": _pacific_midnight_z(period_end),
            }
        )

    # -- installation -------------------------------------------------------

    @contextmanager
    def patch(self) -> Iterator[FakePgeBackend]:
        """Route every aiohttp request in the process through this backend."""
        original = aiohttp.ClientSession._request
        backend = self

        async def _request(session: aiohttp.ClientSession, method: str, str_or_url: Any, **kwargs: Any):
            url = URL(str(str_or_url))
            if url.host in _LOOPBACK:
                return await original(session, method, str_or_url, **kwargs)
            params = kwargs.get("params")
            if params:
                url = url.update_query(params)
            return backend.handle(method, url, kwargs.get("headers"), kwargs.get("json"))

        with patch.object(aiohttp.ClientSession, "_request", _request):
            yield self

    # -- queries for assertions ---------------------------------------------

    def operations(self, name: str) -> list[RecordedRequest]:
        return [r for r in self.requests if r.operation == name]

    def usage_requests(self, display_mode: str) -> list[RecordedRequest]:
        return [
            r
            for r in self.operations("GetUsageCompare")
            if r.json["variables"]["params"]["displayMode"] == display_mode
        ]

    # -- dispatch -----------------------------------------------------------

    def handle(self, method: str, url: URL, headers: Any, body: Any) -> AiohttpClientMockResponse:
        record = RecordedRequest(method.upper(), url, CIMultiDict(headers or {}), copy.deepcopy(body))
        if isinstance(body, dict) and isinstance(body.get("operationName"), str):
            record.operation = body["operationName"]
        self.requests.append(record)
        response = self._route(record)
        if response is None:
            detail = f"{record.method} {url.with_query(None)} operation={record.operation}"
            self.unmatched.append(detail)
            raise UnmockedRequestError(f"Fake PGE backend has no answer for {detail}")
        return response

    def _route(self, req: RecordedRequest) -> AiohttpClientMockResponse | None:
        if req.method == "POST" and req.url.host == COGNITO_HOST and req.url.path == "/":
            return self._cognito(req)
        if req.url.host == API_HOST and req.method == "POST":
            if req.url.path == TOKEN_PATH:
                return self._token_exchange(req)
            if req.url.path == GRAPHQL_PATH:
                return self._graphql(req)
            return None
        return None

    # -- Cognito / Apigee -----------------------------------------------------

    def _cognito(self, req: RecordedRequest) -> AiohttpClientMockResponse | None:
        body = req.json or {}
        target = req.headers.get("X-Amz-Target")
        if target not in {
            COGNITO_TARGET + "ConfirmDevice",
            COGNITO_TARGET + "InitiateAuth",
            COGNITO_TARGET + "RespondToAuthChallenge",
        }:
            return None
        assert req.headers["Content-Type"] == "application/x-amz-json-1.1"
        if target == COGNITO_TARGET + "ConfirmDevice":
            return self._confirm_device(req)
        assert body.get("ClientId") == COGNITO_CLIENT_ID
        if target == COGNITO_TARGET + "RespondToAuthChallenge":
            return self._respond_to_challenge(req)
        params = body["AuthParameters"]
        flow = body["AuthFlow"]
        if flow == "USER_SRP_AUTH":
            assert set(params) == {"USERNAME", "SRP_A"}
            if params["USERNAME"] != self.email:
                return _json(req, {"__type": "UserNotFoundException"}, status=400)
            assert re.fullmatch(r"[0-9a-fA-F]+", params["SRP_A"]) and int(params["SRP_A"], 16) > 0
            self.srp_logins += 1
            self._challenge_session = _SRP_SESSION
            return _json(
                req,
                {
                    "ChallengeName": "PASSWORD_VERIFIER",
                    "Session": _SRP_SESSION,
                    "ChallengeParameters": {
                        "USERNAME": self.email,
                        "USER_ID_FOR_SRP": _SRP_USER,
                        "SECRET_BLOCK": _SECRET_BLOCK,
                        "SALT": "f1e2d3c4",
                        "SRP_B": "c0ffee",
                    },
                },
            )
        if flow == "USER_PASSWORD_AUTH":
            self.password_logins += 1
            if params.get("USERNAME") != self.email or params.get("PASSWORD") != self.password:
                return _json(
                    req,
                    {"__type": "NotAuthorizedException", "message": "Incorrect username or password."},
                    status=400,
                    content_type="application/x-amz-json-1.1",
                )
            if self.sms_code is not None:
                return self._sms_challenge(req)
            return self._cognito_tokens(req, refresh=False)
        if flow == "REFRESH_TOKEN_AUTH":
            # Assumed model: a refresh credential whose device was confirmed
            # (after an SMS sign-in) needs that DEVICE_KEY; one whose device was
            # never confirmed (a password sign-in) is refreshed without one.
            expected = {"REFRESH_TOKEN": COGNITO_REFRESH}
            if self.device_confirmed:
                expected["DEVICE_KEY"] = COGNITO_DEVICE_KEY
            if params != expected:
                return _json(req, {"__type": "NotAuthorizedException", "message": "Invalid Refresh Token."}, status=400)
            self.refresh_logins += 1
            return self._cognito_tokens(req, refresh=True)
        return None

    def _sms_challenge(self, req: RecordedRequest) -> AiohttpClientMockResponse:
        """Cognito texts the code when it answers with the challenge, before any code is sent."""
        self.sms_sent += 1
        self._challenge_session = _SMS_SESSION
        return _json(
            req,
            {
                "ChallengeName": "SMS_MFA",
                "Session": _SMS_SESSION,
                "ChallengeParameters": {"USER_ID_FOR_SRP": _SRP_USER},
            },
        )

    def _respond_to_challenge(self, req: RecordedRequest) -> AiohttpClientMockResponse:
        body = req.json
        answers = body["ChallengeResponses"]
        assert answers.get("USERNAME") == _SRP_USER
        assert self._challenge_session is not None and body["Session"] == self._challenge_session
        if self._challenge_session == _SRP_SESSION:
            assert body["ChallengeName"] == "PASSWORD_VERIFIER"
            assert set(answers) == {"USERNAME", "PASSWORD_CLAIM_SECRET_BLOCK", "PASSWORD_CLAIM_SIGNATURE", "TIMESTAMP"}
            assert answers["PASSWORD_CLAIM_SECRET_BLOCK"] == _SECRET_BLOCK
            # The fake checks the proof's wire format, not the subscriber's password.
            assert len(_base64_bytes(answers["PASSWORD_CLAIM_SIGNATURE"])) == 32
            assert answers["TIMESTAMP"].endswith(" UTC " + str(datetime.now(UTC).year))
            if self.sms_code is not None:
                return self._sms_challenge(req)
        else:
            assert self._challenge_session == _SMS_SESSION and body["ChallengeName"] == "SMS_MFA"
            assert set(answers) == {"USERNAME", "SMS_MFA_CODE"}
            if answers["SMS_MFA_CODE"] != self.sms_code:
                return _json(req, {"__type": "CodeMismatchException"}, status=400)
            self.sms_verifications += 1
        self._challenge_session = None
        return self._cognito_tokens(req, refresh=False)

    def _cognito_tokens(self, req: RecordedRequest, *, refresh: bool) -> AiohttpClientMockResponse:
        serial = self.srp_logins + self.password_logins + self.refresh_logins
        id_token = f"SYNTHETIC_ID_TOKEN_{serial}"
        access_token = f"SYNTHETIC_COGNITO_ACCESS_{serial}"
        self._issued_id_tokens.add(id_token)
        result = {"AccessToken": access_token, "IdToken": id_token, "ExpiresIn": 3600, "TokenType": "Bearer"}
        if not refresh:
            self.device_confirmed = False
            self._unconfirmed_device_access_token = access_token
            result.update(
                {
                    "RefreshToken": COGNITO_REFRESH,
                    "NewDeviceMetadata": {"DeviceGroupKey": "synthetic-device-group", "DeviceKey": COGNITO_DEVICE_KEY},
                }
            )
        return _json(req, {"AuthenticationResult": result}, content_type="application/x-amz-json-1.1")

    def _confirm_device(self, req: RecordedRequest) -> AiohttpClientMockResponse:
        body = req.json
        if (
            self._unconfirmed_device_access_token is None
            or body.get("AccessToken") != self._unconfirmed_device_access_token
            or body.get("DeviceKey") != COGNITO_DEVICE_KEY
        ):
            return _json(req, {"__type": "NotAuthorizedException"}, status=400)
        assert set(body) - {"DeviceName"} == {"AccessToken", "DeviceKey", "DeviceSecretVerifierConfig"}
        if "DeviceName" in body:
            assert isinstance(body["DeviceName"], str) and body["DeviceName"]
        verifier = body["DeviceSecretVerifierConfig"]
        assert set(verifier) == {"PasswordVerifier", "Salt"}
        assert _base64_bytes(verifier["PasswordVerifier"])
        assert _base64_bytes(verifier["Salt"])
        self.device_confirmed = True
        self._unconfirmed_device_access_token = None
        return _json(req, {"UserConfirmationNecessary": True})

    def _token_exchange(self, req: RecordedRequest) -> AiohttpClientMockResponse:
        if req.url.query.get("client_id") != APIGEE_CLIENT_ID:
            return _text(req, "Invalid client", status=401)
        id_token = req.headers.get("idp_access_token")
        if id_token == "probe":
            # The credential-free host probe: a live Apigee host answers 401.
            self.probes += 1
            return _text(req, "Unauthorized", status=401)
        if id_token not in self._issued_id_tokens:
            return _text(req, "Unauthorized", status=401)
        access_token = f"SYNTHETIC_APIGEE_TOKEN_{len(self._issued_access_tokens) + 1}"
        expires_at = (datetime.now(UTC) + APIGEE_TOKEN_LIFETIME).replace(microsecond=0)
        self._issued_access_tokens[access_token] = expires_at
        return _json(req, {"access_token": access_token, "expires_at": int(expires_at.timestamp())})

    # -- GraphQL --------------------------------------------------------------

    def _graphql(self, req: RecordedRequest) -> AiohttpClientMockResponse | None:
        auth = req.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        expires_at = self._issued_access_tokens.get(token)
        if expires_at is None or datetime.now(UTC) >= expires_at:
            return _text(req, "Unauthorized", status=401)
        if req.operation == "GetUsageCompare" and self.usage_error_status is not None:
            return _json(req, {"errors": [{"message": "Internal server error"}]}, status=self.usage_error_status)
        handler = self._graphql_handlers().get(req.operation or "")
        if handler is None:
            return None
        variables = (req.json or {}).get("variables") or {}
        data = handler(req.json.get("query") or "", variables)
        if data is None:
            return None
        return _json(req, data)

    def _graphql_handlers(self) -> dict[str, Callable[[str, dict[str, Any]], dict[str, Any] | None]]:
        return {
            "getAccountInfo": lambda _q, _v: _load_fixture("auth/graphql_get_account_info.json")["response"]["body"],
            "getAccountDetailList": self._account_detail_list,
            "GetUsageCompare": self._usage,
            "getEnergyTrackerData": lambda _q, _v: {"data": {"getEnergyTrackerData": ENERGY_TRACKER}},
            "GetProgramsEnrollmentStatusDetails": lambda _q, _v: {"data": self._programs_status()},
            "getPeakTimeRebateEnrollmentDetails": lambda _q, _v: {
                "data": {"getPeakTimeRebateEnrollmentDetails": {**PTR_DETAIL, "peakTimeEvents": list(self.ptr_events)}}
            },
            "getRenewablesEnrollmentDetails": lambda _q, _v: {"data": {"getRenewablesEnrollmentDetails": RENEWABLES}},
            "getTimeOfDayEnrollmentDetails": lambda _q, _v: {
                "data": {"getTimeOfDayEnrollmentDetails": {**TOD_DETAIL, "isEnrolled": self.time_of_day_enrolled}}
            },
            "getSmartThermostatEnrollmentDetails": lambda _q, _v: {
                "data": {"getSmartThermostatEnrollmentDetails": {"isEnrolled": False, "cardType": "smart_thermostat"}}
            },
            "getSmartChargingEnrollmentDetails": lambda _q, _v: {
                "data": {"getSmartChargingEnrollmentDetails": SMART_CHARGING}
            },
            "getSmartBatteryDetails": lambda _q, _v: {"data": {"getSmartBatteryDetails": SMART_BATTERY}},
            # The portal's operation name (fork issue 34); the root field keeps its lower-case g.
            "GetNetMeteringDetails": lambda _q, _v: {"data": {"getNetMeteringDetails": NET_METERING}},
            "getAccountDetails": self._account_details,
        }

    def _account_details(self, _query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """The portal's Time of Day vs Basic comparison: one account per requested number."""
        requested = ((variables.get("params") or {}).get("accountNumberList")) or []
        accounts = [
            {
                "accountNumber": entry.get("accountNumber"),
                "premiseInfo": [
                    {
                        "encryptedPremiseId": "<ENCRYPTED_PREMISE_ID>",
                        "saDetails": [{"encryptedSAId": "<ENCRYPTED_SA_ID>", "saStatus": "ACTIVE"}],
                    }
                ],
                "timeOfDayInfo": {
                    "enrollmentStatus": "Enrolled" if self.time_of_day_enrolled else None,
                    "eligibility": {"isEligible": True, "ineligibilityType": None},
                    "timeOfDaySummaryInfo": copy.deepcopy(self.tod_summary),
                },
            }
            for entry in requested
            if isinstance(entry, dict)
        ]
        return {"data": {"getAccountDetails": accounts}}

    def _account_detail_list(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if "php" in variables:
            # Nested AccountDetail.paymentHistory, server-paged.
            paging = (variables.get("php") or {}).get("pagingParams") or {}
            limit = int(paging.get("limit", 15))
            offset = int(paging.get("offset", 0))
            page = copy.deepcopy(_load_fixture("billing/payment_history_page.json"))
            account = page["getAccountDetailList"]["accounts"][0]
            rows = account["paymentHistory"]["paymentHistoryDetails"]
            # The fixture holds 15 of the 72 records a live account reported.
            # Serve those 15 as the whole ledger so paging ends.
            account["paymentHistory"]["totalDetailsRecords"] = len(rows)
            account["paymentHistory"]["paymentHistoryDetails"] = rows[offset : offset + limit]
            account["encryptedAccountNumber"] = "<REDACTED>"
            return {"data": page}
        if "billInfo" in query:
            data = copy.deepcopy(self.account_detail)
            data["getAccountDetailList"]["accounts"][0]["autoPay"] = {"isEnrolled": self.autopay_enrolled}
            return {"data": data}
        # Minimal account-switcher form used during discovery.
        return {
            "data": {
                "getAccountDetailList": {
                    "totalCount": 1,
                    "accounts": [{"accountNumber": self.account_id, "encryptedPersonId": "<ENCRYPTED_PERSON_ID>"}],
                }
            }
        }

    def _programs_status(self) -> dict[str, Any]:
        status = copy.deepcopy(_load_fixture("billing/programs_enrollment.json"))
        for program in status["getProgramsEnrollmentStatusDetails"]["energyShifting"]:
            if program["programName"] == "TIME_OF_DAY":
                program["isEnrolled"] = self.time_of_day_enrolled
        return status

    def _usage(self, _query: str, variables: dict[str, Any]) -> dict[str, Any] | None:
        params = variables.get("params") or {}
        if params.get("accountId") != self.account_id:
            return {"errors": [{"message": "Something unexpected happened."}], "data": None}
        start = _parse_params_time(params["startDate"])
        end = _parse_params_time(params["endDate"])
        mode = params.get("displayMode")
        envelope: dict[str, Any] = {
            "isCustomerEnrolledInTOD": False,
            "acctType": "RES",
            "totalKwhUsage": None,
            "totalKwhCost": None,
        }
        if mode == "HOURLY":
            envelope["hourlyUsageList"] = self._hourly_rows(start, end)
        elif mode == "DAILY":
            if end - start < timedelta(days=30):
                # Live DAILY windows shorter than about 31 days hard-error.
                return {"errors": [{"message": "Something unexpected happened."}], "data": None}
            rows = self._daily_rows(start, end)
            envelope["dailyUsageList"] = rows
            envelope["totalKwhUsage"] = str(sum((Decimal(r["kwh"]) for r in rows), Decimal(0)))
            envelope["totalKwhCost"] = str(sum(r["amount"] for r in rows))
        elif mode == "MONTHLY":
            envelope["monthlyUsageList"] = self._monthly_rows(end)
        else:
            return None
        return {"data": {"getUsageCompare": envelope}}

    def _hourly_rows(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        # Every published hour from the start hour through the hour that holds
        # ``end``, so a whole-day request gets its 24 hours plus the +1
        # boundary hour that starts at the next local midnight.
        cursor = start.replace(minute=0, second=0, microsecond=0)
        last = end.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        rows: list[dict[str, Any]] = []
        while cursor <= last:
            local = cursor.astimezone(PACIFIC)
            if cursor + timedelta(hours=1) <= self.published_end and local.date() >= self.service_start:
                rows.append(_hourly_row(local))
            cursor += timedelta(hours=1)
        return rows

    def _published_days(self, start: datetime, end: datetime) -> list[date]:
        day = start.astimezone(PACIFIC).date()
        last = end.astimezone(PACIFIC).date()
        days: list[date] = []
        while day <= last:
            day_end = datetime(day.year, day.month, day.day, tzinfo=PACIFIC) + timedelta(days=1)
            if day >= self.service_start and day_end.astimezone(UTC) <= self.published_end:
                days.append(day)
            day += timedelta(days=1)
        return days

    def _daily_rows(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        return [_coarse_row(d, d + timedelta(days=1), [d], daily=True) for d in self._published_days(start, end)]

    def _monthly_rows(self, end: datetime) -> list[dict[str, Any]]:
        # Calendar months stand in for billing periods; newest 12 relative to end.
        last_day = min(end.astimezone(PACIFIC).date(), (self.published_end - timedelta(hours=1)).date())
        periods: list[dict[str, Any]] = []
        month_start = last_day.replace(day=1)
        while len(periods) < 12 and month_start >= self.service_start.replace(day=1):
            next_month = (month_start + timedelta(days=32)).replace(day=1)
            first = datetime(month_start.year, month_start.month, month_start.day, tzinfo=PACIFIC)
            last = datetime(next_month.year, next_month.month, next_month.day, tzinfo=PACIFIC)
            days = self._published_days(first.astimezone(UTC), last.astimezone(UTC) - timedelta(seconds=1))
            if days:
                periods.append(_coarse_row(month_start, next_month, days, daily=False))
            month_start = (month_start - timedelta(days=1)).replace(day=1)
        return list(reversed(periods))


def _json(
    req: RecordedRequest,
    payload: Any,
    *,
    status: int = 200,
    content_type: str = "application/json",
) -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse(
        req.method, req.url, status=status, json=payload, headers={"Content-Type": content_type}
    )


def _text(req: RecordedRequest, text: str, *, status: int) -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse(
        req.method, req.url, status=status, text=text, headers={"Content-Type": "text/plain"}
    )


# ---------------------------------------------------------------------------
# Synthetic program and estimate payloads. Field names follow the GraphQL
# documents in ``billing_api.py`` and the parser unit tests; values are made up.
# ---------------------------------------------------------------------------

ENERGY_TRACKER: dict[str, Any] = {
    "detailsAvailable": True,
    "hasMoreThan15DaysOfData": True,
    "details": {
        "billingCycleDay": 16,
        "numberOfBillingDays": 30,
        "billToDateAmount": 124,
        "minProjectedAmount": 186.3,
        "maxProjectedAmount": 227.7,
    },
    "currentBillingPeriod": {"totalKwh": 358},
    "previousBillingPeriod": {"totalKwh": 1358},
}

PTR_DETAIL: dict[str, Any] = {
    "enrollmentStatus": "ENROLLED",
    "cardType": "peak_time",
    "totalEarnedCredit": 3.7,
    "activePTRSeason": "Summer 2026",
    "seasonalDates": {
        "summer": {"start": "2026-06-01", "end": "2026-09-30"},
        "winter": {"start": "2026-11-01", "end": "2027-03-31"},
    },
    "lastPTRSeason": "Winter 2025",
    "nextPTRSeason": "Winter 2026",
}

RENEWABLES: dict[str, Any] = {
    "greenFutureProgramDetails": {
        "cardType": "green_future",
        "consumptionPercentage": 100,
        "isEnrolled": True,
        "totalConsumption": None,
    },
    "habitatSupport": {"isEnrolled": False},
}

TOD_DETAIL: dict[str, Any] = {
    "isEnrolled": False,
    "cardType": "time_of_day",
    "annualLookBackEarnedCredit": None,
    "offPeakCharges": None,
    "midPeakCharges": None,
    "onPeakCharges": None,
    "planSavings": None,
}

SMART_CHARGING: dict[str, Any] = {
    "enrollmentStatus": "NOT_ENROLLED",
    "cardType": "ev_smart_charging",
    "lastSeasonEarnedCredit": None,
    "activeSeason": None,
}

SMART_BATTERY: dict[str, Any] = {
    "isEnrolled": False,
    "cardType": "smart_battery",
    "currentBillCreditAmount": None,
    "currentBillKwh": None,
    "ytdCreditAmount": None,
    "ytdKwh": None,
    "peakTimeSeason": None,
}

# The portal's own ``getNetMeteringDetails`` shape (fork issue 34), for an
# account whose net metering application is in review (the program list in
# ``billing/programs_enrollment.json`` has NET_METERING_PROJECT_IN_PROCESS).
NET_METERING: dict[str, Any] = {
    "application": {"status": "REVIEW_IN_PROGRESS", "submitDate": "2026-06-30"},
    "isFirstBillGenerated": False,
    "monthlyBill": None,
}
