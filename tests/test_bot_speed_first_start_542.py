"""First /start must show speed while another task refreshes the 3x-ui list.

Run next to test_pay01_handler.py or put the application's tests on PYTHONPATH.
The shared fixture disables external connections, migrations and Telegram I/O.
"""
import asyncio
from datetime import datetime, timezone
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_bot_speed_540 import report
from test_pay01_handler import MemoryDB, app


@pytest.mark.parametrize("actor", [1, 2], ids=["owner", "family"])
@pytest.mark.parametrize("expiry", [4_000_000_000_000, 0], ids=["paid", "vip"])
def test_first_start_during_snapshot_refresh(app, monkeypatch, actor, expiry):
    main, run = app
    api = main.bot_speed.xui_api
    con = sqlite3.connect(":memory:", check_same_thread=False, factory=MemoryDB)
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE users(tg_id INTEGER PRIMARY KEY, username, display_name, email,
            uuid, sub_id, expiry_time, registration_status, enable);
        CREATE TABLE telegram_profile_links(telegram_id INTEGER PRIMARY KEY, profile_tg_id INTEGER);
        INSERT INTO users VALUES (1,'demo','Demo','demo','demo-key','demo-sub',0,'active',1),
                                 (2,'demo','Demo',NULL,NULL,NULL,0,'active',1);
        INSERT INTO telegram_profile_links VALUES (2,1);
    """)
    con.execute("UPDATE users SET expiry_time=? WHERE tg_id=1", (expiry,))
    con.commit()
    monkeypatch.setattr(main.database_adapter, "connect", lambda *a, **k: con)
    monkeypatch.setattr(main.subscriptions, "get_user_by_tg_id", lambda tg, *_: main.db_get_user(tg))
    # This fixture has a complete, stable identity. Skip the PostgreSQL write boundary.
    monkeypatch.setattr(main.subscriptions, "_upsert_user", lambda tg, *a, **k: main.db_get_user(tg))
    monkeypatch.setattr(api, "_reserve_snapshot_generation", lambda *_: 1)
    monkeypatch.setattr(api, "_CACHE", {})
    monkeypatch.setattr(main, "_IDENTITY_REFRESHED_AT", {actor: -main.IDENTITY_REFRESH_SECONDS})
    monkeypatch.setattr(main, "new_year_greeting", lambda: False)
    monkeypatch.setattr(main, "get_personal_cabinet_url", lambda *_: "")
    monkeypatch.setattr(main.registration_access, "registration_state_sync",
                        lambda *_: SimpleNamespace(status=main.registration_access.ACTIVE))
    monkeypatch.setattr(main, "ensure_referral_code", lambda *_: None)
    monkeypatch.setattr(main, "_schedule_event_record", lambda *a, **k: None)
    monkeypatch.setattr(main, "_schedule_panel_push", lambda *a, **k: None)
    sent = AsyncMock()
    monkeypatch.setattr(main.Message, "answer", sent)

    entered, release = threading.Event(), threading.Event()
    raw = dict(email="demo", uuid="demo-key", subId="demo-sub", tgId=1,
               enable=True, expiryTime=expiry)

    def request(method, path, *args, **kwargs):
        if path == "panel/api/clients/list":
            entered.set()
            if not release.wait(5):
                raise TimeoutError("The menu waited for the blocked full client list")
            return {"success": True, "obj": [raw]}
        if path in {"panel/api/clients/get/tgId/1", "panel/api/clients/get/demo"}:
            return {"success": True, "obj": raw}
        return {"success": True, "obj": []}

    monkeypatch.setattr(api, "request_json_sync", request)
    msg = main.Message(
        message_id=55, date=datetime.now(timezone.utc), chat=dict(id=actor, type="private"),
        from_user=dict(id=actor, is_bot=False, first_name="Demo", username="demo"), text="/start",
    )
    state = AsyncMock()

    def speed_count():
        sent.assert_awaited_once()
        keyboard = sent.await_args.kwargs["reply_markup"].inline_keyboard
        return sum(b.callback_data == "menu:speed" for row in keyboard for b in row)

    async def handler(event, data):
        # The real EventJournalMiddleware spawned the background identity refresh.
        # Let it take the snapshot lock before the command can query 3x-ui.
        assert await asyncio.to_thread(entered.wait, 5)
        await main.cmd_start(event, state)

    async def scenario():
        try:
            await main.EventJournalMiddleware()(handler, msg, {})
            first = speed_count()
        finally:
            release.set()
            if main._background_identity_tasks:
                await asyncio.gather(*main._background_identity_tasks)
        sent.reset_mock()
        await main.cmd_start(msg, state)
        return first, speed_count()

    try:
        assert run(scenario()) == (1, 1)
    finally:
        sqlite3.Connection.close(con)


@pytest.mark.parametrize("snapshot", [None, {}, {"stale": True}, {"expiry_snapshot_stale": True}])
def test_unavailable_list_requires_one_verified_owner_lookup(report, snapshot):
    report.main.get_client_from_panel.return_value = snapshot
    assert len(report.menu(actor=2)) == 1
    report.lookup.assert_called_once_with("demo")
    report.reader.assert_not_called()


@pytest.mark.parametrize("change", [
    {"enable": False}, {"expiry_time": 1}, {"expiry_time": -100}, {"expiry_time": None},
    {"tg_id": 8}, {"uuid": "different"}, {"sub_id": "different"}, {"stale": True},
])
def test_old_list_cannot_override_refused_owner_card(report, change):
    report.main.get_client_from_panel.return_value = {**report.local, "expiry_snapshot_stale": True}
    report.remote.update(change)
    assert not report.menu(actor=2)
    report.lookup.assert_called_once_with("demo")
    report.reader.assert_not_called()


def test_timeout_and_unlinked_member_during_first_menu(report):
    report.main.get_client_from_panel.return_value = None
    report.lookup.side_effect = TimeoutError("offline")
    assert not report.menu(actor=2)

    def unlink(_):
        report.con.execute("DELETE FROM telegram_profile_links WHERE telegram_id=2")
        return {"client": {"enable": True}, "normalized": report.remote}

    report.lookup.side_effect = unlink
    assert not report.menu(actor=2)
    assert report.lookup.call_count == 2
    report.reader.assert_not_called()
