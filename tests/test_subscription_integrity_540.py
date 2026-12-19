"""Independent offline regressions. Real PostgreSQL locking has a separate opt-in test."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
import pytest


DAY = 86400000
START = 2000000000000


@pytest.fixture(scope="module")
def subscription_modules():
    # Other suites may evict xui_api after subscriptions has bound its functions.
    # Isolate the package and its adapters together, then restore the caller's modules.
    root = Path(__file__).resolve().parents[1] / "app"
    local = {"services", "config", "db", "db_transaction", "user_events", "referral_rewards", "time_utils"}
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(root))
        for name in list(sys.modules):
            if name.split(".")[0] in local:
                patch.delitem(sys.modules, name)
        sys.modules["config"] = SimpleNamespace(DB_PATH=None, PAYMENT_PRICE=100)
        try:
            from services import subscriptions as s, xui_api as x
            assert s.get_client_record_sync is x.get_client_record_sync
            assert s.database_adapter is x.database_adapter is x.user_events.database_adapter
            yield s, x
        finally:
            for name in list(sys.modules):
                if name.split(".")[0] in local:
                    sys.modules.pop(name)


@pytest.fixture
def model(subscription_modules, monkeypatch, tmp_path):
    s, x = subscription_modules
    config = s.config
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "model.sqlite"))
    monkeypatch.setattr(x, "time", SimpleNamespace(time=lambda: START / 1000 - 20 * 86400,
                                                   sleep=lambda _: None))
    lock = threading.Lock()
    waiting = threading.Event()

    class TestConnection(sqlite3.Connection):
        def execute(self, statement, params=()):
            if "pg_advisory_lock(hashtextextended" in statement:
                if lock.locked():
                    waiting.set()
                assert lock.acquire(timeout=3)
            elif "pg_advisory_unlock(hashtextextended" in statement:
                lock.release()
            if "pg_advisory" in statement:
                return super().execute("SELECT 1")
            return super().execute(statement.replace(" FOR UPDATE", ""), params)

    def connect(*args, **kwargs):
        return sqlite3.connect(config.DB_PATH, factory=TestConnection, timeout=1)

    con = connect()
    con.executescript("""
        CREATE TABLE xui_sync_state(source TEXT PRIMARY KEY,issued INTEGER,applied INTEGER);
        CREATE TABLE users(tg_id INTEGER PRIMARY KEY, username, uuid, email, expiry_time, enable,
                           sub_id, remote_comment, notes, last_online, last_sync_at, last_reminder_days,
                           custom_payment_price);
        CREATE TABLE payments(id INTEGER PRIMARY KEY, tg_id, payer_tg_id, username, expected_amount,
              status DEFAULT 'pending',ocr_status DEFAULT 'manual',telegram_file_id,purchased_days,
              processed_by,processed_at,last_error,quote_needs_review DEFAULT 0,activation_claim_v2,
              activation_plan,auto_approved);
        CREATE TABLE telegram_profile_links(telegram_id INTEGER PRIMARY KEY,profile_tg_id);
        INSERT INTO payments(id,tg_id,payer_tg_id,username,expected_amount,purchased_days)
        VALUES(1,1,1,'demo',100,30);
    """)
    con.execute("INSERT INTO users(tg_id,email,uuid,sub_id,expiry_time,enable) VALUES(1,'demo','demo-id','demo-sub',?,1)",
                (START,))
    con.commit()
    monkeypatch.setattr(s.database_adapter, "connect", connect)
    monkeypatch.setattr(s.referral_rewards, "apply_referral_reward", lambda *a, **k: {})
    client = dict(email="demo", uuid="demo-id", subId="demo-sub", expiryTime=START, enable=True,
                  tgId=1, comment="", totalGB=5, limitIp=3, security="auto", reset=0, keepAlive="20-40")
    fixture = SimpleNamespace(s=s, x=x, client=client, db=con, posts=[], on_post=None, unavailable=False,
                              waiting=waiting, owner=1)

    def request(method, path, body=None):
        if fixture.unavailable:
            raise TimeoutError("test response unavailable")
        if method == "GET":
            return {"obj": {"client": deepcopy(client), "inboundIds": [1, 2]}}
        assert method == "POST"
        fixture.posts.append(body)
        if fixture.on_post:
            callback, fixture.on_post = fixture.on_post, None
            callback()
        client.update(expiryTime=body["expiryTime"], enable=body["enable"], tgId=body["tgId"])
        return {"success": True}

    def snapshot(*args, **kwargs):
        return {"by_email": {"demo": x.normalize_client(deepcopy(client))}}

    monkeypatch.setattr(x, "request_json_sync", request)
    monkeypatch.setattr(s, "fetch_snapshot_sync", snapshot)
    fixture.user = s.get_user_by_tg_id(1)
    fixture.pay = lambda: s.approve_payment_sync(1, "demo")
    fixture.manual = lambda days: s.adjust_subscription_days_sync(fixture.owner, days, expected_user=fixture.user)
    try:
        yield fixture
    finally:
        con.close()


@pytest.mark.parametrize("delta", [30, -1])
@pytest.mark.parametrize("payment_first", [False, True])
def test_manual_and_paid_share_lock_until_projection(model, delta, payment_first):
    entered = threading.Event()
    release = threading.Event()

    def hold():
        entered.set()
        assert release.wait(3)

    model.on_post = hold
    operations = [lambda: model.manual(delta), model.pay]
    if payment_first:
        operations.reverse()
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(operations[0])
        assert entered.wait(3)
        second = pool.submit(operations[1])
        try:
            assert model.waiting.wait(3), "other writer must wait for the same owner"
        finally:
            release.set()
        results = [first.result(), second.result()]
    payment = results[0 if payment_first else 1]
    assert payment.success and not payment.already_processed
    assert model.pay().already_processed
    assert len(model.posts) == 2
    expected = START + (30 + delta) * DAY
    assert model.client["expiryTime"] == model.s.get_user_by_tg_id(1)["expiry_time"] == expected
    assert all(body["keepAlive"] == "20-40" for body in model.posts)


@pytest.mark.parametrize("changed", [{"tgId": 2}, {"uuid": "changed"}, {"subId": "changed"}])
@pytest.mark.parametrize("stale", [False, True])
def test_reused_email_never_selects_another_client(model, monkeypatch, changed, stale):
    if stale:
        before = model.s.fetch_snapshot_sync()
        monkeypatch.setattr(model.s, "fetch_snapshot_sync", lambda *a, **k: before)
    model.client.update(changed)
    assert not model.pay().success
    with pytest.raises(RuntimeError):
        model.manual(-1)
    assert model.db.execute("SELECT status,activation_plan FROM payments").fetchone() == ("processing", None)
    assert not model.posts
    assert model.s.get_user_by_tg_id(1)["uuid"] == "demo-id"


@pytest.mark.parametrize("change", [{"tgId": 2}, {"tgId": 0}, {"subId": "changed"}])
def test_reconcile_requires_original_owner_and_link(model, change):
    def interrupted():
        model.client["expiryTime"] = START + 30 * DAY
        model.unavailable = True
        raise TimeoutError("test response lost")

    model.on_post = interrupted
    assert not model.pay().success
    model.unavailable = False
    original = deepcopy(model.client)
    model.client.update(change)
    with pytest.raises(RuntimeError):
        model.s.finalize_payment_processing_sync(1, "demo")
    assert model.db.execute("SELECT status FROM payments").fetchone()[0] == "processing"
    assert model.s.get_user_by_tg_id(1)["expiry_time"] == START
    model.client.update(original)
    assert model.s.finalize_payment_processing_sync(1, "demo").success
    assert model.pay().already_processed and len(model.posts) == 1


@pytest.mark.parametrize("days", [30, -1])
def test_negative_adjustment_does_not_repeat_after_lost_reply(model, days):
    def lost():
        model.client["expiryTime"] = START + days * DAY
        raise TimeoutError("response lost")

    model.on_post = lost
    if days == -1:
        assert model.manual(-1)["expiry_time"] == START - DAY
    else:
        with pytest.raises(RuntimeError):
            model.manual(-1)
    assert len(model.posts) == 1 and model.client["expiryTime"] == START + days * DAY


@pytest.mark.parametrize("legacy", [False, True])
def test_processing_payment_survives_upgrade_without_a_second_write(model, legacy):
    # 5.3.20 renewal plans did not save sub_id. Older receipts had no plan at all.
    target = START + 30 * DAY
    plan = None if legacy else json.dumps(
        dict(email="demo", uuid="demo-id", expiry=target, created=False, inbounds=[1, 2],
             sub_id="", tg_id=1)
    )
    model.db.execute(
        "UPDATE payments SET status='processing',last_error='interrupted',activation_claim_v2=?,activation_plan=?",
        (int(not legacy), plan),
    )
    model.db.commit()
    model.client.update(expiryTime=target, tgId=2)
    complete = model.s.finalize_payment_processing_sync
    args = {"verified_legacy_expiry": target} if legacy else {}
    with pytest.raises(RuntimeError):
        complete(1, "demo", **args)
    model.client["tgId"] = 0 if legacy else 1
    assert complete(1, "demo", **args).success
    assert model.s.get_user_by_tg_id(1)["expiry_time"] == target
    assert not model.posts


def test_existing_unbound_identity_can_be_recovered(model):
    model.client["tgId"] = 0
    assert model.pay().success
    assert model.client["tgId"] == 1 and model.client["expiryTime"] == START + 30 * DAY


def test_unbound_legacy_suffix_and_manual_negative_id(model, monkeypatch):
    legacy_id = 12345
    model.client.update(email="demo_" + str(legacy_id), tgId=0)
    monkeypatch.setattr(model.s, "_candidate_for_subscription",
                        lambda *_: model.x.normalize_client(deepcopy(model.client)))
    result = model.s.ensure_subscription_sync(legacy_id, None, 1)
    assert result.tg_id == model.client["tgId"] == legacy_id
    model.owner = -3
    model.db.execute("UPDATE users SET tg_id=-3 WHERE tg_id=1")
    model.db.commit()
    model.client.update(email="demo", tgId=0)
    assert model.manual(-1)["expiry_time"] == START
    assert model.client["tgId"] == 0


def test_reloaded_user_and_failed_projection_do_not_replay(model, monkeypatch):
    model.db.execute("UPDATE users SET uuid='new-id' WHERE tg_id=1")
    model.db.commit()
    with pytest.raises(RuntimeError):
        model.manual(30)
    assert not model.posts
    model.db.execute("UPDATE users SET uuid='demo-id' WHERE tg_id=1")
    model.db.commit()

    def fail(_):
        raise RuntimeError("test failure")

    monkeypatch.setattr(model.s, "mark_panel_change", fail)
    answer = model.manual(30)
    assert answer["local_warning"] and answer["expiry_time"] == START + 30 * DAY
    assert len(model.posts) == 1 and model.s.get_user_by_tg_id(1)["expiry_time"] == START


def test_event_readiness_only_probes_tables_and_does_not_cache_failure(model, monkeypatch):
    events = model.x.user_events
    ready = set()
    monkeypatch.setattr(events, "_SCHEMA_READY", ready)
    path = model.s.config.DB_PATH
    with pytest.raises(sqlite3.OperationalError):
        events.ensure_schema(path)
    assert not ready
    model.db.executescript("""
        CREATE TABLE user_events(id,delivery_status);
        CREATE TABLE telegram_update_dedup(update_id,lease_until);
        CREATE TABLE user_message_state(tg_id);
    """)
    events.ensure_schema(path)
    assert ready == {path}
    assert model.db.execute("SELECT COUNT(*) FROM user_events").fetchone()[0] == 0
