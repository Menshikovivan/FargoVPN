"""PAY-01 / UI-01, from Telegram quote to the subscription write boundary.

No remote calls, persistence, real images or credentials. SQLite runs the application's
SQL sequentially. PostgreSQL lock contention belongs in test_billing_concurrency_pg.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.fsm.storage.base import StorageKey

APP = Path(os.getenv("FARGOVPN_BILLING_APP", Path(__file__).resolve().parents[1] / "app")).resolve()
OWNER, MEMBER, ADMIN = 101, 102, 901
RECEIVER = "Тест Тестов"


def offline(*args, **kwargs):
    pytest.fail("A receipt test attempted a real connection")


@pytest.fixture(scope="module")
def app():
    # Isolate application imports from other suites' configuration doubles. In
    # particular, main.py normally runs migrations immediately when imported.
    local = {path.stem for path in APP.glob("*.py")} | {"services", "config"}
    # Windows initializes an internal socket pair when creating the event loop.
    with closing(asyncio.new_event_loop()) as loop, pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(APP))
        patch.setattr(socket.socket, "connect", offline)
        for name in list(sys.modules):
            if name.split(".")[0] in local:
                patch.delitem(sys.modules, name)
        sys.modules.update(
            config=NS(DB_PATH=":memory:", BOT_TOKEN="", ADMIN_IDS=[ADMIN], SERVICE_NAME="QA",
                      PAYMENT_PRICE=150, PAYMENT_PHONE="", PAYMENT_BANK="", PAYMENT_RECEIVER=RECEIVER,
                      SUBSCRIPTION_DAYS=30, RECEIPT_OCR_ENABLED=True, RECEIPT_AUTO_APPROVE=True),
            db=NS(connect=offline),
            init_db=NS(migrate=lambda: None),
            log_security=NS(install_log_redaction=lambda: None),
            # Unrelated Linux-only infrastructure imports fcntl on startup.
            update_manager=NS(current_version=offline), backup=NS(request_backup_now=offline),
            push_service=NS(schedule_event=Mock()), broadcast_manager=NS(),
        )
        try:
            import main
            from services import receipt_ocr

            assert Path(main.__file__).resolve() == APP / "main.py"
            patch.setattr(receipt_ocr, "recognize_text", lambda content, *_: content.decode())
            patch.setattr(receipt_ocr, "_read_light_text", lambda *_: "")
            yield main, loop.run_until_complete
        finally:
            for name in list(sys.modules):
                if name.split(".")[0] in local:
                    sys.modules.pop(name)


class MemoryDB(sqlite3.Connection):
    def execute(self, sql, params=()):
        if "pg_advisory_xact_lock" in sql:
            return super().execute("SELECT NULL")
        return super().execute(sql.replace(" FOR UPDATE", ""), params)

    def close(self):
        pass  # The fixture owns the single connection, including across asyncio.to_thread.


@pytest.fixture
def case(app, monkeypatch):
    app, run = app
    db = sqlite3.connect(":memory:", factory=MemoryDB, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.create_function("concat_ws", -1, lambda sep, *values: sep.join(x for x in values if x is not None))
    db.executescript("""
        CREATE TABLE users(tg_id PRIMARY KEY, username, notes, custom_payment_price);
        CREATE TABLE telegram_profile_links(telegram_id PRIMARY KEY, profile_tg_id);
        CREATE TABLE payment_quotes(payer_tg_id PRIMARY KEY, billing_tg_id, expected_amount,
            purchased_days, purchase_token, cancel_token, expires_at);
        CREATE TABLE payments(id INTEGER PRIMARY KEY, tg_id, payer_tg_id, username, telegram_file_id,
            amount, expected_amount, status DEFAULT 'pending', purchase_token UNIQUE, purchased_days,
            quote_needs_review, last_error, receipt_sha256, receipt_text_sha256, receipt_phash,
            receipt_amount, receipt_date, receipt_phone, receipt_receiver, ocr_status, ocr_text,
            ocr_details, auto_approved DEFAULT 0, processed_by, processed_at, activation_claim_v2,
            activation_plan);
    """)
    db.executemany("INSERT INTO users(tg_id) VALUES (?)", [(OWNER,), (MEMBER,)])
    monkeypatch.setattr(app.database_adapter, "connect", lambda *a, **k: db)
    monkeypatch.setattr(app.rate_limit, "consume", lambda *a: NS(allowed=True))
    monkeypatch.setattr(app, "bot", AsyncMock())
    monkeypatch.setattr(app, "get_user_menu_async", AsyncMock(return_value=None))
    monkeypatch.setattr(app, "_schedule_panel_push", Mock())
    monkeypatch.setattr(app, "download_telegram_file", Mock())
    monkeypatch.setattr(app.user_events, "safe_record_event", Mock())
    monkeypatch.setattr(app.referral_rewards, "apply_referral_reward", Mock(return_value={}))

    grants = []

    def extend(owner, username, *, days, db_path, before_write):
        grants.append((owner, days))
        expiry = 2_000_000_000_000 + days * 86_400_000
        before_write("fixture", "fixture-id", expiry, False, (1,))
        return app.subscriptions.SubscriptionResult(owner, username, "fixture", "fixture-id", "sub", expiry, False)

    monkeypatch.setattr(app.subscriptions, "ensure_subscription_sync", extend)
    try:
        yield Scenario(app, db, grants, run)
    finally:
        sqlite3.Connection.close(db)


def receipt(status="Выполнено", amount="150 ₽"):
    text = f"Получатель {RECEIVER}\nСумма перевода {amount}"
    return text + (f"\nСтатус {status}" if status else "")


class Scenario:
    def __init__(self, app, db, grants, run):
        self.app, self.db, self.grants = app, db, grants
        self.run = run

    def payment(self, payment_id=1):
        return dict(self.db.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone())

    def submit(self, text, payer=OWNER, file_id="photo", document=False):
        app = self.app
        media = NS(file_id=file_id, mime_type="image/png", file_name="test.png")
        msg = NS(from_user=NS(id=payer, username="qa", full_name="QA"), chat=NS(type="private"),
                 photo=[] if document else [media], document=media if document else None, answer=AsyncMock())
        state = app.FSMContext(app.MemoryStorage(), StorageKey(bot_id=1, user_id=payer, chat_id=payer))
        self.run(app.start_purchase(msg, state))
        data = self.run(app.ActivePurchaseReceiptFilter()(msg, state))
        assert self.run(state.get_value("receipt_token")) == data["purchase_data"]["purchase_token"]
        app.download_telegram_file.return_value = (text.encode(), "image/png", "test.png")
        self.delivery = (msg, state, data["purchase_data"])
        self.replay()
        self.reply = msg.answer.await_args.args[0]
        sender = app.bot.send_document if document else app.bot.send_photo
        notice = sender.await_args.kwargs
        assert notice["chat_id"] == ADMIN
        self.caption = re.sub("<[^>]+>", "", notice["caption"])
        keyboard = notice["reply_markup"]
        self.actions = [btn.callback_data for row in keyboard.inline_keyboard for btn in row] if keyboard else []

    def replay(self):
        self.run(self.app.process_receipt_photo(*self.delivery))

    def click(self, command, actor=ADMIN):
        message = NS(caption=self.caption, answer=AsyncMock(), edit_caption=AsyncMock())
        call = NS(data=command, from_user=NS(id=actor), answer=AsyncMock(), message=message)
        handler = (self.app.cancel_payment_review if command.startswith("review:back:") else
                   self.app.handle_pay_approve_callback if command.startswith(("approve_", "review:approve:"))
                   else self.app.handle_pay_decline_callback)
        self.run(handler(call))
        return call

    def decide(self, command, actor=ADMIN):
        call = self.click(command, actor)
        if call.message.edit_caption.await_count:
            markup = call.message.edit_caption.await_args.kwargs["reply_markup"]
            if markup:
                return self.click(markup.inline_keyboard[0][0].callback_data, actor)
        return call


@pytest.mark.parametrize("status,money,recognized,auto", [
    ("Выполнено", "150 ₽", 150, True),
    ("Исполнено", "150 RUB", 150, True),
    ("Успешно", "150,00 руб.", 150, True),
    ("Отказано", "150 ₽", 150, False),
    ("Перевод не удался", "150 ₽", 150, False),
    ("Отменён", "150 ₽", 150, False),
    ("Черновик", "150 ₽", 150, False),
    ("На уточнении", "150 ₽", 150, False),
    ("", "150 ₽", 150, True),  # default since 5.4.5, exact payee and amount
    ("Выполнено\nСтатус Отказано", "150 ₽", 150, False),
    ("Выполнено", "150 ₸", None, False),
    ("Выполнено", "150 USD", None, False),
    ("Выполнено", "150", None, False),
    ("Выполнено", "150 XYZ", None, False),
    ("Выполнено", "", None, False),
    ("Выполнено", "149,99 ₽", 149.99, False),
], ids=["rub", "rub-latin", "kopecks", "rejected", "failed", "cancelled", "draft", "unclear",
        "no-status", "two-statuses", "kzt", "usd", "no-currency", "unknown-currency", "empty", "underpaid"])
def test_submission_decision(case, status, money, recognized, auto):
    case.submit(receipt(status, money))
    payment = case.payment()
    assert case.grants == ([(OWNER, 30)] if auto else [])
    assert payment["status"] == ("approved" if auto else "pending")
    assert payment["ocr_status"] == ("passed" if auto else "manual")
    assert payment["auto_approved"] == int(auto)
    assert payment["processed_by"] == ("ocr:auto" if auto else None)
    assert ("автоматически" if auto else "ждёт проверки") in case.reply
    assert (f"approve_{OWNER}_1" in case.actions) is not auto
    assert payment["expected_amount"] == 150
    assert payment["receipt_amount"] == recognized


@pytest.mark.parametrize("money,displayed", [
    ("150 ₽", "150 ₽"), ("149,99 ₽", "149,99 ₽"), ("150 USD", "Не распознано"), ("", "Не распознано"),
])
def test_notification_amounts(case, money, displayed):
    case.submit(receipt(amount=money))
    assert "По тарифу 150 ₽" in case.caption
    assert f"На чеке {displayed}" in case.caption
    push = case.app._schedule_panel_push.call_args.args[3]
    assert "По тарифу 150 ₽" in push and "Сумма уточняется" in push


@pytest.mark.parametrize("auto,money,status", [(False, "150 ₽", "passed"), (True, "", "manual")])
def test_manual_approval_uses_saved_days_once(case, monkeypatch, auto, money, status):
    monkeypatch.setattr(case.app.config, "RECEIPT_AUTO_APPROVE", auto)
    monkeypatch.setattr(case.app.config, "SUBSCRIPTION_DAYS", 45)
    case.submit(receipt(amount=money), document=True)
    assert case.payment()["ocr_status"] == status and not case.grants
    command = f"approve_{OWNER}_1"
    assert command in case.actions
    case.decide(command, actor=MEMBER)
    assert case.payment()["status"] == "pending" and not case.grants
    case.decide(command).message.edit_caption.assert_awaited_once()
    repeated = case.decide(command)
    assert "уже был подтверждён" in repeated.message.answer.await_args.args[0]
    assert case.payment()["processed_by"] == str(ADMIN)
    assert case.payment()["auto_approved"] == 0
    assert case.grants == [(OWNER, 45)]


@pytest.mark.parametrize("enabled", [False, True])
def test_ocr_off_or_download_error_leaves_amount_unknown(case, monkeypatch, enabled):
    monkeypatch.setattr(case.app.config, "RECEIPT_OCR_ENABLED", enabled)
    case.app.download_telegram_file.side_effect = TimeoutError("offline")
    case.submit(receipt())
    assert case.app.download_telegram_file.called is enabled
    assert case.payment()["ocr_status"] == ("error" if enabled else "manual")
    assert case.payment()["status"] == "pending" and not case.grants
    assert case.payment()["receipt_amount"] is None
    assert "По тарифу 150 ₽" in case.caption and "На чеке Не распознано" in case.caption


def test_unreadable_amount_declined_cannot_be_approved_later(case):
    case.submit(receipt(amount=""))
    assert "На чеке Не распознано" in case.caption
    assert f"decline_{OWNER}_1" in case.actions
    case.decide(f"decline_{OWNER}_1").message.edit_caption.assert_awaited_once()
    case.decide(f"approve_{OWNER}_1")
    assert case.payment()["status"] == "declined" and not case.grants


def test_unconfigured_receiver_needs_review(case, monkeypatch):
    monkeypatch.setattr(case.app.config, "PAYMENT_RECEIVER", "")
    case.submit(receipt())
    assert case.payment()["ocr_status"] == "manual"
    assert case.payment()["status"] == "pending" and not case.grants


def test_strict_no_status_requires_admin(case, monkeypatch):
    monkeypatch.setattr(case.app.config, "RECEIPT_ALLOW_MISSING_STATUS", False, raising=False)
    case.submit(receipt(status=""))
    payment = case.payment()
    assert not case.grants and payment["status"] == "pending"
    assert payment["ocr_status"] == "manual" and not payment["auto_approved"]
    assert payment["processed_by"] is None
    assert payment["receipt_amount"] == payment["expected_amount"] == 150
    assert "ждёт проверки" in case.reply and f"approve_{OWNER}_1" in case.actions


@pytest.mark.parametrize("status", ["Выполнено", ""], ids=["with-status", "no-status"])
def test_auto_replay_and_family_resubmission_do_not_grant_twice(case, status):
    case.db.execute("INSERT INTO telegram_profile_links VALUES (?,?)", (MEMBER, OWNER))
    original = receipt(status=status, amount="300 ₽")
    case.submit(original, payer=MEMBER)
    assert case.payment()["auto_approved"] == 1
    assert case.payment()["payer_tg_id"] == MEMBER
    case.replay()
    case.app.download_telegram_file.assert_called_once()
    case.app.bot.send_photo.assert_awaited_once()
    assert case.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1
    case.submit(original, payer=OWNER, file_id="another-upload")
    assert case.payment(2)["ocr_status"] == "duplicate"
    assert f"approve_{OWNER}_2" not in case.actions
    case.decide(f"approve_{OWNER}_2")
    assert case.payment(2)["status"] == "pending"
    assert case.grants == [(OWNER, 30)]


def test_another_family_receipt_while_first_is_pending_needs_review(case, monkeypatch):
    case.db.execute("INSERT INTO telegram_profile_links VALUES (?,?)", (MEMBER, OWNER))
    monkeypatch.setattr(case.app.config, "RECEIPT_AUTO_APPROVE", False)
    case.submit(receipt(amount="300 ₽"))
    monkeypatch.setattr(case.app.config, "RECEIPT_AUTO_APPROVE", True)
    case.submit(receipt("Успешно", "300 RUB"), payer=MEMBER, file_id="second")
    assert case.payment(2)["ocr_status"] == "passed" and not case.grants
    assert case.payment(2)["quote_needs_review"] == 1
    assert "заявка #1" in case.caption and f"approve_{MEMBER}_2" not in case.actions
    case.decide(f"approve_{OWNER}_1")
    case.decide(f"approve_{MEMBER}_2")
    assert case.payment(2)["status"] == "pending"
    assert case.grants == [(OWNER, 30)]


def test_first_click_back_stale_and_repeated_confirmation(case, monkeypatch):
    monkeypatch.setattr(case.app.config, "RECEIPT_AUTO_APPROVE", False)
    case.submit(receipt())
    first = case.click(f"approve_{OWNER}_1")
    review = first.message.edit_caption.await_args.kwargs
    assert all(v in review["caption"] for v in ("Чек №1", "Профиль 101", "Плательщик 101", "150 ₽", "30 дн."))
    yes, back = [row[0].callback_data for row in review["reply_markup"].inline_keyboard]
    assert max(map(len, (yes, back))) <= 64
    case.click(back)
    case.click(yes, actor=MEMBER)
    assert not case.grants and case.payment()["status"] == "pending"
    case.db.execute("UPDATE payments SET purchased_days=60 WHERE id=1")
    case.click(yes)
    assert not case.grants
    case.db.execute("UPDATE payments SET purchased_days=30 WHERE id=1")
    case.decide(f"approve_{OWNER}_1")
    case.click(yes)
    assert case.grants == [(OWNER, 30)]


def test_new_image_does_not_replace_first_and_support_is_visible(case):
    case.submit(receipt("Отказано"))
    msg, state, quote = case.delivery
    assert case.run(state.get_state()) is None
    # Exercise a direct reply that passed the filter before the first DB commit.
    msg.reply_to_message = NS(reply_markup=case.app.purchase_cancel_markup(quote["cancel_token"]))
    msg.answer.reset_mock()
    case.replay()
    assert "№1" in msg.answer.await_args.args[0]
    msg.photo[0].file_id = "revised"
    case.replay()
    assert "Новый файл не добавлен" in msg.answer.await_args.args[0]
    assert "№1" in msg.answer.await_args.args[0]
    assert msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "menu:support"
    assert case.payment()["telegram_file_id"] == "photo" and not case.grants
    assert case.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1


def test_receipt_number_precedes_download_and_admin_delivery(case):
    events = []
    def capture(*args, **kwargs):
        events.append("ocr")
        return (receipt().encode(), "image/png", "test.png")
    case.app.download_telegram_file.side_effect = capture
    case.app.bot.send_photo.side_effect = TimeoutError("offline")
    original = case.replay
    def wrapped():
        msg, *_ = case.delivery
        msg.answer.side_effect = lambda text, **kw: events.append(text)
        original()
    case.replay = wrapped
    case.submit(receipt())
    assert "№1" in events[0] and events[1] == "ocr"
    assert case.grants == [(OWNER, 30)]


@pytest.mark.parametrize("active", [True, False])
def test_deep_link_respects_invitation_gate(case, monkeypatch, active):
    app = case.app
    monkeypatch.setattr(app, "db_get_user", lambda _: {"tg_id": OWNER})
    monkeypatch.setattr(app.registration_access, "registration_state_sync",
                        lambda _: NS(status=app.registration_access.ACTIVE if active else "pending", blocked_until=0))
    monkeypatch.setattr(app, "send_registration_prompt", AsyncMock())
    message = NS(text="/start support", from_user=NS(id=OWNER), chat=NS(id=OWNER), answer=AsyncMock())
    state = AsyncMock()
    case.run(app.cmd_start(message, state))
    if active:
        state.set_state.assert_awaited_once_with(app.FSMStates.wait_for_user_support_msg)
        assert "вопрос" in message.answer.await_args.args[0]
    else:
        app.send_registration_prompt.assert_awaited_once()
        state.set_state.assert_not_awaited()


def test_welcome_keeps_summary_and_escapes_text(case, monkeypatch):
    monkeypatch.setattr(case.app.config, "BOT_WELCOME_TEXT", "{service} <Привет> &", raising=False)
    for text in ("Активна до 01.01 · по последним данным", "Истекла", "Не зарегистрирован"):
        rendered = case.app.home_text(summary=text)
        assert "QA &lt;Привет&gt; &amp;" in rendered and rendered.count(text) == 1
