"""Recover a Telegram receipt from its original, still open purchase quote."""

import hmac
import re
import time

from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot_payments import payment_help_markup
from services.payment_submission import QUOTE_LIFETIME_SECONDS

CONFIRM_PREFIX = "purchase:confirm:"
CONFIRM_SECONDS = 15 * 60


def receipt_image(msg: Message):
    if msg.photo:
        return msg.photo[-1]
    doc = msg.document
    if doc and (
        str(doc.mime_type or "").lower().startswith("image/")
        or str(doc.file_name or "").lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"))
    ):
        return doc
    return None


async def explain_missing_quote(msg: Message) -> None:
    await msg.answer(
        "Файл не добавлен к оплате. Сейчас нет открытого ожидания чека. "
        "Если вы уже перевели деньги, не платите повторно. Проверьте статус подписки "
        "в главном меню или напишите в поддержку. Для новой оплаты выберите тариф в меню.",
        reply_markup=payment_help_markup(),
    )


def purchase_reply_token(msg: Message) -> str | None:
    """Only a direct reply to payment instructions carries the quote's cancel button."""
    reply = getattr(msg, "reply_to_message", None)
    rows = getattr(getattr(reply, "reply_markup", None), "inline_keyboard", ())
    for row in rows:
        for button in row:
            data = str(button.callback_data or "")
            if data.startswith("purchase:cancel:"):
                return data.removeprefix("purchase:cancel:")
    return None


def receipt_context(msg: Message, quote: dict) -> str:
    """A queued message can predate the current quote or address a different prompt."""
    sent = getattr(msg, "date", None)
    if sent and int(sent.timestamp()) < int(quote["expires_at"]) - QUOTE_LIFETIME_SECONDS:
        return "stale"
    reply = getattr(msg, "reply_to_message", None)
    if reply is None:
        return "ambiguous" if getattr(msg, "external_reply", None) else "current"
    token = purchase_reply_token(msg)
    if token is None:
        return "ambiguous"
    return "current" if token and token == quote["cancel_token"] else "stale"


def _confirmation(msg: Message, quote: dict, expires: int) -> str:
    # Telegram supplies the original file on reply_to_message. Do not retain
    # another copy or trust a client-supplied file id inside callback_data.
    image = receipt_image(msg)
    payload = f"{msg.from_user.id}:{msg.chat.id}:{msg.message_id}:{image.file_unique_id}:{expires}"
    digest = hmac.new(quote["purchase_token"].encode(), payload.encode(), "sha256").hexdigest()[:24]
    return f"{CONFIRM_PREFIX}{expires}:{digest}"


async def confirm_image(msg: Message, quote: dict, *, terms_changed: bool) -> None:
    expires = min(int(time.time()) + CONFIRM_SECONDS, int(quote["expires_at"]))
    buttons = InlineKeyboardBuilder()
    buttons.button(text="Да, это чек", callback_data=_confirmation(msg, quote, expires))
    buttons.button(text="Поддержка", callback_data="menu:support")
    buttons.button(text="Главное меню", callback_data="menu:home")
    buttons.adjust(1, 2)
    note = " Условия изменились. Чек проверит администратор." if terms_changed else ""
    await msg.reply(
        f"Это чек за подписку на {quote['purchased_days']} дн. на сумму {quote['expected_amount']} ₽?{note} "
        "Подтвердите отправку этого файла на проверку. Повторно платить не нужно.",
        reply_markup=buttons.as_markup(),
    )


def confirmed_image(call: CallbackQuery, quote: dict | None) -> Message | None:
    """Bind the click to one payer, private chat, file, message and unexpired quote."""
    prompt = call.message
    msg = getattr(prompt, "reply_to_message", None)
    payer = call.from_user.id
    if not quote or not msg or not msg.from_user or quote["payer_tg_id"] != payer:
        return None
    if (prompt.chat.type != "private" or prompt.chat.id != payer
            or msg.chat.type != "private" or msg.chat.id != payer or msg.from_user.id != payer
            or not receipt_image(msg)):
        return None
    data = str(call.data or "")
    match = re.fullmatch(r"purchase:confirm:([0-9]{10}):[a-f0-9]{24}", data)
    if not match:
        return None
    expires = int(match[1])
    if not int(time.time()) < expires <= int(quote["expires_at"]):
        return None
    return msg if hmac.compare_digest(data, _confirmation(msg, quote, expires)) else None
