"""Restart boundaries with real database locks and a synthetic 3x-ui transport."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
from threading import Barrier
from types import SimpleNamespace

import pytest

from test_billing_concurrency_pg import app, sample, pytestmark
from test_sync_grant_5316 import Panel


START = 2_000_000_000_000
TARGET = START + 30 * 86_400_000


class Interrupted(BaseException):
    """Simulate a worker disappearing without running payment error handling."""


@pytest.fixture
def renewal(app, sample, monkeypatch):
    ids, sql = sample
    owner, payer = ids[:2]
    service, api = app["subscriptions"], app["xui_api"]
    email = f"synthetic-{owner}"
    sql("UPDATE users SET email=?,uuid='test-id',sub_id='test-sub',expiry_time=? WHERE tg_id=?",
        (email, START, owner))
    sql("INSERT INTO telegram_profile_links(telegram_id,profile_tg_id) VALUES(?,?)", (payer, owner))
    pid, created = app["payment_submission"].submit_receipt_sync(
        owner, "test", secrets.token_hex(16), 400, secrets.token_hex(16), "unused",
    )
    assert created
    sql("UPDATE payments SET payer_tg_id=?,ocr_status='passed',receipt_sha256=? WHERE id=?",
        (payer, secrets.token_hex(32), pid))
    client = dict(email=email, uuid="test-id", subId="test-sub", expiryTime=START, enable=True,
                  tgId=owner, comment="", totalGB=0, limitIp=0, security="auto", reset=0)
    state = SimpleNamespace(client=client, pid=pid, owner=owner, payer=payer, posts=[], ids=[1, 2],
                            stop="applied", sql=sql, service=service)

    def request(method, path, body=None):
        if method == "GET":
            return {"obj": {"client": dict(client), "inboundIds": list(state.ids)}}
        assert method == "POST" and "/clients/update/" in path
        if state.stop == "prepared":
            raise Interrupted
        state.posts.append(body["expiryTime"])
        client.update(expiryTime=body["expiryTime"])
        if state.stop == "applied":
            raise Interrupted
        return {"success": True}

    def candidate(*args):
        if state.stop == "claimed":
            raise Interrupted
        return api.normalize_client(dict(client))

    def referral(*args, **kwargs):
        if state.stop == "approved":
            raise Interrupted
        return {}

    upsert = service._upsert_user

    def save(*args, **kwargs):
        result = upsert(*args, **kwargs)
        if state.stop == "projected":
            raise Interrupted
        return result

    monkeypatch.setattr(api, "request_json_sync", request)
    monkeypatch.setattr(service, "_candidate_for_subscription", candidate)
    monkeypatch.setattr(service, "_upsert_user", save)
    monkeypatch.setattr(app["referral_rewards"], "apply_referral_reward", referral)
    state.pay = lambda: service.approve_payment_sync(pid, "ocr:auto")
    state.row = lambda: dict(sql("SELECT * FROM payments WHERE id=?", (pid,))[0])
    state.age = lambda: sql("UPDATE payments SET processed_at='2025-01-01 00:00:00+00' WHERE id=?", (pid,))
    return state


@pytest.mark.parametrize("stage", ["claimed", "prepared", "applied", "projected", "approved"])
def test_restart_boundaries(renewal, stage):
    r = renewal
    r.stop = stage
    with pytest.raises(Interrupted):
        r.pay()
    r.stop = None
    if stage != "approved":
        assert r.row()["status"] == "processing"
        assert not r.pay().success  # A running worker is still entitled to finish.
        r.age()
    if stage == "claimed":
        assert r.row()["activation_plan"] is None and not r.pay().success
        r.service.reset_payment_processing_sync(r.pid, "web")
    else:
        plan = json.loads(r.row()["activation_plan"])
        assert plan["expiry"] == TARGET and plan["tg_id"] == r.owner
    if stage == "prepared":
        assert not r.pay().success and r.row()["status"] == "processing"
        with pytest.raises(RuntimeError, match="Повтор запрещён"):
            r.service.reset_payment_processing_sync(r.pid, "web")
        assert not r.posts and r.client["expiryTime"] == START
        return
    answer = r.pay()
    assert answer.success and answer.already_processed == (stage == "approved")
    assert answer.payer_tg_id == r.payer and answer.purchased_days == 30
    assert r.pay().already_processed
    row = r.row()
    assert (row["status"], row["auto_approved"], row["processed_by"]) == ("approved", 1, "ocr:auto")
    assert r.service.get_user_by_tg_id(r.owner)["expiry_time"] == r.client["expiryTime"] == TARGET
    assert r.posts == [TARGET]


@pytest.mark.parametrize("change", ["term", "plan", "links", "recipient", "local", "family", "payer", "ocr", "receipt"])
def test_retry_rejects_mismatched_target(renewal, change):
    r = renewal
    with pytest.raises(Interrupted):
        r.pay()
    r.age()
    if change == "term":
        r.client["expiryTime"] += 1
    elif change == "plan":
        plan = json.loads(r.row()["activation_plan"])
        plan["expiry"] = r.client["expiryTime"] = TARGET + 1
        r.sql("UPDATE payments SET activation_plan=? WHERE id=?", (json.dumps(plan), r.pid))
    elif change == "links":
        r.ids.append(3)
    elif change == "recipient":
        r.client["tgId"] = r.payer
    elif change == "local":
        r.sql("UPDATE users SET uuid='replacement' WHERE tg_id=?", (r.owner,))
    elif change == "family":
        r.sql("DELETE FROM telegram_profile_links WHERE telegram_id=?", (r.payer,))
    elif change == "payer":
        r.sql("UPDATE payments SET payer_tg_id=tg_id WHERE id=?", (r.pid,))
    elif change == "ocr":
        r.sql("UPDATE payments SET ocr_status='manual' WHERE id=?", (r.pid,))
    elif change == "receipt":
        r.sql("UPDATE payments SET receipt_sha256=? WHERE id=?", (secrets.token_hex(32), r.pid))
    assert not r.pay().success
    assert r.row()["status"] == "processing"
    assert r.service.get_user_by_tg_id(r.owner)["expiry_time"] == START
    assert r.posts == [TARGET]


@pytest.mark.parametrize("clear_credentials", [True, False])
def test_retry_preserves_replaced_local_email(renewal, clear_credentials):
    r = renewal
    with pytest.raises(Interrupted):
        r.pay()
    r.age()
    r.sql("UPDATE users SET email=? WHERE tg_id=?", (f"replaced-{r.owner}", r.owner))
    if clear_credentials:
        r.sql("UPDATE users SET uuid='',sub_id='' WHERE tg_id=?", (r.owner,))
    replaced = r.service.get_user_by_tg_id(r.owner)
    assert not r.pay().success
    assert r.row()["status"] == "processing" and r.posts == [TARGET]
    assert r.service.get_user_by_tg_id(r.owner) == replaced


def test_retry_race_commits_projection_and_approval_together(renewal, monkeypatch):
    r = renewal
    with pytest.raises(Interrupted):
        r.pay()
    r.age()
    with monkeypatch.context() as patch:
        def fail(*args):
            raise RuntimeError("local transaction aborted")
        patch.setattr(r.service, "mark_panel_change", fail)
        assert not r.pay().success
    assert r.row()["status"] == "processing"
    assert r.service.get_user_by_tg_id(r.owner)["expiry_time"] == START
    gate = Barrier(2)

    def retry():
        gate.wait(5)
        return r.pay()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(retry) for _ in range(2)]
        answers = [f.result(timeout=10) for f in futures]
    assert all(result.success for result in answers)
    assert sum(result.already_processed for result in answers) == 1
    assert r.row()["status"] == "approved" and r.posts == [TARGET]


def test_retry_accepts_reordered_but_intact_plan(renewal):
    r = renewal
    with pytest.raises(Interrupted):
        r.pay()
    r.age()
    plan = json.loads(r.row()["activation_plan"])
    r.sql("UPDATE payments SET activation_plan=? WHERE id=?", (json.dumps(plan, sort_keys=True), r.pid))
    assert r.pay().success
    assert r.row()["status"] == "approved" and r.posts == [TARGET]


def test_created_client_is_only_read_after_interrupted_add(app, sample, monkeypatch):
    ids, sql = sample
    owner = ids[0]
    panel = Panel("unavailable")
    service = app["subscriptions"]
    monkeypatch.setattr(app["xui_api"], "request_json_sync", panel)
    monkeypatch.setattr(service, "_candidate_for_subscription", lambda *_: None)
    monkeypatch.setattr(service, "inbound_ids_sync", lambda: [1, 2])
    monkeypatch.setattr(app["referral_rewards"], "apply_referral_reward", lambda *a, **k: {})
    pid, _ = app["payment_submission"].submit_receipt_sync(
        owner, "test", secrets.token_hex(16), 200, secrets.token_hex(16), "unused",
    )
    assert not service.approve_payment_sync(pid, "web").success
    panel.fault = None
    assert not service.approve_payment_sync(pid, "ocr:auto").success
    result = service.approve_payment_sync(pid, "web")
    assert result.success and result.subscription.created
    assert result.subscription.expiry_time == panel.client["expiryTime"]
    assert service.approve_payment_sync(pid, "web").already_processed
    assert panel.writes == ["add"]
