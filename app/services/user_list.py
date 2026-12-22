"""Derived fields for the panel's live and cached user lists."""
from __future__ import annotations

from datetime import datetime
import math
import re
from typing import Any, NamedTuple


def traffic_fields(row: dict[str, Any]) -> dict[str, int | None]:
    up = int(row.get("up") or 0)
    down = int(row.get("down") or 0)
    total = int(row.get("total") or 0)
    used = up + down
    return {
        "up": up, "down": down, "total": total, "traffic_used": used,
        "quota_remaining": max(0, total - used) if total > 0 else None,
    }


def filter_status(item: dict[str, Any], has_subscription: bool, now_ms: int) -> str:
    """Return the space-separated filter keys expected by users.js."""
    registration = str(item.get("registration_status") or "active").strip().lower()
    if registration in {"new", "awaiting_invite", "unregistered"}:
        return "unregistered"
    family = bool(item.get("family_subscription"))
    enabled = item.get("enable", True)
    expiry = item.get("expiry_time")
    if family:
        enabled = item.get("family_owner_enable", enabled)
        expiry = item.get("family_owner_expiry_time", expiry)
    if registration == "banned":
        status = "blocked"
    elif not has_subscription:
        status = "none"
    elif not enabled:
        status = "blocked"
    elif family and (item.get("family_owner_has_subscription") or "family_owner_expiry_time" in item) and (
        not item.get("expiry_known", True) or not re.fullmatch(r"-?\d+", str(item.get("family_owner_expiry_time", "")))
    ):
        status = "unknown"
    elif 0 < int(expiry or 0) <= now_ms:
        status = "expired"
    else:
        status = "active"
    return "family " + status if family else status


def registration_day(value: Any) -> str:
    """Keep the original local day for the date filters."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
    except (TypeError, ValueError):
        match = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
        return match.group(1) if match else ""


def remaining_sort_value(value: Any) -> int | float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if number == math.inf:
        return 2147483647
    return number if math.isfinite(number) else 0


def quota_sort_value(value: Any) -> int | float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return math.inf
    return int(number) if math.isfinite(number) else math.inf


class UserListRow(NamedTuple):
    item: dict[str, Any]
    day: str
    quota: int | float
    remaining: int | float


def sorted_rows(users: list[dict[str, Any]], sort: str, order: str) -> list[UserListRow]:
    # Keep the no-script order useful and reuse the normalized values in HTML.
    rows = [
        UserListRow(
            item, registration_day(item.get("registered_at")),
            quota_sort_value(item.get("quota_remaining")), remaining_sort_value(item.get("remaining_days")),
        )
        for item in users
    ]
    sort_keys = {
        "registration": lambda row: row.day or "9999-99-99",
        "name": lambda row: str(
            row.item.get("comment") or row.item.get("username") or row.item.get("email") or ""
        ).casefold(),
        "last_online": lambda row: int(row.item.get("last_online_ts") or 0),
        "traffic": lambda row: int(row.item.get("traffic_used") or 0),
        "quota": lambda row: row.quota,
        "remaining": lambda row: row.remaining,
    }
    rows.sort(key=sort_keys.get(sort, sort_keys["remaining"]), reverse=order == "desc")
    return rows
