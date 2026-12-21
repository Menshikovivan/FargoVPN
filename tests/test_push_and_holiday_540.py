"""Synthetic delivery and winter statistics. No browsers or remote providers."""
from datetime import date
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import types

import pytest
from services import push_preferences as prefs
from services import holiday_panel

APP = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
def sender(tmp_path, monkeypatch):
    cfg = types.SimpleNamespace(PUSH_ENABLED=True, DB_PATH=str(tmp_path / "push.db"),
                                WEB_USERNAME="operator", WEB_PUBLIC_PREFIX="/panel")
    monkeypatch.setitem(sys.modules, "config", cfg)
    if sys.platform == "win32":
        monkeypatch.setitem(sys.modules, "fcntl", types.SimpleNamespace())
    spec = importlib.util.spec_from_file_location("sender540", APP / "push_service.py")
    push = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(push)
    db = cfg.DB_PATH
    with sqlite3.connect(db) as c:
        c.executescript("""
        CREATE TABLE panel_push_preferences(username TEXT PRIMARY KEY, preferences TEXT NOT NULL);
        CREATE TABLE panel_push_subscriptions(id INTEGER PRIMARY KEY, username TEXT, endpoint TEXT,
            p256dh TEXT,auth TEXT,enabled INTEGER, vapid_public_key TEXT, updated_at TEXT,
            last_success_at TEXT, last_error TEXT);
        CREATE TABLE panel_push_logs(id INTEGER PRIMARY KEY, username TEXT,level TEXT,event TEXT,
            message TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO panel_push_subscriptions VALUES (1,'operator','a','key','auth',1,'k',NULL,NULL,NULL);
        INSERT INTO panel_push_subscriptions VALUES (2,'another','b','key','auth',1,'k',NULL,NULL,NULL);
        """)
    sent = []
    push.database_adapter = types.SimpleNamespace(connect=sqlite3.connect)
    push.public_key = lambda: "k"
    def deliver(endpoint, point, auth, payload, urgency):
        sent.append((endpoint, json.loads(payload)))
        return True, 201, ""
    push._send_push = deliver
    return push, sent, db


@pytest.mark.parametrize("event", prefs.EVENTS)
def test_individual_topic_and_privacy(sender, event):
    push, sent, db = sender
    data = prefs.DEFAULTS.copy()
    assert push.preferences(db, "operator") == data
    data[event] = False
    push.preferences(db, "operator", data)
    assert push.notify_panel(db, "operator", "private", "sensitive", tag=event)["sent"] == 0
    assert sent == []
    data[event] = True
    push.preferences(db, "operator", data)
    push.publish_event(event, "sensitive")
    assert len(sent) == 1 and sent[0][0] == "a"
    assert sent[0][1]["url"] == "/panel" + prefs.EVENTS[event][2]
    assert sent[0][1]["body"] == prefs.EVENTS[event][3]
    assert push.preferences(db, "another") == prefs.DEFAULTS
    data["private"] = False
    push.preferences(db, "operator", data)
    push.publish_event(event, "visible")
    assert sent[-1][1]["body"] == "visible"
    push.config.PUSH_ENABLED = False
    push.publish_event(event)
    assert len(sent) == 2


@pytest.mark.parametrize("data", [None, [], {"private": True}, {**prefs.DEFAULTS, "private": "false"},
                                  {**prefs.DEFAULTS, "private": 1}, {**prefs.DEFAULTS, "user": "x"}])
def test_invalid_preferences(data):
    with pytest.raises(ValueError):
        prefs.validate(data)


def test_legacy_push_choices_and_distinct_holiday_notices(sender):
    push, sent, db = sender
    before = {key: False for key in prefs.DEFAULTS if key != "holiday-win"}
    before["private"] = True
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO panel_push_preferences VALUES (?, ?)", ("operator", json.dumps(before)))
    assert push.preferences(db, "operator") == {**before, "holiday-win": True}
    for text in ("Player wins a day", "Another VIP winner"):
        push.publish_event("holiday-win", text)
    assert len(sent) == 2 and all(target == "a" for target, _ in sent)
    assert len({msg["tag"] for _, msg in sent}) == 2
    for _, msg in sent:
        assert msg["tag"].startswith("holiday-win-")
        assert msg["body"] == prefs.EVENTS["holiday-win"][3]
        assert msg["url"] == "/panel/logs/holiday"


def test_failed_provider_does_not_log_secrets(sender):
    push, _, db = sender
    push._send_push = lambda *a: (False, 503, "sensitive endpoint")
    assert push.notify_panel(db, "operator", "x", "y")["failed"] == 1
    assert "sensitive" not in str(push.panel_logs(db))
    push._send_push = lambda *a: (False, 410, "gone")
    assert push.notify_panel(db, "operator", "x", "y")["removed"] == 1
    assert push.active_subscription_count(db, "operator") == 0
    assert push.active_subscription_count(db, "another") == 1


def test_season_activity_is_attributed_to_player():
    assert not holiday_panel.enabled("off", date(2026, 12, 31))
    assert holiday_panel.enabled("auto", date(2027, 1, 10))
    assert not holiday_panel.enabled("auto", date(2027, 1, 11))
    with sqlite3.connect(":memory:") as c:
        c.row_factory = sqlite3.Row
        c.executescript("""
        CREATE TABLE users(tg_id INTEGER,username TEXT,display_name TEXT);
        INSERT INTO users VALUES (1,'<script>',NULL),(2,'Family',NULL);
        CREATE TABLE holiday_plays(player_id INTEGER,owner_id INTEGER,play_date TEXT,guess INT,
            drawn INT,state TEXT,created_at TEXT,attempt_no INTEGER DEFAULT 1);
        INSERT INTO holiday_plays VALUES
        (1,2,'2026-12-17',5,5,'won','',1),(1,2,'2026-12-18',6,6,'pending','',1),
        (2,2,'2026-12-18',5,5,'vip','',1),(2,2,'2026-12-19',8,7,'lost','',1);
        """)
        everyone = holiday_panel.render(c, str)
        assert "<script>" not in everyone and "&lt;script&gt;" in everyone
        assert "Дней начислено <b>1</b>" in everyone and "VIP · угадал" in everyone
        player = holiday_panel.render(c, str, 1, profile=True)
        assert "Попыток <b>2</b>" in player and "Ожидает начисления" in player
        assert "Family" in player and "VIP" not in player
