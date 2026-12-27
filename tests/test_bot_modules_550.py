"""Offline checks for the bot's 5.5 module boundaries and worker lifecycle."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_pay01_handler import OWNER, app, case, receipt  # noqa: F401  isolated bot fixtures


def test_reexports_and_connection_guide(app):
    main, _ = app
    import bot_connection_menu
    import bot_notifications
    import bot_payments
    import bot_profiles
    import bot_telegram

    assert main.payment_review is bot_payments.payment_review
    assert main.get_client_from_panel is bot_profiles.get_client_from_panel
    assert main.get_messages_panel_url is bot_notifications.get_messages_panel_url
    assert main.TelegramUpdateIdempotencyMiddleware is bot_telegram.TelegramUpdateIdempotencyMiddleware
    assert main.get_faq_menu is bot_connection_menu.get_faq_menu
    buttons = main.get_faq_menu().inline_keyboard
    assert [[b.callback_data for b in row] for row in buttons] == [
        ["connect:ios", "connect:android"], ["faq:troubleshoot"], ["menu:home"]
    ]


def test_profile_lookup_closes_connection_on_error(app, monkeypatch):
    main, _ = app
    conn = Mock()
    conn.cursor.return_value.execute.side_effect = RuntimeError("offline")
    monkeypatch.setattr(main.database_adapter, "connect", Mock(return_value=conn))
    with pytest.raises(RuntimeError, match="offline"):
        main.db_get_user(101)
    conn.close.assert_called_once_with()


@pytest.mark.parametrize("outcome", ["new", "duplicate", "failure"])
def test_claim_before_handler_and_release_on_failure(app, monkeypatch, outcome):
    main, run = app
    event = SimpleNamespace(update_id=400, message=SimpleNamespace(
        chat=SimpleNamespace(id=101), message_id=8
    ))
    claimed = Mock(return_value=outcome != "duplicate")
    processed, released = Mock(), Mock()
    monkeypatch.setattr(main.user_events, "claim_telegram_update", claimed)
    monkeypatch.setattr(main.user_events, "mark_telegram_update_processed", processed)
    monkeypatch.setattr(main.user_events, "release_telegram_update", released)
    handle = AsyncMock(return_value="ok")
    data = {}
    dispatch = main.TelegramUpdateIdempotencyMiddleware()
    if outcome == "failure":
        handle.side_effect = ValueError("payment failed")
        with pytest.raises(ValueError, match="payment failed"):
            run(dispatch(handle, event, data))
        released.assert_called_once_with(400, main.config.DB_PATH)
        processed.assert_not_called()
    elif outcome == "duplicate":
        assert run(dispatch(handle, event, data)) is None
        handle.assert_not_awaited()
        processed.assert_not_called()
        released.assert_not_called()
    else:
        assert run(dispatch(handle, event, data)) == "ok"
        handle.assert_awaited_once_with(event, data)
        assert data["telegram_message_id"] == 8
        processed.assert_called_once_with(400, main.config.DB_PATH)
        released.assert_not_called()
    assert claimed.call_args.kwargs["message_id"] == 8


@pytest.fixture
def reminder(app, tmp_path, monkeypatch):
    main, run = app
    import bot_notifications as reminders
    path = tmp_path / "state.json"
    monkeypatch.setattr(reminders, "UNREAD_NOTIFICATION_STATE_PATH", path)
    read = Mock(wraps=reminders._read_unread_notification_state)
    monkeypatch.setattr(reminders, "_read_unread_notification_state", read)
    monkeypatch.setattr(reminders, "time", SimpleNamespace(time=Mock(return_value=1000.0)))
    monkeypatch.setattr(reminders, "get_messages_notification_markup", lambda: None)
    summary = Mock(return_value=dict(total=1, users=1, items=[
        dict(tg_id=101, count=1, last_event_id=7, preview="test")
    ]))
    monkeypatch.setattr(main.user_events, "unread_messages_summary", summary)
    bot = AsyncMock()
    return SimpleNamespace(
        send=bot.send_message, read=read, summary=summary, state=path, module=reminders,
        poll=lambda: run(reminders.check_unread_messages(bot)),
    )


def test_reminder_uses_one_read_per_poll_preserves_cooldown_and_resets(reminder):
    r = reminder
    r.state.write_text('{"last_sent_at":"invalid","version":2}', encoding="utf-8")
    r.poll()
    r.send.assert_awaited_once()
    assert r.send.await_args.args[0] == r.module.config.ADMIN_IDS[0]
    state = json.loads(r.state.read_text(encoding="utf-8"))
    assert state["version"] == 2 and state["fingerprint"] and state["last_sent_at"] == 1000
    assert r.read.call_count == 1
    r.poll()
    assert r.summary.call_count == 1 and r.read.call_count == 2
    r.module.time.time.return_value += 61
    r.poll()
    assert r.summary.call_count == 2 and r.read.call_count == 3
    r.send.assert_awaited_once()
    r.summary.return_value = {"total": 0}
    r.poll()
    state = json.loads(r.state.read_text(encoding="utf-8"))
    assert not state["fingerprint"] and state["version"] == 2 and state["last_sent_at"] == 1000
    assert r.read.call_count == 4


def test_disabled_and_unsent_reminders_do_not_mark_delivery(reminder, monkeypatch):
    r = reminder
    monkeypatch.setattr(r.module.config, "UNREAD_ADMIN_NOTIFICATION_ENABLED", False, raising=False)
    r.poll()
    r.read.assert_not_called()
    r.summary.assert_not_called()
    monkeypatch.setattr(r.module.config, "UNREAD_ADMIN_NOTIFICATION_ENABLED", True)
    r.send.side_effect = RuntimeError("offline")
    r.poll()
    assert not r.state.exists()
    r.send.side_effect = None
    r.poll()
    assert r.state.is_file() and r.send.await_count == 2


@pytest.fixture
def startup(app, monkeypatch):
    main, run = app
    monkeypatch.setattr(main.config, "BOT_TOKEN", "placeholder")
    monkeypatch.setattr(main, "new_year_greeting", lambda: False)
    monkeypatch.setattr(main, "JournalBot", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(main, "get_all_inbound_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(main, "sync_panel_to_db", AsyncMock())
    monkeypatch.setattr(main.user_events, "prune_events", Mock())
    monkeypatch.setattr(main.user_events, "prune_telegram_update_dedup", Mock())
    monkeypatch.setattr(main.message_journal, "shutdown", AsyncMock())
    monkeypatch.setattr(main.dp, "start_polling", AsyncMock())

    return app


def test_shutdown_awaits_periodic_tasks(startup):
    main, run = startup

    async def simulate():
        before = asyncio.all_tasks()
        await main.main()
        remaining = asyncio.all_tasks() - before
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)
        assert not remaining
    run(simulate())


def test_restart_preserves_pending_telegram_updates_for_polling(startup):
    main, run = startup

    async def started(bot):
        bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
    main.dp.start_polling.side_effect = started
    run(main.main())
    main.dp.start_polling.assert_awaited_once_with(main.bot)


@pytest.fixture
def dedup_db(case, monkeypatch):
    main = case.app
    case.db.executescript("""
        CREATE TABLE user_events(id, delivery_status);
        CREATE TABLE user_message_state(tg_id);
        CREATE TABLE telegram_update_dedup(
            update_id INTEGER PRIMARY KEY, chat_id, message_id, update_type, status,
            first_seen_at, processed_at, lease_until
        );
        CREATE UNIQUE INDEX uq_telegram_update_message
          ON telegram_update_dedup(chat_id, message_id, update_type)
          WHERE chat_id IS NOT NULL AND message_id IS NOT NULL AND update_type<>'';
    """)
    monkeypatch.setattr(main.user_events, "_SCHEMA_READY", set())


def test_ordinary_photo_replayed_during_restart_stays_in_chat_once(case, dedup_db, monkeypatch):
    from aiogram.types import Message

    main = case.app
    for name in ("_schedule_event_record", "_schedule_identity_refresh", "_schedule_legacy_keyboard_cleanup"):
        monkeypatch.setattr(main, name, Mock())
    msg = Message(
        message_id=90, chat={"type": "private", "id": OWNER}, date=1,
        from_user={"id": OWNER, "is_bot": False, "first_name": "QA"},
        caption="Скриншот для поддержки",
        photo=[{"file_id": "image", "file_unique_id": "unique", "width": 10, "height": 20}],
    )
    state = AsyncMock()
    state.get_state.return_value = None

    async def dispatch(event, data):
        return await main.dp.message.trigger(event.message, state=state, raw_state=None,
                                             event_router=main.dp, **data)

    async def journal(event, data):
        return await main.EventJournalMiddleware()(dispatch, event, data)

    for update_id in (400, 400, 401):
        event = SimpleNamespace(update_id=update_id, message=msg)
        case.run(main.TelegramUpdateIdempotencyMiddleware()(journal, event, {"bot": main.bot}))
    main._schedule_event_record.assert_called_once()
    row = main._schedule_event_record.call_args.kwargs
    assert row["event_type"] == "telegram_photo" and row["text"] == msg.caption
    assert row["metadata"]["media"]["file_id"] == "image"
    assert row["telegram_message_id"] == msg.message_id
    main._schedule_panel_push.assert_called_once()
    main.download_telegram_file.assert_not_called()
    assert not case.grants and case.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0


def test_receipt_queued_during_restart_is_credited_once(case, dedup_db):
    """A reply to current payment instructions survives a restart and replay."""
    main = case.app
    msg = SimpleNamespace(
        message_id=90, chat=SimpleNamespace(type="private", id=OWNER),
        from_user=SimpleNamespace(id=OWNER, username="qa", full_name="QA"),
        answer=AsyncMock(), photo=[SimpleNamespace(file_id="image")], document=None,
    )
    case.run(main.start_purchase(msg, AsyncMock()))
    msg.reply_to_message = SimpleNamespace(reply_markup=msg.answer.await_args.kwargs["reply_markup"])
    main.download_telegram_file.return_value = (receipt().encode(), "image/png", "test.png")
    state = AsyncMock()
    state.get_state.return_value = None
    handled = []

    async def receive(event, data):
        handled.append(event.update_id)
        match = await main.ActivePurchaseReceiptFilter()(event.message, state)
        assert match and match["purchase_data"]
        await main.process_receipt_photo(event.message, state, match["purchase_data"])

    for update_id in (400, 400, 401):
        event = SimpleNamespace(update_id=update_id, message=msg)
        case.run(main.TelegramUpdateIdempotencyMiddleware()(receive, event, {}))
    assert handled == [400]
    assert case.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1
    assert case.payment()["auto_approved"] == 1
    assert case.grants == [(OWNER, 30)]
    main.download_telegram_file.assert_called_once()
    main.bot.send_photo.assert_awaited_once()
