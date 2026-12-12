"""PGE's Time of Day vs Basic comparison, ``getAccountDetails`` (fork issue 214).

No live answer with a non-null ``timeOfDaySummaryInfo`` exists yet, so every
summary here is constructed. Positive ``deltaBasicToTodAmount``: Time of Day
cost less than Basic over the bills PGE compared.
"""

from __future__ import annotations

import copy
import math
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.pge_energy.billing_api import (
    GET_ACCOUNT_DETAILS_TOD_SUMMARY,
    PGEBillingApiClient,
    parse_tod_summary,
)
from custom_components.pge_energy.billing_models import (
    TOD_SUMMARY_MAX_BILLS,
    TodBillComparisonRow,
    TodSavingsSummary,
    TodSummarySnapshot,
)
from custom_components.pge_energy.exceptions import (
    PGEAuthenticationError,
    PGEConnectionError,
    PGEDocumentRejectedError,
    PGEGraphQLError,
    PGELoginConnectionError,
    PGERateLimitError,
    PGESchemaError,
)
from custom_components.pge_energy.store import ImportStoreData

ACCOUNT = "0000012345"

SUMMARY = {
    "accountId": "acct-id-should-not-be-kept",
    "basicBillAmount": 410.5,
    "todBillAmount": "398.25",
    "deltaBasicToTodAmount": 12.25,
    "numberOfCalculatedBills": 3,
    "totalNumberOfBills": 4,
    "timeofDaySummaryDetails": [
        {"billDate": "2026-11-04T08:00:00.000Z", "basicBillAmount": 130.5, "todBillAmount": 128.75},
        {"billDate": "2026-09-05", "basicBillAmount": 140.0, "todBillAmount": 131.0},
        {"billDate": "10/05/2026", "basicBillAmount": 140.0, "todBillAmount": 138.5},
    ],
}


def _account(summary: dict | None, *, number: str = ACCOUNT) -> dict:
    return {
        "accountNumber": number,
        "premiseInfo": [
            {"encryptedPremiseId": "enc-premise", "saDetails": [{"encryptedSAId": "enc-sa", "saStatus": "ACTIVE"}]}
        ],
        "timeOfDayInfo": {
            "enrollmentStatus": "Enrolled",
            "eligibility": {"isEligible": True, "ineligibilityType": None},
            "timeOfDaySummaryInfo": copy.deepcopy(summary),
        },
    }


def _client(answer: object = None, *, error: Exception | None = None) -> PGEBillingApiClient:
    auth = MagicMock()
    auth.ensure_valid_token = AsyncMock(return_value="tok")
    client = PGEBillingApiClient(MagicMock(), auth)
    if error is not None:
        client._post_graphql = AsyncMock(side_effect=error)
    else:
        client._post_graphql = AsyncMock(return_value={"getAccountDetails": answer})
    return client


class TestDocument:
    @pytest.mark.asyncio
    async def test_sends_the_portal_document_and_variables(self):
        client = _client([_account(None)])
        await client.get_tod_summary(ACCOUNT, "enc-person")
        query, variables, operation = client._post_graphql.await_args.args
        assert query is GET_ACCOUNT_DETAILS_TOD_SUMMARY
        assert operation == "getAccountDetails"
        assert "query getAccountDetails($params: AccountDetailParams!)" in query
        for name in (
            "deltaBasicToTodAmount",
            "numberOfCalculatedBills",
            "totalNumberOfBills",
            "timeofDaySummaryDetails",
            "enrollmentStatus",
            "ineligibilityType",
        ):
            assert name in query
        assert variables == {
            "params": {"accountNumberList": [{"accountNumber": ACCOUNT, "encryptedPersonId": "enc-person"}]}
        }


class TestParse:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("delta", [12.25, -7.5, 0, "0.00"])
    async def test_keeps_the_sign_of_the_delta(self, delta):
        summary = {**SUMMARY, "deltaBasicToTodAmount": delta}
        snapshot = await _client([_account(summary)]).get_tod_summary(ACCOUNT, "enc-person")
        assert snapshot is not None
        assert snapshot.summary is not None
        assert snapshot.summary.delta_basic_to_tod_amount == float(delta)

    @pytest.mark.asyncio
    async def test_parses_the_summary_and_bills_oldest_first(self):
        snapshot = await _client([_account(SUMMARY)]).get_tod_summary(ACCOUNT, "enc-person")
        assert snapshot is not None
        assert snapshot.fetched_at is not None
        assert snapshot.enrollment_status == "Enrolled"
        assert snapshot.is_eligible is True
        assert snapshot.ineligibility_type is None
        assert snapshot.summary == TodSavingsSummary(
            basic_bill_amount=410.5,
            tod_bill_amount=398.25,
            delta_basic_to_tod_amount=12.25,
            number_of_calculated_bills=3,
            total_number_of_bills=4,
            bills=(
                TodBillComparisonRow("2026-09-05", 140.0, 131.0),
                TodBillComparisonRow("2026-10-05", 140.0, 138.5),
                # The date PGE wrote, not shifted to UTC.
                TodBillComparisonRow("2026-11-04", 130.5, 128.75),
            ),
        )

    @pytest.mark.asyncio
    async def test_a_null_summary_is_an_answer_with_no_comparison(self):
        snapshot = await _client([_account(None)]).get_tod_summary(ACCOUNT, "enc-person")
        assert snapshot is not None
        assert snapshot.enrollment_status == "Enrolled"
        assert snapshot.summary is None

    @pytest.mark.asyncio
    async def test_picks_the_bound_account(self):
        other = {**SUMMARY, "deltaBasicToTodAmount": -99.0}
        answer = [_account(other, number="0000099999"), _account(SUMMARY, number="12345")]
        snapshot = await _client(answer).get_tod_summary(ACCOUNT, "enc-person")
        assert snapshot is not None
        assert snapshot.summary is not None
        assert snapshot.summary.delta_basic_to_tod_amount == 12.25

    @pytest.mark.asyncio
    async def test_a_single_object_answer_is_read_as_a_list(self):
        snapshot = await _client(_account(SUMMARY)).get_tod_summary(ACCOUNT, "enc-person")
        assert snapshot is not None
        assert snapshot.summary is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param([_account(SUMMARY, number="0000099999")], id="other-account"),
            pytest.param([], id="empty-list"),
            pytest.param(None, id="null"),
            pytest.param("text", id="not-a-list"),
            pytest.param([{"timeOfDayInfo": {}}], id="no-account-number"),
        ],
    )
    async def test_no_entry_for_the_account_is_no_answer(self, answer):
        assert await _client(answer).get_tod_summary(ACCOUNT, "enc-person") is None

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, "NaN", "inf", True, "n/a", [1]])
    def test_non_finite_or_non_numeric_values_are_dropped(self, bad):
        summary = {
            "basicBillAmount": bad,
            "todBillAmount": bad,
            "deltaBasicToTodAmount": bad,
            "numberOfCalculatedBills": bad,
            "totalNumberOfBills": bad,
            "timeofDaySummaryDetails": [{"billDate": "2026-11-04", "basicBillAmount": bad, "todBillAmount": bad}],
        }
        snapshot = parse_tod_summary(_account(summary))
        assert snapshot.summary == TodSavingsSummary(bills=(TodBillComparisonRow("2026-11-04", None, None),))

    def test_counts_must_be_whole_and_not_negative(self):
        summary = {**SUMMARY, "numberOfCalculatedBills": 2.5, "totalNumberOfBills": -1}
        snapshot = parse_tod_summary(_account(summary))
        assert snapshot.summary is not None
        assert snapshot.summary.number_of_calculated_bills is None
        assert snapshot.summary.total_number_of_bills is None

    def test_rows_without_a_valid_date_are_dropped_and_12_kept(self):
        rows = [
            {"billDate": f"2025-{month:02d}-01", "basicBillAmount": month, "todBillAmount": month}
            for month in range(1, 13)
        ] + [
            {"billDate": "2026-01-01", "basicBillAmount": 13, "todBillAmount": 13},
            {"billDate": "2026-02-30", "basicBillAmount": 1, "todBillAmount": 1},
            {"billDate": None, "basicBillAmount": 1, "todBillAmount": 1},
            "not-a-row",
        ]
        snapshot = parse_tod_summary(_account({**SUMMARY, "timeofDaySummaryDetails": rows}))
        assert snapshot.summary is not None
        dates = [row.bill_date for row in snapshot.summary.bills]
        assert len(dates) == TOD_SUMMARY_MAX_BILLS
        assert dates[0] == "2025-02-01"
        assert dates[-1] == "2026-01-01"

    def test_no_identifier_is_kept(self):
        stored = repr(parse_tod_summary(_account(SUMMARY)).to_dict())
        for value in ("acct-id-should-not-be-kept", ACCOUNT, "enc-premise", "enc-sa", "ACTIVE"):
            assert value not in stored


class TestFailures:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            PGEDocumentRejectedError("HTTP 400: Cannot query field"),
            PGEConnectionError("HTTP 500"),
            PGEGraphQLError("Something unexpected happened."),
            PGESchemaError("bad shape"),
            PGERateLimitError("Rate limited, retry after 60s"),
            # An auth error read from an answer, not a failed login.
            PGEAuthenticationError("Token expired or invalid"),
        ],
    )
    async def test_a_failed_request_soft_fails(self, error):
        assert await _client(error=error).get_tod_summary(ACCOUNT, "enc-person") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            PGELoginConnectionError("PGE Cognito login failed (HTTP 503)"),
            PGERateLimitError("PGE Cognito rate-limited the login", retry_after=60, service="Cognito"),
        ],
    )
    async def test_a_failed_login_is_raised(self, error):
        with pytest.raises(type(error)):
            await _client(error=error).get_tod_summary(ACCOUNT, "enc-person")

    @pytest.mark.asyncio
    async def test_an_error_the_auth_manager_raised_is_raised(self):
        error = PGEAuthenticationError("PGE login not authorized")
        client = _client([_account(SUMMARY)])
        client._auth_manager.ensure_valid_token = AsyncMock(side_effect=error)

        async def _post(*_args):
            # The request path asks for the token first.
            await client._token()

        client._post_graphql = AsyncMock(side_effect=_post)
        with pytest.raises(PGEAuthenticationError):
            await client.get_tod_summary(ACCOUNT, "enc-person")
        assert client.login_error is error


class TestStore:
    def test_round_trip(self):
        snapshot = parse_tod_summary(_account(SUMMARY), now=datetime(2026, 12, 1, tzinfo=UTC))
        assert TodSummarySnapshot.from_dict(snapshot.to_dict()) == snapshot

    def test_a_null_summary_round_trips_as_no_comparison(self):
        snapshot = parse_tod_summary(_account(None), now=datetime(2026, 12, 1, tzinfo=UTC))
        restored = TodSummarySnapshot.from_dict(snapshot.to_dict())
        assert restored == snapshot
        assert restored is not None
        assert restored.summary is None

    def test_from_dict_is_tolerant(self):
        assert TodSummarySnapshot.from_dict(None) is None
        assert TodSummarySnapshot.from_dict({}) is None
        restored = TodSummarySnapshot.from_dict(
            {
                "fetched_at": "not a date",
                "enrollment_status": 3,
                "is_eligible": "yes",
                "summary": {
                    "delta_basic_to_tod_amount": "NaN",
                    "number_of_calculated_bills": 2,
                    "bills": [{"bill_date": "2026-11-04", "tod_bill_amount": "inf"}, {"bill_date": 5}, "x"],
                },
            }
        )
        assert restored == TodSummarySnapshot(
            summary=TodSavingsSummary(
                number_of_calculated_bills=2, bills=(TodBillComparisonRow("2026-11-04", None, None),)
            )
        )

    def test_import_store_keeps_the_field(self):
        snapshot = parse_tod_summary(_account(SUMMARY), now=datetime(2026, 12, 1, tzinfo=UTC))
        data = ImportStoreData(tod_summary_snapshot=snapshot.to_dict())
        loaded = ImportStoreData.from_dict(data.to_dict())
        assert TodSummarySnapshot.from_dict(loaded.tod_summary_snapshot) == snapshot
        assert ImportStoreData.from_dict({"schema_version": 1}).tod_summary_snapshot is None
