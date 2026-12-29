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
    waiting = new_state()
    case.run(main.start_purchase(msg, waiting))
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

    return NS(msg=msg, markup=markup, media=media, confirm=confirm, untouched=untouched, waiting=waiting,
              submit=lambda state=None: dispatch(main.dp.message, msg, state),
              click=lambda call, state=None: dispatch(main.dp.callback_query, call, state))


@pytest.mark.parametrize("mode", ["no_quote", "restart", "other_reply", "start"])
@pytest.mark.parametrize("document", [False, True])
def test_chat_images_do_not_enter_receipt_flow(case, flow, monkeypatch, mode, document):
    main = case.app
    state = new_state()
    if mode == "no_quote":
        case.db.execute("DELETE FROM payment_quotes")
    elif mode == "other_reply":
        flow.msg.reply_to_message = NS(reply_markup=main.payment_help_markup())
    elif mode == "start":
        state = flow.waiting
        monkeypatch.setattr(main.registration_access, "registration_state_sync",
                            Mock(return_value=NS(status=main.registration_access.ACTIVE)))
        monkeypatch.setattr(main, "ensure_referral_code", Mock())
        monkeypatch.setattr(main, "send_home", AsyncMock())
        case.run(main.cmd_start(NS(from_user=flow.msg.from_user, text="/start"), state))
        main.send_home.assert_awaited_once()
        assert case.run(state.get_state()) is None
        assert main.get_purchase_quote_sync(OWNER, ":memory:")  # reply recovery remains available
    if document:
        flow.msg.photo, flow.msg.document = [], flow.media
    monkeypatch.setattr(main, "get_purchase_quote_sync", Mock())
    flow.submit(state)
    main.get_purchase_quote_sync.assert_not_called()
    flow.msg.answer.assert_not_awaited()
    flow.msg.reply.assert_not_awaited()
    flow.untouched()


@pytest.mark.parametrize("route", ["menu:speed", "menu:invite", "subscription_text"])
def test_leaving_payment_resumes_chat_and_keeps_reply_recovery(case, flow, monkeypatch, route):
    main = case.app
    state = flow.waiting
    monkeypatch.setattr(main.bot_speed, "report", Mock(return_value="OK"))
    monkeypatch.setattr(main, "invitation_text", Mock(return_value="Код приглашения"))
    monkeypatch.setattr(main, "send_user_stats", AsyncMock())
    if route == "subscription_text":
        flow.msg.text, flow.msg.photo = "Моя подписка", []
        flow.submit(state)
        main.send_user_stats.assert_awaited_once()
        flow.msg.text, flow.msg.photo = None, [flow.media]
    else:
        menu = NS(chat=flow.msg.chat, answer=AsyncMock())
        flow.click(NS(message=menu, from_user=flow.msg.from_user, data=route, answer=AsyncMock()), state)
        menu.answer.assert_awaited_once()
    assert case.run(state.get_state()) is None
    flow.submit(state)
    flow.untouched()
    flow.msg.answer.assert_not_awaited()
    flow.msg.reply.assert_not_awaited()
    flow.msg.reply_to_message = NS(reply_markup=flow.markup)
    flow.msg.message_id += 1
    flow.submit(state)
    assert case.payment()["auto_approved"] and case.grants == [(OWNER, 30)]


@pytest.mark.parametrize("direct_reply", [False, True])
def test_expired_wait_resumes_chat_and_only_warns_for_explicit_reply(case, flow, direct_reply):
    case.db.execute("UPDATE payment_quotes SET expires_at=1")
    if direct_reply:
        flow.msg.reply_to_message = NS(reply_markup=flow.markup)
    flow.submit(flow.waiting)
    assert case.run(flow.waiting.get_state()) is None
    if direct_reply:
        assert "не платите повторно" in flow.msg.answer.await_args.args[0]
    else:
        flow.msg.answer.assert_not_awaited()
    flow.msg.reply.assert_not_awaited()
    flow.untouched()


def test_wait_ended_while_loading_quote_does_not_submit_chat_photo(case, flow):
    main = case.app
    match = case.run(main.ActivePurchaseReceiptFilter()(flow.msg, flow.waiting))
    assert match["purchase_data"]
    case.run(flow.waiting.clear())
    case.run(main.process_receipt_photo(flow.msg, flow.waiting, **match))
    flow.untouched()
    flow.msg.answer.assert_not_awaited()
    flow.msg.reply.assert_not_awaited()


def test_explicit_wait_consumes_one_photo_and_returns_to_chat(case, flow):
    flow.submit(flow.waiting)
    assert case.payment()["auto_approved"] and case.grants == [(OWNER, 30)]
    assert case.run(flow.waiting.get_state()) is None
    flow.msg.answer.reset_mock()
    flow.msg.message_id += 1
    flow.submit(flow.waiting)
    flow.msg.answer.assert_not_awaited()
    flow.msg.reply.assert_not_awaited()
    case.app.download_telegram_file.assert_called_once()
    assert case.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1


def test_prompt_timeout_leaves_chat_open_but_reply_can_recover(case, flow):
    main = case.app
    state = new_state()

    async def timeout(*args, **kwargs):
        assert await main.ActivePurchaseReceiptFilter()(flow.msg, state) is False
        raise TimeoutError

    prompt = NS(from_user=flow.msg.from_user, answer=AsyncMock(side_effect=timeout))
    with pytest.raises(TimeoutError):
        case.run(main.start_purchase(prompt, state))
    assert case.run(state.get_state()) is None
    flow.submit(state)
    flow.untouched()
    flow.msg.answer.assert_not_awaited()
    flow.msg.reply_to_message = NS(reply_markup=prompt.answer.await_args.kwargs["reply_markup"])
    flow.submit(state)
    assert case.payment()["auto_approved"] and case.grants == [(OWNER, 30)]


def test_failed_prompt_cannot_cancel_later_successful_prompt_for_same_quote(case, flow):
    main = case.app
    state = new_state()

    async def retry(*args, **kwargs):
        await main.start_purchase(flow.msg, state)
        assert kwargs["reply_markup"] == flow.msg.answer.await_args.kwargs["reply_markup"]
        raise TimeoutError

    prompt = NS(from_user=flow.msg.from_user, answer=AsyncMock(side_effect=retry))
    with pytest.raises(TimeoutError):
        case.run(main.start_purchase(prompt, state))
    flow.submit(state)
    assert case.payment()["auto_approved"] and case.grants == [(OWNER, 30)]


def test_navigation_during_prompt_cannot_rearm_wait(case, flow):
    state = new_state()

    async def navigate(*args, **kwargs):
        await state.clear()

    prompt = NS(from_user=flow.msg.from_user, answer=AsyncMock(side_effect=navigate))
    case.run(case.app.start_purchase(prompt, state))
    assert case.run(state.get_state()) is None
    flow.submit(state)
    flow.untouched()


def test_rejected_family_start_leaves_payment_before_returning(case, flow, monkeypatch):
    main = case.app
    monkeypatch.setattr(main.billing, "approve_profile_link_sync", Mock(side_effect=ValueError("expired")))
    msg = NS(from_user=flow.msg.from_user, text="/start family_expired", answer=AsyncMock())
    case.run(main.cmd_start(msg, flow.waiting))
    main.billing.approve_profile_link_sync.assert_called_once()
    assert case.run(flow.waiting.get_state()) is None
    flow.submit(flow.waiting)
    flow.untouched()
    flow.msg.answer.assert_not_awaited()


def test_recorded_receipt_releases_chat_before_ack_and_ocr(case, flow, monkeypatch):
    main = case.app
    state = flow.waiting
    check = main.ActivePurchaseReceiptFilter()

    async def before_ocr(msg, payment_id):
        assert case.payment(payment_id)["ocr_status"] == "checking"
        assert await state.get_state() is None
        assert await check(msg, state) is False
        main.download_telegram_file.assert_not_called()
        # Also cover a second update between the DB commit and FSM cleanup.
        stale = new_state()
        await stale.set_state(main.FSMStates.wait_for_receipt)
        await stale.set_data({"receipt_token": case.payment(payment_id)["purchase_token"]})
        assert await check(msg, stale) is False
        assert await stale.get_state() is None
        return True

    ack = AsyncMock(side_effect=before_ocr)
    monkeypatch.setattr(main.bot_receipts, "acknowledge_receipt", ack)
    flow.submit(state)
    ack.assert_awaited_once()
    assert case.grants == [(OWNER, 30)]
    main.download_telegram_file.assert_called_once()


def test_receipt_commit_cannot_clear_a_different_wait(case, flow, monkeypatch):
    main = case.app
    state = flow.waiting
    original = main.asyncio.to_thread

    async def interleave(fn, *args, **kwargs):
        result = await original(fn, *args, **kwargs)
        if fn is main.record_quoted_receipt_sync:
            await main.start_purchase(flow.msg, state)
        return result

    monkeypatch.setattr(main.asyncio, "to_thread", interleave)
    flow.submit(state)
    assert case.grants == [(OWNER, 30)]
    match = case.run(main.ActivePurchaseReceiptFilter()(flow.msg, state))
    assert match["purchase_data"]["purchase_token"] != case.payment()["purchase_token"]


@pytest.mark.parametrize("pause", ["quote", "price", "limit"])
def test_new_quote_during_lookup_does_not_consume_previous_photo(case, flow, monkeypatch, pause):
    main = case.app
    state = flow.waiting
    original = main.asyncio.to_thread
    pause_at = {"quote": main.get_purchase_quote_sync, "price": main.billing.expected_payment_amount,
                "limit": main.rate_limit.consume}[pause]
    changed = False

    async def interleave(fn, *args, **kwargs):
        nonlocal changed
        result = await original(fn, *args, **kwargs)
        if not changed and fn is pause_at:
            changed = True
            case.db.execute("DELETE FROM payment_quotes")
            prompt = NS(from_user=flow.msg.from_user, answer=AsyncMock())
            await main.start_purchase(prompt, state)
        return result

    monkeypatch.setattr(main.asyncio, "to_thread", interleave)
    flow.submit(state)
    assert changed
    flow.untouched()
    flow.msg.answer.assert_not_awaited()
    flow.msg.reply.assert_not_awaited()
    assert case.run(state.get_value("receipt_token")) == main.get_purchase_quote_sync(OWNER, ":memory:")["purchase_token"]


@pytest.mark.parametrize("reason", ["expired", "cancelled", "other_payer"])
def test_missing_quote_offers_a_safe_way_back(case, flow, reason):
    flow.msg.reply_to_message = NS(reply_markup=flow.markup)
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
        flow.msg.reply_to_message = NS(reply_markup=flow.markup)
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
    flow.submit(flow.waiting)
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
    flow.submit(flow.waiting)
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
    flow.msg.reply_to_message = NS(reply_markup=flow.markup)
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
    flow.msg.reply.assert_not_awaited()
    flow.msg.answer.assert_not_awaited()
    flow.msg.reply_to_message = NS(reply_markup=flow.markup)
    flow.submit(state)
    flow.untouched()
    flow.msg.reply.assert_awaited_once()
    assert case.run(state.get_state()) == case.app.FSMStates.wait_for_holiday_guess.state
