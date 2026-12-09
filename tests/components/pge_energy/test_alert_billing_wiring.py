"""Alert calls in the billing sync and at setup (fork issue 202, slice C).

The sync runs with a real ``AlertManager`` on a fake coordinator. The network
steps are replaced; the ledger, PTR detection and bill PDF steps are replaced
by stand-ins that log themselves and save the Store, as the real ones do, so a
test can see where the alert flush sits against the run's other saves.
"""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

import custom_components.pge_energy as pge_integration
from custom_components.pge_energy.alert_manager import AlertManager
from custom_components.pge_energy.alert_state import AlertState, FailureStreak
from custom_components.pge_energy.alerts import ALERT_DOMAIN_EVENT
from custom_components.pge_energy.billing_models import (
    AccountSnapshot,
    BillDetails,
    BillingFreshness,
    ProgramsSnapshot,
)
from custom_components.pge_energy.billing_sync import async_run_billing_sync
from custom_components.pge_energy.const import (
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_ENCRYPTED_PERSON_ID,
    CONF_INCLUDE_BILLING,
)
from custom_components.pge_energy.exceptions import PGEGraphQLError
from custom_components.pge_energy.store import ImportStoreData
from custom_components.pge_energy.time_util import PGE_TZ

NOW = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)
ACCOUNT_KEY = "keykeykeykeykeyk"
SERVER_TEXT = "Server said: account 0000012345 is locked"
_MOD = "custom_components.pge_energy.billing_sync"


def _pacific_midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=PGE_TZ).astimezone(UTC)


def _account(
    *,
    bill_date: date = date(2026, 11, 4),
    amount_due: float = 299.99,
    autopay: bool = True,
) -> AccountSnapshot:
    return AccountSnapshot(
        account_number="0000012345",
        amount_due=amount_due,
        due_date=datetime(2026, 12, 22, tzinfo=UTC),
        last_payment_amount=250.0,
        last_payment_date=datetime(2026, 11, 20, tzinfo=UTC),
        autopay_enrolled=autopay,
        paperless_enrolled=True,
        bill=BillDetails(
            amount_due=amount_due,
            kwh=1358.5,
            bill_date=_pacific_midnight(bill_date),
            period_start=_pacific_midnight(bill_date - timedelta(days=33)),
            period_end=_pacific_midnight(bill_date - timedelta(days=3)),
            encrypted_bill_id="ENCRYPTED-BILL",
        ),
        encrypted_account_number="enc-a",
        encrypted_person_id="enc-p",
        encrypted_premise_id="enc-prem",
        encrypted_sa_id="enc-sa",
    )


def _programs(*, time_of_day: bool = False) -> ProgramsSnapshot:
    return ProgramsSnapshot(peak_time_rebates_enrolled=True, time_of_day_enrolled=time_of_day)


class _Harness:
    """A fake coordinator with a real AlertManager and one ordered log."""

    def __init__(self, *, include_billing: bool = True, store: ImportStoreData | None = None) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.account: AccountSnapshot = _account()
        self.programs: ProgramsSnapshot = _programs()
        self.account_error: BaseException | None = None
        self.timeout_on_success_save = False
        self._fail_next_save = False

        coord = MagicMock()
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.options = {CONF_INCLUDE_BILLING: include_billing}
        entry.data = {}
        coord.entry = entry
        coord.retired = False
        coord.account_key = ACCOUNT_KEY
        coord.account_id = "0000012345"
        auth = MagicMock()
        auth.ensure_valid_token = AsyncMock(return_value="tok")
        auth.encrypted_account_number = "enc-a"
        auth.encrypted_person_id = "enc-p"
        auth.encrypted_premise_id = "enc-prem"
        auth.encrypted_sa_id = "enc-sa"
        coord.auth_manager = auth
        coord.import_store = store if store is not None else ImportStoreData(account_key=ACCOUNT_KEY)
        coord.sync_job_in_progress = False
        coord.billing_freshness = BillingFreshness()
        coord.freshness = SimpleNamespace(last_successful_update=None)
        coord.account_snapshot = None
        coord.programs_snapshot = None
        coord.tracker_estimates = None
        coord.net_metering_snapshot = None
        coord.rate_compare_snapshot = None
        coord.async_update_listeners = MagicMock()
        coord.async_save_store = self._save
        # A spec'd mock has only attributes a real instance has (AGENTS.md, fork issue 61).
        hass = MagicMock(spec=HomeAssistant)
        hass.bus = MagicMock()
        hass.bus.async_fire.side_effect = lambda event, data: self.log.append(("fire", event, dict(data)))
        coord.hass = hass
        coord.alerts = AlertManager(coord, clock=lambda: NOW)
        self.coord = coord

    @property
    def store(self) -> ImportStoreData:
        return self.coord.import_store

    @property
    def state(self) -> AlertState:
        return self.coord.import_store.alert_state

    async def _save(self, *, critical: bool = True) -> bool | None:
        self.log.append(("save", critical, copy.deepcopy(self.state.to_dict())))
        if self._fail_next_save:
            self._fail_next_save = False
            raise TimeoutError
        return True if critical else None

    async def _step(self, name: str, *_args: Any, **_kwargs: Any) -> None:
        """A run step that saves the Store, as the ledger, PTR detection and bill PDFs do."""
        self.log.append((name,))
        await self.coord.async_save_store()
        if name == "pdfs" and self.timeout_on_success_save:
            # The next save is the success block's.
            self._fail_next_save = True

    @property
    def fired(self) -> list[tuple[str, dict[str, Any]]]:
        return [(entry[2]["alert_type"], entry[2]) for entry in self.log if entry[0] == "fire"]

    def kinds(self) -> list[str]:
        """The log as names: ``save``, ``fire:<type>`` or the step name."""
        out = []
        for entry in self.log:
            if entry[0] == "fire":
                out.append(f"fire:{entry[2]['alert_type']}")
            else:
                out.append(entry[0])
        return out

    async def run(self) -> None:
        client = MagicMock()
        if self.account_error is not None:
            client.get_account_detail = AsyncMock(side_effect=self.account_error)
        else:
            client.get_account_detail = AsyncMock(return_value=self.account)
        client.get_programs = AsyncMock(return_value=self.programs)

        async def _ledger(*args: Any, **kwargs: Any) -> None:
            await self._step("ledger")

        async def _ptr(*args: Any, **kwargs: Any) -> None:
            await self._step("ptr")

        async def _pdfs(*args: Any, **kwargs: Any) -> None:
            await self._step("pdfs")

        with (
            patch(f"{_MOD}.aiohttp_client.async_get_clientsession", return_value=MagicMock()),
            patch(f"{_MOD}.PGEBillingApiClient", return_value=client),
            patch(f"{_MOD}.async_import_billing_snapshot", new=AsyncMock()),
            patch(f"{_MOD}._async_page_ledger", new=_ledger),
            patch(f"{_MOD}._async_fetch_tracker_estimates", new=AsyncMock(return_value=None)),
            patch(f"{_MOD}.async_import_programs_metrics", new=AsyncMock()),
            patch(f"{_MOD}._async_check_ptr_detection", new=_ptr),
            patch(f"{_MOD}._async_fetch_net_metering", new=AsyncMock(return_value=None)),
            patch(f"{_MOD}._async_fetch_rate_compare", new=AsyncMock(return_value=None)),
            patch(f"{_MOD}.async_refresh_billing_lifetime_totals", new=AsyncMock(return_value=(None, None))),
            patch(f"{_MOD}.async_sync_bill_pdfs", new=_pdfs),
        ):
            await async_run_billing_sync(self.coord.hass, self.coord)


def _types(fired: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [alert_type for alert_type, _payload in fired]


@pytest.mark.asyncio
async def test_first_sync_is_the_baseline_saved_before_the_runs_other_saves():
    harness = _Harness()
    await harness.run()

    assert harness.fired == []
    assert harness.state.account_baseline is not None
    assert harness.state.programs_baseline == {"peak_time_rebates": True, "time_of_day": False}
    kinds = harness.kinds()
    # The first save of the run already holds the account baseline, and the
    # programs baseline is saved before PTR detection's save.
    first_save = next(entry for entry in harness.log if entry[0] == "save")
    assert first_save[2]["account_baseline"] is not None
    assert first_save[2]["programs_baseline"] is None
    assert kinds.index("save") < kinds.index("ledger")
    programs_save = next(
        i for i, entry in enumerate(harness.log) if entry[0] == "save" and entry[2]["programs_baseline"] is not None
    )
    assert programs_save < kinds.index("ptr")


@pytest.mark.asyncio
async def test_new_bill_is_sent_once_and_before_the_ledger_save():
    harness = _Harness()
    await harness.run()
    harness.log.clear()

    harness.account = _account(bill_date=date(2026, 12, 4), amount_due=150.25)
    await harness.run()

    assert _types(harness.fired) == ["new_bill", "amount_due_changed"]
    new_bill = harness.fired[0][1]
    assert new_bill["bill_date"] == "2026-12-04"
    assert new_bill["source"] == "billing"
    amount = harness.fired[1][1]
    assert amount["cause"] == "new_bill"
    assert amount["amount_due"] == 150.25
    assert amount["previous_amount_due"] == 299.99
    # Persist before fire, and both before the ledger step saves the Store.
    kinds = harness.kinds()
    assert kinds[:4] == ["save", "fire:new_bill", "fire:amount_due_changed", "ledger"]
    assert harness.log[0][1] is True  # a critical save: events were queued
    assert harness.log[0][2]["account_baseline"]["bill_date"] == "2026-12-04"
    assert harness.coord.hass.bus.async_fire.call_args_list[0].args[0] == ALERT_DOMAIN_EVENT

    harness.log.clear()
    await harness.run()
    assert harness.fired == []


@pytest.mark.asyncio
async def test_autopay_flip_sends_autopay_changed():
    harness = _Harness()
    await harness.run()
    harness.account = _account(autopay=False)
    await harness.run()
    assert _types(harness.fired) == ["autopay_changed"]
    assert harness.fired[0][1]["enrolled"] is False
    assert harness.fired[0][1]["previous"] is True


@pytest.mark.asyncio
async def test_program_flip_is_sent_on_the_second_sync_in_a_row_before_ptr_saves():
    harness = _Harness()
    await harness.run()
    harness.programs = _programs(time_of_day=True)
    await harness.run()
    assert harness.fired == []
    assert harness.state.program_candidates == {"time_of_day": True}

    harness.log.clear()
    await harness.run()
    assert _types(harness.fired) == ["program_enrollment_changed"]
    payload = harness.fired[0][1]
    assert (payload["program"], payload["enrolled"], payload["previous"]) == ("time_of_day", True, False)
    kinds = harness.kinds()
    assert kinds.index("fire:program_enrollment_changed") < kinds.index("ptr")

    harness.log.clear()
    await harness.run()
    assert harness.fired == []


@pytest.mark.asyncio
async def test_three_failed_syncs_send_billing_sync_failed_once_then_recovered():
    harness = _Harness()
    harness.account_error = PGEGraphQLError(SERVER_TEXT)
    for _ in range(4):
        await harness.run()
        assert harness.store.billing_last_error == SERVER_TEXT
    assert _types(harness.fired) == ["billing_sync_failed"]
    failed = harness.fired[0][1]
    assert failed["failed_syncs"] == 3
    assert failed["reason"] == "api"
    assert SERVER_TEXT not in repr(failed)
    assert harness.state.billing.count == 4

    harness.log.clear()
    harness.account_error = None
    await harness.run()
    assert _types(harness.fired) == ["billing_sync_recovered"]
    assert harness.fired[0][1]["failed_syncs"] == 4
    assert harness.state.billing.is_default
    assert harness.store.billing_last_error is None


@pytest.mark.asyncio
async def test_failure_alert_is_sent_by_the_sync_itself_as_at_the_end_of_a_backfill():
    """The run at the end of a backfill job is not inside a poll: the sync's own ``finally`` flushes."""
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    store.alert_state.billing = FailureStreak(count=2, since="2026-12-08T08:00:00+00:00", reason="api")
    harness = _Harness(store=store)
    harness.account_error = PGEGraphQLError(SERVER_TEXT)
    await harness.run()
    assert _types(harness.fired) == ["billing_sync_failed"]
    assert harness.coord.alerts.pending_alert_types == ()
    # Saved (alerted) before it fired.
    kinds = harness.kinds()
    last_save_before_fire = max(
        i for i, kind in enumerate(kinds[: kinds.index("fire:billing_sync_failed")]) if kind == "save"
    )
    assert harness.log[last_save_before_fire][2]["billing"]["alerted"] is True


@pytest.mark.asyncio
async def test_a_timeout_from_the_success_save_counts_as_a_failure_only():
    """``note_billing_succeeded`` comes after the save, so the run is not noted as both."""
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    store.alert_state.billing = FailureStreak(count=2, since="2026-12-08T08:00:00+00:00", reason="api")
    harness = _Harness(store=store)
    harness.timeout_on_success_save = True
    await harness.run()
    assert harness.state.billing.count == 3
    assert _types(harness.fired) == ["billing_sync_failed"]
    assert harness.fired[0][1]["reason"] == "connection"


@pytest.mark.asyncio
async def test_a_failed_fetch_never_passes_the_rehydrated_snapshots_as_live():
    harness = _Harness()
    rehydrated_account = _account(bill_date=date(2026, 12, 4))
    rehydrated_programs = _programs(time_of_day=True)
    harness.coord.account_snapshot = rehydrated_account
    harness.coord.programs_snapshot = rehydrated_programs
    harness.account_error = PGEGraphQLError(SERVER_TEXT)
    with (
        patch.object(harness.coord.alerts, "note_account_snapshot") as note_account,
        patch.object(harness.coord.alerts, "note_programs") as note_programs,
    ):
        await harness.run()
    note_account.assert_not_called()
    note_programs.assert_not_called()


@pytest.mark.asyncio
async def test_programs_are_not_noted_without_a_live_programs_fetch():
    harness = _Harness()
    harness.coord.programs_snapshot = _programs(time_of_day=True)  # rehydrated from the Store
    harness.coord.auth_manager.encrypted_sa_id = None
    with patch.object(harness.coord.alerts, "note_programs") as note_programs:
        await harness.run()
    note_programs.assert_not_called()
    assert harness.state.programs_baseline is None


def _with_baselines() -> ImportStoreData:
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    state = store.alert_state
    state.account_baseline = {"bill_date": "2026-11-04", "amount_due_cents": 29999}
    state.programs_baseline = {"time_of_day": False}
    state.program_candidates = {"time_of_day": True}
    state.billing = FailureStreak(count=2, since="2026-12-08T08:00:00+00:00", reason="api")
    return store


@pytest.mark.asyncio
async def test_billing_off_drops_the_baselines_at_the_early_return_and_saves():
    harness = _Harness(include_billing=False, store=_with_baselines())
    with patch(f"{_MOD}.PGEBillingApiClient") as client_cls:
        await async_run_billing_sync(harness.coord.hass, harness.coord)
    client_cls.assert_not_called()
    state = harness.state
    assert state.account_baseline is None
    assert state.programs_baseline is None
    assert state.program_candidates == {}
    assert state.billing.is_default
    assert harness.fired == []
    saves = [entry for entry in harness.log if entry[0] == "save"]
    assert len(saves) == 1
    assert saves[0][2]["account_baseline"] is None


class _SetupStoppedError(Exception):
    pass


async def _setup_until_after_the_store_load(include_billing: bool) -> _Harness:
    """Run ``async_setup_entry`` with the harness as its coordinator, stopping after the Store load."""
    harness = _Harness(include_billing=include_billing, store=_with_baselines())
    coord = harness.coord
    coord.async_load_store = AsyncMock()
    coord.restore_cognito_rate_limit = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {
        CONF_ACCOUNT_ID: "0000012345",
        CONF_ACCOUNT_KEY: ACCOUNT_KEY,
        CONF_ENCRYPTED_PERSON_ID: "enc-p",
    }
    entry.options = {CONF_INCLUDE_BILLING: include_billing}
    with (
        patch.object(pge_integration, "PGEAuthManager", return_value=MagicMock(account_key=ACCOUNT_KEY)),
        patch.object(pge_integration, "PGEApiClient"),
        patch.object(pge_integration.aiohttp_client, "async_get_clientsession"),
        patch.object(pge_integration, "PGECoordinator", return_value=coord),
        patch.object(pge_integration, "async_migrate_legacy_bill_pdfs", side_effect=_SetupStoppedError),
        pytest.raises(_SetupStoppedError),
    ):
        await pge_integration.async_setup_entry(MagicMock(), entry)
    coord.async_load_store.assert_awaited_once()
    coord.restore_cognito_rate_limit.assert_called_once()
    return harness


@pytest.mark.asyncio
async def test_setup_with_billing_off_drops_the_baselines():
    harness = await _setup_until_after_the_store_load(include_billing=False)
    state = harness.state
    assert state.account_baseline is None
    assert state.programs_baseline is None
    assert state.program_candidates == {}
    assert state.billing.is_default
    assert harness.fired == []


@pytest.mark.asyncio
async def test_setup_with_billing_on_keeps_the_baselines():
    harness = await _setup_until_after_the_store_load(include_billing=True)
    assert harness.state.account_baseline is not None
    assert harness.state.programs_baseline == {"time_of_day": False}
    assert harness.state.billing.count == 2


@pytest.mark.asyncio
async def test_an_error_inside_the_alert_manager_leaves_the_sync_outcome_alone():
    harness = _Harness()
    with (
        patch("custom_components.pge_energy.alert_manager.diff_account", side_effect=RuntimeError("alert bug")),
        patch("custom_components.pge_energy.alert_manager.diff_programs", side_effect=RuntimeError("alert bug")),
    ):
        await harness.run()
    assert harness.store.billing_last_error is None
    assert harness.coord.billing_freshness.last_error is None
    assert harness.coord.billing_freshness.last_success is not None
    assert harness.coord.account_snapshot is harness.account
    assert "pdfs" in harness.kinds()


def _raising_alerts() -> MagicMock:
    alerts = MagicMock()
    for name in (
        "note_account_snapshot",
        "note_programs",
        "note_billing_succeeded",
        "note_billing_failed",
        "drop_lifecycle_baseline",
    ):
        getattr(alerts, name).side_effect = RuntimeError("alert bug")
    alerts.async_flush = AsyncMock(side_effect=RuntimeError("alert bug"))
    return alerts


@pytest.mark.asyncio
async def test_a_raising_alert_call_never_reaches_billing_last_error_on_success():
    harness = _Harness()
    harness.coord.alerts = _raising_alerts()
    await harness.run()
    assert harness.store.billing_last_error is None
    assert harness.coord.billing_freshness.last_error is None
    assert harness.coord.billing_freshness.last_success is not None
    assert harness.coord.programs_snapshot is harness.programs
    harness.coord.alerts.note_account_snapshot.assert_called_once_with(harness.account)
    harness.coord.alerts.note_programs.assert_called_once_with(harness.programs)
    harness.coord.alerts.note_billing_succeeded.assert_called_once_with()


@pytest.mark.asyncio
async def test_a_raising_alert_call_keeps_the_real_error_on_failure():
    harness = _Harness()
    harness.coord.alerts = _raising_alerts()
    harness.account_error = PGEGraphQLError(SERVER_TEXT)
    await harness.run()
    assert harness.store.billing_last_error == SERVER_TEXT
    assert harness.coord.billing_freshness.last_error == SERVER_TEXT
    harness.coord.alerts.note_billing_failed.assert_called_once()
    assert harness.coord.alerts.note_billing_failed.call_args.args[0].args == (SERVER_TEXT,)


@pytest.mark.asyncio
async def test_a_raising_alert_call_at_the_early_return_does_not_raise():
    harness = _Harness(include_billing=False)
    harness.coord.alerts = _raising_alerts()
    await async_run_billing_sync(harness.coord.hass, harness.coord)
    harness.coord.alerts.drop_lifecycle_baseline.assert_called_once_with()
