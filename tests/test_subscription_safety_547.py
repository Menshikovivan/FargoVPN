"""Subscription import, local grants and family identity changes. No live panel."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import secrets
import threading

import pytest

import test_billing_concurrency_pg as pg
import test_subscription_integrity_540 as offline


app, sample = pg.app, pg.sample
subscription_modules, model = offline.subscription_modules, offline.model


def test_import_restores_only_known_active_subscriptions(model, monkeypatch):
    service = model.s
    deadline = 4_000_000_000_000
    model.db.executescript("""
        ALTER TABLE users ADD COLUMN registration_status TEXT;
        UPDATE users SET registration_status='awaiting_invite';
    """)
    model.db.executemany(
        """INSERT INTO users(tg_id,registration_status,uuid,email,sub_id,enable,expiry_time)
           VALUES(?,?,?,?,?,?,?)""",
        [
            (2, "active", " ", "", None, 1, 0),  # /start shell with no VPN identity
            (3, "banned", "blocked", "", "", 1, 0),
            (4, "active", "disabled", "", "", 0, 0),
            (5, "active", "", "expired", "", 1, 1),
            (6, "active", "", "unknown", "", 1, None),
            (7, "active", "", "deferred", "", 1, -86400000),
            (8, "active", "", "unknown-enable", "", None, 0),
            (9, None, "no-registration", "", "", 1, deadline),
            (10, "active", "retained-uuid", "", "", 1, deadline),
            (11, "active", "", "lifetime", "", 1, 0),
            (12, "active", "", "", "retained-sub", 1, deadline),
            (13, "active", "", "late-ban", "", 1, deadline),
        ],
    )
    model.db.commit()
    added = {}

    def snapshot(**kwargs):
        model.db.execute("UPDATE users SET registration_status='banned' WHERE tg_id=13")
        model.db.commit()
        return {"by_email": {}}

    def create(client, inbounds):
        assert inbounds == [1, 2]
        added[client["tgId"]] = client
        return model.x.normalize_client(client)

    monkeypatch.setattr(service, "fetch_snapshot_sync", snapshot)
    monkeypatch.setattr(service, "inbound_ids_sync", lambda: [1, 2])
    monkeypatch.setattr(service, "add_client_sync", create)
    result = service.import_local_users_to_3xui_sync()
    assert not result["errors"] and result["created"] == 3 and result["skipped"] == 10
    assert set(added) == {10, 11, 12}
    assert added[10]["id"] == "retained-uuid" and added[10]["expiryTime"] == deadline
    assert added[11]["email"] == "lifetime" and added[11]["expiryTime"] == 0
    assert added[12]["subId"] == "retained-sub" and added[12]["expiryTime"] == deadline
    assert service.get_user_by_tg_id(7)["expiry_time"] == -86400000


def test_pre_import_repair_cannot_supply_a_shell_with_an_identity(model, monkeypatch):
    model.db.executescript("""
        ALTER TABLE users ADD COLUMN registration_status TEXT;
        UPDATE users SET registration_status='active',email='',uuid='',sub_id='',expiry_time=0;
    """)
    client = dict(tg_id=1, email="external", uuid="external-id")
    monkeypatch.setattr(model.s, "fetch_snapshot_sync", lambda **kw: {"clients": [client]})
    monkeypatch.setattr(model.s, "get_client_record_sync", lambda *_: pytest.fail("unexpected bind"))
    monkeypatch.setattr(model.s, "inbound_ids_sync", lambda: pytest.fail("unexpected provision"))
    assert model.s.repair_panel_client_identities_sync(for_import=True)["checked"] == 0
    assert model.s.import_local_users_to_3xui_sync()["skipped"] == 1


@pytest.mark.parametrize("conflict", ["snapshot", "fresh_record"])
def test_import_never_rebinds_reused_email_with_different_sub_id(model, monkeypatch, conflict):
    model.db.executescript("""
        ALTER TABLE users ADD COLUMN registration_status TEXT;
        UPDATE users SET registration_status='active',uuid='',notes='retain',expiry_time=4000000000000;
    """)
    client = dict(email="demo", uuid="", tg_id=0, sub_id="demo-sub", expiry_time=4_000_000_000_000)
    if conflict == "snapshot":
        client["sub_id"] = "other"
    actual = dict(client, sub_id="other")
    snapshot = {"clients": [client], "by_email": {"demo": client}}
    monkeypatch.setattr(model.s, "fetch_snapshot_sync", lambda **kw: snapshot)
    monkeypatch.setattr(model.s, "get_client_record_sync",
                        lambda *_: {"normalized": actual, "client": {"tgId": 0}})
    monkeypatch.setattr(model.s, "inbound_ids_sync", lambda: [1])
    monkeypatch.setattr(model.x, "update_client_sync", lambda *a, **k: pytest.fail("unexpected rename/bind"))
    monkeypatch.setattr(model.x, "fill_empty_local_client_comment_sync", lambda *_: pytest.fail("unexpected comment"))
    monkeypatch.setattr(model.s, "add_client_sync", lambda *_: pytest.fail("unexpected creation"))
    before = model.s.get_user_by_tg_id(1)
    repair = model.s.repair_panel_client_identities_sync(for_import=True)
    assert repair["updated"] == 0 and "Идентификаторы" in repair["errors"][0]
    restored = model.s.import_local_users_to_3xui_sync()
    assert "Идентификаторы" in restored["errors"][0]["error"]
    assert model.s.get_user_by_tg_id(1) == before and not model.posts


@pytest.mark.parametrize("credential", [{"uuid": "DEMO-ID"}, {"sub_id": "demo-sub"}])
def test_import_never_creates_a_copy_of_another_owners_credentials(model, monkeypatch, credential):
    model.db.executescript("""
        ALTER TABLE users ADD COLUMN registration_status TEXT;
        UPDATE users SET registration_status='active',expiry_time=4000000000000;
    """)
    other = dict(email="other", tg_id=2, **credential)
    snapshot = {"clients": [other], "by_email": {"other": other}, "by_tg_id": {2: other}}
    monkeypatch.setattr(model.s, "fetch_snapshot_sync", lambda **kw: snapshot)
    monkeypatch.setattr(model.s, "inbound_ids_sync", lambda: [1])
    monkeypatch.setattr(model.s, "get_client_record_sync", lambda *_: pytest.fail("unexpected bind"))
    monkeypatch.setattr(model.s, "add_client_sync", lambda *_: pytest.fail("unexpected creation"))
    assert model.s.repair_panel_client_identities_sync(for_import=True)["errors"]
    result = model.s.import_local_users_to_3xui_sync()
    assert result["created"] == result["reused"] == 0
    assert "UUID или subId" in result["errors"][0]["error"]
    assert not model.posts


def test_import_can_still_bind_verified_unassigned_client(model, monkeypatch):
    model.db.executescript("""
        ALTER TABLE users ADD COLUMN registration_status TEXT;
        UPDATE users SET registration_status='active';
    """)
    model.client["tgId"] = 0
    monkeypatch.setattr(model.s, "inbound_ids_sync", lambda: [1])
    before = model.s.get_user_by_tg_id(1)
    result = model.s.import_local_users_to_3xui_sync()
    assert result["reused"] == 1 and not result["errors"]
    assert len(model.posts) == 1 and model.client["tgId"] == 1
    after = model.s.get_user_by_tg_id(1)
    for field in ("uuid", "email", "sub_id", "expiry_time"):
        assert after[field] == before[field]


@pytest.mark.parametrize("snapshot", [
    {"stale": True, "by_email": {}},
    {"by_email": {"demo": {"tg_id": 2, "email": "demo", "uuid": "demo-id", "sub_id": "demo-sub"}}},
    {"by_email": {"demo": {"tg_id": 1, "email": "demo", "uuid": "demo-id", "sub_id": "demo-sub"}}},
])
def test_import_does_not_replace_a_conflicting_or_incomplete_client(model, monkeypatch, snapshot):
    model.db.executescript("""
        ALTER TABLE users ADD COLUMN registration_status TEXT;
        UPDATE users SET registration_status='active',expiry_time=4000000000000;
    """)
    monkeypatch.setattr(model.s, "fetch_snapshot_sync", lambda **kw: snapshot)
    monkeypatch.setattr(model.s, "inbound_ids_sync", lambda: [1])
    monkeypatch.setattr(model.s, "add_client_sync", lambda *_: pytest.fail("unexpected create"))
    monkeypatch.setattr(model.s, "bind_client_tg_id_sync", lambda *_: pytest.fail("unexpected bind"))
    assert model.s.import_local_users_to_3xui_sync()["errors"]
    assert model.s.get_user_by_tg_id(1)["expiry_time"] == 4_000_000_000_000


def test_family_unknown_term_and_explicit_zero(subscription_modules):
    billing = subscription_modules[0].billing
    member = dict(family_subscription=True, family_owner_has_subscription=True)
    for data in ({}, {"family_owner_expiry_time": None}, {"family_owner_expiry_time": ""}):
        label = billing.subscription_label({**member, **data})
        assert label == "Семейная · срок не указан"
        assert billing.subscription_status_tone(label) == "warn"
    assert billing.subscription_label(dict(member, family_owner_enable=False)) == "Семейная · доступ отключён"
    assert billing.subscription_label(dict(member, family_owner_expiry_time=0)) == "Семейная · бессрочная подписка"
    assert [billing.renewal_amount(value, 3) for value in (None, 0, 777, -1)] == [300, 0, 777, 0]


@pg.pytestmark
def test_manual_grants_serialize_allocation_and_reject_duplicate_requests(app, sample, monkeypatch):
    ids, sql = sample
    service = app["subscriptions"]
    nonce = secrets.token_hex(12)
    name = "manual-" + nonce
    old_id = -ids[0]
    ids.append(old_id)
    sql("""INSERT INTO users(tg_id,username,email,uuid,expiry_time)
           VALUES(?,?,?,'keep-id',4000000000000)""", (old_id, name, name))
    reserved_id = -10_000_000_000 - ids[0]
    sql("""INSERT INTO telegram_link_requests(token,local_tg_id,created_at,expires_at)
           VALUES(?,?,CURRENT_TIMESTAMP,'2099-01-01')""", (nonce, reserved_id))
    entered, release = threading.Event(), threading.Event()
    created = []

    def add(client, inbounds):
        assert client["tgId"] == 0 and inbounds == [1]
        created.append(client)
        if len(created) == 1:
            entered.set()
            assert release.wait(10)
        return app["xui_api"].normalize_client(client)

    monkeypatch.setattr(service, "inbound_ids_sync", lambda: [1])
    monkeypatch.setattr(service, "fetch_snapshot_sync", lambda **kw: {"by_email": {name + "_2": {}}})
    monkeypatch.setattr(service, "add_client_sync", add)
    monkeypatch.setattr(service, "extend_client_sync", lambda *a, **k: pytest.fail("unexpected extension"))
    keys = ("web:" + nonce, "bot:" + nonce)

    def grant(key):
        result = service.ensure_subscription_sync(0, name, manual_request_id=key)
        ids.append(result.tg_id)
        return result

    try:
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(grant, keys[0])
            try:
                assert entered.wait(10)
                assert not sql("SELECT pg_try_advisory_xact_lock(498, 0)")[0][0]
                second = pool.submit(grant, keys[1])
                duplicate = pool.submit(grant, keys[0])
                with pytest.raises(service.ManualRequestAlreadyProcessed):
                    duplicate.result(timeout=5)
            finally:
                release.set()
            a, b = first.result(), second.result()
        assert a.created and b.created and len(created) == 2
        assert b.tg_id < a.tg_id < reserved_id
        assert (a.email, b.email) == (name + "_3", name + "_4")
        assert a.uuid != b.uuid and a.sub_id != b.sub_id
        assert service.get_user_by_tg_id(a.tg_id)["uuid"] == a.uuid
        assert service.get_user_by_tg_id(b.tg_id)["uuid"] == b.uuid
        previous = service.get_user_by_tg_id(old_id)
        assert previous["uuid"] == "keep-id" and previous["expiry_time"] == 4_000_000_000_000
        with pytest.raises(service.ManualRequestAlreadyProcessed):
            grant(keys[1])
        assert len(created) == 2
    finally:
        sql("DELETE FROM telegram_link_requests WHERE token=?", (nonce,))
        for key in keys:
            sql("DELETE FROM action_rate_limits WHERE action='manual_subscription' AND identity=?",
                (hashlib.sha256(key.encode()).hexdigest(),))


@pg.pytestmark
def test_first_contact_race_preserves_committed_user(app, sample, monkeypatch):
    ids, sql = sample
    service = app["subscriptions"]
    target = ids[0]
    sql("DELETE FROM users WHERE tg_id=?", (target,))
    lookup = service.get_user_by_tg_id
    barrier = threading.Barrier(2)
    ready = threading.Event()

    def concurrent_lookup(*args):
        value = lookup(*args)
        if value is None:
            if barrier.wait(timeout=5):
                assert ready.wait(5)
        return value

    def register(name):
        result = service.ensure_telegram_user_shell_sync(target, name)
        if not ready.is_set():
            sql("UPDATE users SET uuid='preserved',notes='keep',registration_status='active' WHERE tg_id=?", (target,))
            ready.set()
        return result

    monkeypatch.setattr(service, "get_user_by_tg_id", concurrent_lookup)
    with ThreadPoolExecutor(2) as pool:
        rows = list(pool.map(register, ("first", "second")))
    assert rows[0]["username"] == rows[1]["username"]
    record = lookup(target)
    assert (record["uuid"], record["notes"], record["registration_status"]) == ("preserved", "keep", "active")


@pg.pytestmark
def test_binding_preserves_family_keys_history_and_billing(app, sample):
    ids, sql = sample
    service, billing = app["subscriptions"], app["billing"]
    owner, member, new_owner, new_member, occupied = ids[:5]
    sql("DELETE FROM users WHERE tg_id IN (?,?)", (new_owner, new_member))
    sql("UPDATE users SET uuid='family',expiry_time=NULL,notes='keep' WHERE tg_id=?", (owner,))
    sql("""INSERT INTO telegram_profile_links(telegram_id,profile_tg_id,linked_by)
           VALUES(?,?,?),(?,?,?)""", (owner, owner, owner, member, owner, owner))
    token = billing.create_profile_link_request_sync(owner)
    assert billing.family_profile_map(telegram_ids=[member])[member]["family_owner_expiry_time"] is None
    with pytest.raises(RuntimeError, match="уже привязан"):
        service.bind_database_user_tg_id_sync(owner, occupied)
    assert billing.profile_owner(member) == owner
    service.bind_database_user_tg_id_sync(owner, new_owner)
    service.bind_database_user_tg_id_sync(member, new_member)
    assert service.get_user_by_tg_id(new_owner)["notes"] == "keep"
    assert billing.profile_owner(new_member) == new_owner
    assert billing.expected_payment_amount(new_member) == 400
    links = sql("SELECT telegram_id,profile_tg_id,linked_by FROM telegram_profile_links WHERE profile_tg_id=?",
                (new_owner,))
    assert {(row[0], row[1], row[2]) for row in links} == {
        (new_owner, new_owner, new_owner), (new_member, new_owner, new_owner),
    }
    request = sql("SELECT profile_tg_id,created_by FROM telegram_profile_link_requests WHERE token_hash=?",
                  (hashlib.sha256(token.encode()).hexdigest(),))[0]
    assert (request[0], request[1]) == (new_owner, new_owner)
