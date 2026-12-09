"""Load rules of the stored alert state (fork issue 202)."""

from __future__ import annotations

import json

import pytest

from custom_components.pge_energy.alert_state import AlertState, FailureStreak
from custom_components.pge_energy.store import IMPORT_PROGRESS_FIELDS, ImportStoreData, reset_import_progress


def _full_state() -> AlertState:
    return AlertState(
        usage=FailureStreak(count=3, since="2026-12-01T08:00:00+00:00", reason="connection", alerted=True),
        billing=FailureStreak(count=1, since="2026-12-02T08:00:00+00:00", reason="api", alerted=False),
        auth=FailureStreak(count=2, since="2026-12-03T08:00:00+00:00", reason="password_rejected", alerted=True),
        account_baseline={
            "bill_date": "2026-11-20",
            "bill_period_end": "2026-11-17",
            "amount_due_cents": 31235,
            "due_date": "2026-12-08",
            "last_payment_date": "2026-11-01",
            "autopay": True,
        },
        programs_baseline={"time_of_day": True, "peak_time_rebates": False},
        program_candidates={"time_of_day": False},
        last_alert_type="sync_failed",
        last_alert_at="2026-12-03T08:00:00+00:00",
    )


@pytest.mark.parametrize("raw", [None, "garbage", 3, [], {}])
def test_missing_or_wrongly_typed_state_loads_the_default(raw):
    assert AlertState.from_dict(raw) == AlertState()


def test_round_trip_keeps_every_member():
    state = _full_state()
    payload = json.loads(json.dumps(state.to_dict()))
    assert AlertState.from_dict(payload) == state


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"count": "3"}, FailureStreak()),
        ({"count": -1}, FailureStreak()),
        ({"count": True}, FailureStreak()),
        ({"count": 2.0}, FailureStreak()),
        ({"since": "yesterday"}, FailureStreak()),
        # A naive timestamp is malformed: the 72-hour rule compares aware instants.
        ({"since": "2026-12-01T08:00:00"}, FailureStreak()),
        ({"since": 12}, FailureStreak()),
        ({"reason": "Server said: account 123 locked"}, FailureStreak()),
        ({"reason": 5}, FailureStreak()),
        ({"alerted": "yes"}, FailureStreak()),
        ({"alerted": 1}, FailureStreak()),
        ("not a dict", FailureStreak()),
        ({"count": 4, "extra": "dropped"}, FailureStreak(count=4)),
    ],
)
def test_malformed_streak_members_load_their_default(raw, expected):
    assert FailureStreak.from_dict(raw) == expected


def test_partial_state_keeps_valid_members_and_defaults_the_rest():
    raw = {
        "usage": {"count": 2, "since": "2026-12-01T08:00:00+00:00", "reason": "rate_limited"},
        "billing": "broken",
        "account_baseline": {
            "bill_date": "2026-13-01",  # not a date
            "amount_due_cents": 312.35,  # not whole cents
            "due_date": "2026-12-08",
            "autopay": "true",  # not a bool
            "account_number": "0000012345",  # unknown key, dropped
        },
        "programs_baseline": {"time_of_day": True, "smart_battery": "yes", "unknown_program": True},
        "program_candidates": {"time_of_day": False, "green_future": 1, "unknown_program": True},
        "last_alert_type": 7,
        "last_alert_at": "not a time",
        "unknown_top_level": {"x": 1},
    }
    state = AlertState.from_dict(raw)
    assert state.usage == FailureStreak(count=2, since="2026-12-01T08:00:00+00:00", reason="rate_limited")
    assert state.billing == FailureStreak()
    assert state.auth == FailureStreak()
    assert state.account_baseline == {
        "bill_date": None,
        "bill_period_end": None,
        "amount_due_cents": None,
        "due_date": "2026-12-08",
        "last_payment_date": None,
        "autopay": None,
    }
    assert state.programs_baseline == {"time_of_day": True}
    assert state.program_candidates == {"time_of_day": False}
    assert state.last_alert_type is None
    assert state.last_alert_at is None
    assert "unknown_top_level" not in state.to_dict()


@pytest.mark.parametrize("raw", [None, [], "x", 0])
def test_baselines_that_are_not_dicts_mean_no_baseline(raw):
    state = AlertState.from_dict({"account_baseline": raw, "programs_baseline": raw})
    assert state.account_baseline is None
    assert state.programs_baseline is None


def test_empty_baseline_dicts_stay_baselines():
    """An empty programs baseline is a baseline (later values arrive silently), not None."""
    state = AlertState.from_dict({"account_baseline": {}, "programs_baseline": {}})
    assert state.programs_baseline == {}
    assert state.account_baseline is not None
    assert set(state.account_baseline.values()) == {None}


def test_older_store_without_the_key_loads_the_default():
    """A Store an older version wrote has no ``alert_state``: no baseline, no streak."""
    older = ImportStoreData(account_key="k").to_dict()
    del older["alert_state"]
    older["account_snapshot"] = {"account_number": "0000012345", "amount_due": 99.5}
    loaded = ImportStoreData.from_dict(older)
    assert loaded.alert_state == AlertState()
    assert loaded.alert_state.account_baseline is None
    assert loaded.alert_state.programs_baseline is None


def test_new_store_has_the_default():
    assert ImportStoreData().alert_state == AlertState()
    # Each object owns its state; the default is not shared.
    assert ImportStoreData().alert_state is not ImportStoreData().alert_state


def test_store_round_trip_through_json():
    data = ImportStoreData(account_key="k", alert_state=_full_state())
    payload = json.loads(json.dumps(data.to_dict()))
    assert isinstance(payload["alert_state"], dict)
    assert ImportStoreData.from_dict(payload).alert_state == _full_state()


def test_store_with_a_malformed_alert_state_still_loads():
    payload = ImportStoreData(account_key="k").to_dict()
    payload["alert_state"] = ["not", "a", "dict"]
    assert ImportStoreData.from_dict(payload).alert_state == AlertState()


def test_checkpoint_reset_keeps_the_alert_state():
    assert "alert_state" not in IMPORT_PROGRESS_FIELDS
    data = ImportStoreData(account_key="k", alert_state=_full_state(), completed_local_dates=["2026-12-01"])
    reset_import_progress(data)
    assert data.completed_local_dates == []
    assert data.alert_state == _full_state()


@pytest.mark.parametrize("raw", [None, [], "x", {"time_of_day": "yes"}])
def test_malformed_program_candidates_load_empty(raw):
    assert AlertState.from_dict({"program_candidates": raw}).program_candidates == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-12-02", "2026-12-02"),
        # Other forms ``date.fromisoformat`` reads are stored as YYYY-MM-DD,
        # because the baselines compare dates as text.
        ("2026-W49-3", "2026-12-02"),
        ("20261202", "2026-12-02"),
        ("2026-12-32", None),
        ("12/02/2026", None),
        ("", None),
        (20261202, None),
    ],
)
def test_baseline_dates_load_normalised(raw, expected):
    state = AlertState.from_dict({"account_baseline": {"bill_date": raw, "due_date": raw}})
    assert state.account_baseline is not None
    assert state.account_baseline["bill_date"] == expected
    assert state.account_baseline["due_date"] == expected
