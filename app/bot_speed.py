"""Show the latest scheduled measurement. This module never runs a speed test."""
from __future__ import annotations

import logging
import math
import time
from aiogram.utils.keyboard import InlineKeyboardBuilder

import db
from services import xui_api
from time_utils import subscription_datetime

logger = logging.getLogger(__name__)
LOCATIONS = {"by": "Беларусь", "lv": "Латвия", "de": "Германия"}
UNAVAILABLE = "Сохранённого замера пока нет. Проверьте позже."
DENIED = "Не удалось подтвердить активную подписку. Откройте «Моя подписка» и проверьте доступ."


def _profile(actor: int, db_path: str):
    """Resolve the actor and owner together, including family accounts."""
    with db.connect(db_path) as connection:
        row = connection.execute(
            """SELECT owner.tg_id,owner.email,owner.uuid,owner.sub_id,owner.expiry_time
                 FROM users AS actor
                 LEFT JOIN telegram_profile_links AS family ON family.telegram_id=actor.tg_id
                 JOIN users AS owner ON owner.tg_id=COALESCE(family.profile_tg_id,actor.tg_id)
                WHERE actor.tg_id=? AND actor.registration_status='active'
                  AND owner.tg_id>0 AND owner.registration_status='active' AND owner.enable=1""",
            (actor,),
        ).fetchone()
    return tuple(row) if row else None


def _current(expiry, now_ms: int) -> bool:
    # Negative values mean the first connection is still pending. Zero is VIP.
    return type(expiry) is int and (expiry == 0 or expiry > now_ms)


def allowed(actor: int, db_path: str, *, menu_client: dict | None = None) -> bool:
    """Menu may reuse a live snapshot. A tap always gets the current 3x-ui card."""
    if actor <= 0:
        return False
    try:
        profile = _profile(actor, db_path)
        if not profile:
            return False
        owner, email, uid, sub_id, expiry = profile
        if not email or not (uid or sub_id) or not _current(expiry, int(time.time() * 1000)):
            return False
        if menu_client is None:
            record = xui_api.get_client_record_sync(email)
            if not record["client"].get("enable"):
                return False
            remote = record["normalized"]
        else:
            remote = menu_client
        if (remote.get("expiry_snapshot_stale") or remote.get("stale") or not remote.get("enable")
                or remote.get("email") != email or int(remote.get("tg_id") or 0) not in (0, owner)
                or (uid and str(remote.get("uuid") or "").casefold() != str(uid).casefold())
                or (sub_id and remote.get("sub_id") != sub_id)
                or not _current(remote.get("expiry_time"), int(time.time() * 1000))):
            return False
        return menu_client is not None or _profile(actor, db_path) == profile
    except Exception as error:
        # Never put server details, account identifiers or request URLs in the chat.
        logger.warning("Speed report access check failed (%s)", type(error).__name__)
        return False


def _rate(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return (f"{value:.1f}".replace(".", ",") + " Мбит/с")


def _country_hint(speed, now):
    """Keep the original report usable when the optional history is unavailable."""
    try:
        from services.node_performance import report as exit_report
        summary = exit_report(speed, now=now, history=False)
        choice = summary.get("recommendation") or {}
        key = choice.get("key")
        if key in LOCATIONS and summary.get("measured_at") == speed.get("measured_at"):
            return (f"<b>Сейчас рекомендуем «{LOCATIONS[key]}»</b>\n"
                    "Проверки прошли без сбоев. У этого выхода лучшее сочетание "
                    "скорости и свободных ресурсов. Профиль не изменён.\n\n")
    except Exception as error:
        logger.warning("Exit recommendation unavailable (%s)", type(error).__name__)
    return "Пока нет уверенной рекомендации по стране.\n\n"


def render(data: dict, now: int | None = None) -> str:
    """Only known labels, validated numbers and a timestamp may reach Telegram."""
    state = data.get("state")
    if state == "off":
        return "Почасовые замеры скорости отключены."
    when = data.get("measured_at")
    now = int(time.time()) if now is None else now
    age = now - when if type(when) is int else None
    if state == "stale" or (state in ("ok", "partial") and age is not None and age > 3600):
        return "Последний замер старше часа. Дождитесь следующего почасового замера."
    if state not in ("ok", "partial") or age is None or age < 0 or when <= 0:
        return UNAVAILABLE
    nodes = data.get("nodes")
    indexed = {node["key"]: node for node in nodes if isinstance(node, dict)
               and isinstance(node.get("key"), str) and node["key"] in LOCATIONS} if isinstance(nodes, list) else {}
    rows = []
    valid = 0
    for key, label in LOCATIONS.items():
        node = indexed.get(key, {})
        outbound = _rate(node.get("to_exit_mbps"))
        inbound = _rate(node.get("to_moscow_mbps"))
        valid += int(outbound is not None) + int(inbound is not None)
        rows.append(f"<b>{label}</b>\nИз Москвы · {outbound or 'нет данных'}\nВ Москву · {inbound or 'нет данных'}")
    if not valid:
        return UNAVAILABLE
    stamp = subscription_datetime(when * 1000).strftime("%d.%m.%Y %H:%M")
    partial = "Часть направлений не удалось измерить.\n" if state == "partial" or valid < 6 else ""
    return (f"<b>Скорость VPN</b>\n{stamp} · Екатеринбург\n{partial}"
            "Последний часовой замер, по 8 МиБ в каждую сторону.\n\n"
            + _country_hint(data, now)
            + "\n\n".join(rows)
            + "\n\nЭто замер между серверами, скорость на вашем устройстве может отличаться.")


def report(actor: int, db_path: str) -> str:
    if not allowed(actor, db_path):
        return DENIED
    try:
        from services.speed_report import latest
        return render(latest())
    except Exception as error:
        logger.warning("Could not read the saved speed report (%s)", type(error).__name__)
        return UNAVAILABLE


def back():
    builder = InlineKeyboardBuilder()
    builder.button(text="← Назад", callback_data="menu:home")
    return builder.as_markup()
