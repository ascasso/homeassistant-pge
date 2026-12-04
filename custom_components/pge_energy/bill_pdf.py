"""REST download and filesystem helpers for PGE bill PDFs."""

from __future__ import annotations

import asyncio
import contextlib
import filecmp
import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import aiohttp_client

from .api_host import (
    MAX_AUTH_ATTEMPTS,
    FailureClass,
    bill_pdf_url,
    classify_http,
    content_type_of,
    host_detail,
    is_redirect,
    redirect_failure,
    resolver_from_client,
)
from .auth import PGEAuthManager
from .bill_pdf_models import BillPdfFileRecord, BillPdfForm
from .billing_api import _parse_retry_after
from .const import BILL_PDF_MAX_BYTES, BILL_PDF_URL_BASE, PGE_PORTAL_ORIGIN, PGE_PORTAL_REFERER
from .exceptions import PGEAuthenticationError, PGEAuthorizationError, PGEConnectionError, PGERateLimitError

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=5, sock_connect=5)

# Portal-style origin (bill PDF calls originate from the main portal SPA).
_ORIGIN = PGE_PORTAL_ORIGIN
_REFERER = PGE_PORTAL_REFERER

# Bill PDFs hold the customer name, service address, and account number. They
# live under ``<config>/pge_energy/<account_key>/bills/`` and are served only by
# the authenticated view in ``bill_pdf_view.py``. They must never sit under
# ``<config>/www/``, which Home Assistant serves at ``/local/`` without login.
_BILL_PDF_DIR = "pge_energy"
_BILLS_SUBDIR = "bills"
_LEGACY_WWW_DIR = "www"
_FILENAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_(?:detailed|simplified)\.pdf$")
# One migration at a time: every entry setup sweeps the same ``www/pge_energy``
# folder, and two sweeps moving the same file would report false failures.
_MIGRATION_LOCK = threading.Lock()
# ``tempfile.mkstemp(prefix=f".{filename}.")`` leftovers of an interrupted write.
_TEMP_FILENAME_RE = re.compile(r"^\.\d{4}-\d{2}-\d{2}_(?:detailed|simplified)\.pdf\.[A-Za-z0-9_]+$")


class BillPdfHostsUnavailableError(PGEConnectionError):
    """No PGE API host was left for a bill PDF request (fork issue 130).

    Every host failed (a transport failure, a timeout, a server answer, a
    redirect) or is cooling down. Not about the bill: the next bill would meet
    the same outage, so the PDF sync stops.
    """


def bill_pdf_form_flags(form: BillPdfForm) -> tuple[bool, bool]:
    """Return REST body flags ``(isSummary, isNonDetailed)`` for ``form``."""
    return False, form == BillPdfForm.SIMPLIFIED


def bill_pdf_relpath(bill_date: str | date, form: BillPdfForm | str) -> str:
    """Return the integration filename ``YYYY-MM-DD_<form>.pdf``."""
    date_str = bill_date.isoformat() if isinstance(bill_date, date) else str(bill_date)
    form_value = form.value if isinstance(form, BillPdfForm) else str(form)
    _validate_bill_date(date_str)
    _validate_form_value(form_value)
    return f"{date_str}_{form_value}.pdf"


def bill_pdf_full_relpath(account_key: str, bill_date: str | date, form: BillPdfForm | str) -> str:
    """Return the path stored on ``BillPdfFileRecord.relpath``.

    It is relative to :func:`bill_pdf_root` (the Home Assistant config
    directory). Before the files moved out of ``www/`` the same string was
    relative to ``www/``, so a stored index stays valid across the move.
    """
    _validate_account_key(account_key)
    filename = bill_pdf_relpath(bill_date, form)
    return f"{_BILL_PDF_DIR}/{account_key}/{_BILLS_SUBDIR}/{filename}"


def bill_pdf_root(hass: HomeAssistant) -> Path:
    """Return the directory that holds ``pge_energy/<account_key>/bills/``.

    This is the Home Assistant config directory, which is not served over HTTP.
    """
    return Path(hass.config.path())


def bill_pdf_filename(relpath: str) -> str:
    """Return the validated ``YYYY-MM-DD_<form>.pdf`` name of a stored relpath."""
    filename = PurePosixPath(relpath.replace("\\", "/")).name
    if not _FILENAME_RE.fullmatch(filename):
        raise ValueError("invalid bill PDF relpath")
    _validate_bill_date(_bill_date_from_filename(filename))
    return filename


def bill_pdf_authenticated_url(entry_id: str, relpath: str) -> str:
    """Return the login-protected API path that serves a stored bill PDF.

    The path is not a public link. The view behind it answers only an admin
    user: a bearer token, or a short-lived signed URL from the
    ``pge_energy/bill_pdf/sign`` websocket command.
    """
    if not entry_id:
        raise ValueError("entry_id is required")
    return f"{BILL_PDF_URL_BASE}/{quote(entry_id, safe='')}/{bill_pdf_filename(relpath)}"


def validate_bill_pdf_response(data: bytes) -> None:
    """Reject a payload that is not a PDF or is over the size limit before it is written."""
    if not data.startswith(b"%PDF-"):
        raise ValueError("response is not a PDF")
    if len(data) > BILL_PDF_MAX_BYTES:
        raise ValueError(f"PDF exceeds {BILL_PDF_MAX_BYTES} byte safety limit")


def sha256_pdf(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def async_download_bill_pdf(
    hass: HomeAssistant,
    auth: PGEAuthManager,
    encrypted_bill_id: str,
    form: BillPdfForm,
) -> bytes | None:
    """Download one bill PDF from the portal REST API.

    Returns ``None`` for portal 404/empty/not-found responses. Raises typed PGE
    errors after bounded retries for auth/network failures.
    """
    if not encrypted_bill_id:
        return None

    is_summary, is_non_detailed = bill_pdf_form_flags(form)
    payload = {
        "encryptedBillId": encrypted_bill_id,
        "isSummary": is_summary,
        "isNonDetailed": is_non_detailed,
    }
    session = aiohttp_client.async_get_clientsession(hass)

    hosts = resolver_from_client(auth)
    renewed = False
    exclude: set[str] = set()
    last_error: PGEConnectionError | None = None
    for _attempt in range(MAX_AUTH_ATTEMPTS):
        try:
            origin = await hosts.acquire(session, exclude=exclude)
        except PGEConnectionError as exc:
            # No host left. A failure a host gave says more than the empty sweep.
            last_error = last_error or exc
            if _attempt + 1 >= MAX_AUTH_ATTEMPTS:
                break
            await asyncio.sleep(min(2**_attempt, 8))
            continue
        url = bill_pdf_url(origin)
        token = await auth.ensure_valid_token()
        headers = {
            "accept": "application/pdf,*/*",
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
            "origin": _ORIGIN,
            "referer": _REFERER,
        }
        try:
            async with session.post(
                url,
                json=payload,
                headers=headers,
                timeout=DEFAULT_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                if is_redirect(resp.status):
                    exclude.add(origin)
                    hosts.mark_failure(origin, status=resp.status)
                    last_error = redirect_failure(resp, url)
                    continue
                if resp.status == 404:
                    return None
                if resp.status == 401:
                    if not renewed:
                        renewed = True
                        await auth.force_renew(rejected_token=token)
                        continue
                    raise PGEAuthenticationError("Token expired or invalid")
                if resp.status == 403:
                    # Stops the PDF sync, which tries again next sync (fork issue 125).
                    raise PGEAuthorizationError("Access forbidden")
                if resp.status == 429:
                    # Stops the PDF sync, which tries again next sync (fork issue 113).
                    delay = _parse_retry_after(resp.headers.get("Retry-After"))
                    raise PGERateLimitError(f"Rate limited, retry after {delay:.0f}s", retry_after=delay)
                if resp.status != 200:
                    body = await resp.text()
                    _LOGGER.debug(
                        "Bill PDF download failed with HTTP %s (body length %s)",
                        resp.status,
                        len(body),
                    )
                    kind = classify_http(resp.status, content_type=content_type_of(resp), body=body)
                    if kind is FailureClass.HOST:
                        exclude.add(origin)
                        hosts.mark_failure(origin, status=resp.status)
                        last_error = PGEConnectionError(host_detail(f"HTTP {resp.status}", url))
                        continue
                    raise PGEConnectionError(host_detail(f"HTTP {resp.status}", url))

                data = await resp.read()
                if not data:
                    return None
                if len(data) > BILL_PDF_MAX_BYTES:
                    raise PGEConnectionError(f"PDF exceeds {BILL_PDF_MAX_BYTES} byte safety limit")
                if not data.startswith(b"%PDF-"):
                    text = data.decode("utf-8", errors="ignore").strip().lower()
                    if not text or "not found" in text:
                        return None
                    raise PGEConnectionError("Response is not a PDF")
                hosts.mark_success(origin, reason="bill PDF download succeeded")
                auth.note_token_accepted(token)
                return data
        except (TimeoutError, aiohttp.ClientError) as exc:
            exclude.add(origin)
            hosts.mark_failure(origin, status=None)
            last_error = PGEConnectionError(host_detail(f"Connection failed ({type(exc).__name__})", url))
            continue

    failure = last_error or PGEConnectionError(
        host_detail("PGE API host unavailable", url or bill_pdf_url(hosts.endpoint_origin()))
    )
    raise BillPdfHostsUnavailableError(str(failure)) from failure


async def async_write_bill_pdf(
    hass: HomeAssistant,
    account_key: str,
    bill_date: str | date,
    form: BillPdfForm,
    data: bytes,
) -> BillPdfFileRecord:
    """Atomically write validated PDF bytes under ``<config>/pge_energy/.../bills/``."""
    validate_bill_pdf_response(data)
    filename = bill_pdf_relpath(bill_date, form)
    _validate_account_key(account_key)
    await hass.async_add_executor_job(_write_bill_pdf_sync, bill_pdf_root(hass), account_key, filename, data)
    return BillPdfFileRecord(
        form=form.value,
        relpath=bill_pdf_full_relpath(account_key, bill_date, form),
        source_sha256=sha256_pdf(data),
        byte_size=len(data),
        fetched_at=datetime.now(UTC).isoformat(),
    )


async def async_read_bill_pdf(
    hass: HomeAssistant,
    account_key: str,
    relpath: str,
) -> bytes:
    """Read a retained bill PDF after path traversal checks."""
    return await hass.async_add_executor_job(_read_bill_pdf_sync, bill_pdf_root(hass), account_key, relpath)


async def async_bill_pdf_exists(hass: HomeAssistant, account_key: str, relpath: str) -> bool:
    """Whether a retained bill PDF is on disk, by an existence check only (the file is not read).

    A stored path that fails the path checks, or that cannot be checked,
    counts as absent.
    """
    try:
        await hass.async_add_executor_job(_resolve_bill_pdf_path, bill_pdf_root(hass), account_key, relpath)
    except (OSError, ValueError):
        return False
    return True


async def async_gc_bill_pdf_files(
    hass: HomeAssistant,
    account_key: str,
    keep_relpaths: set[str],
) -> None:
    """Delete retained PDFs outside ``keep_relpaths`` matching the integration pattern."""
    _validate_account_key(account_key)
    await hass.async_add_executor_job(_gc_bill_pdf_files_sync, bill_pdf_root(hass), account_key, keep_relpaths)


async def async_migrate_legacy_bill_pdfs(hass: HomeAssistant, account_key: str) -> dict[str, int]:
    """Move bill PDFs out of ``www/`` (served at ``/local/`` without login).

    This account first, then every other account folder left under
    ``www/pge_energy/`` (removed or disabled entries).

    Runs on every entry setup and is a cheap no-op once the old folder is gone.
    A failure is logged and never raised, so setup continues. An old file is
    deleted only after a complete copy exists at the new location.
    """
    stats = {"moved": 0, "already_present": 0, "failed": 0, "left": 0}
    try:
        stats = await hass.async_add_executor_job(_migrate_legacy_bill_pdfs_sync, bill_pdf_root(hass), account_key)
    except Exception as exc:  # noqa: BLE001
        stats["failed"] += 1
        _LOGGER.warning(
            "Could not move bill PDFs out of www/pge_energy (%s). Files there stay reachable at /local/ without "
            "login until a later start succeeds; move or delete them by hand if this repeats",
            exc.__class__.__name__,
        )
        return stats
    relocated = stats["moved"] + stats["already_present"]
    if relocated:
        _LOGGER.info(
            "Moved %s bill PDF file(s) out of www/pge_energy; they are no longer reachable at /local/ without login",
            relocated,
        )
    if stats["failed"] or stats["left"]:
        _LOGGER.warning(
            "%s item(s) remain under www/pge_energy (%s could not be moved, %s were not "
            "written by this integration). They stay reachable at /local/ without login; move or delete them "
            "by hand",
            stats["failed"] + stats["left"],
            stats["failed"],
            stats["left"],
        )
    return stats


def _validate_account_key(account_key: str) -> None:
    if (
        not account_key
        or "/" in account_key
        or "\\" in account_key
        or ".." in account_key
        or "\x00" in account_key
        or account_key == "."
    ):
        raise ValueError("invalid account_key")


def _validate_bill_date(bill_date: str) -> None:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", bill_date):
        raise ValueError("invalid bill_date")
    date.fromisoformat(bill_date)


def _validate_form_value(form: str) -> None:
    if form not in {BillPdfForm.DETAILED.value, BillPdfForm.SIMPLIFIED.value}:
        raise ValueError("invalid bill_pdf form")


def _bills_dir(root: Path, account_key: str) -> Path:
    """Resolve one account's bills directory. Touches the filesystem: executor only."""
    _validate_account_key(account_key)
    resolved_root = root.resolve()
    bills_dir = (resolved_root / _BILL_PDF_DIR / account_key / _BILLS_SUBDIR).resolve()
    if bills_dir != resolved_root / _BILL_PDF_DIR / account_key / _BILLS_SUBDIR:
        # A symlinked component would let a read or write land outside the root.
        raise ValueError("bill PDF path escapes the storage root")
    return bills_dir


def _resolve_bill_pdf_path(root: Path, account_key: str, relpath: str) -> Path:
    """Map a stored relpath to a real file inside the account's bills directory.

    Touches the filesystem: executor only. Raises ``ValueError`` for anything
    that is not exactly ``pge_energy/<account_key>/bills/<valid name>`` or that
    would leave the bills directory, and ``FileNotFoundError`` when absent.
    """
    _validate_account_key(account_key)
    filename = bill_pdf_filename(relpath)
    expected_relpath = bill_pdf_full_relpath(
        account_key,
        _bill_date_from_filename(filename),
        _form_from_filename(filename),
    )
    if relpath.replace("\\", "/") != expected_relpath:
        raise ValueError("relpath does not match account_key")
    bills_dir = _bills_dir(root, account_key)
    candidate = bills_dir / filename
    if candidate.is_symlink():
        raise ValueError("bill PDF symlinks are not allowed")
    target = candidate.resolve()
    if target.parent != bills_dir:
        raise ValueError("bill PDF path escapes bills directory")
    if not target.is_file():
        raise FileNotFoundError(filename)
    return target


def _read_bill_pdf_sync(root: Path, account_key: str, relpath: str) -> bytes:
    return _resolve_bill_pdf_path(root, account_key, relpath).read_bytes()


def _bill_date_from_filename(filename: str) -> str:
    return filename.split("_", 1)[0]


def _form_from_filename(filename: str) -> str:
    stem = filename.removesuffix(".pdf")
    return stem.rsplit("_", 1)[1]


def _write_bill_pdf_sync(root: Path, account_key: str, filename: str, data: bytes) -> None:
    if not _FILENAME_RE.fullmatch(filename):
        raise ValueError("invalid bill PDF filename")
    bills_dir = _bills_dir(root, account_key)
    bills_dir.mkdir(parents=True, exist_ok=True)
    dest = bills_dir / filename
    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", dir=str(bills_dir))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, dest)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _gc_bill_pdf_files_sync(
    root: Path,
    account_key: str,
    keep_relpaths: set[str],
) -> None:
    bills_dir = _bills_dir(root, account_key)
    if not bills_dir.is_dir():
        return
    for entry in bills_dir.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        filename = entry.name
        if not _FILENAME_RE.fullmatch(filename):
            continue
        relpath = bill_pdf_full_relpath(
            account_key,
            _bill_date_from_filename(filename),
            _form_from_filename(filename),
        )
        if relpath in keep_relpaths:
            continue
        with contextlib.suppress(OSError):
            entry.unlink()


def _copy_bill_pdf_atomic(source: Path, dest: Path) -> None:
    """Copy ``source`` to ``dest`` through a verified temp file in ``dest``'s directory."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=str(dest.parent))
    os.close(fd)
    try:
        shutil.copyfile(source, tmp_name)
        if not filecmp.cmp(source, tmp_name, shallow=False):
            raise OSError("bill PDF copy does not match its source")
        os.replace(tmp_name, dest)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _legacy_account_keys(root: Path) -> list[str]:
    """Account folders still present under ``www/pge_energy/``."""
    legacy_root = root / _LEGACY_WWW_DIR / _BILL_PDF_DIR
    if legacy_root.is_symlink() or not legacy_root.is_dir():
        return []
    keys: list[str] = []
    for child in sorted(legacy_root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        try:
            _validate_account_key(child.name)
        except ValueError:
            continue
        keys.append(child.name)
    return keys


def _migrate_legacy_bill_pdfs_sync(root: Path, account_key: str) -> dict[str, int]:
    """Move bill PDFs from ``www/pge_energy/<key>/bills`` to the private root.

    The entry's own account goes first. Every other account folder under
    ``www/pge_energy/`` follows: an entry that was removed, disabled, or
    re-added under another key never runs setup for its old folder, and its
    files would stay reachable at ``/local/`` without login. A sibling entry
    that is loaded keeps working, because its stored relpaths are the same at
    the new root.

    Idempotent. ``moved`` counts files copied and then deleted from ``www/``.
    ``already_present`` counts old copies deleted because the new location
    already held that statement (an earlier run, or a newer download; both are
    written atomically, so an existing file is complete). ``failed`` counts
    files left in place after an error. ``left`` counts entries that are not
    bill PDFs written by this integration and are never touched.
    """
    stats = {"moved": 0, "already_present": 0, "failed": 0, "left": 0}
    _validate_account_key(account_key)
    with _MIGRATION_LOCK:
        _migrate_legacy_account_sync(root, account_key, stats)
        for other_key in _legacy_account_keys(root):
            if other_key == account_key:
                continue
            try:
                _migrate_legacy_account_sync(root, other_key, stats)
            except (ValueError, OSError) as exc:
                stats["failed"] += 1
                _LOGGER.debug("Bill PDF move failed for another account folder: %s", exc.__class__.__name__)
    return stats


def _migrate_legacy_account_sync(root: Path, account_key: str, stats: dict[str, int]) -> None:
    """Move one account's PDFs out of ``www/`` and add the counts to ``stats``."""
    www_root = root / _LEGACY_WWW_DIR
    legacy_dir = www_root / _BILL_PDF_DIR / account_key / _BILLS_SUBDIR
    if legacy_dir.is_symlink() or not legacy_dir.is_dir():
        return
    resolved_legacy = legacy_dir.resolve()
    if not resolved_legacy.is_relative_to(www_root.resolve()):
        raise ValueError("legacy bill PDF path escapes www")
    bills_dir = _bills_dir(root, account_key)
    if bills_dir == resolved_legacy:
        raise ValueError("legacy and current bill PDF directories are the same")
    bills_dir.mkdir(parents=True, exist_ok=True)

    for entry in sorted(resolved_legacy.iterdir()):
        name = entry.name
        if entry.is_symlink() or not entry.is_file():
            stats["left"] += 1
            continue
        if _TEMP_FILENAME_RE.fullmatch(name):
            # Partial bytes of an interrupted download: never indexed, nothing to keep.
            try:
                entry.unlink()
            except OSError:
                stats["failed"] += 1
            continue
        if not _FILENAME_RE.fullmatch(name):
            stats["left"] += 1
            continue
        dest = bills_dir / name
        try:
            if dest.is_symlink() or (dest.exists() and not dest.is_file()):
                raise OSError("bill PDF destination is not a regular file")
            already_present = dest.is_file()
            if not already_present:
                _copy_bill_pdf_atomic(entry, dest)
            # Reached only with a complete file at the new location.
            entry.unlink()
            stats["already_present" if already_present else "moved"] += 1
        except OSError as exc:
            stats["failed"] += 1
            _LOGGER.debug("Bill PDF move failed for %s: %s", name, exc.__class__.__name__)

    # Drop the folders this integration created once they are empty. ``www/``
    # itself belongs to the user and is never removed.
    for directory in (resolved_legacy, resolved_legacy.parent, resolved_legacy.parent.parent):
        try:
            directory.rmdir()
        except OSError:
            break
