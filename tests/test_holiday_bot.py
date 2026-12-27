"""Telegram game contract with a real aiogram router and fake backend/media."""
import asyncio
import sys
import threading
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("aiogram")
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from test_pay01_handler import app  # isolated import with all real connections forbidden

DAY = "2026-12-24"
START = f"holiday:start:{DAY}"
ACTOR = 812


@pytest.fixture
def game(app, monkeypatch):
    main, run = app
    clock = Mock(return_value=datetime.fromisoformat(DAY))
    monkeypatch.setattr(main, "now_local", clock)
    monkeypatch.setattr(main.holiday_ui, "now_local", clock)
    monkeypatch.setattr(main.config, "BOT_NEW_YEAR_THEME", "auto", raising=False)
    monkeypatch.setattr(main, "get_personal_cabinet_url", lambda *_: "")
    monkeypatch.setattr(main, "send_home", AsyncMock())
    actor = NS(id=ACTOR, username=None, full_name="Player")
    chat = NS(type="private", id=ACTOR)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, user_id=ACTOR, chat_id=ACTOR))
    backend = NS(offer=Mock(return_value="reward"), play=Mock(), recheck_pending=Mock())
    media = NS(show_spin=AsyncMock(return_value=True))
    monkeypatch.setitem(sys.modules, "holiday_game", backend)
    monkeypatch.setitem(sys.modules, "holiday_media", media)
    output = NS(chat=chat, answer=AsyncMock())
    bot = AsyncMock()

    async def trigger(route, event):
        await route.trigger(event, bot=bot, event_router=main.dp, state=state, raw_state=await state.get_state())
        return event

    def tap(key=START):
        call = NS(from_user=actor, data=key, message=output, answer=AsyncMock())
        return run(trigger(main.dp.callback_query, call))

    def send(text, *, message_id=None):
        msg = Mock(spec=Message, from_user=actor, chat=chat, text=text, caption=None, photo=None,
                   document=None, users_shared=None, answer=AsyncMock(), bot=bot)
        if message_id is not None:
            msg.message_id = message_id
        return run(trigger(main.dp.message, msg))

    return NS(main=main, run=run, clock=clock, state=state, chat=chat, backend=backend, media=media,
              output=output, tap=tap, send=send, current=lambda: run(state.get_state()))


def test_family_menu_uses_player_not_account_and_is_off_loop(game):
    main = game.main
    owner = {"tg_id": 321, "uuid": "fixture", "expiry_time": 4_000_000_000_000}
    caller = threading.get_ident()
    game.backend.offer.side_effect = lambda _: "reward" if threading.get_ident() != caller else ""

    def rows(user):
        return game.run(main.get_user_menu_async(ACTOR, user)).inline_keyboard

    def hidden(user):
        assert not any((b.callback_data or "").startswith("holiday:") for row in rows(user) for b in row)

    for fields in ({"enable": False}, {"expiry_time": None}, {"expiry_time": -1}, {"expiry_time": 1}):
        hidden({**owner, **fields})
    main.config.BOT_NEW_YEAR_THEME = "off"
    hidden(owner)
    game.backend.offer.assert_not_called()
    main.config.BOT_NEW_YEAR_THEME = "on"
    menu = rows(owner)
    game.backend.offer.assert_called_once_with(ACTOR)
    assert len(menu[1]) == 1 and menu[1][0].callback_data == START
    assert menu[1][0].text == "🎁 Угадай число · +1 день"
    assert len(menu[-1]) == 1 and menu[-1][0].url
    game.backend.offer.side_effect = ["", RuntimeError("offline")]
    hidden(owner)
    hidden(owner)


@pytest.mark.parametrize("form", ["wait_for_user_support_msg", "wait_for_receipt", "confirm_broadcast",
                                  "wait_for_manual_username", "wait_for_admin_msg"])
def test_old_game_buttons_never_replace_another_form(game, form):
    waiting = getattr(game.main.FSMStates, form)
    game.run(game.state.set_state(waiting))
    game.run(game.state.set_data({"draft": "keep"}))
    game.tap()
    game.tap("holiday:back:expired")
    assert game.current() == waiting.state and game.run(game.state.get_data()) == {"draft": "keep"}
    game.backend.offer.assert_not_called()
    game.backend.play.assert_not_called()


def test_start_rechecks_day_theme_private_chat_and_eligibility(game):
    game.chat.type = "group"
    game.tap()
    game.chat.type = "private"
    game.tap("holiday:start:2026-12-23")
    game.main.config.BOT_NEW_YEAR_THEME = "off"
    game.tap()
    game.backend.offer.assert_not_called()
    game.main.config.BOT_NEW_YEAR_THEME = "on"
    game.backend.offer.return_value = ""
    game.tap()
    game.backend.offer.assert_called_once_with(ACTOR)
    assert game.current() is None
    game.backend.play.assert_not_called()


def test_cancel_is_bound_to_current_prompt_and_commands_are_not_guesses(game):
    game.tap()
    cancel = game.output.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    game.tap(cancel)
    assert game.current() is None
    game.tap()
    game.tap(cancel)
    game.send("/unknown").answer.assert_not_awaited()
    assert game.current() == game.main.FSMStates.wait_for_holiday_guess.state
    game.send("/cancel")
    assert game.current() is None
    assert game.main.send_home.await_count == 2
    game.backend.play.assert_not_called()


def test_stored_receipt_quote_is_still_discoverable_during_game(game, monkeypatch):
    game.tap()
    quote = {"purchase_token": "fixture"}
    lookup = Mock(return_value=quote)
    monkeypatch.setattr(game.main, "get_purchase_quote_sync", lookup)
    msg = NS(from_user=NS(id=ACTOR), chat=game.chat)
    assert game.run(game.main.ActivePurchaseReceiptFilter()(msg, game.state)) is False
    lookup.assert_not_called()
    msg.reply_to_message = NS(reply_markup=game.main.purchase_cancel_markup("current"))
    result = game.run(game.main.ActivePurchaseReceiptFilter()(msg, game.state))
    assert result == {"purchase_data": quote}
    lookup.assert_called_once_with(ACTOR, game.main.config.DB_PATH, include_submitted=False)
    game.backend.play.assert_not_called()


def test_only_game_digits_are_excluded_from_support_notifications(game, monkeypatch):
    main = game.main
    for name in ("_schedule_event_record", "_schedule_identity_refresh", "_schedule_panel_push"):
        monkeypatch.setattr(main, name, Mock())
    msg = Message(message_id=1, date=datetime.fromisoformat(DAY), chat={"type": "private", "id": ACTOR},
                  from_user={"id": ACTOR, "is_bot": False, "first_name": "Player"}, text="7")
    middleware = main.EventJournalMiddleware()
    for form, pushed in ((main.FSMStates.wait_for_holiday_guess, False), (main.FSMStates.wait_for_user_support_msg, True)):
        game.run(middleware(AsyncMock(), msg, {"raw_state": form.state}))
        event_type = main._schedule_event_record.call_args.kwargs["event_type"]
        assert (event_type in main.user_events.UNREAD_EVENT_TYPES) == pushed
        assert main._schedule_panel_push.called == pushed


@pytest.mark.parametrize("change", ["day", "theme", "support"])
def test_stale_guess_cannot_spend_a_turn(game, change, monkeypatch):
    game.tap()
    if change == "support":
        monkeypatch.setattr(game.main, "start_support", AsyncMock())
        game.tap("menu:support")
        game.main.start_support.assert_awaited_once()
    elif change == "day":
        game.clock.return_value = datetime(2026, 12, 25)
    else:
        game.main.config.BOT_NEW_YEAR_THEME = "off"
    game.send("1")
    assert game.current() is None
    game.backend.play.assert_not_called()
    game.media.show_spin.assert_not_awaited()


@pytest.mark.parametrize("status,drawn,phrase", [
    ("won", 7, "+1 день"), ("lost", 1, "не совпали"), ("pending", 7, "сохранён"),
])
def test_exact_digit_one_spin_no_extra_text(game, status, drawn, phrase):
    caller = threading.get_ident()

    def play(*_, expected_mode):
        assert threading.get_ident() != caller
        assert expected_mode == "reward"
        return dict(status=status, guess=7, drawn=drawn, expiry_time=2_000_000_000_000)

    game.backend.play.side_effect = play
    game.tap()
    game.tap()
    game.output.answer.assert_awaited_once()
    for bad in ("0", "10", " -1 ", "3.0", "①", "три"):
        assert "Попытка" in game.send(bad).answer.await_args.args[0]
    game.backend.play.assert_not_called()
    msg = game.send(" 7 ")
    assert game.current() is None
    game.send("7")
    game.backend.play.assert_called_once_with(ACTOR, 7, DAY, expected_mode="reward")
    game.media.show_spin.assert_awaited_once()
    sent, guess, actual, text, markup = game.media.show_spin.await_args.args
    assert (sent, guess, actual) == (msg, 7, drawn)
    assert phrase in text and "<b>7</b>" in text and f"<b>{drawn}</b>" in text
    assert ("Екатеринбург" in text) == (status == "won")
    actions = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "menu:home" in actions and ("menu:support" in actions) == (status == "pending")
    msg.answer.assert_not_awaited()


@pytest.mark.parametrize("drawn,repeat", [(3, False), (8, False), (3, True), (8, True)])
def test_vip_personal_turn_has_no_reward_claim(game, drawn, repeat):
    main = game.main
    owner = {"tg_id": 321, "expiry_time": 0, "uuid": "fixture"}
    game.backend.offer.return_value = "vip"
    menu = game.run(main.get_user_menu_async(ACTOR, owner)).inline_keyboard
    game.backend.offer.assert_called_once_with(ACTOR)
    assert menu[1][0].text == "🎄 Угадай число · VIP"
    game.tap(menu[1][0].callback_data)
    assert game.run(game.state.get_data())["holiday_mode"] == "vip"
    prompt = game.output.answer.await_args.args[0]
    assert "Одна попытка в день" in prompt
    game.backend.play.return_value = dict(status="vip", guess=3, drawn=drawn, expiry_time=None, repeat=repeat)
    msg = game.send("6" if repeat else "3")
    game.backend.play.assert_called_once_with(ACTOR, 6 if repeat else 3, DAY, expected_mode="vip")
    assert game.backend.offer.call_count == 2  # once per menu and per tap, never when submitting
    if repeat:
        game.media.show_spin.assert_not_awaited()
        text = msg.answer.await_args.args[0]
        assert "уже играли" in text
    else:
        game.media.show_spin.assert_awaited_once()
        text = game.media.show_spin.await_args.args[3]
        msg.answer.assert_not_awaited()
    for body in (prompt, text):
        assert "У вас уже есть VIP-привилегии" in body and "дни не начисляются" in body
        assert "+1" not in body and "1 день" not in body and "до " not in body.split("👑")[-1]
    assert ("Угадали!" in text) == (drawn == 3)
    assert ("не совпали" in text) == (drawn != 3)
    assert game.current() is None


def test_mode_changes_can_neither_award_nor_consume_vip_turn(game):
    game.backend.offer.side_effect = ["reward", "vip"]
    user = {"tg_id": ACTOR, "expiry_time": 4_000_000_000_000, "uuid": "fixture"}
    menu = game.run(game.main.get_user_menu_async(ACTOR, user)).inline_keyboard
    assert "+1" in menu[1][0].text
    game.tap(menu[1][0].callback_data)
    assert "VIP" in game.output.answer.await_args.args[0]
    game.backend.play.return_value = {"status": "ineligible"}
    msg = game.send("5")
    game.backend.play.assert_called_once_with(ACTOR, 5, DAY, expected_mode="vip")
    assert "изменились" in msg.answer.await_args.args[0]
    game.media.show_spin.assert_not_awaited()
    assert game.current() is None


@pytest.mark.parametrize("mode", ["repeat", "no_media", "exception"])
def test_fallback_uses_saved_numbers_without_retry(game, mode):
    game.tap()
    game.backend.play.return_value = dict(status="lost", guess=3, drawn=9, repeat=mode == "repeat")
    game.media.show_spin.return_value = False
    if mode == "exception":
        game.media.show_spin.side_effect = ValueError("private")
    msg = game.send("2" if mode == "repeat" else "3")
    game.backend.play.assert_called_once()
    assert game.media.show_spin.await_count == int(mode != "repeat")
    msg.answer.assert_awaited_once()
    text = msg.answer.await_args.args[0]
    assert "<b>3</b>" in text and "<b>9</b>" in text and "private" not in text
    assert ("уже играли" in text) == (mode == "repeat")


@pytest.mark.parametrize("status", ["ineligible", "off", "stale", "invalid", "failure"])
def test_rejected_backend_round_never_animates(game, status):
    game.tap()
    if status == "failure":
        game.backend.play.side_effect = RuntimeError("private")
    else:
        game.backend.play.return_value = dict(status=status)
    msg = game.send("9")
    assert game.current() is None
    game.media.show_spin.assert_not_awaited()
    msg.answer.assert_awaited_once()
    assert "private" not in msg.answer.await_args.args[0]


@pytest.mark.parametrize("mode", ["on", "off"])
def test_startup_rechecks_in_background_only_when_enabled(game, mode, monkeypatch):
    main = game.main
    main.config.BOT_TOKEN = "placeholder"
    main.config.BOT_NEW_YEAR_THEME = mode
    caller = threading.get_ident()
    threads = []
    game.backend.recheck_pending.side_effect = lambda: threads.append(threading.get_ident())
    monkeypatch.setattr(main, "JournalBot", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(main, "get_all_inbound_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(main, "sync_panel_to_db", AsyncMock())
    monkeypatch.setattr(main.user_events, "prune_events", Mock())
    monkeypatch.setattr(main.user_events, "prune_telegram_update_dedup", Mock())
    monkeypatch.setattr(main.message_journal, "shutdown", AsyncMock())
    monkeypatch.setattr(main.dp, "start_polling", AsyncMock())
    # Avoid leaving the two unrelated periodic tasks in this fixture's event loop.
    async def startup():
        existing = asyncio.all_tasks()
        await main.main()
        remaining = asyncio.all_tasks() - existing
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)
    game.run(startup())
    main.dp.start_polling.assert_awaited_once()
    assert len(threads) == int(mode == "on") and caller not in threads


@pytest.mark.parametrize("mode", ["vip", "reward"])
def test_multi_turn_prompt_carries_message_and_offers_replay_only_with_budget(game, monkeypatch, mode):
    monkeypatch.setattr(game.main.config, "BOT_HOLIDAY_ATTEMPTS", 3, raising=False)
    game.backend.invitation = Mock(side_effect=[(mode, 2, 3, "demo"), (mode, 3, 3, "demo")])
    game.backend.play.side_effect = [
        dict(status="vip" if mode == "vip" else "won", guess=4, drawn=4, remaining=1,
             repeat=False, expiry_time=2_000_000_000_000),
        dict(status="vip" if mode == "vip" else "lost", guess=7, drawn=5, remaining=0, repeat=False),
    ]
    game.tap()
    assert "2 из 3" in game.output.answer.await_args.args[0]
    game.send("4", message_id=701)
    game.backend.play.assert_called_once_with(ACTOR, 4, DAY, expected_mode=mode, expected_attempt=2,
                                              message_id=701, expected_profile="demo")
    _, _, _, text, markup = game.media.show_spin.await_args.args
    assert "осталось <b>1</b>" in text and ("+1 день" in text) == (mode == "reward")
    assert START in [button.callback_data for row in markup.inline_keyboard for button in row]
    game.tap()
    assert "3 из 3" in game.output.answer.await_args.args[0]
    game.send("7", message_id=702)
    assert game.media.show_spin.await_count == 2
    _, _, _, text, markup = game.media.show_spin.await_args.args
    assert "завтра" in text and START not in [b.callback_data for row in markup.inline_keyboard for b in row]
