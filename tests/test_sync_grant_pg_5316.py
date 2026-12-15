"""Use only the ephemeral PostgreSQL fixture shared with billing regression tests."""
import json
import multiprocessing
import os
from pathlib import Path
import runpy
import secrets
import sys
from types import ModuleType

import pytest

from test_billing_concurrency_pg import app, sample, pytestmark
from test_sync_grant_5316 import EXPIRY, FAULTS, Panel, panel_list, snapshot_client


def test_installer_runs_schema_migration_before_service_start(app, sample, monkeypatch):
    ids, sql = sample
    script = str(app["root"] / "init_db.py")
    db = app["db"]
    connect = db.connect
    calls = []

    def tracked_connection():
        calls.append(True)
        return connect()

    monkeypatch.setattr(db, "connect", tracked_connection)
    runpy.run_path(script, run_name="__main__")
    assert calls
    assert sql("SELECT to_regclass('public.xui_sync_state') IS NOT NULL")[0][0]
    assert sql("SELECT registration_status FROM users WHERE tg_id=?", (ids[0],))[0][0] == "active"
    # A cached engine must not allow an invalid active configuration through.
    calls.clear()
    monkeypatch.setenv("FARGOVPN_DATABASE_URL", "sqlite:///not-a-postgres-db")
    with pytest.raises(SystemExit, match="Ошибка миграции PostgreSQL"):
        runpy.run_path(script, run_name="__main__")
    assert not calls


@pytest.mark.parametrize("fault", [None, "lost-add", "lost-attach", "unavailable", *FAULTS])
def test_paid_creation_and_reconciliation(app, sample, monkeypatch, fault):
    ids, sql = sample
    owner = ids[0]
    panel = Panel(fault)
    service = app["subscriptions"]
    monkeypatch.setattr(app["xui_api"], "request_json_sync", panel)
    monkeypatch.setattr(service, "_candidate_for_subscription", lambda *_: None)
    monkeypatch.setattr(service, "inbound_ids_sync", lambda: [1, 2])
    monkeypatch.setattr(app["referral_rewards"], "apply_referral_reward", lambda *a, **k: {})
    pid, created = app["payment_submission"].submit_receipt_sync(
        owner, "fixture", secrets.token_hex(16), 200, secrets.token_hex(16), "unused",
    )
    assert created
    result = service.approve_payment_sync(pid, "moderator")
    if fault in FAULTS or fault == "unavailable":
        assert not result.success and not result.subscription
        row = sql("SELECT status,activation_plan FROM payments WHERE id=?", (pid,))[0]
        assert row[0] == "processing"
        plan = json.loads(row[1])
        assert plan["tg_id"] == owner and plan["sub_id"] == panel.client["subId"]
        assert not sql("SELECT email FROM users WHERE tg_id=?", (owner,))[0][0]
        assert not service.approve_payment_sync(pid, "moderator").success
        with pytest.raises((RuntimeError, TimeoutError)):
            service.finalize_payment_processing_sync(pid, "moderator")
        # The operator corrects the actual panel state. Reconciliation only reads.
        panel.fault = None
        result = service.finalize_payment_processing_sync(pid, "moderator")
    assert result.success and result.subscription.expiry_time == panel.client["expiryTime"]
    assert service.approve_payment_sync(pid, "moderator").already_processed
    assert service.finalize_payment_processing_sync(pid, "moderator").already_processed
    assert panel.writes == (["add"] if fault == "unavailable" else ["add", "attach"])
    assert sql("SELECT status FROM payments WHERE id=?", (pid,))[0][0] == "approved"
    local = sql("SELECT email,uuid,sub_id,expiry_time,enable FROM users WHERE tg_id=?", (owner,))[0]
    assert tuple(local[i] for i in range(5)) == (
        panel.client["email"], panel.client["id"], panel.client["subId"], panel.client["expiryTime"], 1,
    )


def _late_worker(root, owner, started, release, result):
    # A separate Python process, engine and panel cache. Never receive a DSN in argv.
    assert os.environ["FARGOVPN_DATABASE_URL"] == os.environ["FARGOVPN_TEST_BILLING_DSN"]
    sys.path.insert(0, root)
    config = ModuleType("config")
    config.__dict__.update(runpy.run_path(str(Path(root) / "config.example.py")))
    config.DB_PATH = "unused"
    sys.modules["config"] = config
    from services import xui_api

    def delayed_list():
        started.set()  # after reserving the generation, before receiving the panel response
        assert release.wait(25)
        return {"obj": [snapshot_client(owner, EXPIRY)]}

    with pytest.MonkeyPatch.context() as patch:
        panel_list(xui_api, patch, delayed_list)
        late = xui_api.fetch_and_sync(force=True)
        result.put((late["generation"], late["stale"]))


def test_two_processes_and_replay_after_restart(app, sample, monkeypatch):
    ids, sql = sample
    owner = ids[0]
    api = app["xui_api"]
    latest = EXPIRY - 86_400_000
    # sample creates an empty registration shell. The identity guard correctly
    # refuses to overwrite a shell based solely on a client-supplied Telegram ID.
    saved = snapshot_client(owner, EXPIRY)
    sql("UPDATE users SET email=?,uuid=?,sub_id=?,expiry_time=?,enable=1 WHERE tg_id=?",
        (saved["email"], saved["id"], saved["subId"], EXPIRY, owner))
    panel_list(api, monkeypatch, lambda: {"obj": [snapshot_client(owner, latest)]})
    ctx = multiprocessing.get_context("spawn")
    started, release, result = ctx.Event(), ctx.Event(), ctx.Queue()
    worker = ctx.Process(target=_late_worker, args=(str(app["root"]), owner, started, release, result))
    worker.start()
    try:
        assert started.wait(25)
        new = api.fetch_and_sync(force=True)
        assert not new["stale"]
        assert sql("SELECT expiry_time FROM users WHERE tg_id=?", (owner,))[0][0] == latest
    finally:
        release.set()
        worker.join(timeout=25)
        if worker.is_alive():
            worker.terminate()
            worker.join()
    assert worker.exitcode == 0
    generation, stale = result.get(timeout=5)
    assert generation < new["generation"] and stale
    api.invalidate_snapshot_cache()
    assert api.sync_snapshot_to_db(new) == 0
    assert sql("SELECT expiry_time FROM users WHERE tg_id=?", (owner,))[0][0] == latest


def test_identity_refresh_preserves_newer_manual_state_and_other_profiles(app, sample, monkeypatch):
    ids, sql = sample
    owner, other = ids[:2]
    api, service = app["xui_api"], app["subscriptions"]
    clients = [snapshot_client(tg, EXPIRY) for tg in (owner, other)]
    for client in clients:
        sql("UPDATE users SET email=?,uuid=?,sub_id=?,expiry_time=? WHERE tg_id=?",
            (client["email"], client["id"], client["subId"], EXPIRY - 5, client["tgId"]))
    panel_list(api, monkeypatch, lambda: {"obj": clients})
    assert service.recover_user_identity_sync(owner, "fixture", force=True)["expiry_time"] == EXPIRY
    assert sql("SELECT expiry_time FROM users WHERE tg_id=?", (other,))[0][0] == EXPIRY - 5
    assert not api.fetch_and_sync(force=False)["stale"]
    assert sql("SELECT expiry_time FROM users WHERE tg_id=?", (other,))[0][0] == EXPIRY

    delayed = service._client_from_snapshot_by_email(clients[0]["email"], sync_target="unused")
    service._upsert_user(owner, "fixture", dict(delayed, expiry_time=0))
    monkeypatch.setattr(service, "_client_from_snapshot_by_email", lambda *a, **k: delayed)
    assert service.recover_user_identity_sync(owner, "fixture")["expiry_time"] == 0
    assert sql("SELECT expiry_time FROM users WHERE tg_id=?", (owner,))[0][0] == 0


def test_delayed_direct_identity_read_cannot_recreate_erased_account(app, sample, monkeypatch):
    ids, sql = sample
    owner = ids[0]
    api, service = app["xui_api"], app["subscriptions"]
    monkeypatch.setattr(api, "request_json_sync", lambda *a: {"obj": snapshot_client(owner, EXPIRY)})
    delayed = api.find_client_by_telegram_id_sync(owner, sync_target="unused")
    with app["db"].connect() as con:
        api.mark_panel_change(con)
        con.execute("DELETE FROM users WHERE tg_id=?", (owner,))
    monkeypatch.setattr(service, "find_client_by_telegram_id_sync", lambda *a, **k: delayed)
    assert service.recover_user_identity_sync(owner, "fixture") is None
    assert not sql("SELECT tg_id FROM users WHERE tg_id=?", (owner,))
