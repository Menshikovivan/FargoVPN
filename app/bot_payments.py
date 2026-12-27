"""Payment prompts, OCR options and two-step administrator receipt review.

Applying payments and changing subscription state stay in the service layer.
"""

import asyncio
import hmac
import html
import json
import re
import secrets

from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import db as database_adapter
from bot_telegram import safe_callback_answer
from services.receipt_ocr import payment_amounts

SUBSCRIPTION_DAYS = max(1, min(3650, int(getattr(config, "SUBSCRIPTION_DAYS", 30))))


def payment_text() -> str:
    amount = int(round(float(getattr(config, "PAYMENT_PRICE", 0) or 0)))
    return payment_text_for_user(amount)


def payment_text_for_user(amount: int, days: int | None = None) -> str:
    quoted_days = max(1, int(SUBSCRIPTION_DAYS if days is None else days))
    return (
        f"<b>💳 Оплата подписки {html.escape(str(config.SERVICE_NAME))}</b>\n\n"
        f"• Цена: <code>{int(amount)}</code> ₽ / {quoted_days} дней\n"
        f"• Номер: <code>{html.escape(str(config.PAYMENT_PHONE))}</code>\n"
        f"• Банк: <b>{html.escape(str(config.PAYMENT_BANK))}</b>\n"
        f"• Получатель: <b>{html.escape(str(config.PAYMENT_RECEIVER))}</b>\n\n"
        "После перевода отправьте фото или скриншот чека в ответ на это сообщение. "
        "Так я узнаю чек даже после /start или перезапуска бота. Результат проверки придёт сюда."
    )


def payment_help_markup():
    builder = InlineKeyboardBuilder()
    builder.button(text="Поддержка", callback_data="menu:support")
    builder.button(text="Главное меню", callback_data="menu:home")
    return builder.as_markup()


def receipt_ocr_options(minimum_amount: float | None = None) -> dict:
    return {
        "receiver": str(getattr(config, "PAYMENT_RECEIVER", "")),
        "phone": str(getattr(config, "PAYMENT_PHONE", "")),
        "minimum_amount": float(getattr(config, "RECEIPT_MIN_AMOUNT", 150) if minimum_amount is None else minimum_amount),
        "max_age_hours": int(getattr(config, "RECEIPT_MAX_AGE_HOURS", 24)),
        "aliases": getattr(config, "RECEIPT_RECEIVER_ALIASES", ""),
        "allow_masked_phone": bool(getattr(config, "RECEIPT_ALLOW_MASKED_PHONE", True)),
        "timezone_name": str(getattr(config, "RECEIPT_TIMEZONE", "Europe/Moscow")),
        "languages": str(getattr(config, "RECEIPT_OCR_LANGUAGES", "rus+eng")),
        "timeout_seconds": int(getattr(config, "RECEIPT_OCR_TIMEOUT", 20)),
        "check_name": bool(getattr(config, "RECEIPT_FILTER_NAME", True)),
        "check_phone": bool(getattr(config, "RECEIPT_FILTER_PHONE", False)),
        "check_amount": bool(getattr(config, "RECEIPT_FILTER_AMOUNT", True)),
        "check_date": bool(getattr(config, "RECEIPT_FILTER_DATE", False)),
        "check_status": bool(getattr(config, "RECEIPT_FILTER_STATUS", True)),
        "allow_missing_status": getattr(config, "RECEIPT_ALLOW_MISSING_STATUS", True) is True,
        "check_duplicate": bool(getattr(config, "RECEIPT_FILTER_DUPLICATE", True)),
    }


def payment_actions(payer_id: int, payment_id: int, may_approve: bool):
    keyboard = InlineKeyboardBuilder()
    if may_approve:
        keyboard.button(text="Подтвердить оплату", callback_data=f"approve_{payer_id}_{payment_id}")
    keyboard.button(text="Отклонить чек", callback_data=f"decline_{payer_id}_{payment_id}")
    keyboard.adjust(1)
    return keyboard.as_markup()


def _payment_review_row(payment_id: int):
    with database_adapter.connect(config.DB_PATH) as connection:
        row = connection.execute(
            """SELECT id, tg_id, payer_tg_id, COALESCE(expected_amount, amount) AS price,
                      purchased_days, receipt_amount, ocr_status, status, quote_needs_review,
                      receipt_sha256, purchase_token FROM payments WHERE id=?""", (payment_id,),
        ).fetchone()
        return dict(row) if row else None


async def payment_review(call: CallbackQuery, action: str) -> int | None:
    """Only a second, actor- and snapshot-bound click can request a decision."""
    if call.from_user.id not in config.ADMIN_IDS:
        await safe_callback_answer(call, "Нет доступа", show_alert=True)
        return None
    await safe_callback_answer(call)
    data = str(call.data or "")
    original = re.fullmatch(r"(approve|decline)_(\d+)_(\d+)", data)
    confirm = re.fullmatch(r"review:(approve|decline|back):(\d+):([a-f0-9]{20})", data)
    if not (original or confirm) or not call.message:
        return None
    if (original or confirm)[1] != action:
        return None
    payment_id = int(original[3] if original else confirm[2])
    row = await asyncio.to_thread(_payment_review_row, payment_id)
    if not row or (row["status"] or "pending") != "pending":
        await call.message.answer("Этот чек уже был подтверждён." if row and row["status"] == "approved"
                                  else "Заявка больше не ожидает решения. Обновите очередь.")
        return None
    payer = int(row["payer_tg_id"] or row["tg_id"])
    if original and int(original[2]) != payer:
        await call.message.answer("Плательщик изменился. Откройте заявку в панели.")
        return None
    allowed = not row["quote_needs_review"] and (row["ocr_status"] or "not_checked") in {
        "not_checked", "passed", "manual", "error"
    }
    if action == "approve" and not allowed:
        await call.message.answer("Подтверждение недоступно. Проверьте заявку в панели.")
        return None

    def signature(verb):
        snapshot = json.dumps([call.from_user.id, verb, row], sort_keys=True, default=str)
        return hmac.new(str(config.BOT_TOKEN).encode(), snapshot.encode(), "sha256").hexdigest()[:20]

    if confirm and not secrets.compare_digest(confirm[3], signature(action)):
        await call.message.answer("Данные заявки изменились. Откройте её заново в панели.")
        return None
    if confirm and action != "back":
        return payment_id
    price, amount = payment_amounts(row["price"], row["receipt_amount"], row["ocr_status"])
    text = (f"Чек №{payment_id} · {row['purchased_days'] or SUBSCRIPTION_DAYS} дн.\n"
            f"Профиль {row['tg_id']} · Плательщик {payer}\nПо тарифу {price}\nНа чеке {amount}")
    if action == "back":
        markup = payment_actions(payer, payment_id, allowed)
        text += "\n\nРешение отменено. Заявка осталась в очереди."
    else:
        approving = action == "approve"
        text += "\n\nСверьте поступление в банке. " + ("Продлить или выдать доступ?" if approving
                                                        else "Отклонить этот чек?")
        keyboard = InlineKeyboardBuilder()
        keyboard.button(text="Поступление сверено, подтвердить" if approving else "Да, отклонить чек",
                        style="success" if approving else "danger",
                        callback_data=f"review:{action}:{payment_id}:{signature(action)}")
        keyboard.button(text="Отмена", callback_data=f"review:back:{payment_id}:{signature('back')}")
        keyboard.adjust(1)
        markup = keyboard.as_markup()
    await call.message.edit_caption(caption=text, reply_markup=markup, parse_mode=None)
    return None
