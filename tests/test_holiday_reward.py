"""Synthetic 3x-ui HTTP transport and a private local database. No live users."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
DAY = 86_400_000
BEFORE = 2_000_000_000_000


@pytest.fixture
def reward(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(APP))
    spec = importlib.util.spec_from_file_location("config", APP / "config.example.py")
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    monkeypatch.setitem(sys.modules, "config", config)
    from services import holiday_reward as service

    db = tmp_path / "test.db"
    monkeypatch.setattr(service.subscriptions, "database_adapter", SimpleNamespace(connect=sqlite3.connect))
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: BEFORE / 1000 - 1))
    state = SimpleNamespace(
        writes=[], plans=[], inbounds=[1, 2], after_post=None, service=service,
        client=dict(email="fixture", uuid=str(uuid4()), expiryTime=BEFORE, enable=True,
                    tgId=42, comment="original", limitIp=0, reset=0, security="auto", subId="demo",
                    totalGB=0, keepAlive="15-25"),
    )

    def sql(statement, args=()):
        with service.subscriptions._connect(db) as connection:
            return connection.execute(statement, args).fetchone()

    sql("CREATE TABLE users(tg_id INTEGER PRIMARY KEY,email TEXT,uuid TEXT,sub_id TEXT,"
        "enable INT,registration_status TEXT,expiry_time INTEGER,last_reminder_days INT)")
    sql("INSERT INTO users VALUES(42,'fixture',?,'demo',1,'active',?,3)", (state.client["uuid"], BEFORE))
    sql("CREATE TABLE payments(tg_id INT,status TEXT,activation_plan TEXT)")
    sql("CREATE TABLE xui_sync_state(source TEXT PRIMARY KEY,issued INT,applied INT)")

    def request(method, path, payload=None):
        if method == "GET":
            assert path == "panel/api/clients/get/fixture"
            return {"success": True, "obj": deepcopy({
                "client": state.client, "inboundIds": state.inbounds,
            }) if state.client is not None else None}
        assert method == "POST" and path == "panel/api/clients/update/fixture"
        assert state.plans[-1]["target_ms"] == payload["expiryTime"]
        state.writes.append(payload)
        if state.after_post:
            state.after_post()
        else:
            state.client["expiryTime"] = payload["expiryTime"]
        return {"success": True}

    monkeypatch.setattr(service.xui_api, "request_json_sync", request)
    monkeypatch.setattr(service.xui_api, "invalidate_snapshot_cache", lambda: None)
    state.grant = lambda plan=None, save=state.plans.append: service.grant_day_sync(42, plan, save, db)
    state.sql = sql
    return state


def test_two_winners_on_one_profile_and_reconciliation(reward):
    assert reward.grant() == BEFORE + DAY
    plan = json.loads(json.dumps(reward.plans[0]))
    assert set(plan) == {"before_ms", "target_ms", "identity_hash"}
    assert reward.grant(plan) == BEFORE + DAY
    assert reward.grant() == BEFORE + 2 * DAY
    assert [row["expiryTime"] for row in reward.writes] == [BEFORE + DAY, BEFORE + 2 * DAY]
    for row in reward.writes:
        assert row["id"] == reward.client["uuid"]
        assert row["keepAlive"] == "15-25" and row["comment"] == "original"
    assert tuple(reward.sql("SELECT expiry_time,last_reminder_days FROM users")) == (BEFORE + 2 * DAY, -1)
    assert reward.sql("SELECT applied FROM xui_sync_state")[0] > 0
    with pytest.raises(RuntimeError):
        reward.grant(plan)
    assert len(reward.writes) == len(reward.plans) == 2


@pytest.mark.parametrize("change", [
    {"expiryTime": 0}, {"expiryTime": -DAY}, {"expiryTime": BEFORE - DAY}, {"enable": False},
    {"expiryTime": BEFORE + DAY}, {"tgId": 99}, {"uuid": "changed"}, {"subId": "changed"}, {"email": ""},
])
def test_panel_must_confirm_existing_active_owner_and_exact_term(reward, change):
    reward.client.update(change)
    with pytest.raises((RuntimeError, ValueError)):
        reward.grant()
    assert not reward.writes and not reward.plans


def test_missing_profile_and_payment_in_progress(reward):
    reward.client = None
    with pytest.raises(reward.service.RewardIneligible):
        reward.grant()
    reward.sql("INSERT INTO payments VALUES (42,'processing','{}')")
    with pytest.raises(RuntimeError, match="платёж"):
        reward.grant()
    assert not reward.writes and not reward.plans


@pytest.mark.parametrize("expiry", [0, -DAY, BEFORE - DAY])
def test_local_unlimited_deferred_or_inactive_never_starts_a_reward(reward, expiry):
    reward.sql("UPDATE users SET expiry_time=?", (expiry,))
    with pytest.raises(reward.service.RewardIneligible):
        reward.grant()
    assert not reward.writes and not reward.plans


def test_reconciliation_does_not_repeat_reminders(reward):
    assert reward.grant() == BEFORE + DAY
    assert reward.sql("SELECT last_reminder_days FROM users")[0] == -1
    reward.sql("UPDATE users SET last_reminder_days=1")
    assert reward.grant(reward.plans[0]) == BEFORE + DAY
    assert reward.sql("SELECT last_reminder_days FROM users")[0] == 1
    assert len(reward.writes) == len(reward.plans) == 1


@pytest.mark.parametrize("change", ["checkpoint", "inbounds", "renewal", "local"])
def test_failed_checkpoint_or_concurrent_edit_never_overwritten(reward, change):
    def save(plan):
        if change == "checkpoint":
            raise RuntimeError("no commit")
        reward.plans.append(plan)
        if change == "inbounds":
            reward.inbounds.append(3)
        elif change == "renewal":
            reward.client["expiryTime"] += 30 * DAY
        else:
            reward.sql("UPDATE users SET sub_id='new'")

    with pytest.raises(RuntimeError):
        reward.grant(save=save)
    assert not reward.writes


@pytest.mark.parametrize("applied", [True, False])
def test_lost_response_never_resends_and_only_exact_target_is_confirmed(reward, applied):
    def lose_response():
        if applied:
            reward.client["expiryTime"] += DAY
        raise TimeoutError

    reward.after_post = lose_response
    if applied:
        assert reward.grant() == BEFORE + DAY
    else:
        with pytest.raises(RuntimeError):
            reward.grant()
        with pytest.raises(RuntimeError):
            reward.grant(reward.plans[0])
        assert reward.sql("SELECT expiry_time FROM users")[0] == BEFORE
        reward.client["expiryTime"] += DAY
    assert reward.grant(reward.plans[0]) == BEFORE + DAY
    assert len(reward.writes) == len(reward.plans) == 1


@pytest.mark.parametrize("change", ["inbounds", "expiry", "local"])
def test_post_drift_requires_review_instead_of_overwriting(reward, change):
    def drift():
        reward.client["expiryTime"] += DAY
        if change == "inbounds":
            reward.inbounds.pop()
        elif change == "expiry":
            reward.client["expiryTime"] += DAY
        else:
            reward.sql("UPDATE users SET uuid='new'")

    reward.after_post = drift
    with pytest.raises(RuntimeError):
        reward.grant()
    with pytest.raises(RuntimeError):
        reward.grant(reward.plans[0])
    assert reward.sql("SELECT expiry_time FROM users")[0] == BEFORE
    assert len(reward.writes) == len(reward.plans) == 1
