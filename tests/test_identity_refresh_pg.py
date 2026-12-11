"""Identity refresh and CRM read scope. Disposable PostgreSQL only."""
from test_billing_concurrency_pg import app, sample, pytestmark


def test_recovery_keeps_reminder_and_skips_extra_read(app, sample, monkeypatch):
    ids, sql = sample
    tg_id = ids[0]
    subscriptions = app["subscriptions"]
    remote = dict(tg_id=tg_id, uuid="fixture-A", email=f"fixture-{tg_id}", expiry_time=2000000000000)
    subscriptions._upsert_user(tg_id, "fixture", remote)
    sql("UPDATE users SET last_reminder_days=3 WHERE tg_id=?", (tg_id,))
    monkeypatch.setattr(subscriptions, "_client_from_snapshot_by_email", lambda *a, **kw: remote)
    reads = []
    original_read = subscriptions.get_user_by_tg_id

    def counted_read(*args):
        row = original_read(*args)
        reads.append(row)
        return row

    monkeypatch.setattr(subscriptions, "get_user_by_tg_id", counted_read)
    refreshed = subscriptions.recover_user_identity_sync(tg_id, "fixture")
    print("READS", len(reads), "REMINDER", refreshed["last_reminder_days"])
    assert refreshed["last_reminder_days"] == 3
    assert len(reads) == 2 and refreshed is reads[-1]


def test_crm_page_scope(app, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from time import perf_counter
    from statistics import median
    billing = app["billing"]
    page = list(range(1, 11))
    with app["db"].connect() as con:
        con.execute("CREATE TEMP TABLE users ON COMMIT DROP AS SELECT i AS tg_id, i::text AS uuid, i::text AS email, i::text AS sub_id, 2000000000000::bigint AS expiry_time, 1 AS enable FROM generate_series(1,3001) AS i")
        con.execute("CREATE TEMP TABLE telegram_profile_links ON COMMIT DROP AS SELECT i AS telegram_id, i+1 AS profile_tg_id FROM generate_series(1,3000) AS i")
        con.execute("CREATE UNIQUE INDEX ON telegram_profile_links(telegram_id)")
        con.execute("CREATE UNIQUE INDEX ON users(tg_id)")
        con.execute("ANALYZE users")
        con.execute("ANALYZE telegram_profile_links")
        monkeypatch.setattr(billing, "db", SimpleNamespace(connect=lambda _: nullcontext(con)))
        for kwargs in ({}, {"telegram_ids": page}):
            timings = []
            for _ in range(8):
                started = perf_counter()
                profiles = billing.family_profile_map("unused", **kwargs)
                timings.append((perf_counter() - started) * 1000)
            print("FAMILIES", len(profiles), "MS", round(median(timings[1:]), 3))
            if not kwargs:
                assert len(profiles) == 3000
                expected = {key: profiles[key] for key in page}
            else:
                assert profiles == expected
        assert billing.family_profile_map("unused", telegram_ids=[]) == {}
        assert billing.family_profile_map("unused", telegram_ids=iter([10, 10])) == {10: expected[10]}


def test_reminder_reset_only_for_new_term_or_different_account(app, sample):
    ids, sql = sample
    tg_id = ids[0]
    panel = dict(uuid="a", email=f"fixture-{tg_id}", expiry_time=2000000000000)

    def save(**fields):
        panel.update(fields)
        sql("UPDATE users SET last_reminder_days=2 WHERE tg_id=?", (tg_id,))
        return app["subscriptions"]._upsert_user(tg_id, "fixture", panel)["last_reminder_days"]

    assert save() == -1
    assert save(uuid="A", sub_id="rotated") == 2
    assert save(expiry_time=2000000000100) == -1
    assert save(uuid="b") == -1
    assert save(uuid="") == -1
    assert save(email=panel["email"].upper()) == 2
    assert save(email=f"other-{tg_id}") == -1


def test_recovery_rejects_partial_or_conflicting_identity(app, sample, monkeypatch):
    from unittest.mock import Mock
    ids, _ = sample
    tg_id = ids[0]
    subs = app["subscriptions"]
    remote = dict(tg_id=tg_id, uuid="fixture", email=f"fixture-{tg_id}", sub_id="link",
                  comment="test", expiry_time=2000000000000, enable=True)
    original = subs._upsert_user(tg_id, "fixture", remote)
    incomplete = {**remote, "uuid": "", "sub_id": "", "raw": {"traffic": {"uuid": ""}}}
    bind = Mock(return_value=incomplete)
    monkeypatch.setattr(subs, "bind_client_tg_id_sync", bind)

    def recover(candidate):
        monkeypatch.setattr(subs, "_client_from_snapshot_by_email", lambda *a, **kw: candidate)
        return subs.recover_user_identity_sync(tg_id, "fixture")

    for bad in (incomplete, {**incomplete, "tg_id": 0}, {**remote, "tg_id": tg_id + 1},
                {**remote, "tg_id": 0, "uuid": "different"}, {**remote, "sub_id": ""},
                {**remote, "comment": ""}):
        assert recover(bad) == original
    bind.assert_not_called()
    assert recover({**remote, "tg_id": 0}) == original
    bind.assert_called_once_with(remote["email"], tg_id)
    cleared = recover({**remote, "sub_id": "", "raw": {"client": {"subId": ""}}})
    assert cleared["sub_id"] == "" and cleared["uuid"] == remote["uuid"]
