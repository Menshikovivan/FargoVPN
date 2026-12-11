"""Offline renewal checks at the 3x-ui HTTP boundary; no panel or DB required."""
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
DAY = 86_400_000
CURRENT = 2_000_000_000_000
TARGET = CURRENT + 30 * DAY


@pytest.fixture
def panel(monkeypatch):
    monkeypatch.syspath_prepend(str(APP))
    spec = importlib.util.spec_from_file_location("config", APP / "config.example.py")
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    monkeypatch.setitem(sys.modules, "config", config)
    from services import xui_api as api

    state = SimpleNamespace(
        api=api, writes=[], plans=[], after_write=None, before_read=None,
        client=dict(email="fixture", uuid=str(uuid4()), expiryTime=CURRENT, enable=True,
                    tgId=42, comment="", limitIp=0, reset=0, security="auto", subId="demo",
                    totalGB=0, keepAlive="15-25"),
        inbounds=[1, 2], traffic={},
    )

    def request(method, path, payload=None):
        if method == "GET":
            assert path == "panel/api/clients/get/fixture"
            if state.before_read:
                state.before_read()
            return {"success": True, "obj": deepcopy({
                "client": state.client, "inboundIds": state.inbounds, "traffic": state.traffic,
            })}
        assert method == "POST" and path == "panel/api/clients/update/fixture"
        state.writes.append(payload)
        if state.after_write:
            state.after_write()
        else:
            state.client.update(expiryTime=payload["expiryTime"], enable=payload["enable"])
        return {"success": True}

    monkeypatch.setattr(api, "request_json_sync", request)
    monkeypatch.setattr(api, "time", SimpleNamespace(
        time=lambda: CURRENT / 1000 - 1, sleep=lambda _: None, monotonic=api.time.monotonic,
    ))
    monkeypatch.setattr(api, "invalidate_snapshot_cache", lambda: None)
    state.renew = lambda: api.extend_client_sync(
        "fixture", 30, tg_id=42, before_write=lambda *args: state.plans.append(args),
    )
    return state


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("change", ["uuid", "email", "missing_inbound", "extra_inbound", "owner"])
def test_changed_client_or_attachments_abort_without_replay(panel, timeout, change):
    def write():
        panel.client["expiryTime"] = TARGET
        if change == "uuid":
            panel.client["uuid"] = str(uuid4())
        elif change == "email":
            panel.client["email"] = "other"
        elif change == "owner":
            panel.client["tgId"] = 100
        else:
            panel.inbounds = [1] if change == "missing_inbound" else [1, 2, 3]
        if timeout:
            raise TimeoutError

    panel.after_write = write
    with pytest.raises(RuntimeError):
        panel.renew()
    assert len(panel.writes) == len(panel.plans) == 1


@pytest.mark.parametrize("days", [30, 90])
def test_lost_response_preserves_confirmed_or_later_expiry(panel, days):
    def write():
        panel.client["expiryTime"] = CURRENT + days * DAY
        panel.inbounds.reverse()
        raise TimeoutError

    panel.after_write = write
    result = panel.renew()
    assert result["expiry_time"] == CURRENT + days * DAY
    assert result["enable"] is True
    assert [w["expiryTime"] for w in panel.writes] == [TARGET]
    assert panel.plans == [("fixture", panel.client["uuid"], TARGET, False, (1, 2))]


@pytest.mark.parametrize("expiry", [0, None, -DAY, CURRENT + DAY])
def test_changed_or_unknown_term_does_not_get_overwritten(panel, expiry):
    def write():
        panel.client["expiryTime"] = expiry
        raise TimeoutError

    panel.after_write = write
    with pytest.raises((RuntimeError, ValueError)):
        panel.renew()
    assert panel.client["expiryTime"] == expiry
    assert len(panel.writes) == 1


def test_only_unchanged_state_can_retry_with_fresh_record_and_one_checkpoint(panel):
    def write():
        if len(panel.writes) == 1:
            panel.client["limitIp"] = 9
            raise TimeoutError
        panel.client["expiryTime"] = TARGET

    panel.after_write = write
    assert panel.renew()["expiry_time"] == TARGET
    assert [w["expiryTime"] for w in panel.writes] == [TARGET, TARGET]
    assert panel.writes[-1]["limitIp"] == 9
    assert panel.writes[-1]["keepAlive"] == "15-25"
    assert len(panel.plans) == 1


def test_missing_verification_never_replays_even_after_a_successful_post(panel):
    def read():
        if panel.writes:
            raise TimeoutError

    panel.before_read = read
    with pytest.raises(RuntimeError):
        panel.renew()
    assert len(panel.writes) == 1


def test_failed_checkpoint_is_not_replayed(panel):
    def fail(*args):
        panel.plans.append(args)
        raise RuntimeError("claim failed")

    with pytest.raises(RuntimeError, match="claim failed"):
        panel.api.extend_client_sync("fixture", 30, before_write=fail)
    assert len(panel.plans) == 1
    assert panel.writes == []


@pytest.mark.parametrize("enabled", [True, False])
def test_adding_days_never_shrinks_an_unlimited_subscription(panel, enabled):
    panel.client.update(expiryTime=0, enable=enabled)
    with pytest.raises(ValueError, match="Бессроч"):
        panel.api.change_client_days_sync("fixture", 30)
    assert panel.writes == []


def test_reenable_finite_subscription_after_traffic_catches_up(panel):
    panel.client["enable"] = False
    reads = []

    def read():
        if panel.writes:
            reads.append(True)
            panel.traffic["enable"] = len(reads) > 1

    panel.before_read = read
    assert panel.api.change_client_days_sync("fixture", 30)["enable"] is True
    assert len(panel.writes) == 1 and len(reads) == 2


def test_later_but_disabled_profile_does_not_confirm_or_replay(panel):
    def write():
        panel.client.update(expiryTime=TARGET + DAY, enable=False)

    panel.after_write = write
    with pytest.raises(RuntimeError):
        panel.renew()
    assert len(panel.writes) == 1


@pytest.fixture
def local(panel, monkeypatch, tmp_path):
    import sqlite3

    path = tmp_path / "renewal.sqlite"

    def connect(path, timeout=20):
        db = sqlite3.connect(path, timeout=timeout)
        db.create_function("GREATEST", -1, lambda *args: max(x for x in args if x is not None))
        return db

    monkeypatch.setattr(panel.api.database_adapter, "connect", connect)
    with connect(path) as db:
        db.execute("""CREATE TABLE users (
            tg_id INTEGER PRIMARY KEY, username TEXT, uuid TEXT, email TEXT,
            expiry_time INTEGER, enable INTEGER, up INTEGER, down INTEGER, total INTEGER,
            sub_id TEXT, last_reminder_days INTEGER, notes TEXT, last_online TEXT,
            last_online_ts INTEGER, remote_comment TEXT)""")
        db.execute("""INSERT INTO users (tg_id, username, uuid, email, expiry_time, enable,
                     sub_id, remote_comment) VALUES (42,'demo',?,'fixture',?,1,'demo','note')""",
                   (panel.client["uuid"], CURRENT))

    def sync(rows):
        panel.api.sync_snapshot_to_db({"clients": rows}, db_path=path)
        with connect(path) as db:
            return db.execute("""SELECT tg_id, uuid, sub_id, remote_comment, expiry_time, enable
                               FROM users WHERE tg_id=42""").fetchone()

    return sync


@pytest.mark.parametrize("traffic_uuid", ["", None, "present"])
def test_compact_list_after_renewal_preserves_existing_binding(panel, local, monkeypatch, traffic_uuid):
    renewed = panel.renew()
    uid = panel.client["uuid"]
    assert renewed["expiry_time"] == TARGET
    local([renewed | {"comment": "note"}])
    calls = []

    def compact(method, path, *args, **kwargs):
        calls.append(path)
        if path == "panel/api/clients/list":
            return {"obj": [{"email": "fixture", "expiryTime": TARGET,
                             "traffic": {"id": "9001", "enable": True,
                                         "uuid": uid if traffic_uuid else traffic_uuid}}]}
        return {"obj": []}

    monkeypatch.setattr(panel.api, "request_json_sync", compact)
    monkeypatch.setattr(panel.api, "_CACHE", {})
    snap = panel.api.fetch_snapshot_sync(force=True)
    assert not snap["stale"]
    assert snap["clients"][0]["uuid"] == (uid if traffic_uuid else "")
    assert local(snap["clients"]) == (42, uid, "demo", "note", TARGET, 1)
    assert not any("clients/get" in path for path in calls)


def test_explicit_clears_and_confirmed_rotation_are_not_missing_fields(panel, local):
    client = panel.api.normalize_client({
        "client": dict(panel.client, uuid="", subId="", comment=""),
        "traffic": {"uuid": "stale", "subId": "stale", "id": "1234"},
    })
    assert local([client]) == (42, "", "", "", CURRENT, 1)
    rotated = panel.api.normalize_client(dict(panel.client, uuid="new", subId="other"))
    assert local([rotated]) == (42, "new", "other", "", CURRENT, 1)
    rotated_again = panel.api.normalize_client(dict(panel.client, uuid="newer", subId="latest"))
    assert local([rotated_again]) == (42, "newer", "latest", "", CURRENT, 1)


@pytest.mark.parametrize("conflict", [{"tgId": 99}, {"uuid": "other"}, {"subId": "other"}])
def test_email_alone_cannot_reassign_an_existing_subscription(panel, local, conflict):
    other = panel.api.normalize_client(dict(email="fixture", enable=False, expiryTime=TARGET, **conflict))
    assert local([other]) == (42, panel.client["uuid"], "demo", "note", CURRENT, 1)


def test_legacy_inbounds_fallback_never_uses_traffic_row_id(panel, local, monkeypatch):
    def fallback(method, path):
        if path == "panel/api/clients/list":
            raise panel.api.httpx.HTTPStatusError(
                "missing", request=None, response=panel.api.httpx.Response(404),
            )
        assert path == "panel/api/inbounds/list"
        return {"obj": [{"id": 7, "protocol": "vless",
                         "settings": {"clients": [{"email": "fixture", "expiryTime": TARGET}]},
                         "clientStats": [{"email": "fixture", "id": "9001", "uuid": ""}]}]}

    monkeypatch.setattr(panel.api, "request_json_sync", fallback)
    client = panel.api.normalize_client(panel.api._client_list_sync()["obj"][0])
    assert client["uuid"] == ""
    assert local([client]) == (42, panel.client["uuid"], "demo", "note", TARGET, 1)


def test_admin_can_still_enable_disabled_unlimited_access(monkeypatch, panel):
    panel.client.update(expiryTime=0, enable=False)

    def enable(method, path, payload):
        assert (method, path) == ("POST", "panel/api/clients/bulkEnable")
        assert payload == {"emails": ["fixture"]}
        panel.client["enable"] = True
        return {"success": True}

    monkeypatch.setattr(panel.api, "request_json_sync", enable)
    panel.api.set_client_status_sync("fixture", True)
    assert panel.client["enable"] is True and panel.client["expiryTime"] == 0


@pytest.mark.parametrize("ids", [[], [0], [1, -2]])
def test_no_payment_checkpoint_for_missing_or_invalid_inbounds(panel, ids):
    panel.inbounds = ids
    with pytest.raises(RuntimeError, match="подключения"):
        panel.renew()
    assert panel.plans == panel.writes == []


def test_older_read_cannot_authorize_replay_after_changed_term(panel):
    def read():
        if panel.writes:
            panel.client.update(expiryTime=CURRENT, enable=True)

    def write():
        panel.client.update(expiryTime=TARGET + DAY, enable=False)
        panel.before_read = lambda: setattr(panel, "before_read", read)
        raise TimeoutError

    panel.after_write = write
    with pytest.raises(RuntimeError):
        panel.renew()
    assert len(panel.writes) == 1
