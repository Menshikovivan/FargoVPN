"""Navigation and short-lived confirmation for the web payment queue."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from services.receipt_ocr import payment_amounts


def location(view, page_number):
    try:
        page = max(1, min(int(page_number), 100_000_000))
    except (ValueError, TypeError, OverflowError):
        page = 1
    return ("history" if view == "history" else "queue"), page


def suffix(view, page_number, **params):
    view, page_number = location(view, page_number)
    if view == "queue" and page_number == 1 and not params:
        return ""
    return "?" + urlencode(dict(view=view, page_number=page_number, **params))


def previous_page(connection, history, size):
    status = "COALESCE(status,'pending') IN ('pending','processing')"
    if history:
        status = "NOT (" + status + ")"
    count = connection.execute("SELECT COUNT(*) FROM payments WHERE " + status).fetchone()[0]
    return max(1, (int(count) + size - 1) // size)


def amounts(row):
    return payment_amounts(
        row["expected_amount"] if row["expected_amount"] is not None else row["amount"],
        row["receipt_amount"], row["ocr_status"],
    )


def reviewable(row, decision):
    if not row or (row["status"] or "pending") != "pending":
        return False
    if decision == "decline":
        return True
    if (row["ocr_status"] or "not_checked") not in {"not_checked", "passed", "manual", "error"}:
        return False
    return decision == ("approve-original" if int(row["quote_needs_review"] or 0) else "approve")


def review_token(secret, session, row, decision, days, issued=None):
    """Bind the final POST to this operator, decision and exact database snapshot."""
    issued = int(time.time()) if issued is None else issued
    snapshot = {name: row[name] for name in row.keys()}
    payload = json.dumps(
        [session.get("user"), session["csrf_token"], snapshot, decision, days, issued],
        sort_keys=True, default=str,
    )
    signature = hmac.new(str(secret).encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{issued}.{signature}"


def matches_review(token, secret, session, row, decision, days):
    try:
        issued = int(token.partition(".")[0])
    except ValueError:
        return False
    if not token.isascii() or not 0 <= time.time() - issued <= 600:
        return False
    expected = review_token(secret, session, row, decision, days, issued)
    return hmac.compare_digest(token, expected)
