"""Read and render one admin report page without starting the Telegram bot."""
from __future__ import annotations

import html
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date

from services import billing
from time_utils import format_subscription_expiry, subscription_datetime
from user_identity import latest_trusted_telegram_usernames, normalize_username

PAGE_SIZE = 8
FILTER_NAMES = {
    "all": "Все", "soon": "Скоро истекают", "active": "Активные", "expired": "Истекшие",
    "disabled": "Отключены", "unpaid": "Без подписки",
}
GROUP_ORDER = {"soon": 0, "active": 1, "expired": 2, "disabled": 3, "unpaid": 4}
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Entry:
    tg_id: int
    owner: int
    username: str
    display_name: str
    notes: str
    family: bool
    expiry: int
    reminder: int | None
    group: str
    days_left: int | None


def _entry(row, now_ms: int, today: date) -> _Entry:
    username, display, tg_id, expiry, reminder, enabled, uid, email, sub_id = row[:9]
    profile_id, owner_uid, owner_email, owner_sub, owner_expiry, owner_enabled, owner_reminder = row[9:16]
    notes, has_family = row[16:18]
    tg_id = int(tg_id or 0)
    owner = int(profile_id or 0)
    member = owner > 0 and owner != tg_id
    if member:
        uid, email, sub_id = owner_uid, owner_email, owner_sub
        expiry, reminder = owner_expiry, owner_reminder
        if owner_enabled is not None:
            enabled = owner_enabled
    expiry = int(expiry or 0)
    days_left = None
    if not any(str(value or "").strip() for value in (uid, email, sub_id)):
        group = "unpaid"
    elif not enabled:
        group = "disabled"
    elif expiry <= 0:
        group = "active"
    elif expiry <= now_ms:
        group = "expired"
    else:
        days_left = max(0, (subscription_datetime(expiry).date() - today).days)
        group = "soon" if days_left <= 7 else "active"
    return _Entry(tg_id, owner if member else tg_id, username, display, notes, (profile_id is not None and owner != tg_id) or has_family is not None,
                  expiry, reminder, group, days_left)


def _entries(connection, now_ms: int) -> list[_Entry]:
    rows = connection.execute(
        """SELECT u.username, u.display_name, u.tg_id, u.expiry_time, u.last_reminder_days,
                  u.enable, u.uuid, u.email, u.sub_id,
                  l.profile_tg_id, p.uuid, p.email, p.sub_id, p.expiry_time, p.enable,
                  p.last_reminder_days, u.notes, f.profile_tg_id
             FROM users u
             LEFT JOIN telegram_profile_links l ON l.telegram_id=u.tg_id
             LEFT JOIN users p ON p.tg_id=l.profile_tg_id
             LEFT JOIN (SELECT DISTINCT profile_tg_id FROM telegram_profile_links
                         WHERE telegram_id<>profile_tg_id) f ON f.profile_tg_id=u.tg_id"""
    ).fetchall()
    today = subscription_datetime(now_ms).date()
    entries = [_entry(row, now_ms, today) for row in rows if row is not None]
    if len(entries) != len(rows):
        logger.warning("Subscription report skipped %d null rows", len(rows) - len(entries))
        if not entries:
            raise RuntimeError("Запрос списка подписок вернул только пустые строки")
    return entries


def _trusted_names(connection, selected: list[_Entry]) -> dict[int, str]:
    ids = tuple(item.tg_id for item in selected if item.tg_id > 0)
    if not ids:
        return {}
    # Only the latest incoming Telegram event counts. Its empty username must
    # also replace an older username, even if an outgoing message came later.
    placeholders = ",".join("?" for _ in ids)
    try:
        rows = connection.execute(
            f"""SELECT id,tg_id,username,direction,actor FROM user_events
                 WHERE id IN (
                    SELECT MAX(id) FROM user_events
                     WHERE tg_id IN ({placeholders}) AND direction='in'
                       AND (LOWER(COALESCE(actor,'')) LIKE 'telegram:%'
                            OR LOWER(COALESCE(actor,''))='telegram_user')
                     GROUP BY tg_id
                 )""",
            ids,
        ).fetchall()
        return latest_trusted_telegram_usernames(
            dict(zip(("id", "tg_id", "username", "direction", "actor"), row))
            for row in rows if row is not None
        )
    except Exception as error:
        # Legacy deployments may lack the message journal.
        logger.debug("Не удалось разрешить Telegram username из журнала: %s", error)
        return {}


def _status(item: _Entry) -> tuple[str, str, str]:
    if item.group == "unpaid":
        return "Без подписки", "⚪", "—"
    if item.group == "disabled":
        return "Отключена", "🔴", "—"
    if item.expiry < 0:
        return "Ожидает первого подключения", "🟢", "—"
    if item.expiry == 0:
        return "Активна · бессрочно", "🟢", "∞"
    if item.group == "expired":
        return "Истекла", "🔴", "0 дн."
    if item.group == "soon":
        return "Скоро закончится", "🟡", f"{item.days_left} дн."
    return "Активна", "🟢", f"{item.days_left} дн."


def _card(item: _Entry, names: dict[int, str], price: int | None) -> list[str]:
    tg_id = item.tg_id
    username = names[tg_id] if tg_id in names else normalize_username(item.username, tg_id)
    label = billing.telegram_identity_label(tg_id, username, item.display_name or "", item.notes or "")
    label_markup = f"<b>{html.escape(str(label)[:100])}</b>"
    if tg_id > 0:
        label_markup = f'<a href="tg://user?id={tg_id}">{label_markup}</a>'
    expiry_text = format_subscription_expiry(item.expiry) if item.group != "unpaid" else "—"
    status_text, status_icon, remaining_text = _status(item)
    reminder = item.reminder
    reminder_text = "не отправлялось" if reminder is None or int(reminder) == -1 else f"за {int(reminder)} дн."
    family_type = "Семейная" if item.family else "Обычная"
    price_text = f" · {price} ₽ к продлению" if price is not None else ""
    return [
        f"👤 {label_markup} · TG <code>{tg_id}</code>",
        f"📊 Статус: {status_icon} {html.escape(status_text)} · 📅 Окончание: {html.escape(expiry_text)} · ⏳ Осталось: {html.escape(remaining_text)}",
        f"👨‍👩‍👧 Тип: {family_type}{price_text} · 🔔 Уведомление: {html.escape(reminder_text)}",
        "",
    ]


def render(connection, page_no: int = 1, filter_key: str = "all", *, now_ms: int | None = None) -> str:
    entries = _entries(connection, int(time.time() * 1000) if now_ms is None else now_ms)
    if not entries:
        return "📭 Пользователи не найдены. · Страница 1/1"
    counts = Counter(item.group for item in entries)
    if filter_key not in FILTER_NAMES:
        filter_key = "all"
    if filter_key != "all":
        groups = {"active", "soon"} if filter_key == "active" else {filter_key}
        entries = [item for item in entries if item.group in groups]
    entries.sort(key=lambda i: (GROUP_ORDER[i.group], max(0, i.expiry) if i.group == "active" else i.expiry, i.tg_id))
    total_pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
    page_no = max(1, min(int(page_no or 1), total_pages))
    selected = entries[(page_no - 1) * PAGE_SIZE:page_no * PAGE_SIZE]
    prices = billing.expected_payment_amounts(connection, (item.owner for item in selected))
    names = _trusted_names(connection, selected)
    lines = [
        f"📋 <b>Подписки</b> · Страница {page_no}/{total_pages} · всего: {len(entries)}",
        f"Фильтр: <b>{FILTER_NAMES[filter_key]}</b>",
        f"🟡 Скоро: {counts['soon']} · 🟢 Активные/бессрочные: {counts['active']} · 🔴 Истекшие: {counts['expired']}",
        f"⚫ Отключены: {counts['disabled']} · ⚪ Без подписки: {counts['unpaid']}",
        "",
    ]
    for item in selected:
        lines.extend(_card(item, names, prices.get(item.owner)))
    return "\n".join(lines).rstrip()


def split_subscription_report(text: str, max_length: int = 3900) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    current_length = 0
    for line in text.splitlines(keepends=True):
        if len(line.encode("utf-16-le")) // 2 > max_length:
            parts: list[str] = []
            part: list[str] = []
            part_length = 0
            tokens = re.findall(
                r"<[^>]*>|&(?:#[0-9]+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);|.",
                line,
                re.DOTALL,
            )
            for token in tokens:
                token_length = len(token.encode("utf-16-le")) // 2
                if token_length > max_length:
                    raise ValueError("Элемент отчёта о подписках превышает допустимый размер сообщения Telegram")
                if part and part_length + token_length > max_length:
                    parts.append("".join(part))
                    part = []
                    part_length = 0
                part.append(token)
                part_length += token_length
            if part:
                parts.append("".join(part))
        else:
            parts = [line]
        for piece in parts:
            piece_length = len(piece.encode("utf-16-le")) // 2
            if current and current_length + piece_length > max_length:
                chunks.append("".join(current))
                current = []
                current_length = 0
            current.append(piece)
            current_length += piece_length
    if current:
        chunks.append("".join(current))
    return chunks or [text]
