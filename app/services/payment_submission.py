"""Atomically accept one receipt per purchase and one open payment per user."""
from __future__ import annotations

import secrets
import time

import config
import db


def submit_receipt_sync(tg_id: int, username: str, file_id: str, amount: int,
                        purchase_token: str, db_path: str, purchased_days: int | None = None) -> tuple[int, bool]:
    purchased_days = int(getattr(config, "SUBSCRIPTION_DAYS", 30) if purchased_days is None else purchased_days)
    if purchased_days <= 0:
        raise ValueError("Количество оплаченных дней должно быть положительным")
    with db.connect(db_path) as connection:
        # Transaction-scoped lock is shared by all bot processes, unlike an
        # asyncio lock. Namespace 493 separates it from other advisory locks.
        connection.execute("SELECT pg_advisory_xact_lock(493, hashtext(?))", (str(tg_id),))
        existing = connection.execute(
            """SELECT id FROM payments WHERE tg_id=? AND (
                purchase_token=? OR COALESCE(status,'pending') IN ('pending','processing')
            ) ORDER BY id DESC LIMIT 1""", (int(tg_id), purchase_token),
        ).fetchone()
        if existing:
            return int(existing[0]), False
        cursor = connection.execute(
            """INSERT INTO payments
                (tg_id,username,telegram_file_id,amount,expected_amount,ocr_status,purchase_token,purchased_days)
                VALUES (?,?,?,?,?,'not_checked',?,?)""",
            (int(tg_id), username, file_id, int(amount), int(amount), purchase_token, purchased_days),
        )
        return int(cursor.lastrowid), True


# Keep the last displayed quote through a bot restart and through retries of
# the same receipt. An explicit cancel or a new purchase after submission may
# replace it. Quotes carry no Telegram file or payment account credentials.
QUOTE_LIFETIME_SECONDS = 7 * 86400


def open_purchase_quote_sync(payer_id: int, owner_id: int, amount: int, days: int, db_path: str) -> dict:
    now = int(time.time())
    with db.connect(db_path) as connection:
        row = connection.execute(
            """INSERT INTO payment_quotes
               (payer_tg_id,billing_tg_id,expected_amount,purchased_days,purchase_token,cancel_token,expires_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT (payer_tg_id) DO UPDATE SET
                 billing_tg_id=EXCLUDED.billing_tg_id,expected_amount=EXCLUDED.expected_amount,
                 purchased_days=EXCLUDED.purchased_days,purchase_token=EXCLUDED.purchase_token,
                 cancel_token=EXCLUDED.cancel_token,expires_at=EXCLUDED.expires_at
               WHERE payment_quotes.expires_at<=? OR EXISTS (
                 SELECT 1 FROM payments WHERE purchase_token=payment_quotes.purchase_token
               )
               RETURNING *""",
            (int(payer_id), int(owner_id), int(amount), int(days), secrets.token_hex(24),
             secrets.token_hex(8), now + QUOTE_LIFETIME_SECONDS, now),
        ).fetchone()
        if row is None:
            row = connection.execute("SELECT * FROM payment_quotes WHERE payer_tg_id=?", (int(payer_id),)).fetchone()
        return dict(row)


def get_purchase_quote_sync(payer_id: int, db_path: str, *, include_submitted: bool = True) -> dict | None:
    with db.connect(db_path) as connection:
        query = "SELECT * FROM payment_quotes WHERE payer_tg_id=? AND expires_at>?"
        if not include_submitted:
            query += " AND NOT EXISTS (SELECT 1 FROM payments WHERE purchase_token=payment_quotes.purchase_token)"
        row = connection.execute(query, (int(payer_id), int(time.time()))).fetchone()
        return dict(row) if row else None


def cancel_purchase_quote_sync(payer_id: int, cancel_token: str, db_path: str) -> bool:
    with db.connect(db_path) as connection:
        cursor = connection.execute(
            "DELETE FROM payment_quotes WHERE payer_tg_id=? AND cancel_token=?",
            (int(payer_id), cancel_token),
        )
        return cursor.rowcount == 1


def submit_quoted_receipt_sync(
    payer_id: int, purchase_token: str, username: str, file_id: str, needs_review: bool, db_path: str,
    *, ocr_required: bool | None = None,
) -> tuple[int, bool]:
    payment_id, created, _ = record_quoted_receipt_sync(
        payer_id, purchase_token, username, file_id, needs_review, db_path, ocr_required=ocr_required,
    )
    return payment_id, created


def record_quoted_receipt_sync(
    payer_id: int, purchase_token: str, username: str, file_id: str, needs_review: bool, db_path: str,
    *, ocr_required: bool | None = None,
) -> tuple[int, bool, str]:
    """Publish the receipt and its OCR gate together, before any admin notification."""
    if ocr_required is None:
        ocr_required = bool(getattr(config, "RECEIPT_OCR_ENABLED", True))
    with db.connect(db_path) as connection:
        quote = connection.execute(
            "SELECT * FROM payment_quotes WHERE payer_tg_id=? AND purchase_token=? AND expires_at>? FOR UPDATE",
            (int(payer_id), purchase_token, int(time.time())),
        ).fetchone()
        if not quote:
            return 0, False, ""
        terms = dict(quote)
        owner = int(terms["billing_tg_id"])
        connection.execute("SELECT pg_advisory_xact_lock(493, hashtext(?))", (str(owner),))
        existing = connection.execute(
            """SELECT id,status,tg_id,payer_tg_id,telegram_file_id FROM payments
               WHERE purchase_token=? OR (tg_id=? AND telegram_file_id=?) ORDER BY CASE WHEN purchase_token=? THEN 0 ELSE 1 END,id LIMIT 1""",
            (purchase_token, owner, file_id, purchase_token),
        ).fetchone()
        if existing:
            if int(existing[3] or existing[2]) == int(payer_id) and existing[4] != file_id:
                return int(existing[0]), False, (
                    f"В заявке №{existing[0]} уже есть другой чек. Новый файл не добавлен. "
                    "Отправьте уточнение в поддержку с номером заявки. Повторно платить не нужно."
                )
            note = ""
            if existing[1] == "declined":
                if int(existing[3] or existing[2]) == int(payer_id):
                    note = ("Этот чек уже отклонён. Если перевод прошёл, обратитесь в поддержку "
                            "для ручной сверки. Повторно платить не нужно.")
                else:
                    note = "Этот чек уже отправляли. Обратитесь в поддержку для ручной сверки."
            return int(existing[0]), False, note
        related = connection.execute(
            """SELECT id FROM payments WHERE tg_id=? AND
               COALESCE(status,'pending') IN ('pending','processing') ORDER BY id DESC LIMIT 1""", (owner,),
        ).fetchone()
        reasons = []
        if needs_review:
            reasons.append("Условия оплаты изменились. Сверьте чек и исходный профиль.")
        if related:
            reasons.append(f"По этому профилю уже есть заявка #{related[0]}. Убедитесь, что это отдельный перевод.")
        reason = " ".join(reasons)
        note = reason
        if not ocr_required:
            note = (note + " Автопроверка отключена. Сверьте чек и поступление вручную.").strip()
        result = connection.execute(
            """INSERT INTO payments
               (tg_id,payer_tg_id,username,telegram_file_id,amount,expected_amount,
                ocr_status,purchase_token,purchased_days,quote_needs_review,last_error)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (owner, int(payer_id), username, file_id, int(terms["expected_amount"]), int(terms["expected_amount"]),
             "checking" if ocr_required else "manual", purchase_token, int(terms["purchased_days"]),
             int(bool(reason)), note or None),
        )
        return int(result.lastrowid), True, reason
