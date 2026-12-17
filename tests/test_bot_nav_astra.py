"""Offline checks for the actual aiogram menus and admin form routing."""
import ast
import asyncio
import html
import re
import secrets
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

aiogram = pytest.importorskip("aiogram")
from aiogram import Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import KeyboardButton, KeyboardButtonRequestUsers, ReplyKeyboardMarkup, ReplyKeyboardRemove
from aiogram.utils.keyboard import InlineKeyboardBuilder


@pytest.fixture
def bot_nav():
    # Keep Telegram and the project DB offline. Use the same handler ordering as main.py.
    names = {
        "FSMStates", "get_user_menu", "get_admin_menu", "home_text", "admin_menu_text",
        "new_year_greeting", "new_year_garland", "invitation_text", "get_user_menu_async",
        "prompt_admin_grant", "prompt_admin_broadcast", "leave_admin_form", "clear_admin_form", "cmd_admin_kb",
        "cancel_admin_input", "unknown_admin_command", "broad_proc", "manual_grant_process",
        "manual_grant_start", "broad_start", "crm_main", "cmd_sync_button",
        "admin_subscriptions_report", "dynamic_admin_menu", "prepare_broadcast",
    }
    source = (Path(__file__).parents[1] / "app/main.py").read_text(encoding="utf-8")
    tree = ast.parse("from __future__ import annotations\n")
    tree.body += [n for n in ast.parse(source).body if getattr(n, "name", "") in names]
    config = NS(ADMIN_IDS=[7, 9], DB_PATH="unused", SERVICE_NAME="A&B", BOT_COMMUNITY_URL="https://example.org/news")
    env = dict(globals(), dp=Dispatcher(), config=config, SUBSCRIPTION_DAYS=30,
               now_local=Mock(return_value=datetime(2026, 12, 24)), ensure_referral_code=lambda _: "0000",
               _broadcast_claim_lock=asyncio.Lock(),
               message_journal=NS(service_message=nullcontext, suppress=nullcontext),
               broadcast_manager=NS(start_broadcast=Mock(return_value={"job_id":"sample","status":{"total":2}})),
               logger=Mock(),
               user_events=NS(safe_record_event=Mock()),
               bot=NS(send_message=AsyncMock(), send_photo=AsyncMock(), send_video=AsyncMock(), send_document=AsyncMock()),
               MANUAL_USER_REQUEST_ID=2704, get_messages_panel_url=lambda: "https://example.org/messages",
               get_personal_cabinet_url=lambda *_: "https://example.org/home",
               has_subscription=lambda u: bool(u), has_active_subscription=lambda u: bool(u),
               safe_callback_answer=AsyncMock(return_value=True), send_crm_list=AsyncMock(), run_admin_sync=AsyncMock(),
               send_subscription_report=AsyncMock())
    exec(compile(tree, "main.py", "exec"), env)
    return NS(**{k: v for k, v in env.items() if not k.startswith("_")})


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("news", [True, False])
def test_user_controls(bot_nav, admin, active, news):
    if not news:
        bot_nav.config.BOT_COMMUNITY_URL = ""
    rows = bot_nav.get_user_menu(7 if admin else 8, {"active": True} if active else None).inline_keyboard
    assert len(rows) <= 6 and all(1 <= len(row) <= 2 for row in rows)
    assert len(rows[0]) == (2 if active else 1)
    buttons = [b for row in rows for b in row]
    actions = [b.callback_data for b in buttons]
    assert actions[:2] == (["menu:stats", "menu:buy"] if active else ["menu:buy", "menu:stats"])
    assert ("menu:devices" in actions) == active
    assert ("menu:admin" in actions) == admin
    assert all(bool(b.callback_data) != bool(b.url) for b in buttons)
    assert sum(b.style == "primary" for b in buttons) == 1
    if news:
        assert len(rows[-1]) == 1 and rows[-1][0].url == bot_nav.config.BOT_COMMUNITY_URL
    assert "A&amp;B" in bot_nav.home_text()


@pytest.mark.parametrize("text", ["/admin", "/cancel", "❌ Отмена рассылки", "✖ Отменить выдачу",
                                  "👥 Управление", "🔄 Синхронизация", "Подписки и уведомления", "/unknown"])
@pytest.mark.parametrize("mode", ["wait_for_broadcast_msg", "confirm_broadcast", "wait_for_manual_username"])
def test_admin_text_never_enters_delivery_or_grant(bot_nav, text, mode):
    msg = Mock(spec=aiogram.types.Message, from_user=NS(id=7), text=text, answer=AsyncMock())
    state = NS(clear=AsyncMock(), get_state=AsyncMock(return_value=getattr(bot_nav.FSMStates, mode).state))
    asyncio.run(bot_nav.dp.message.trigger(msg, bot=Mock(), event_router=bot_nav.dp, state=state, raw_state=getattr(bot_nav.FSMStates, mode).state))
    state.clear.assert_awaited_once()


@pytest.mark.parametrize("key", ["admin:users", "admin:subscriptions", "admin:sync"])
def test_callback_disarms_broadcast(bot_nav, key):
    msg = NS(answer=AsyncMock())
    event = NS(from_user=NS(id=7), data=key, message=msg)
    state = NS(clear=AsyncMock())
    asyncio.run(bot_nav.dp.callback_query.trigger(event, bot=Mock(), event_router=bot_nav.dp, state=state, raw_state=bot_nav.FSMStates.wait_for_broadcast_msg.state))
    state.clear.assert_awaited_once()
    bot_nav.safe_callback_answer.assert_awaited_once()


def test_denied_and_stale_cancel(bot_nav):
    state = NS(clear=AsyncMock(), get_state=AsyncMock(return_value=bot_nav.FSMStates.wait_for_manual_username.state))
    event = NS(from_user=NS(id=8), data="admin:users", message=NS(answer=AsyncMock()))
    asyncio.run(bot_nav.dynamic_admin_menu(event, state))
    bot_nav.send_crm_list.assert_not_awaited()
    event.from_user.id, event.data = 7, "admin:cancel"
    asyncio.run(bot_nav.dynamic_admin_menu(event, state))
    state.clear.assert_not_awaited()

async def _draft(nav, state, kind="message", body="Важно <1> & тест"):
    actor = NS(id=7, username="unit")
    msg = Mock(spec=aiogram.types.Message, from_user=actor, chat=NS(id=7), reply=AsyncMock(),
               answer=AsyncMock(), photo=None, video=None, document=None,
               caption=body if kind != "message" else None, text=body if kind == "message" else None)
    if kind == "photo":
        msg.photo = [NS(file_id="thumb"), NS(file_id="full")]
    elif kind != "message":
        setattr(msg, kind, NS(file_id="full"))
    await nav.dp.message.trigger(msg, bot=Mock(), event_router=nav.dp, state=state, raw_state=await state.get_state())
    msg.reply.assert_awaited_once()
    preview = msg.reply.await_args
    assert "Черновик" in preview.args[0] and html.escape(body[:360]) in preview.args[0]
    buttons = preview.kwargs["reply_markup"].inline_keyboard[0]
    assert len(buttons) == 2 and all(len(b.callback_data.encode()) <= 64 for b in buttons)
    reply = NS(chat=msg.chat, message_id=30, edit_text=AsyncMock(), answer=AsyncMock())
    return [NS(data=b.callback_data, message=reply, from_user=actor) for b in buttons]


async def _tap(nav, state, event):
    await nav.dp.callback_query.trigger(event, bot=Mock(), event_router=nav.dp, state=state,
                                        raw_state=await state.get_state())


@pytest.mark.parametrize("kind", ["message", "photo", "document", "video"])
def test_broadcast_double_tap_queues_original_once(bot_nav, kind):
    async def run():
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, user_id=7, chat_id=7))
        await bot_nav.prompt_admin_broadcast(NS(answer=AsyncMock()), state)
        body = "🔥<&\">" * 90
        _, send = await _draft(bot_nav, state, kind, body)
        start = bot_nav.broadcast_manager.start_broadcast
        start.assert_not_called()
        # A deferred acknowledgement could overwrite the worker's final edit.
        start.side_effect = lambda **_: send.message.edit_text.assert_awaited_once()
        await asyncio.gather(_tap(bot_nav, state, send), _tap(bot_nav, state, send))
        assert await state.get_state() is None and not await state.get_data()
        start.assert_called_once_with(
            actor="admin:7", message=body, kind="text" if kind == "message" else kind,
            telegram_file_id="" if kind == "message" else "full", admin_chat_id=7, admin_message_id=30,
        )
        send.message.edit_text.assert_awaited_once()
        send.message.answer.assert_not_awaited()
        getattr(bot_nav.bot, "send_" + kind).assert_not_awaited()
        bot_nav.user_events.safe_record_event.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["preview", "queue"])
def test_broadcast_failed_launch_does_not_replay_confirmed_draft(bot_nav, stage):
    async def run():
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, user_id=7, chat_id=7))
        await bot_nav.prompt_admin_broadcast(NS(answer=AsyncMock()), state)
        _, send = await _draft(bot_nav, state)
        start = bot_nav.broadcast_manager.start_broadcast
        if stage == "queue":
            start.side_effect = RuntimeError("internal detail")
        else:
            send.message.edit_text.side_effect = [RuntimeError("internal detail"), None]
        await _tap(bot_nav, state, send)
        await _tap(bot_nav, state, send)
        assert start.call_count == (1 if stage == "queue" else 0)
        assert await state.get_state() is None and not await state.get_data()
        notice = send.message.edit_text.await_args.args[0]
        assert "проверьте статус" in notice and "internal detail" not in notice
        send.message.answer.assert_not_awaited()
        bot_nav.bot.send_message.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("reason", ["cancel", "replaced", "expired", "admin", "denied", "different_admin", "chat", "restart", "expired_callback"])
def test_broadcast_stale_confirmation_never_sends(bot_nav, reason):
    async def run():
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, user_id=7, chat_id=7))
        await bot_nav.prompt_admin_broadcast(NS(answer=AsyncMock()), state)
        cancel, send = await _draft(bot_nav, state)
        if reason == "cancel":
            await _tap(bot_nav, state, cancel)
            assert not await state.get_data()
        elif reason == "replaced":
            await _draft(bot_nav, state, body="Новый текст")
            await _tap(bot_nav, state, cancel)
            assert await state.get_state() == bot_nav.FSMStates.confirm_broadcast.state
        elif reason == "expired":
            data = await state.get_data()
            data["broadcast_draft"]["expires"] = time.monotonic() - 1
            await state.set_data(data)
        elif reason == "admin":
            command = Mock(spec=aiogram.types.Message, text="/admin", answer=AsyncMock(), from_user=send.from_user)
            await bot_nav.dp.message.trigger(command, bot=Mock(), event_router=bot_nav.dp,
                                             state=state, raw_state=await state.get_state())
        elif reason in {"denied", "different_admin"}:
            send.from_user = NS(id=8 if reason == "denied" else 9)
        elif reason == "chat":
            send.message.chat.id = 42
        elif reason == "expired_callback":
            bot_nav.safe_callback_answer.return_value = False
        elif reason == "restart":
            state = FSMContext(MemoryStorage(), state.key)
        await _tap(bot_nav, state, send)
        bot_nav.broadcast_manager.start_broadcast.assert_not_called()
        bot_nav.bot.send_message.assert_not_awaited()
        bot_nav.user_events.safe_record_event.assert_not_called()
    asyncio.run(run())


def test_legacy_cancel_does_not_consume_new_preview(bot_nav):
    async def run():
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, user_id=7, chat_id=7))
        prompt = NS(answer=AsyncMock(return_value=NS(message_id=321)))
        await bot_nav.prompt_admin_broadcast(prompt, state)
        event = NS(data="admin:cancel", from_user=NS(id=7),
                   message=NS(message_id=320, chat=NS(id=7), answer=AsyncMock()))
        await _tap(bot_nav, state, event)
        assert await state.get_state() == bot_nav.FSMStates.wait_for_broadcast_msg.state
        cancel, send = await _draft(bot_nav, state, body="🚀" * 360 + "<&>")
        event.message.message_id = 321
        await _tap(bot_nav, state, event)
        assert await state.get_state() == bot_nav.FSMStates.confirm_broadcast.state
        await _tap(bot_nav, state, cancel)
        await _tap(bot_nav, state, send)
        bot_nav.broadcast_manager.start_broadcast.assert_not_called()
    asyncio.run(run())

@pytest.mark.parametrize("when, expected", [
    ("2026-12-14T23:59:59", ""), ("2026-12-15T00:00:00", "С наступающим Новым годом!"),
    ("2026-12-31T23:59:59", "С наступающим Новым годом!"), ("2027-01-01T00:00:00", "С Новым годом!"),
    ("2027-01-10T23:59:59", "С Новым годом!"), ("2027-01-11T00:00:00", ""),
])
def test_new_year_boundaries_use_service_clock(bot_nav, when, expected):
    bot_nav.now_local.return_value = datetime.fromisoformat(when)
    assert bot_nav.new_year_greeting() == expected
    bot_nav.config.BOT_NEW_YEAR_THEME = "auto"
    assert bot_nav.new_year_greeting() == expected
    assert ("🎄" in bot_nav.home_text()) == bool(expected)
    assert ("🎄" in bot_nav.admin_menu_text()) == bool(expected)


@pytest.mark.parametrize("uid", [7, 8])
@pytest.mark.parametrize("active", [True, False])
def test_seasonal_menus_preserve_routes_and_permissions(bot_nav, uid, active):
    nav = bot_nav
    user = {"active": True} if active else None
    nav.config.BOT_NEW_YEAR_THEME = "off"
    plain = [nav.get_user_menu(uid, user), nav.get_admin_menu()]
    assert "🎄" not in nav.home_text()
    nav.now_local.return_value = datetime(2026, 6, 12)
    nav.config.BOT_NEW_YEAR_THEME = "on"
    themed = [nav.get_user_menu(uid, user), nav.get_admin_menu()]
    for base, holiday in zip(plain, themed):
        def routes(kb):
            return [[(button.callback_data, button.url) for button in row] for row in kb.inline_keyboard]
        assert routes(base) == routes(holiday)
        assert [b.style for r in holiday.inline_keyboard for b in r][:2] == ["primary", "success"]
    assert any(b.callback_data == "menu:admin" for r in themed[0].inline_keyboard for b in r) == (uid == 7)
    if active:
        assert asyncio.run(nav.get_user_menu_async(uid, user)) == themed[0]
    summary = "🟢 Активна · до <code>20.01.2027</code>"
    assert summary in nav.home_text(summary=summary)
    assert "A&amp;B" in nav.home_text()
    assert nav.new_year_garland() in nav.home_text() and nav.new_year_garland() in nav.admin_menu_text()
    assert "<code>0000</code>" in nav.invitation_text(uid)
    nav.config.BOT_WELCOME_TEXT = "<Мой текст> · {service}"
    assert nav.home_text(summary=summary) == "&lt;Мой текст&gt; · A&amp;B\n\n" + summary
