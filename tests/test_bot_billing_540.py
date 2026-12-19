"""Offline billing notifications and bot purchase navigation on synthetic profiles."""
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_pay01_handler import ADMIN, MEMBER, OWNER, app, case, receipt


def callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def test_received_but_unconfirmed_receipt_is_not_another_decision(case, monkeypatch):
    def interrupted(*args, **kwargs):
        kwargs["before_write"]("demo","demo-key",2000000000000,False,(1,))
        raise TimeoutError("demo private provider detail")
    monkeypatch.setattr(case.app.subscriptions, "ensure_subscription_sync", interrupted)
    case.submit(receipt())
    assert case.payment()["status"] == "processing"
    assert case.payment()["ocr_status"] == "passed"
    assert "Чек №1" in case.reply and "Повторно платить" in case.reply
    assert "не удалось подтвердить срок" in case.reply
    assert "сверьте" in case.caption and not case.actions
    assert "demo private" not in case.caption + case.reply
    assert "menu:support" in callbacks(case.delivery[0].answer.await_args.kwargs["reply_markup"])


@pytest.mark.parametrize("expiry", [0, -86400000])
@pytest.mark.parametrize("family", [False, True])
def test_special_term_blocks_direct_or_old_purchase_button(case, monkeypatch, expiry, family):
    bot = case.app
    payer = MEMBER if family else OWNER
    if family:
        case.db.execute("INSERT INTO telegram_profile_links VALUES (?,?)", (MEMBER,OWNER))
    local = dict(tg_id=OWNER, email="demo", sub_id="demo-sub", enable=True, expiry_time=2000000000000)
    user = {**local, "expiry_time": expiry}
    monkeypatch.setattr(bot, "db_get_user", lambda owner: local if owner == OWNER else None)
    monkeypatch.setattr(bot, "resolve_user", AsyncMock(return_value=local))
    monkeypatch.setattr(bot, "get_client_from_panel", AsyncMock(return_value=user))
    monkeypatch.setattr(bot, "refresh_telegram_identity", Mock())
    monkeypatch.setattr(bot, "current_subscription_url_sync", lambda *a, **k: "")
    monkeypatch.setattr(bot, "get_personal_cabinet_url", lambda *a, **k: "")
    monkeypatch.setattr(bot, "new_year_greeting", lambda:False)
    msg = NS(from_user=NS(id=ADMIN),answer=AsyncMock())
    state = AsyncMock()
    assert "menu:buy" not in callbacks(bot.get_user_menu(payer,user,festive=False))
    case.run(bot.send_user_stats(msg, payer, None))
    details = msg.answer.await_args
    assert "menu:buy" not in callbacks(details.kwargs["reply_markup"])
    assert "menu:support" in callbacks(details.kwargs["reply_markup"])
    if expiry < 0:
        assert "Ожидает первого подключения" in details.args[0]
    case.run(bot.start_purchase(msg,state,payer_tg_id=payer))
    assert "Продление не требуется" in msg.answer.await_args.args[0]
    assert "Цена:" not in msg.answer.await_args.args[0]
    assert not case.db.execute("SELECT COUNT(*) FROM payment_quotes").fetchone()[0]
    state.set_state.assert_not_awaited()


def test_reminder_sent_during_renewal_does_not_consume_new_term(case, monkeypatch):
    if sys.platform == "win32":
        monkeypatch.setitem(sys.modules, "fcntl", NS())
    import trigger_reminders as reminders
    cfg = case.app.config
    monkeypatch.setattr(reminders, "config", cfg)
    monkeypatch.setattr(cfg, "ADMIN_IDS", [])
    monkeypatch.setattr(cfg, "REMINDER_DAYS", [1], raising=False)
    monkeypatch.setattr(reminders, "database_adapter", case.app.database_adapter)
    day = 86400000
    now = 1900000000000
    for field in ("expiry_time", "last_reminder_days", "registration_status", "enable"):
        case.db.execute("ALTER TABLE users ADD COLUMN " + field)
    case.db.execute("UPDATE users SET expiry_time=?,enable=1,registration_status='active',last_reminder_days=-1 WHERE tg_id=?",
                    (now+day, OWNER))
    case.db.commit()
    timer = NS(time=lambda: now / 1000)
    monkeypatch.setattr(reminders, "time", timer)
    monkeypatch.setattr(reminders, "fetch_and_sync", lambda *a: {"stale":False})
    monkeypatch.setattr(reminders, "_record_reminder", Mock())
    monkeypatch.setattr(reminders, "_reminder_text", lambda *a: "demo")
    monkeypatch.setattr(reminders.message_journal, "record_outgoing_sync", Mock())
    async def send(*args, **kwargs):
        if timer.time() == now / 1000:
            case.db.execute("UPDATE users SET expiry_time=?,last_reminder_days=-1 WHERE tg_id=?",
                            (now+31*day,OWNER))
            case.db.commit()
        return NS(message_id=7)
    sender=NS(session=NS(close=AsyncMock()),send_message=send)
    monkeypatch.setattr(reminders, "Bot", lambda *a:sender)
    assert case.run(reminders.run()) == 1
    assert case.db.execute("SELECT last_reminder_days FROM users WHERE tg_id=?", (OWNER,)).fetchone()[0] == -1
    timer.time = lambda:(now+30*day)/1000
    assert case.run(reminders.run()) == 1
    assert case.run(reminders.run()) == 0
