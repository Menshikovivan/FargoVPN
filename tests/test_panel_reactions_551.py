"""Offline checks for authenticated Telegram reactions and journal consistency."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from test_panel_settings_551 import APP, PREFIX, load_panel, panel_client


def load_reactions():
    spec = importlib.util.spec_from_file_location("panel_reactions", APP / "services/panel_reactions.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reactions = load_reactions()
OK = httpx.Response(200, json={"ok": True, "result": True})
META = {"telegram_message_id": 88, "media": {"file_id": "local-file", "kind": "photo"},
        "panel_bot_reaction": "👍", "other": ["Проверка", 1, None]}


def database():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE user_events(id INTEGER PRIMARY KEY, created_at, tg_id, username, direction,
          event_type, text, actor, success, metadata, message_kind, delivery_status, delivery_error,
          telegram_update_id, telegram_chat_id, telegram_message_id);
        CREATE TABLE users(tg_id, username, display_name, notes, telegram_available,
          telegram_unavailable_at, telegram_unavailable_reason);
        CREATE TABLE telegram_update_dedup(update_id, lease_until);
        CREATE TABLE user_message_state(tg_id PRIMARY KEY, last_read_event_id, last_incoming_event_id,
          unread_count, last_message_at, last_message_text);
    """)
    return db


@pytest.fixture
def journal():
    db = database()
    with db:
        db.execute("""INSERT INTO user_events(id,tg_id,direction,event_type,success,metadata,
                      message_kind,telegram_chat_id,telegram_message_id)
                      VALUES(7,42,'in','telegram_photo',1,?,'message',42,88)""", (json.dumps(META),))
    with patch.object(reactions.httpx, "post", return_value=OK) as telegram:
        yield db, telegram
    db.close()


def metadata(db):
    return json.loads(db.execute("SELECT metadata FROM user_events").fetchone()[0])


def change(db, emoji="🔥", user=42):
    return reactions.change(lambda: db, "test-only", user, 7, emoji)


def test_replace_repeat_remove_and_restore_preserve_metadata(journal):
    db, telegram = journal
    for emoji in ("🔥", "🔥", "", "", "❤"):
        assert change(db, emoji) == emoji
        expected = META.copy()
        expected.pop("panel_bot_reaction")
        if emoji:
            expected["panel_bot_reaction"] = emoji
        assert metadata(db) == expected
        url, = telegram.call_args.args
        assert url == "https://api.telegram.org/bottest-only/setMessageReaction"
        assert telegram.call_args.kwargs["json"] == {
            "chat_id": 42, "message_id": 88,
            "reaction": [{"type": "emoji", "emoji": emoji}] if emoji else []}


@pytest.mark.parametrize(("reply", "status"), [
    (httpx.ReadTimeout("local timeout"), 502),
    (httpx.Response(200, json={"ok": True, "result": False}), 502),
    (httpx.Response(400, json={"ok": False}), 502),
    (httpx.Response(429, json={"ok": False}), 429),
    (httpx.Response(200, text="invalid JSON"), 502),
])
def test_unconfirmed_reaction_keeps_previous_selection(journal, reply, status):
    db, telegram = journal
    telegram.side_effect = [reply]
    before = db.total_changes
    with pytest.raises(reactions.ReactionError) as error:
        change(db, "")
    assert error.value.status == status
    assert db.total_changes == before and metadata(db) == META
    telegram.assert_called_once()


@pytest.mark.parametrize(("assignment", "user", "emoji", "status"), [
    ("telegram_chat_id=43", 42, "🔥", 409),
    ("telegram_chat_id=-42", 42, "🔥", 409),
    ("telegram_message_id=NULL", 42, "🔥", 409),
    ("event_type='telegram_callback'", 42, "🔥", 409),
    ("message_kind='service'", 42, "🔥", 409),
    ("direction='out'", 42, "🔥", 409),
    ("success=0", 42, "🔥", 409),
    ("metadata='broken'", 42, "🔥", 409),
    (None, 43, "🔥", 404),
    (None, 42, "unsupported", 400),
])
def test_invalid_target_or_emoji_never_contacts_telegram(journal, assignment, user, emoji, status):
    db, telegram = journal
    if assignment:
        with db:
            db.execute("UPDATE user_events SET " + assignment)
    before = db.total_changes
    with pytest.raises(reactions.ReactionError) as error:
        change(db, emoji, user)
    assert error.value.status == status and db.total_changes == before
    telegram.assert_not_called()


def test_double_click_while_in_flight_has_one_telegram_call(journal):
    db, telegram = journal

    def during_request(*args, **kwargs):
        assert not db.in_transaction
        with pytest.raises(reactions.ReactionError) as error:
            change(db, "")
        assert error.value.status == 409
        return OK

    telegram.side_effect = during_request
    assert change(db) == "🔥"
    telegram.assert_called_once()
    assert metadata(db)["panel_bot_reaction"] == "🔥"


def test_concurrent_metadata_write_cannot_be_lost(journal):
    db, telegram = journal
    newer = dict(META, other="Обновлено во время запроса")

    def during_request(*args, **kwargs):
        with db:
            db.execute("UPDATE user_events SET metadata=?", (json.dumps(newer),))
        return OK

    telegram.side_effect = during_request
    assert change(db) == "🔥"
    assert metadata(db) == dict(newer, panel_bot_reaction="🔥")


def test_edited_message_updates_both_versions_but_not_callback_or_another_chat(journal):
    db, telegram = journal
    edited = {"telegram_message_id": 88, "media": {"file_id": "edited", "kind": "video"}}
    with db:
        db.executemany("""INSERT INTO user_events(id,tg_id,direction,event_type,success,metadata,
                          message_kind,telegram_chat_id,telegram_message_id)
                          VALUES(?,?,'in',?,1,?,'message',?,88)""", [
            (8, 42, "telegram_video", json.dumps(edited), 42),
            (9, 42, "telegram_callback", "{}", 42),
            (10, 43, "telegram_photo", "{}", 43),
        ])
    assert reactions.change(lambda: db, "test-only", 42, 8, "🔥") == "🔥"
    telegram.assert_called_once()
    rows = [json.loads(row[0]) for row in db.execute("SELECT metadata FROM user_events ORDER BY id")]
    assert rows == [dict(META, panel_bot_reaction="🔥"), dict(edited, panel_bot_reaction="🔥"), {}, {}]
    with db:
        db.execute("""CREATE TRIGGER block_one_version BEFORE UPDATE ON user_events
                      WHEN OLD.id = 8 BEGIN SELECT RAISE(IGNORE); END""")
    with pytest.raises(reactions.ReactionError) as error:
        change(db, "")
    assert error.value.status == 409
    assert rows == [json.loads(row[0]) for row in db.execute("SELECT metadata FROM user_events ORDER BY id")]


def test_reaction_api_with_incoming_journal_record(tmp_path):
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def check_api():
    web = load_panel(PREFIX)
    from services.telegram_events import incoming_message_event_payload

    db = database()
    web.database = lambda: db
    web.user_events._connect = lambda *args: db
    web.config.BOT_TOKEN = "test-only"
    message = SimpleNamespace(message_id=88, caption="Тест", photo=[SimpleNamespace(file_id="local-file")])
    event_type, text, meta = incoming_message_event_payload(message)
    event_id = web.user_events.record_event(
        42, direction="in", event_type=event_type, text=text, metadata=meta,
        telegram_update_id=32, telegram_chat_id=42, telegram_message_id=message.message_id)
    endpoint = PREFIX + f"/api/users/42/events/{event_id}/reaction"
    client = panel_client(web)
    csrf = {"X-CSRF-Token": "fixture"}
    with patch.object(httpx, "post", return_value=OK) as telegram:
        guest = panel_client(web)
        guest.cookies.clear()
        assert guest.post(endpoint, data={"emoji": "🔥"}, headers=csrf).status_code == 401
        assert client.post(endpoint, data={"emoji": "🔥"}).status_code == 403
        assert client.post(endpoint, data={"emoji": "🔥"}, headers={"X-CSRF-Token": "bad"}).status_code == 403
        for data in ({}, {"emoji": ["🔥", "👍"]}, {"emoji": "unknown"}):
            assert client.post(endpoint, data=data, headers=csrf).status_code == 400
        telegram.assert_not_called()
        for emoji in ("🔥", "🙏", ""):
            response = client.post(endpoint, data={"emoji": emoji}, headers=csrf)
            assert response.status_code == 200 and response.json() == {"ok": True, "reaction": emoji}
            event = web.user_events.all_events(tg_id=42)[0]
            assert event["metadata"]["media"] == meta["media"]
            public = web.event_for_web(event, 42)
            assert public["bot_reaction"] == emoji and "file_id" not in public["metadata"]["media"]
            if emoji == "🔥":
                message.edit_date = 1
                message.caption = "После правки"
                typ, body, edited = incoming_message_event_payload(message)
                next_id = web.user_events.record_event(
                    42, direction="in", event_type=typ, text=body, metadata=edited,
                    telegram_update_id=33, telegram_chat_id=42, telegram_message_id=message.message_id)
                assert web.event_for_web(web.user_events.get_event(42, next_id), 42)["bot_reaction"] == emoji
        assert telegram.call_count == 3
        assert all(web.event_for_web(e, 42)["bot_reaction"] == ""
                   for e in web.user_events.all_events(tg_id=42))
        for broken in ('{"media":{"file_id":"internal"', '["internal"]'):
            db.execute("UPDATE user_events SET metadata=? WHERE id=?", (broken, event_id))
            malformed = web.event_for_web(web.user_events.get_event(42, event_id), 42)
            assert "internal" not in repr(malformed["metadata"]) and malformed["bot_reaction"] is None
            assert client.post(endpoint, data={"emoji": "🔥"}, headers=csrf).status_code == 409
        assert telegram.call_count == 3
    db.close()


if __name__ == "__main__":
    check_api()
