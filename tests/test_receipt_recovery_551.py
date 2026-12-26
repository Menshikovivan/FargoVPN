"""Receipt recovery with a new FSM, synthetic Telegram messages and an isolated DB."""

from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from test_pay01_handler import MEMBER, OWNER, app, case, receipt  # noqa: F401


def new_state():
    return FSMContext(MemoryStorage(), StorageKey(bot_id=1, user_id=OWNER, chat_id=OWNER))


@pytest.fixture
def flow(case):
    main = case.app
    actor = NS(id=OWNER, username="qa", full_name="QA")
    chat = NS(type="private", id=OWNER)
    media = NS(file_id="photo", file_unique_id="unique", mime_type="image/png", file_name="test.png")
    msg = Mock(spec=Message, from_user=actor, chat=chat, message_id=90, text=None, caption=None,
               reply_to_message=None, external_reply=None, date=None, users_shared=None,
               photo=[media], document=None, answer=AsyncMock(), reply=AsyncMock())
    case.run(main.start_purchase(msg, new_state()))
    markup = msg.answer.await_args.kwargs["reply_markup"]
    msg.answer.reset_mock()
    main.download_telegram_file.return_value = (receipt().encode(), "image/png", "test.png")

    def dispatch(route, event, state=None):
        state = state or new_state()
        case.run(route.trigger(event, bot=main.bot, event_router=main.dp, state=state,
                               raw_state=case.run(state.get_state())))

    def confirm():
        button = msg.reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        assert len(button.callback_data.encode()) <= 64
        prompt = NS(chat=chat, reply_to_message=msg)
        return NS(data=button.callback_data, message=prompt, from_user=actor, answer=AsyncMock())

    def untouched():
        assert not case.grants and not case.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        main.download_telegram_file.assert_not_called()
        main.bot.send_photo.assert_not_awaited()
        main.bot.send_document.assert_not_awaited()

    return NS(msg=msg, markup=markup, media=media, confirm=confirm, untouched=untouched,
              submit=lambda state=None: dispatch(main.dp.message, msg, state),
              click=lambda call, state=None: dispatch(main.dp.callback_query, call, state))


@pytest.mark.parametrize("reason", ["expired", "cancelled", "other_payer"])
def test_missing_quote_offers_a_safe_way_back(case, flow, reason):
    if reason == "expired":
        case.db.execute("UPDATE payment_quotes SET expires_at=1")
    elif reason == "cancelled":
        quote = case.app.get_purchase_quote_sync(OWNER, ":memory:")
        assert case.app.cancel_purchase_quote_sync(OWNER, quote["cancel_token"], ":memory:")
    else:
        case.db.execute("UPDATE payment_quotes SET payer_tg_id=?", (MEMBER,))
    flow.submit()
    flow.untouched()
    text = flow.msg.answer.await_args.args[0]
    assert "не платите повторно" in text and "меню" in text
    assert {b.callback_data for row in flow.msg.answer.await_args.kwargs["reply_markup"].inline_keyboard
            for b in row} == {"menu:support", "menu:home"}
    assert case.app.get_purchase_quote_sync(OWNER, ":memory:") is None


@pytest.mark.parametrize("reason", ["before_quote", "old_prompt"])
def test_never_attach_an_old_queued_image_to_a_new_quote(case, flow, reason):
    if reason == "before_quote":
        flow.msg.date = datetime.fromtimestamp(1, tz=timezone.utc)
    else:
        flow.msg.reply_to_message = NS(reply_markup=case.app.purchase_cancel_markup("previous"))
    flow.submit()
    flow.untouched()
    assert "предыдущим" in flow.msg.answer.await_args.args[0]
    flow.msg.reply.assert_not_awaited()
    flow.msg.date = datetime.now(tz=timezone.utc)
    flow.msg.reply_to_message = NS(reply_markup=flow.markup)
    flow.submit()
    assert case.grants == [(OWNER, 30)] and case.payment()["auto_approved"]


def test_ambiguous_document_needs_one_click_but_no_reupload_even_after_another_restart(case, flow):
    flow.msg.photo, flow.msg.document = [], flow.media
    flow.msg.reply_to_message = NS(reply_markup=None)
    flow.submit()
    flow.untouched()
    call = flow.confirm()
    flow.click(call)
    flow.click(call)
    assert call.answer.await_args.kwargs["show_alert"]
    assert case.grants == [(OWNER, 30)] and case.payment()["auto_approved"]
    assert case.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1
    case.app.download_telegram_file.assert_called_once()
    case.app.bot.send_document.assert_awaited_once()


@pytest.mark.parametrize("change", ["actor", "chat", "message", "image", "quote", "time", "missing", "other_form"])
def test_stale_or_unrelated_click_cannot_submit_a_receipt(case, flow, change, monkeypatch):
    flow.msg.reply_to_message = NS(reply_markup=None)
    flow.submit()
    call = flow.confirm()
    state = new_state()
    if change == "actor":
        call.from_user = NS(id=MEMBER)
    elif change == "chat":
        call.message.chat = NS(type="group", id=OWNER)
    elif change == "message":
        flow.msg.message_id += 1
    elif change == "image":
        flow.media.file_unique_id = "unrelated"
    elif change == "quote":
        case.db.execute("UPDATE payment_quotes SET purchase_token='new-token'")
    elif change == "time":
        recovery = case.app.receipt_recovery
        monkeypatch.setattr(recovery, "time", NS(time=lambda: int(call.data.split(":")[2])))
    elif change == "missing":
        call.message.reply_to_message = None
    else:
        case.run(state.set_state(case.app.FSMStates.wait_for_user_support_msg))
    flow.click(call, state)
    assert call.answer.await_args.kwargs["show_alert"]
    flow.untouched()


def test_changed_terms_remain_manual_after_confirmation(case, flow):
    case.db.execute("UPDATE users SET custom_payment_price=300 WHERE tg_id=?", (OWNER,))
    flow.submit()
    flow.untouched()
    assert "администратор" in flow.msg.reply.await_args.args[0]
    flow.click(flow.confirm())
    payment = case.payment()
    assert payment["expected_amount"] == 150 and payment["quote_needs_review"]
    assert payment["status"] == "pending" and not case.grants


def test_games_and_support_have_distinct_media_contexts(case, flow):
    state = new_state()
    case.run(state.set_state(case.app.FSMStates.wait_for_user_support_msg))
    assert case.run(case.app.ActivePurchaseReceiptFilter()(flow.msg, state)) is False
    case.run(state.set_state(case.app.FSMStates.wait_for_holiday_guess))
    flow.submit(state)
    flow.untouched()
    flow.msg.reply.assert_awaited_once()
    assert case.run(state.get_state()) == case.app.FSMStates.wait_for_holiday_guess.state
