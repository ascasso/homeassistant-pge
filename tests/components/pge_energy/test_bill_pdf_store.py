"""Store schema v2 migration and bill PDF index helpers."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.pge_energy.bill_pdf_models import BillPdfDownloadAttempt, BillPdfFileRecord
from custom_components.pge_energy.bill_pdf_store import (
    bill_pdf_retry_due,
    bill_pdf_retry_wait,
    eligible_bill_pdf_entries,
    record_bill_pdf_download_failure,
    retained_bill_pdf_relpaths,
    set_bill_pdf_file,
    upsert_bill_pdf_identity,
)
from custom_components.pge_energy.store import ImportStoreData

ACCOUNT_KEY = "acct1234acct1234"


def test_store_v1_payload_migrates_with_empty_bill_pdf_index():
    legacy = {
        "schema_version": 1,
        "account_key": "acct1234",
        "billing_history_offset": 15,
        "billing_history_complete": True,
        "completed_local_dates": ["2025-01-01"],
    }
    loaded = ImportStoreData.from_dict(legacy)
    assert loaded.schema_version == 1
    assert loaded.billing_history_offset == 15
    assert loaded.completed_local_dates == ["2025-01-01"]
    assert loaded.bill_pdf_index == {}
    assert loaded.bill_pdf_parse_cleanup_done is False


def _file(bill_date: str, form: str = "detailed") -> BillPdfFileRecord:
    return BillPdfFileRecord(
        form=form,
        relpath=f"pge_energy/{ACCOUNT_KEY}/bills/{bill_date}_{form}.pdf",
        source_sha256="0" * 64,
        byte_size=1234,
        fetched_at="2025-02-14T00:00:00+00:00",
    )


# Written by 0.12 with the parser: every parse field present.
_PARSER_ERA_ENTRY = {
    "bill_date": "2025-02-13",
    "encrypted_bill_id": "enc-id",
    "expected_amount_due": "169.50",
    "expected_total_kwh": "790.00",
    "expected_period_start": "2025-01-11",
    "expected_period_end": "2025-02-11",
    "files": {
        "detailed": {
            "form": "detailed",
            "relpath": f"pge_energy/{ACCOUNT_KEY}/bills/2025-02-13_detailed.pdf",
            "source_sha256": "a" * 64,
            "byte_size": 98765,
            "page_count": None,
            "fetched_at": "2025-02-14T03:00:00+00:00",
        }
    },
    "normalized_by_form": {"detailed": {"statement_date": "2025-02-13", "metrics": {}, "safe_to_publish": True}},
    "parse_attempts_by_form": {
        "detailed": {
            "status": "parsed",
            "attempted_at": "2025-02-14T03:00:01+00:00",
            "source_sha256": "a" * 64,
            "parser_version": 1,
            "warnings": [],
            "advisories": ["advisory"],
            "error_code": None,
        }
    },
    "canonical_form": "detailed",
    "statistics_imported_at": "2025-02-14T03:00:02+00:00",
}


def test_parser_era_store_loads_and_drops_the_parse_fields_on_save():
    raw = {
        "schema_version": 2,
        "account_key": ACCOUNT_KEY,
        "bill_pdf_index": {"2025-02-13": copy.deepcopy(_PARSER_ERA_ENTRY)},
        "bill_pdf_last_success": "2025-02-14T03:00:02+00:00",
        "bill_pdf_last_error": None,
    }
    loaded = ImportStoreData.from_dict(raw)
    assert loaded.bill_pdf_parse_cleanup_done is False

    saved = loaded.to_dict()["bill_pdf_index"]["2025-02-13"]
    assert saved == {
        "bill_date": "2025-02-13",
        "encrypted_bill_id": "enc-id",
        "files": {
            "detailed": {
                "form": "detailed",
                "relpath": f"pge_energy/{ACCOUNT_KEY}/bills/2025-02-13_detailed.pdf",
                "source_sha256": "a" * 64,
                "byte_size": 98765,
                "fetched_at": "2025-02-14T03:00:00+00:00",
            }
        },
        "attempts_by_form": {},
    }
    # A second round trip is stable, and the cleanup flag survives it.
    loaded.bill_pdf_parse_cleanup_done = True
    again = ImportStoreData.from_dict(loaded.to_dict())
    assert again.to_dict() == loaded.to_dict()
    assert again.bill_pdf_parse_cleanup_done is True


def test_identity_upsert_and_download_set():
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    for day in ("2025-01-13", "2025-02-13", "2024-12-12"):
        upsert_bill_pdf_identity(store, bill_date=day, encrypted_bill_id=f"enc-{day}")

    def dates(**kwargs):
        return [e.bill_date for e in eligible_bill_pdf_entries(store, **kwargs)]

    assert dates(retention="latest") == ["2025-02-13"]
    assert dates(retention="rolling_n", rolling_count=2) == ["2025-02-13", "2025-01-13"]
    assert dates(retention="all_imported") == ["2025-02-13", "2025-01-13", "2024-12-12"]
    assert dates(retention="latest", extra_bill_dates={"2024-12-12", "1999-01-01"}) == ["2025-02-13", "2024-12-12"]


def test_retention_keeps_the_newest_bills_that_have_a_file():
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    for day in ("2025-03-13", "2025-02-13", "2025-01-13"):
        upsert_bill_pdf_identity(store, bill_date=day, encrypted_bill_id=f"enc-{day}")
    # The newest bill has no PDF yet.
    set_bill_pdf_file(store.bill_pdf_index["2025-02-13"], _file("2025-02-13"))
    set_bill_pdf_file(store.bill_pdf_index["2025-01-13"], _file("2025-01-13"))
    set_bill_pdf_file(store.bill_pdf_index["2025-01-13"], _file("2025-01-13", "simplified"))

    assert retained_bill_pdf_relpaths(store, retention="latest", configured_form="detailed") == {
        _file("2025-02-13").relpath
    }
    assert retained_bill_pdf_relpaths(store, retention="rolling_n", configured_form="detailed", rolling_count=5) == {
        _file("2025-02-13").relpath,
        _file("2025-01-13").relpath,
    }
    assert retained_bill_pdf_relpaths(
        store, retention="latest", configured_form="detailed", extra_bill_dates={"2025-01-13"}
    ) == {_file("2025-02-13").relpath, _file("2025-01-13").relpath}
    assert retained_bill_pdf_relpaths(store, retention="latest", configured_form="simplified") == {
        _file("2025-01-13", "simplified").relpath
    }


@pytest.mark.parametrize(
    ("count", "hours"),
    [(1, 12), (2, 24), (3, 48), (4, 96), (5, 168), (6, 168), (40, 168)],
)
def test_retry_wait_doubles_up_to_a_week(count: int, hours: int):
    assert bill_pdf_retry_wait(count) == timedelta(hours=hours)


def test_retry_due_counts_failures_and_a_new_bill_id_or_success_resets_them():
    now = datetime(2026, 7, 14, 12, tzinfo=UTC)
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    entry = upsert_bill_pdf_identity(store, bill_date="2026-07-13", encrypted_bill_id="enc-1")
    assert bill_pdf_retry_due(entry.attempts_by_form.get("detailed"), now)

    record_bill_pdf_download_failure(entry, "detailed", "not_found", now=now)
    record_bill_pdf_download_failure(entry, "detailed", "download_failed", now=now)
    attempt = entry.attempts_by_form["detailed"]
    assert (attempt.status, attempt.count) == ("download_failed", 2)
    assert not bill_pdf_retry_due(attempt, now + timedelta(hours=23, minutes=59))
    assert bill_pdf_retry_due(attempt, now + timedelta(hours=24))

    # The same id again changes nothing; a new id forgets the failures.
    upsert_bill_pdf_identity(store, bill_date="2026-07-13", encrypted_bill_id="enc-1")
    assert entry.attempts_by_form["detailed"].count == 2
    upsert_bill_pdf_identity(store, bill_date="2026-07-13", encrypted_bill_id="enc-2")
    assert entry.attempts_by_form == {}

    record_bill_pdf_download_failure(entry, "detailed", "not_found", now=now)
    set_bill_pdf_file(entry, _file("2026-07-13"))
    assert entry.attempts_by_form == {}


def test_unreadable_attempt_time_is_due():
    attempt = BillPdfDownloadAttempt(status="not_found", attempted_at="garbage", count=3)
    assert bill_pdf_retry_due(attempt, datetime(2026, 7, 14, tzinfo=UTC))


@pytest.mark.parametrize(
    "old_value",
    [{"rates": {"off_peak": 0.09}, "savings_total": 12.5, "fetched_at": "2026-07-13T07:00:00+00:00"}, "not-a-dict"],
)
def test_removed_tod_snapshot_key_is_ignored_and_dropped(old_value):
    """Stores written before fork issue 57 hold a portal ``tod_snapshot``; it is no longer read or written."""
    loaded = ImportStoreData.from_dict({"account_key": "acct1234", "tod_snapshot": old_value})
    assert loaded.account_key == "acct1234"
    assert not hasattr(loaded, "tod_snapshot")
    assert "tod_snapshot" not in loaded.to_dict()
