"""Receipt notifications for the payer, the admin panel and Telegram reviewers."""

import html
import logging

from aiogram.types import Message

import config
from bot_payments import payment_actions, payment_help_markup
from services.receipt_ocr import ReceiptAnalysis, payment_amounts

logger = logging.getLogger(__name__)


async def acknowledge_receipt(msg: Message, payment_id: int) -> bool:
    """The record is durable. A failed Telegram reply must never cancel OCR."""
    try:
        await msg.answer(f"Чек №{payment_id} сохранён и ждёт проверки. Повторно отправлять его не нужно.",
                         reply_markup=payment_help_markup())
        return True
    except Exception as error:
        logger.warning("Не доставлен номер чека %s (%s)", payment_id, type(error).__name__)
        return False


def notify_panel(schedule_push, payer_label: str, payment_id: int, expected_amount: int, ocr_enabled: bool) -> None:
    """Schedule an independent PWA notification before OCR starts."""
    try:
        admin_username = str(getattr(config, "WEB_USERNAME", "admin") or "admin").strip()
        price, receipt = payment_amounts(expected_amount, None, "checking" if ocr_enabled else "manual")
        payment_url = str(getattr(config, "WEB_PUBLIC_PREFIX", "") or "") + "/payments"
        schedule_push(
            config.DB_PATH,
            admin_username,
            "Получен чек об оплате",
            f"Чек #{payment_id} от {payer_label} · По тарифу {price} · На чеке — {receipt}",
            payment_url,
            "payment-received",
            "high",
        )
    except Exception as push_error:
        logger.debug("Admin payment Web Push не отправлен (%s)", type(push_error).__name__)


def admin_review_message(
    payer_id: int, payer_label: str, payment_id: int, expected_amount: int, purchased_days: int,
    *, analysis: ReceiptAnalysis | None, ocr_enabled: bool, approval,
    automatically_approved: bool, needs_reconciliation: bool, needs_manual_review: bool, review_reason: str,
):
    """Build the caption and only the actions still safe for this decision."""
    receipt_user_label = html.escape(payer_label)
    price, receipt = payment_amounts(expected_amount, analysis.amount if analysis else None,
                                     analysis.status if analysis else "manual")
    amounts = f"По тарифу <b>{price}</b>\nНа чеке <b>{receipt}</b>"
    user_info = (
        f"📑 Чек #{payment_id} от {receipt_user_label} "
        f"(ID: <code>{payer_id}</code>)\n{amounts}"
    )
    if needs_manual_review:
        user_info += ("\n\n⚠️ " + html.escape(review_reason) + " "
                      f"Исходный срок — {purchased_days} дней. "
                      "Проверьте исходный профиль и чек в веб-панели.")
    if analysis:
        user_info += "\n\n<b>Автопроверка:</b>\n<pre>" + html.escape(analysis.compact_summary()) + "</pre>"
    elif not ocr_enabled:
        user_info += "\n\n⚪ Автопроверка отключена в настройках."
    else:
        user_info += "\n\n⚠ OCR не завершён; требуется ручная проверка."

    builder = None
    if automatically_approved:
        user_info += f"\n\n✅ <b>Подтверждено автоматически, выдано {purchased_days} дней.</b>"
    elif needs_reconciliation:
        user_info += ("\n\n⚠️ Срок подписки не подтверждён. Откройте «Оплаты» в веб-панели "
                      "и сверьте заявку с 3x-ui перед любым изменением срока.")
    else:
        if approval and not approval.success:
            user_info += "\n\n⚠ Активация не выполнена. " + html.escape(approval.message)
        builder = payment_actions(payer_id, payment_id, not needs_manual_review and
                                  not (analysis and analysis.status == "duplicate"))

    admin_caption = user_info
    if len(admin_caption) > 1024:
        admin_caption = (
            f"📑 Чек #{payment_id} · ID <code>{payer_id}</code>\n{amounts}\n\n"
            + ("✅ Подтверждено автоматически. " if automatically_approved else "")
            + "Откройте подробности проверки в веб-панели."
        )
    return admin_caption, builder
