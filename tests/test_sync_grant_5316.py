"""Offline tests for creation read-back and the durable snapshot ordering rules."""
from copy import deepcopy
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace
import uuid

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
EXPIRY = 2_000_000_000_000
FAULTS = ("email", "id", "subId", "tgId", "expiryTime", "enable", "inbounds")


class Panel:
    """Only transport is fake. The client parser, add and attach logic are real."""
    def __init__(self, fault=None):
        self.fault = fault
        self.add_attached_all = fault == "unavailable"
        self.writes = []
        self.reads = 0
        self.client = None

    def __call__(self, method, path, payload=None):
        if method == "POST":
            action = path.rsplit("/", 1)[-1]
            self.writes.append(action)
            if action == "add":
                self.client = dict(payload["client"], comment="from-panel")
            elif action == "attach":
                assert payload["inboundIds"] == [2]
            else:
                pytest.fail(f"unexpected panel write: {action}")
            if self.fault == f"lost-{action}":
                raise TimeoutError("simulated lost response")
            return {"success": True}

        assert method == "GET" and "/clients/get/" in path
        if self.fault == "unavailable":
            raise TimeoutError("simulated missing read-back")
        self.reads += 1
        client = deepcopy(self.client)
        ids = [1]
        if self.add_attached_all or "attach" in self.writes:
            if self.fault != "inbounds":
                ids.append(2)
            if self.fault in FAULTS[:-1]:
                client[self.fault] = {"tgId": client["tgId"] + 1, "expiryTime": client["expiryTime"] - 86400000,
                                      "enable": False}.get(self.fault, "different")
            elif self.fault in ("missing-enable", "missing-email"):
                client.pop(self.fault.split("-")[1])
        return {"success": True, "obj": {"client": client, "inboundIds": ids}}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setitem(sys.modules, "config", SimpleNamespace(DB_PATH="unused"))
    from services import xui_api
    monkeypatch.setattr(xui_api, "_CACHE", {})
    return xui_api


@pytest.mark.parametrize("fault", [None, "lost-add", "lost-attach", *FAULTS, "missing-email", "missing-enable"])
def test_add_verifies_final_record(api, monkeypatch, fault):
    panel = Panel(fault)
    monkeypatch.setattr(api, "request_json_sync", panel)
    client = dict(email="fixture", id="credential", uuid="credential", subId="sub", expiryTime=EXPIRY, tgId=42, enable=True)
    if fault in (None, "lost-add", "lost-attach"):
        observed = api.add_client_sync(client, [1, 2])
        assert observed["comment"] == "from-panel"
        assert observed["expiry_time"] == EXPIRY
    else:
        with pytest.raises(RuntimeError):
            api.add_client_sync(client, [1, 2])
    assert panel.writes == ["add", "attach"] and panel.reads == 2


@pytest.mark.parametrize("flag,ids", [(2, [1, 2]), ("unknown", [1, 2]), (True, [True, 2]),
                                     (True, [1.8, 2]), (True, [1, 2, "invalid"])])
def test_invalid_wire_types_are_not_normalized_into_a_success(api, monkeypatch, flag, ids):
    client = dict(email="fixture", id="credential", subId="sub", expiryTime=EXPIRY, tgId=42, enable=True)
    observed = {"client": dict(client, enable=flag), "inboundIds": ids}
    monkeypatch.setattr(api, "request_json_sync", lambda *args: {"success": True, "obj": observed})
    with pytest.raises(RuntimeError):
        api.add_client_sync(client, [1, 2])


def snapshot_client(owner, expiry):
    return dict(email=f"fixture-{owner}", id=f"cred-{owner}", subId=f"sub-{owner}",
                tgId=owner, expiryTime=expiry, enable=True)


def panel_list(api, monkeypatch, listing):
    monkeypatch.setattr(api, "_client_list_sync", listing)
    monkeypatch.setattr(api, "_inbounds_sync", lambda **kwargs: [])
    monkeypatch.setattr(api, "request_json_sync", lambda *args, **kwargs: {"obj": []})


@pytest.fixture
def database(api, monkeypatch):
    # Share an in-memory schema between the short reservation and application transactions.
    uri = f"file:sync-{uuid.uuid4().hex}?mode=memory&cache=shared"

    def connect(*args, **kwargs):
        db = sqlite3.connect(uri, uri=True)
        db.create_function("GREATEST", -1, max)
        return db

    monkeypatch.setattr(api.database_adapter, "connect", connect)
    db = connect()
    ddl = (APP / "init_db.py").read_text(encoding="utf-8")
    for table in ("xui_sync_state", "users"):
        db.execute(re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\);", ddl, re.S).group())
    try:
        yield db
    finally:
        db.close()


@pytest.mark.parametrize("latest", [EXPIRY + 1, EXPIRY - 1, 0, -86_400_000])
def test_old_read_cannot_replace_newer_value(api, database, monkeypatch, latest):
    target = str(Path("unused").resolve())
    client = snapshot_client(101, EXPIRY - 100)
    panel_list(api, monkeypatch, lambda: {"obj": [client.copy()]})
    api.fetch_and_sync(force=True, db_path=target)
    client["expiryTime"] = EXPIRY
    old = api.fetch_snapshot_sync(force=True, sync_target=target)
    client["expiryTime"] = latest
    new = api.fetch_and_sync(force=True, db_path=target)
    assert new["generation"] > old["generation"]
    api.invalidate_snapshot_cache()
    assert api.sync_snapshot_to_db(old, target) == 0 and old["stale"]
    assert api.sync_snapshot_to_db(new, target) == 0
    # A deferred duration is not a deadline. Keep the prior local deadline.
    expected = latest if latest >= 0 else EXPIRY - 100
    assert new["clients"][0]["expiry_time"] == latest
    assert database.execute("SELECT expiry_time FROM users WHERE tg_id=101").fetchone()[0] == expected


def test_manual_change_and_failed_commit(api, database, monkeypatch):
    target = str(Path("unused").resolve())
    client = snapshot_client(101, EXPIRY)
    panel_list(api, monkeypatch, lambda: {"obj": [client.copy()]})
    first = api.fetch_and_sync(force=True, db_path=target)
    delayed = api.fetch_snapshot_sync(force=True, sync_target=target)
    with database:
        api.mark_panel_change(database)
        database.execute("UPDATE users SET expiry_time=0 WHERE tg_id=101")
    assert api.sync_snapshot_to_db(delayed, target) == 0 and delayed["stale"]
    assert database.execute("SELECT expiry_time FROM users").fetchone()[0] == 0

    client["expiryTime"] = EXPIRY - 1
    pending = api.fetch_snapshot_sync(force=True, sync_target=target)
    # A deferred constraint makes COMMIT itself fail, after the users UPDATE.
    database.executescript("""
        CREATE TABLE guard(value INTEGER PRIMARY KEY);
        CREATE TABLE forbidden(value REFERENCES guard(value) DEFERRABLE INITIALLY DEFERRED);
        CREATE TRIGGER break_commit AFTER UPDATE ON users BEGIN INSERT INTO forbidden VALUES (1); END;
    """)
    connect = api.database_adapter.connect

    def enforcing(*args, **kwargs):
        con = connect()
        con.execute("PRAGMA foreign_keys=ON")
        return con

    monkeypatch.setattr(api.database_adapter, "connect", enforcing)
    with pytest.raises(sqlite3.IntegrityError):
        api.sync_snapshot_to_db(pending, target)
    assert database.execute("SELECT expiry_time FROM users").fetchone()[0] == 0
    assert first["generation"] < database.execute("SELECT applied FROM xui_sync_state").fetchone()[0] < pending["generation"]
    database.execute("DROP TRIGGER break_commit")
    assert api.fetch_and_sync(db_path=target)["generation"] == pending["generation"]
    assert database.execute("SELECT expiry_time FROM users").fetchone()[0] == EXPIRY - 1
