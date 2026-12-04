"""Bill PDF storage root, path checks, ``www/`` migration, and the signing command."""

from __future__ import annotations

import inspect
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import Unauthorized

import custom_components.pge_energy as pge_integration
from custom_components.pge_energy import bill_pdf as bill_pdf_mod
from custom_components.pge_energy.bill_pdf import (
    _migrate_legacy_bill_pdfs_sync,
    _resolve_bill_pdf_path,
    async_gc_bill_pdf_files,
    async_migrate_legacy_bill_pdfs,
    async_read_bill_pdf,
    async_write_bill_pdf,
    bill_pdf_authenticated_url,
    bill_pdf_filename,
    bill_pdf_full_relpath,
)
from custom_components.pge_energy.bill_pdf_models import BillPdfFileRecord, BillPdfForm
from custom_components.pge_energy.bill_pdf_store import set_bill_pdf_file, upsert_bill_pdf_identity
from custom_components.pge_energy.bill_pdf_sync import build_bill_pdf_summary
from custom_components.pge_energy.bill_pdf_view import (
    async_setup_bill_pdf_view,
    retained_bill_pdf_record,
    retained_bill_pdf_url,
)
from custom_components.pge_energy.const import BILL_PDF_SIGNED_URL_TTL, DOMAIN, LOGIN_BUDGET_DATA_KEY
from custom_components.pge_energy.coordinator import PGECoordinator
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.websocket import websocket_bill_pdf_sign
from tests.loaded_entries import add_loaded_entry

ACCOUNT_KEY = "abcdabcdabcdabcd"
OTHER_KEY = "1234123412341234"
ENTRY_ID = "01ENTRYAAAAAAAAAAAAAAAAAAA"
OTHER_ENTRY_ID = "01ENTRYBBBBBBBBBBBBBBBBBBB"
FILENAME = "2026-07-13_detailed.pdf"
OLDER_FILENAME = "2026-06-12_detailed.pdf"
PDF_BYTES = b"%PDF-1.4\nsynthetic statement\n%%EOF\n"


def _hass(config_dir: Path) -> MagicMock:
    hass = MagicMock()
    hass.data = {}
    hass.config.path = lambda *parts: os.path.join(str(config_dir), *parts)

    async def _run(func, *args):
        return func(*args)

    hass.async_add_executor_job = _run
    return hass


def _legacy_dir(config_dir: Path, account_key: str = ACCOUNT_KEY) -> Path:
    path = config_dir / "www" / "pge_energy" / account_key / "bills"
    path.mkdir(parents=True)
    return path


def _bills_dir(config_dir: Path, account_key: str = ACCOUNT_KEY) -> Path:
    return config_dir / "pge_energy" / account_key / "bills"


def _record(account_key: str, filename: str) -> BillPdfFileRecord:
    return BillPdfFileRecord(
        form="detailed",
        relpath=f"pge_energy/{account_key}/bills/{filename}",
        source_sha256="0" * 64,
        byte_size=len(PDF_BYTES),
        fetched_at="2026-07-14T00:00:00+00:00",
    )


def _coordinator(account_key: str = ACCOUNT_KEY, filenames: tuple[str, ...] = (FILENAME,)) -> MagicMock:
    coordinator = MagicMock(spec=PGECoordinator)
    coordinator.account_key = account_key
    coordinator.import_store = ImportStoreData(account_key=account_key)
    for filename in filenames:
        bill = upsert_bill_pdf_identity(
            coordinator.import_store,
            bill_date=filename.split("_", 1)[0],
            encrypted_bill_id=f"enc-{filename}",
        )
        set_bill_pdf_file(bill, _record(account_key, filename))
    coordinator.bill_pdf_summary = {}
    return coordinator


# ---------------------------------------------------------------- path checks


@pytest.mark.parametrize(
    "relpath",
    [
        f"pge_energy/{ACCOUNT_KEY}/bills/../../../secrets.yaml",
        f"pge_energy/{ACCOUNT_KEY}/bills/../{FILENAME}",
        f"pge_energy/{OTHER_KEY}/bills/{FILENAME}",
        f"www/pge_energy/{ACCOUNT_KEY}/bills/{FILENAME}",
        f"/etc/{FILENAME}",
        FILENAME,
        f"pge_energy/{ACCOUNT_KEY}/bills/2026-07-13_detailed.pdf.bak",
        f"pge_energy/{ACCOUNT_KEY}/bills/2026-13-40_detailed.pdf",
        f"pge_energy/{ACCOUNT_KEY}/bills/2026-07-13_summary.pdf",
        "",
    ],
)
async def test_read_rejects_paths_outside_the_account_bills_dir(tmp_path: Path, relpath: str):
    hass = _hass(tmp_path)
    await async_write_bill_pdf(hass, ACCOUNT_KEY, "2026-07-13", BillPdfForm.DETAILED, PDF_BYTES)
    await async_write_bill_pdf(hass, OTHER_KEY, "2026-07-13", BillPdfForm.DETAILED, PDF_BYTES)
    (tmp_path / "secrets.yaml").write_text("api_password: synthetic\n")

    with pytest.raises(ValueError):
        await async_read_bill_pdf(hass, ACCOUNT_KEY, relpath)


@pytest.mark.parametrize("account_key", ["", ".", "..", "../x", "a/b", "a\\b", "a\x00b"])
async def test_invalid_account_key_is_rejected(tmp_path: Path, account_key: str):
    hass = _hass(tmp_path)
    with pytest.raises(ValueError):
        await async_write_bill_pdf(hass, account_key, "2026-07-13", BillPdfForm.DETAILED, PDF_BYTES)
    with pytest.raises(ValueError):
        await async_read_bill_pdf(hass, account_key, f"pge_energy/{account_key}/bills/{FILENAME}")


async def test_read_refuses_a_symlinked_bill_file(tmp_path: Path):
    hass = _hass(tmp_path)
    secret = tmp_path / "secrets.yaml"
    secret.write_text("api_password: synthetic\n")
    bills = _bills_dir(tmp_path)
    bills.mkdir(parents=True)
    (bills / FILENAME).symlink_to(secret)

    with pytest.raises(ValueError):
        await async_read_bill_pdf(hass, ACCOUNT_KEY, bill_pdf_full_relpath(ACCOUNT_KEY, "2026-07-13", "detailed"))


async def test_read_refuses_a_symlinked_bills_directory(tmp_path: Path):
    hass = _hass(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / FILENAME).write_bytes(PDF_BYTES)
    (tmp_path / "pge_energy" / ACCOUNT_KEY).mkdir(parents=True)
    _bills_dir(tmp_path).symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        await async_read_bill_pdf(hass, ACCOUNT_KEY, bill_pdf_full_relpath(ACCOUNT_KEY, "2026-07-13", "detailed"))


async def test_missing_file_is_file_not_found(tmp_path: Path):
    hass = _hass(tmp_path)
    with pytest.raises(FileNotFoundError):
        await async_read_bill_pdf(hass, ACCOUNT_KEY, bill_pdf_full_relpath(ACCOUNT_KEY, "2026-07-13", "detailed"))


async def test_retention_gc_works_at_the_private_root(tmp_path: Path):
    hass = _hass(tmp_path)
    kept = await async_write_bill_pdf(hass, ACCOUNT_KEY, "2026-07-13", BillPdfForm.DETAILED, PDF_BYTES)
    await async_write_bill_pdf(hass, ACCOUNT_KEY, "2026-06-12", BillPdfForm.DETAILED, PDF_BYTES)
    (_bills_dir(tmp_path) / "notes.txt").write_text("not ours")

    await async_gc_bill_pdf_files(hass, ACCOUNT_KEY, {kept.relpath})

    assert sorted(p.name for p in _bills_dir(tmp_path).iterdir()) == [FILENAME, "notes.txt"]


# ------------------------------------------------------------------ migration


def test_migration_moves_files_and_removes_the_old_folders(tmp_path: Path):
    legacy = _legacy_dir(tmp_path)
    (legacy / FILENAME).write_bytes(PDF_BYTES)
    (legacy / OLDER_FILENAME).write_bytes(PDF_BYTES + b"older")
    (legacy / f".{FILENAME}.a1B2c3_d").write_bytes(b"%PDF-partial")

    stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats == {"moved": 2, "already_present": 0, "failed": 0, "left": 0}
    assert (_bills_dir(tmp_path) / FILENAME).read_bytes() == PDF_BYTES
    assert (_bills_dir(tmp_path) / OLDER_FILENAME).read_bytes() == PDF_BYTES + b"older"
    assert sorted(p.name for p in _bills_dir(tmp_path).iterdir()) == [OLDER_FILENAME, FILENAME]
    # The integration's folders under www/ are gone; www/ itself is the user's.
    assert not (tmp_path / "www" / "pge_energy").exists()
    assert (tmp_path / "www").is_dir()


def test_migration_is_idempotent(tmp_path: Path):
    legacy = _legacy_dir(tmp_path)
    (legacy / FILENAME).write_bytes(PDF_BYTES)

    first = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)
    second = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)
    third = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert first["moved"] == 1
    assert second == third == {"moved": 0, "already_present": 0, "failed": 0, "left": 0}
    assert (_bills_dir(tmp_path) / FILENAME).read_bytes() == PDF_BYTES


def test_migration_without_www_is_a_no_op(tmp_path: Path):
    assert _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY) == {
        "moved": 0,
        "already_present": 0,
        "failed": 0,
        "left": 0,
    }
    assert not (tmp_path / "pge_energy").exists()
    assert not (tmp_path / "www").exists()


def test_migration_also_moves_other_accounts_left_under_www(tmp_path: Path):
    """A removed or disabled entry never runs setup, so its folder is swept too."""
    (_legacy_dir(tmp_path) / FILENAME).write_bytes(PDF_BYTES)
    other = _legacy_dir(tmp_path, OTHER_KEY)
    (other / FILENAME).write_bytes(PDF_BYTES + b"other")

    stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats == {"moved": 2, "already_present": 0, "failed": 0, "left": 0}
    assert (_bills_dir(tmp_path) / FILENAME).read_bytes() == PDF_BYTES
    assert (_bills_dir(tmp_path, OTHER_KEY) / FILENAME).read_bytes() == PDF_BYTES + b"other"
    # The integration's folder is gone; www/ itself belongs to the user and stays.
    assert not (tmp_path / "www" / "pge_energy").exists()
    assert (tmp_path / "www").is_dir()
    # The sibling entry's own setup then finds nothing left to do.
    assert _migrate_legacy_bill_pdfs_sync(tmp_path, OTHER_KEY) == {
        "moved": 0,
        "already_present": 0,
        "failed": 0,
        "left": 0,
    }


def test_migration_sweeps_other_accounts_when_its_own_folder_is_gone(tmp_path: Path):
    other = _legacy_dir(tmp_path, OTHER_KEY)
    (other / FILENAME).write_bytes(PDF_BYTES)
    (tmp_path / "www" / "pge_energy" / "notes.txt").write_text("not ours")

    stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats["moved"] == 1
    assert (_bills_dir(tmp_path, OTHER_KEY) / FILENAME).read_bytes() == PDF_BYTES
    assert not (tmp_path / "www" / "pge_energy" / OTHER_KEY).exists()
    # A file the integration did not write stays, and so does its folder.
    assert (tmp_path / "www" / "pge_energy" / "notes.txt").read_text() == "not ours"


def test_migration_skips_a_symlinked_account_folder(tmp_path: Path):
    outside = tmp_path / "outside" / "bills"
    outside.mkdir(parents=True)
    (outside / FILENAME).write_bytes(PDF_BYTES)
    legacy_root = tmp_path / "www" / "pge_energy"
    legacy_root.mkdir(parents=True)
    (legacy_root / OTHER_KEY).symlink_to(outside.parent, target_is_directory=True)

    stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats == {"moved": 0, "already_present": 0, "failed": 0, "left": 0}
    assert (outside / FILENAME).read_bytes() == PDF_BYTES


def test_migration_keeps_the_old_file_when_the_copy_fails(tmp_path: Path):
    legacy = _legacy_dir(tmp_path)
    (legacy / FILENAME).write_bytes(PDF_BYTES)
    (legacy / OLDER_FILENAME).write_bytes(PDF_BYTES)
    real_copy = bill_pdf_mod.shutil.copyfile

    def _copy(source, dest):
        if Path(source).name == FILENAME:
            raise OSError("disk full")
        return real_copy(source, dest)

    with patch.object(bill_pdf_mod.shutil, "copyfile", side_effect=_copy):
        stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats == {"moved": 1, "already_present": 0, "failed": 1, "left": 0}
    assert (legacy / FILENAME).read_bytes() == PDF_BYTES
    assert not (legacy / OLDER_FILENAME).exists()
    # No partial file and no temp file is left at the new location.
    assert sorted(p.name for p in _bills_dir(tmp_path).iterdir()) == [OLDER_FILENAME]

    # The next start finishes the job.
    assert _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)["moved"] == 1
    assert not (tmp_path / "www" / "pge_energy").exists()


def test_migration_keeps_the_old_file_when_the_copy_is_corrupt(tmp_path: Path):
    legacy = _legacy_dir(tmp_path)
    (legacy / FILENAME).write_bytes(PDF_BYTES)

    def _truncating_copy(source, dest):
        Path(dest).write_bytes(Path(source).read_bytes()[:5])

    with patch.object(bill_pdf_mod.shutil, "copyfile", side_effect=_truncating_copy):
        stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats["failed"] == 1
    assert (legacy / FILENAME).read_bytes() == PDF_BYTES
    assert list(_bills_dir(tmp_path).iterdir()) == []


def test_migration_drops_the_old_copy_when_the_new_location_has_the_statement(tmp_path: Path):
    legacy = _legacy_dir(tmp_path)
    (legacy / FILENAME).write_bytes(PDF_BYTES + b"old download")
    _bills_dir(tmp_path).mkdir(parents=True)
    (_bills_dir(tmp_path) / FILENAME).write_bytes(PDF_BYTES + b"new download")

    stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats == {"moved": 0, "already_present": 1, "failed": 0, "left": 0}
    assert (_bills_dir(tmp_path) / FILENAME).read_bytes() == PDF_BYTES + b"new download"
    assert not (tmp_path / "www" / "pge_energy").exists()


def test_migration_leaves_files_it_did_not_write(tmp_path: Path):
    legacy = _legacy_dir(tmp_path)
    (legacy / FILENAME).write_bytes(PDF_BYTES)
    (legacy / "tax-return.pdf").write_bytes(b"%PDF-user file")
    (legacy / "2026-07-13_other.pdf").symlink_to(tmp_path / "nowhere")

    stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats == {"moved": 1, "already_present": 0, "failed": 0, "left": 2}
    assert (legacy / "tax-return.pdf").read_bytes() == b"%PDF-user file"
    assert (legacy / "2026-07-13_other.pdf").is_symlink()
    assert not (legacy / FILENAME).exists()
    assert sorted(p.name for p in _bills_dir(tmp_path).iterdir()) == [FILENAME]


def test_migration_ignores_a_symlinked_legacy_folder(tmp_path: Path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / FILENAME).write_bytes(PDF_BYTES)
    (tmp_path / "www" / "pge_energy" / ACCOUNT_KEY).mkdir(parents=True)
    (tmp_path / "www" / "pge_energy" / ACCOUNT_KEY / "bills").symlink_to(outside, target_is_directory=True)

    stats = _migrate_legacy_bill_pdfs_sync(tmp_path, ACCOUNT_KEY)

    assert stats == {"moved": 0, "already_present": 0, "failed": 0, "left": 0}
    assert (outside / FILENAME).read_bytes() == PDF_BYTES


async def test_async_migration_soft_fails(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    hass = _hass(tmp_path)
    (_legacy_dir(tmp_path) / FILENAME).write_bytes(PDF_BYTES)

    with patch.object(bill_pdf_mod, "_migrate_legacy_bill_pdfs_sync", side_effect=PermissionError("read-only")):
        stats = await async_migrate_legacy_bill_pdfs(hass, ACCOUNT_KEY)

    assert stats["failed"] == 1
    assert "Could not move bill PDFs out of www/pge_energy" in caplog.text
    # Nothing was deleted.
    assert (tmp_path / "www" / "pge_energy" / ACCOUNT_KEY / "bills" / FILENAME).read_bytes() == PDF_BYTES


async def test_async_migration_runs_in_the_executor_and_keeps_the_index_valid(tmp_path: Path):
    hass = _hass(tmp_path)
    (_legacy_dir(tmp_path) / FILENAME).write_bytes(PDF_BYTES)
    jobs: list[str] = []

    async def _run(func, *args):
        jobs.append(func.__name__)
        return func(*args)

    hass.async_add_executor_job = _run

    stats = await async_migrate_legacy_bill_pdfs(hass, ACCOUNT_KEY)

    assert stats["moved"] == 1
    assert jobs == ["_migrate_legacy_bill_pdfs_sync"]
    # A relpath stored before the move still resolves, now under the private root.
    stored_relpath = f"pge_energy/{ACCOUNT_KEY}/bills/{FILENAME}"
    assert await async_read_bill_pdf(hass, ACCOUNT_KEY, stored_relpath) == PDF_BYTES
    assert _resolve_bill_pdf_path(tmp_path, ACCOUNT_KEY, stored_relpath) == (
        (tmp_path / "pge_energy" / ACCOUNT_KEY / "bills" / FILENAME).resolve()
    )


def test_entry_setup_migrates_before_platforms_and_registers_the_view():
    source = inspect.getsource(pge_integration.async_setup_entry)
    migrate = source.index("await async_migrate_legacy_bill_pdfs(hass, coordinator.account_key)")
    assert migrate < source.index("async_forward_entry_setups")
    assert "async_setup_bill_pdf_view(hass)" in source


def test_bill_pdf_view_is_registered_once():
    hass = MagicMock()
    hass.data = {}
    async_setup_bill_pdf_view(hass)
    async_setup_bill_pdf_view(hass)
    assert hass.http.register_view.call_count == 1
    view = hass.http.register_view.call_args.args[0]
    assert view.requires_auth is True
    assert view.url == "/api/pge_energy/bill_pdf/{entry_id}/{filename}"


# ------------------------------------------------------ url and index helpers


def test_authenticated_url_shape():
    relpath = f"pge_energy/{ACCOUNT_KEY}/bills/{FILENAME}"
    assert bill_pdf_authenticated_url(ENTRY_ID, relpath) == f"/api/pge_energy/bill_pdf/{ENTRY_ID}/{FILENAME}"
    assert bill_pdf_authenticated_url("a/b?c", relpath) == f"/api/pge_energy/bill_pdf/a%2Fb%3Fc/{FILENAME}"
    with pytest.raises(ValueError):
        bill_pdf_authenticated_url("", relpath)
    with pytest.raises(ValueError):
        bill_pdf_authenticated_url(ENTRY_ID, f"pge_energy/{ACCOUNT_KEY}/bills/../../secrets.yaml")
    assert bill_pdf_filename(relpath) == FILENAME


def test_summary_url_is_the_authenticated_path():
    coordinator = _coordinator()
    summary = build_bill_pdf_summary(coordinator.import_store, "detailed", entry_id=ENTRY_ID)
    assert summary["url"] == f"/api/pge_energy/bill_pdf/{ENTRY_ID}/{FILENAME}"
    assert summary["path"] == f"pge_energy/{ACCOUNT_KEY}/bills/{FILENAME}"
    assert "/local/" not in str(summary)


def test_summary_omits_the_link_for_an_unexpected_stored_path():
    coordinator = _coordinator()
    coordinator.import_store.bill_pdf_index["2026-07-13"].files["detailed"].relpath = "../../secrets.yaml"
    summary = build_bill_pdf_summary(coordinator.import_store, "detailed", entry_id=ENTRY_ID)
    assert "url" not in summary


def test_retained_record_only_matches_the_entry_own_index():
    coordinator = _coordinator(filenames=(FILENAME, OLDER_FILENAME))
    assert retained_bill_pdf_record(coordinator, FILENAME).relpath.endswith(FILENAME)
    assert retained_bill_pdf_record(coordinator, OLDER_FILENAME).relpath.endswith(OLDER_FILENAME)
    for bad in (
        "2026-05-12_detailed.pdf",  # valid name, not in this entry's index
        "2026-07-13_simplified.pdf",  # other form was never retained
        f"../{FILENAME}",
        f"x/{FILENAME}",
        f"..%2F{FILENAME}",
        "../../secrets.yaml",
        "secrets.yaml",
        "",
    ):
        assert retained_bill_pdf_record(coordinator, bad) is None, bad

    # An index row that points at another account's folder is never served.
    coordinator.import_store.bill_pdf_index["2026-07-13"].files[
        "detailed"
    ].relpath = f"pge_energy/{OTHER_KEY}/bills/{FILENAME}"
    assert retained_bill_pdf_record(coordinator, FILENAME) is None


def test_retained_record_defaults_to_the_summary_file():
    coordinator = _coordinator(filenames=(FILENAME, OLDER_FILENAME))
    assert retained_bill_pdf_record(coordinator) is None
    coordinator.bill_pdf_summary = build_bill_pdf_summary(coordinator.import_store, "detailed", entry_id=ENTRY_ID)
    assert retained_bill_pdf_record(coordinator).relpath.endswith(FILENAME)


def _hass_with_entry(state: ConfigEntryState = ConfigEntryState.LOADED) -> MagicMock:
    hass = MagicMock()
    hass.data = {LOGIN_BUDGET_DATA_KEY: MagicMock()}
    add_loaded_entry(hass, _coordinator(), entry_id=ENTRY_ID, state=state)
    return hass


def test_retained_url_needs_a_loaded_pge_entry():
    hass = _hass_with_entry()
    assert retained_bill_pdf_url(hass, ENTRY_ID, FILENAME) == f"/api/pge_energy/bill_pdf/{ENTRY_ID}/{FILENAME}"
    assert retained_bill_pdf_url(hass, OTHER_ENTRY_ID, FILENAME) is None
    assert retained_bill_pdf_url(hass, LOGIN_BUDGET_DATA_KEY, FILENAME) is None
    for state in (ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_RETRY):
        assert retained_bill_pdf_url(_hass_with_entry(state), ENTRY_ID, FILENAME) is None


# ------------------------------------------------------------ signing command


def _connection(*, is_admin: bool, refresh_token_id: str | None = "refresh-1") -> MagicMock:
    connection = MagicMock()
    connection.user.is_admin = is_admin
    connection.refresh_token_id = refresh_token_id
    return connection


def _sign_msg(**extra) -> dict:
    return {"id": 5, "type": f"{DOMAIN}/bill_pdf/sign", "entry_id": ENTRY_ID, **extra}


def test_sign_command_is_admin_only():
    hass = _hass_with_entry()
    connection = _connection(is_admin=False)

    with (
        patch("custom_components.pge_energy.websocket.async_sign_path") as sign,
        pytest.raises(Unauthorized),
    ):
        websocket_bill_pdf_sign(hass, connection, _sign_msg(filename=FILENAME))

    sign.assert_not_called()
    connection.send_result.assert_not_called()


def test_sign_command_signs_the_entry_own_path_for_the_asking_user():
    hass = _hass_with_entry()
    connection = _connection(is_admin=True)

    with patch(
        "custom_components.pge_energy.websocket.async_sign_path",
        side_effect=lambda _hass, path, _ttl, **_kw: f"{path}?authSig=synthetic",
    ) as sign:
        websocket_bill_pdf_sign(hass, connection, _sign_msg(filename=FILENAME))

    path = f"/api/pge_energy/bill_pdf/{ENTRY_ID}/{FILENAME}"
    sign.assert_called_once_with(hass, path, BILL_PDF_SIGNED_URL_TTL, refresh_token_id="refresh-1")
    connection.send_result.assert_called_once_with(5, {"url": f"{path}?authSig=synthetic", "expires_in": 60})
    assert BILL_PDF_SIGNED_URL_TTL.total_seconds() <= 120


@pytest.mark.parametrize(
    "msg",
    [
        _sign_msg(entry_id=OTHER_ENTRY_ID, filename=FILENAME),
        _sign_msg(filename="2026-05-12_detailed.pdf"),
        _sign_msg(filename="../../secrets.yaml"),
        _sign_msg(),  # no summary yet, so no newest file
    ],
)
def test_sign_command_refuses_unknown_entries_and_files(msg: dict):
    hass = _hass_with_entry()
    connection = _connection(is_admin=True)

    with patch("custom_components.pge_energy.websocket.async_sign_path") as sign:
        websocket_bill_pdf_sign(hass, connection, msg)

    sign.assert_not_called()
    connection.send_result.assert_not_called()
    assert connection.send_error.call_args.args[:2] == (5, "not_found")


def test_sign_command_never_signs_as_the_content_user():
    hass = _hass_with_entry()
    connection = _connection(is_admin=True, refresh_token_id=None)

    with patch("custom_components.pge_energy.websocket.async_sign_path") as sign:
        websocket_bill_pdf_sign(hass, connection, _sign_msg(filename=FILENAME))

    sign.assert_not_called()
    assert connection.send_error.call_args.args[:2] == (5, "unauthorized")
