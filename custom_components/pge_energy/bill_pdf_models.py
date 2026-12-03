"""Typed models for the PGE bill PDF download index."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class BillPdfForm(StrEnum):
    """Portal REST PDF form selection."""

    DETAILED = "detailed"
    SIMPLIFIED = "simplified"


class BillPdfRetention(StrEnum):
    """Which downloaded PDF files stay on disk."""

    LATEST = "latest"
    ALL_IMPORTED = "all_imported"
    ROLLING_N = "rolling_n"


class BillPdfDownloadStatus(StrEnum):
    """Why the last download of one bill and form did not leave a file."""

    NOT_FOUND = "not_found"
    DOWNLOAD_FAILED = "download_failed"
    WRITE_FAILED = "write_failed"


@dataclass
class BillPdfFileRecord:
    """Retained binary metadata for one form of a bill."""

    form: str
    relpath: str
    source_sha256: str
    byte_size: int
    fetched_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "form": self.form,
            "relpath": self.relpath,
            "source_sha256": self.source_sha256,
            "byte_size": self.byte_size,
            "fetched_at": self.fetched_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BillPdfFileRecord:
        # Records written before 0.13 also carry ``page_count``; it is dropped.
        return cls(
            form=str(data["form"]),
            relpath=str(data["relpath"]),
            source_sha256=str(data["source_sha256"]),
            byte_size=int(data["byte_size"]),
            fetched_at=str(data["fetched_at"]),
        )


@dataclass
class BillPdfDownloadAttempt:
    """The last failed download of one bill and form, and how many in a row failed."""

    status: str
    attempted_at: str
    count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "attempted_at": self.attempted_at, "count": self.count}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BillPdfDownloadAttempt:
        try:
            count = max(1, int(data.get("count", 1)))
        except (TypeError, ValueError):
            count = 1
        return cls(
            status=str(data.get("status", BillPdfDownloadStatus.DOWNLOAD_FAILED.value)),
            attempted_at=str(data.get("attempted_at", "")),
            count=count,
        )


@dataclass
class BillPdfIndexEntry:
    """One bill identity, its retained files per form, and failed download attempts per form."""

    bill_date: str
    encrypted_bill_id: str
    files: dict[str, BillPdfFileRecord] = field(default_factory=dict)
    attempts_by_form: dict[str, BillPdfDownloadAttempt] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bill_date": self.bill_date,
            "encrypted_bill_id": self.encrypted_bill_id,
            "files": {k: v.to_dict() for k, v in self.files.items()},
            "attempts_by_form": {k: v.to_dict() for k, v in self.attempts_by_form.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BillPdfIndexEntry:
        # Entries written before 0.13 also carry the parser's fields
        # (``expected_*``, ``normalized_by_form``, ``parse_attempts_by_form``,
        # ``canonical_form``, ``statistics_imported_at``). They are not read, so
        # the next save of the import state drops them.
        files_raw = data.get("files") or {}
        attempts_raw = data.get("attempts_by_form") or {}
        return cls(
            bill_date=str(data["bill_date"]),
            encrypted_bill_id=str(data["encrypted_bill_id"]),
            files={str(k): BillPdfFileRecord.from_dict(v) for k, v in files_raw.items()},
            attempts_by_form={
                str(k): BillPdfDownloadAttempt.from_dict(v) for k, v in attempts_raw.items() if isinstance(v, dict)
            },
        )
