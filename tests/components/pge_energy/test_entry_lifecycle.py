"""Reload admission, options-only reload, and stalled-write poll deferral.

These tests drive the real config-entry update dispatcher. Network login is
stubbed. They do not talk to PGE.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_test_home_assistant,
)

from custom_components.pge_energy import (
    _async_post_setup_body,
    async_migrate_entry,
    async_setup_entry,
)
from custom_components.pge_energy.config_flow import PGEConfigFlow, PGEOptionsFlow
from custom_components.pge_energy.const import (
    AUTH_MODE_CREDENTIAL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_AUTH_MODE,
    CONF_BEARER_TOKEN,
    CONF_DEVICE_KEY,
    CONF_EMAIL,
    CONF_ENCRYPTED_PERSON_ID,
    CONF_PASSWORD,
    CONF_POLLING_INTERVAL,
    CONF_REFRESH_CREDENTIAL,
    DOMAIN,
)
from custom_components.pge_energy.coordinator import (
    _RELOAD_SUPPRESSIONS,
    PGECoordinator,
    claim_refresh_admission,
    clear_refresh_admission,
)
from custom_components.pge_energy.exceptions import PGEConnectionError
from custom_components.pge_energy.options import resolve_polling_timedelta
from custom_components.pge_energy.portal_auth import PortalAuthResult
from custom_components.pge_energy.store import ImportStoreData
from tests.loaded_entries import add_loaded_entry

_ENTRY_DATA = {
    CONF_AUTH_MODE: AUTH_MODE_CREDENTIAL,
    CONF_BEARER_TOKEN: "old-token",
    CONF_ENCRYPTED_PERSON_ID: "enc-person",
    CONF_ACCOUNT_ID: "1071234567",
    CONF_ACCOUNT_KEY: "abcd1234abcd1234",
    CONF_EMAIL: "user@example.com",
}


def _add_entry(
    hass, *, entry_id: str = "entry1", options: dict | None = None, version: int = 2, data: dict | None = None
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=dict(_ENTRY_DATA if data is None else data),
        options=options or {CONF_POLLING_INTERVAL: 4},
        title="PGE 1071234567",
        unique_id="1071234567",
        entry_id=entry_id,
        version=version,
    )
    entry.add_to_hass(hass)
    return entry


async def _stop_hass(hass) -> None:
    """Stop the test instance before pytest closes the loop."""
    await hass.async_stop(force=True)
    await hass.async_block_till_done()
    await asyncio.get_running_loop().shutdown_default_executor()


def _arm(hass, *entries) -> list[str]:
    """Attach listeners without HA's debounced entry-store write.

    That delayed write crashes CPython 3.14 during interpreter shutdown in
    this test process. The update listeners still run inside
    ``async_update_entry``.
    """
    from custom_components.pge_energy import _attach_update_listener

    hass.config_entries._async_schedule_save = lambda: None
    for entry in entries:
        _attach_update_listener(entry)
    return _count_reloads(hass)


def _count_reloads(hass) -> list[str]:
    reloads: list[str] = []

    async def _reload(entry_id: str) -> bool:
        reloads.append(entry_id)
        return True

    hass.config_entries.async_reload = _reload
    return reloads


async def test_token_updates_do_not_reload():
    """Data-only writes, including ones from a replaced coordinator, do not reload."""
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        reloads = _arm(hass, entry)
        entry.runtime_data = object()

        for token in ("t1", "t2"):
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_BEARER_TOKEN: token},
            )
        assert reloads == []

        # The listener no longer consults whichever coordinator is registered.
        entry.runtime_data = object()
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_BEARER_TOKEN: "from-replacement"},
        )
        del entry.runtime_data
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_BEARER_TOKEN: "from-nobody"},
        )
        hass.config_entries.async_update_entry(entry, title="Renamed")
        hass.config_entries.async_update_entry(entry, options=dict(entry.options))
        assert reloads == []

        stale = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_ACCOUNT_ID: "1071234567", CONF_ENCRYPTED_PERSON_ID: "enc-person"},
            title="old",
            entry_id="migrate-entry",
            version=1,
        )
        stale.add_to_hass(hass)
        from custom_components.pge_energy import _attach_update_listener

        _attach_update_listener(stale)
        assert await async_migrate_entry(hass, stale) is True
        assert reloads == []
        await _stop_hass(hass)


async def test_token_updates_queued_listener_does_not_reload():
    """A listener queued behind a newer setup cannot reload after its generation retires."""
    from custom_components.pge_energy import _attach_update_listener

    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        reloads = _arm(hass, entry)
        held: list = []
        original = hass.async_create_task_internal

        def _defer_listeners(target, name=None, eager_start=True):
            if isinstance(name, str) and "config entry update listener" in name:
                held.append(target)
                future = hass.loop.create_future()
                future.set_result(None)
                return future
            return original(target, name, eager_start)

        hass.async_create_task_internal = _defer_listeners
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_BEARER_TOKEN: "queued-1"},
        )
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_POLLING_INTERVAL: 2},
        )
        assert held
        assert reloads == []

        # A new setup retires the queued generation before those callbacks run.
        _attach_update_listener(entry)
        for pending in held:
            await pending
        assert reloads == []
        await _stop_hass(hass)


async def test_options_change_reloads_once():
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        other = _add_entry(hass, entry_id="entry2")
        reloads = _arm(hass, entry, other)

        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_POLLING_INTERVAL: 2},
        )
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_BEARER_TOKEN: "after-options"},
        )
        hass.config_entries.async_update_entry(
            other,
            data={**other.data, CONF_BEARER_TOKEN: "sibling"},
        )
        assert reloads == ["entry1"]
        await _stop_hass(hass)


async def test_credentials_reload_once():
    """Both explicit credential flows reload once. The listener must not add another."""
    login = PortalAuthResult(
        access_token="new-token",
        encrypted_person_id="enc-person",
        account_ids=["1071234567"],
        expires_at=None,
        refresh_credential="durable-refresh",
    )
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _add_entry(hass)
        reloads = _arm(hass, entry)
        with (
            patch(
                "custom_components.pge_energy.config_flow.portal_auth.async_login_or_refresh",
                AsyncMock(return_value=login),
            ),
            patch(
                "custom_components.pge_energy.config_flow._async_discover_billing_ids",
                AsyncMock(return_value={}),
            ),
        ):
            options = PGEOptionsFlow()
            options.hass = hass
            options.handler = entry.entry_id
            options.flow_id = "options-flow"
            result = await options.async_step_credentials(
                {
                    CONF_ACCOUNT_ID: "1071234567",
                    CONF_EMAIL: "user@example.com",
                    CONF_PASSWORD: "secret",
                }
            )
            assert result["reason"] == "credentials_updated"
            assert reloads == ["entry1"]

            reauth = PGEConfigFlow()
            reauth.hass = hass
            reauth.flow_id = "reauth-flow"
            reauth.context = {"source": "reauth", "entry_id": entry.entry_id}
            result = await reauth.async_step_reauth_credential(
                {CONF_EMAIL: "user@example.com", CONF_PASSWORD: "secret"}
            )
            assert result["reason"] == "reauth_successful"
            assert reloads == ["entry1", "entry1"]
            assert entry.data[CONF_BEARER_TOKEN] == "new-token"
        await _stop_hass(hass)


class _StopAtStoreLoadError(Exception):
    """End setup before unrelated store and platform work."""


async def _coordinator_built_by_setup(hass, entry) -> PGECoordinator:
    coordinators = []

    async def _capture(coordinator):
        coordinators.append(coordinator)
        raise _StopAtStoreLoadError

    with (
        patch.object(PGECoordinator, "async_load_store", _capture),
        patch("custom_components.pge_energy.aiohttp_client.async_get_clientsession", return_value=MagicMock()),
        pytest.raises(_StopAtStoreLoadError),
    ):
        await async_setup_entry(hass, entry)

    return coordinators[0]


async def test_bound_refresh_rotates_credential_without_losing_device_on_restart():
    initial_data = {**_ENTRY_DATA, CONF_REFRESH_CREDENTIAL: "initial-refresh", CONF_DEVICE_KEY: "confirmed-device"}
    account_id = initial_data[CONF_ACCOUNT_ID]
    login = AsyncMock(
        side_effect=[
            PortalAuthResult("rotated-token", "enc-person", [account_id], None, "rotated-refresh"),
            PortalAuthResult("restarted-token", "enc-person", [account_id], None, None),
        ]
    )
    with patch("custom_components.pge_energy.portal_auth.async_login_or_refresh", login):
        async with async_test_home_assistant(load_registries=False) as hass:
            hass.config_entries._async_schedule_save = lambda: None
            entry = _add_entry(hass, data=initial_data)
            coordinator = await _coordinator_built_by_setup(hass, entry)

            assert await coordinator.auth_manager.ensure_valid_token() == "rotated-token"
            coordinator.persist_auth_to_entry()
            saved = dict(entry.data)
            assert saved[CONF_BEARER_TOKEN] == "rotated-token"
            assert saved[CONF_REFRESH_CREDENTIAL] == "rotated-refresh"
            assert saved[CONF_DEVICE_KEY] == "confirmed-device"
            # The second HA instance needs this test's event-loop executor too.
            await hass.async_stop(force=True)
            await hass.async_block_till_done()

        async with async_test_home_assistant(load_registries=False) as hass:
            hass.config_entries._async_schedule_save = lambda: None
            restored = _add_entry(hass, data=saved)
            coordinator = await _coordinator_built_by_setup(hass, restored)
            assert await coordinator.auth_manager.ensure_valid_token() == "restarted-token"
            coordinator.persist_auth_to_entry()
            assert restored.data[CONF_BEARER_TOKEN] == "restarted-token"
            assert restored.data[CONF_REFRESH_CREDENTIAL] == "rotated-refresh"
            assert restored.data[CONF_DEVICE_KEY] == "confirmed-device"
            await _stop_hass(hass)

    first, restarted = login.await_args_list
    assert first.kwargs["refresh_credential"] == "initial-refresh"
    assert restarted.kwargs["refresh_credential"] == "rotated-refresh"
    for renewal in (first, restarted):
        assert renewal.kwargs["device_key"] == "confirmed-device"
        assert renewal.kwargs["password"] is None
        assert not renewal.kwargs.get("use_srp")


def _make_coordinator(entry_id: str = "entry1") -> PGECoordinator:
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_update_entry = MagicMock()
    # A poll's alert flush (fork issue 202) can make an enqueued Store save;
    # close its debounce coroutine instead of leaving it unawaited on a mock.
    hass.async_create_background_task = MagicMock(side_effect=lambda coro, **_kwargs: coro.close())
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.data = {
        CONF_ACCOUNT_ID: "acct",
        CONF_ACCOUNT_KEY: "keykeykeykeykeyk",
        "correction_window": 1,
    }
    auth = MagicMock()
    auth.account_key = "keykeykeykeykeyk"
    auth.auth_mode = AUTH_MODE_CREDENTIAL
    auth.ensure_valid_token = AsyncMock(return_value="tok")
    auth.persistable_auth_data = MagicMock(return_value={CONF_BEARER_TOKEN: "tok"})
    auth.cognito_rate_limit_remaining_seconds = MagicMock(return_value=0.0)
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = ImportStoreData(account_key="keykeykeykeykeyk")
    return coord


def _arm_retained(coord: PGECoordinator) -> None:
    """Give the poll something to keep so a forced-login failure stays soft."""
    coord.data = {"intervals": ["kept"], "failed_days": []}
    coord._recent_intervals = ["kept"]
    coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEConnectionError("down"))


@pytest.mark.asyncio
async def test_reload_refresh_circuit_breaker(monkeypatch, caplog):
    clock = {"now": 10_000.0}
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator._monotonic",
        lambda: clock["now"],
    )
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator.resolve_polling_timedelta",
        lambda _entry: timedelta(hours=4),
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.coordinator")
    coord = _make_coordinator("entry-loop")
    _arm_retained(coord)
    await coord._async_update_data()
    assert coord.auth_manager.ensure_valid_token.await_count == 1
    assert coord.update_interval >= timedelta(hours=4)

    for _ in range(9):
        payload = await coord._async_update_data()
        assert payload["intervals"] == ["kept"]
        assert payload["stale"] is True
    assert coord.auth_manager.ensure_valid_token.await_count == 1
    # This coordinator claimed the window itself, so no reload happened (fork
    # issue 82): the deferral is DEBUG, not the reload-loop ERROR.
    deferred = [r for r in caplog.records if "deferred by the reload breaker" in r.getMessage()]
    assert len(deferred) == 9
    assert {r.levelno for r in deferred} == {logging.DEBUG}
    assert "PGE reload loop detected" not in caplog.text

    clock["now"] += 60
    await coord._async_update_data()
    assert coord.auth_manager.ensure_valid_token.await_count == 2
    assert coord.update_interval >= timedelta(hours=4)
    await coord._async_update_data()
    assert coord.auth_manager.ensure_valid_token.await_count == 2


@pytest.mark.asyncio
async def test_reload_refresh_respects_later_deadline(monkeypatch):
    clock = {"now": 20_000.0}
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator._monotonic",
        lambda: clock["now"],
    )
    schedule = {"interval": timedelta(seconds=30)}
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator.resolve_polling_timedelta",
        lambda _entry: schedule["interval"],
    )
    coord = _make_coordinator("entry-deadline")
    _arm_retained(coord)
    coord.auth_manager.cognito_rate_limit_remaining_seconds.return_value = 900.0
    await coord._async_update_data()
    assert coord.update_interval >= timedelta(seconds=900)

    clear_refresh_admission("entry-deadline")
    schedule["interval"] = timedelta(hours=4)
    coord.auth_manager.cognito_rate_limit_remaining_seconds.return_value = 120.0
    await coord._async_update_data()
    assert coord.update_interval >= timedelta(hours=4)


@pytest.mark.asyncio
async def test_reload_refresh_entries_are_independent(monkeypatch):
    clock = {"now": 30_000.0}
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator._monotonic",
        lambda: clock["now"],
    )
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator.resolve_polling_timedelta",
        lambda _entry: timedelta(hours=4),
    )
    first = _make_coordinator("entry-a")
    second = _make_coordinator("entry-b")
    _arm_retained(first)
    _arm_retained(second)
    await first._async_update_data()
    await second._async_update_data()
    assert first.auth_manager.ensure_valid_token.await_count == 1
    assert second.auth_manager.ensure_valid_token.await_count == 1
    await first._async_update_data()
    await second._async_update_data()
    assert first.auth_manager.ensure_valid_token.await_count == 1
    assert second.auth_manager.ensure_valid_token.await_count == 1


@pytest.mark.asyncio
async def test_reload_refresh_post_setup_admits_once(monkeypatch, caplog):
    clock = {"now": 40_000.0}
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator._monotonic",
        lambda: clock["now"],
    )
    caplog.set_level(logging.ERROR, logger="custom_components.pge_energy.coordinator")
    scheduled: list[float] = []
    cancelled = {"n": 0}

    def _later(_hass, delay, _action):
        scheduled.append(delay)

        def _cancel() -> None:
            cancelled["n"] += 1

        return _cancel

    monkeypatch.setattr("custom_components.pge_energy.async_call_later", _later)
    refreshes: list[str] = []
    hass = MagicMock()
    hass.data = {}

    def _install(entry_id: str) -> PGECoordinator:
        coord = _make_coordinator(entry_id)
        coord.hass = hass

        async def _refresh() -> None:
            refreshes.append(entry_id)

        coord.async_refresh = _refresh
        coord.async_start_tod = AsyncMock()
        coord.async_start_ptr = AsyncMock()
        coord.async_repair_dirty_if_needed = AsyncMock()
        coord.async_migrate_coarse_provenance_if_needed = AsyncMock()
        coord.async_migrate_null_hours_if_needed = AsyncMock()
        coord.async_refresh_lifetime_totals = AsyncMock()
        add_loaded_entry(hass, coord)
        return coord

    entry = MagicMock()
    entry.entry_id = "entry-setup"
    with (
        patch("custom_components.pge_energy.async_cleanup_orphaned_billing_entity_mirrors", AsyncMock()),
        patch("custom_components.pge_energy.async_clear_bill_avg_temp_entity_statistics", AsyncMock()),
        patch("custom_components.pge_energy.async_remove_bill_pdf_parse_artifacts", AsyncMock()),
        patch("custom_components.pge_energy.async_reopen_fall_back_days", AsyncMock()),
        patch("custom_components.pge_energy.async_migrate_signed_usage_split", AsyncMock()),
        patch("custom_components.pge_energy._async_maybe_start_auto_backfill", AsyncMock()),
    ):
        for _ in range(10):
            coord = _install("entry-setup")
            await _async_post_setup_body(hass, entry, coord)
        other = _install("entry-other")
        other_entry = MagicMock()
        other_entry.entry_id = "entry-other"
        await _async_post_setup_body(hass, other_entry, other)

    assert refreshes == ["entry-setup", "entry-other"]
    # Each of the nine later coordinators found the window claimed by an
    # earlier one: a reload. The first two defer at DEBUG (the logger is at
    # ERROR here); the ERROR starts with the third in a row (fork issue 39).
    assert caplog.text.count("PGE reload loop detected") == 7
    # Nine suppressed reloads of the first entry replace one timer; the other
    # entry was admitted and did not schedule one.
    assert len(scheduled) == 9
    assert cancelled["n"] == 8
    assert scheduled[-1] > 0


@pytest.mark.asyncio
async def test_storage_cooldown_suppresses_poll(monkeypatch, caplog):
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator.import_state_backoff_remaining",
        lambda _entry_id: 45.0,
    )
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator.resolve_polling_timedelta",
        lambda _entry: timedelta(hours=4),
    )
    caplog.set_level(logging.WARNING, logger="custom_components.pge_energy.coordinator")
    coord = _make_coordinator("entry-stall")
    coord.data = {"intervals": ["kept"], "failed_days": []}
    coord._recent_intervals = ["kept"]
    payload = await coord._async_update_data()
    assert payload["intervals"] == ["kept"]
    coord.auth_manager.ensure_valid_token.assert_not_awaited()
    assert "PGE import state save still stalled" in caplog.text
    assert "PGE reload loop detected" not in caplog.text
    assert timedelta(seconds=40) <= coord.update_interval <= timedelta(seconds=45)
    assert claim_refresh_admission("entry-stall") is True


def _breaker_logs(caplog) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records]


@pytest.mark.asyncio
async def test_reload_loop_error_starts_with_the_third_reload(monkeypatch, caplog):
    """Fork issues 82 and 39: only repeated reloads, not one, log the ERROR."""
    clock = {"now": 50_000.0}
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator._monotonic",
        lambda: clock["now"],
    )
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator.resolve_polling_timedelta",
        lambda _entry: timedelta(hours=4),
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.coordinator")
    first = _make_coordinator("entry-claim")
    _arm_retained(first)
    await first._async_update_data()
    assert first.auth_manager.ensure_valid_token.await_count == 1

    # The same coordinator inside its own window: deferred, DEBUG only.
    caplog.clear()
    await first._async_update_data()
    assert first.auth_manager.ensure_valid_token.await_count == 1
    assert _breaker_logs(caplog) == [
        (logging.DEBUG, "PGE refresh for entry-cl deferred by the reload breaker; next refresh in 60s"),
    ]

    # Replacement coordinators for the same entry (reloads) inside the window.
    # The earlier ones are gone, so nothing but the breaker's own record of the
    # claim can tell them apart.
    del first
    deferred = (logging.DEBUG, "PGE refresh for entry-cl deferred after a reload; next refresh in 60s")
    loop_error = (logging.ERROR, "PGE reload loop detected for entry-cl; next refresh in 60s")
    for expected in (deferred, deferred, loop_error):
        replacement = _make_coordinator("entry-claim")
        _arm_retained(replacement)
        caplog.clear()
        await replacement._async_update_data()
        replacement.auth_manager.ensure_valid_token.assert_not_awaited()
        assert _breaker_logs(caplog) == [expected]
        # The same replacement suppressed again is the same reload, not another.
        if expected is deferred:
            caplog.clear()
            await replacement._async_update_data()
            assert _breaker_logs(caplog) == [expected]

    # Once the window has passed, the last replacement claims it and its own
    # later polls are deferred quietly again.
    clock["now"] += 60
    await replacement._async_update_data()
    assert replacement.auth_manager.ensure_valid_token.await_count == 1
    caplog.clear()
    await replacement._async_update_data()
    assert "PGE reload loop detected" not in caplog.text
    assert "deferred by the reload breaker" in caplog.text


@pytest.mark.asyncio
async def test_admitted_refresh_resets_the_reload_count(monkeypatch, caplog):
    clock = {"now": 60_000.0}
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator._monotonic",
        lambda: clock["now"],
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy.coordinator")
    assert claim_refresh_admission("entry-reset", object()) is True
    for _ in range(2):
        _make_coordinator("entry-reset").note_refresh_suppressed()
    # Window over: an admitted refresh starts the count again.
    clock["now"] += 60
    assert claim_refresh_admission("entry-reset", object()) is True
    caplog.clear()
    for _ in range(2):
        _make_coordinator("entry-reset").note_refresh_suppressed()
    assert {r.levelno for r in caplog.records} == {logging.DEBUG}
    assert "PGE reload loop detected" not in caplog.text
    _make_coordinator("entry-reset").note_refresh_suppressed()
    assert "PGE reload loop detected" in caplog.text


@pytest.mark.asyncio
async def test_clear_refresh_admission_clears_the_reload_count(monkeypatch):
    # The count is also reset by an admitted refresh, so read it directly: a
    # clear that kept it would leave the next reload one step nearer the ERROR.
    monkeypatch.setattr(
        "custom_components.pge_energy.coordinator._monotonic",
        lambda: 70_000.0,
    )
    for cleared in ("entry-one", None):
        assert claim_refresh_admission("entry-one", object()) is True
        assert claim_refresh_admission("entry-two", object()) is True
        for entry_id in ("entry-one", "entry-two"):
            _make_coordinator(entry_id).note_refresh_suppressed()
        assert set(_RELOAD_SUPPRESSIONS) == {"entry-one", "entry-two"}
        clear_refresh_admission(cleared)
        assert set(_RELOAD_SUPPRESSIONS) == ({"entry-two"} if cleared else set())
        clear_refresh_admission()


def _loaded_entry(hass) -> MockConfigEntry:
    entry = _add_entry(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    return entry


def _real_hass_coordinator(hass, entry) -> PGECoordinator:
    auth = MagicMock()
    auth.account_key = "keykeykeykeykeyk"
    auth.auth_mode = AUTH_MODE_CREDENTIAL
    auth.password_rejected = False
    auth.password_mfa_required = False
    auth.ensure_valid_token = AsyncMock(return_value="tok")
    auth.persistable_auth_data = MagicMock(return_value={CONF_BEARER_TOKEN: "tok"})
    auth.cognito_rate_limit_remaining_seconds = MagicMock(return_value=0.0)
    coord = PGECoordinator(hass, entry, auth, MagicMock())
    coord._import_store = ImportStoreData(account_key="keykeykeykeykeyk")
    entry.runtime_data = coord
    return coord


def _reauth_issue_ids(hass, entry) -> list[str]:
    """Repair issues Home Assistant created for this entry's reauth flow."""
    from homeassistant.helpers import issue_registry as ir

    return sorted(issue_id for (_domain, issue_id) in ir.async_get(hass).issues if entry.entry_id in issue_id)


def _record_after_refresh_steps(coord: PGECoordinator, order: list[str]) -> list:
    async def _migrate() -> None:
        # The recorder read this await stands for is what let set-up finish
        # before the first refresh (fork issue 82).
        await asyncio.sleep(0)
        order.append("migrate")

    def _step(name: str) -> AsyncMock:
        return AsyncMock(side_effect=lambda *args, **kwargs: order.append(name))

    coord.async_migrate_coarse_provenance_if_needed = _migrate
    coord.async_migrate_null_hours_if_needed = AsyncMock()
    coord.async_start_tod = AsyncMock()
    coord.async_start_ptr = AsyncMock()
    coord.async_repair_dirty_if_needed = _step("repair")
    coord.async_refresh_lifetime_totals = AsyncMock()
    return [
        patch("custom_components.pge_energy.async_cleanup_orphaned_billing_entity_mirrors", AsyncMock()),
        patch("custom_components.pge_energy.async_clear_bill_avg_temp_entity_statistics", AsyncMock()),
        patch("custom_components.pge_energy.async_remove_bill_pdf_parse_artifacts", AsyncMock()),
        patch("custom_components.pge_energy.async_reopen_fall_back_days", AsyncMock()),
        patch("custom_components.pge_energy.async_migrate_signed_usage_split", AsyncMock()),
        patch("custom_components.pge_energy._async_maybe_start_auto_backfill", _step("auto_backfill")),
    ]


async def test_post_setup_refreshes_when_the_entry_is_already_loaded(caplog):
    """Fork issue 82: the background first refresh works after set-up has finished.

    Home Assistant refuses ``async_config_entry_first_refresh`` once the entry
    is LOADED, which it usually is by the time this background body gets there.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy")
    async with async_test_home_assistant(load_registries=False) as hass:
        entry = _loaded_entry(hass)
        coord = _real_hass_coordinator(hass, entry)
        order: list[str] = []

        async def _poll() -> dict:
            # The body's own claim covers this poll; it is not claimed twice.
            assert coord._setup_refresh_claimed is True
            coord._setup_refresh_claimed = False
            order.append("poll")
            return {"intervals": [], "failed_days": []}

        coord._async_poll_usage = _poll
        unsub = coord.async_add_listener(lambda: None)
        patches = _record_after_refresh_steps(coord, order)
        for p in patches:
            p.start()
        try:
            await _async_post_setup_body(hass, entry, coord)
        finally:
            for p in patches:
                p.stop()

        assert entry.state is ConfigEntryState.LOADED
        assert order == ["migrate", "poll", "repair", "auto_backfill"]
        assert coord.last_update_success is True
        assert coord.data == {"intervals": [], "failed_days": []}
        # The refresh scheduled the next poll on the configured interval.
        assert coord._unsub_refresh is not None
        assert coord.update_interval == resolve_polling_timedelta(entry)
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []
        unsub()
        await coord.async_shutdown()
        await _stop_hass(hass)


async def test_post_setup_auth_failure_stops_before_repair_and_backfill(caplog):
    """A refused login in the first refresh: one ERROR, one reauth flow, no repair or backfill."""
    from homeassistant.loader import DATA_COMPONENTS

    from custom_components.pge_energy import config_flow as config_flow_module
    from custom_components.pge_energy.exceptions import PGEAuthenticationError

    caplog.set_level(logging.DEBUG, logger="custom_components.pge_energy")
    async with async_test_home_assistant(load_registries=False) as hass:
        # Run the integration's real reauth flow, as an installed integration
        # whose config flow module Home Assistant has already imported.
        hass.data[DATA_COMPONENTS][f"{DOMAIN}.config_flow"] = config_flow_module
        entry = _loaded_entry(hass)
        coord = _real_hass_coordinator(hass, entry)
        coord.auth_manager.ensure_valid_token = AsyncMock(side_effect=PGEAuthenticationError("refused"))
        order: list[str] = []
        unsub = coord.async_add_listener(lambda: None)
        patches = _record_after_refresh_steps(coord, order)
        for p in patches:
            p.start()
        try:
            await _async_post_setup_body(hass, entry, coord)
            await hass.async_block_till_done()
        finally:
            for p in patches:
                p.stop()

        assert order == ["migrate"]
        assert coord.last_update_success is False
        assert coord._reauth_requested is True
        # Home Assistant's own request (ConfigEntryAuthFailed) and the
        # coordinator's both ran: one flow and one repair issue (fork issue 84).
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN, include_uninitialized=True)
        assert [f["context"]["source"] for f in flows] == ["reauth"]
        assert _reauth_issue_ids(hass, entry) == [f"config_entry_reauth_{DOMAIN}_{entry.entry_id}"]
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [
            "Authentication failed while fetching pge_energy data: "
            "Authentication failed: refused [PGEAuthenticationError]"
        ]
        # As before, a refused login does not schedule the next poll; the
        # reauth flow reloads the entry.
        assert coord._unsub_refresh is None
        unsub()
        await coord.async_shutdown()
        await _stop_hass(hass)


async def test_request_reauth_opens_one_flow_and_one_repair_issue():
    """Fork issue 84: the coordinator asks through ``entry.async_start_reauth``.

    That path takes the entry's reauth lock, skips a second flow while one is
    open and creates the repair issue. A bare ``flow.async_init`` made the flow
    and no issue.
    """
    from homeassistant.loader import DATA_COMPONENTS

    from custom_components.pge_energy import config_flow as config_flow_module

    async with async_test_home_assistant(load_registries=False) as hass:
        hass.data[DATA_COMPONENTS][f"{DOMAIN}.config_flow"] = config_flow_module
        entry = _loaded_entry(hass)
        coord = _real_hass_coordinator(hass, entry)

        coord._request_reauth()
        coord._request_reauth()  # the latch: a second request does nothing
        await hass.async_block_till_done()

        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN, include_uninitialized=True)
        assert [f["context"]["source"] for f in flows] == ["reauth"]
        assert flows[0]["context"]["entry_id"] == entry.entry_id
        assert _reauth_issue_ids(hass, entry) == [f"config_entry_reauth_{DOMAIN}_{entry.entry_id}"]
        assert coord._reauth_requested is True

        # The latch is cleared by a good poll; Home Assistant still skips the
        # second request while the flow is open.
        coord._reauth_requested = False
        coord._request_reauth()
        await hass.async_block_till_done()
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN, include_uninitialized=True)
        assert len(flows) == 1
        assert len(_reauth_issue_ids(hass, entry)) == 1
        await coord.async_shutdown()
        await _stop_hass(hass)
