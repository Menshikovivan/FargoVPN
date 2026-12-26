"""Administrator reminders and background monitoring in the bot process."""

import asyncio
import hashlib
import json
import logging
import math
import time
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.utils.keyboard import InlineKeyboardBuilder

import cabinet_service
import config
import message_journal
import push_service
import user_events
from user_identity import get_display_name

logger = logging.getLogger(__name__)
UNREAD_NOTIFICATION_STATE_PATH = str(getattr(
    config, "UNREAD_ADMIN_NOTIFICATION_STATE_PATH", "/var/lib/vpn-service/unread-admin-notification.json"
))


def _read_unread_notification_state() -> dict[str, Any]:
    path = Path(UNREAD_NOTIFICATION_STATE_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _unread_notification_due(state: dict[str, Any]) -> bool:
    interval = max(60, int(getattr(config, "UNREAD_ADMIN_NOTIFICATION_INTERVAL_SECONDS", 60)))
    try:
        last = float(state.get("last_sent_at") or 0)
    except (TypeError, ValueError, OverflowError):
        last = 0.0
    if not math.isfinite(last):
        last = 0.0
    return (time.time() - last) >= interval


def _write_unread_notification_state(state: dict[str, Any]) -> None:
    path = Path(UNREAD_NOTIFICATION_STATE_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError as error:
        logger.warning("Не удалось сохранить состояние уведомлений о непрочитанных: %s", error)


def get_messages_panel_url() -> str:
    """Return the direct public FargoVPN web-service URL for admin links."""
    base = cabinet_service.public_web_base_url().rstrip("/")
    return f"{base}/messages" if base else ""


def get_messages_notification_markup():
    """Build a Telegram inline button for opening the web-panel messages page.

    The URL is derived from the public HTTPS origin and unique FargoVPN path prefix.
    API tokens are never included in the generated URL.
    """
    url = get_messages_panel_url()
    if not url:
        return None
    builder = InlineKeyboardBuilder()
    builder.button(text="💬 Открыть сообщения", url=url)
    return builder.as_markup()


async def check_unread_messages(bot: Bot) -> None:
    """One poll uses the same snapshot for its cooldown, deduplication and update."""
    if not bool(getattr(config, "UNREAD_ADMIN_NOTIFICATION_ENABLED", True)):
        return
    state = await asyncio.to_thread(_read_unread_notification_state)
    if not _unread_notification_due(state=state):
        return
    summary = await asyncio.to_thread(
        user_events.unread_messages_summary, db_path=config.DB_PATH
    )
    total = int(summary.get("total") or 0)
    if total <= 0:
        # Clear the previous fingerprint so the next genuinely new
        # message starts a fresh notification cycle.
        if state.get("fingerprint") or state.get("delivered"):
            state.pop("delivered", None)
            await asyncio.to_thread(_write_unread_notification_state, {**state, "fingerprint": ""})
        return
    items_all = list(summary.get("items") or [])
    fingerprint_parts = [
        f"{int(item.get('tg_id') or 0)}:{int(item.get('count') or 0)}:{str(item.get('last_event_id') or '')}"
        for item in items_all
    ]
    fingerprint = hashlib.sha256("|".join(sorted(fingerprint_parts)).encode("utf-8")).hexdigest()
    if fingerprint == state.get("fingerprint"):
        return
    items = items_all[:20]
    lines = [
        f"📨 Непрочитанные сообщения в панели: {total} от {int(summary.get('users') or 0)} пользователей.",
        "",
    ]
    for item in items:
        who = get_display_name(item, int(item.get('tg_id') or 0))
        count = int(item.get("count") or 0)
        preview = " ".join(str(item.get("preview") or "").split())[:140]
        suffix = f": {preview}" if preview else ""
        lines.append(f"• {who} — {count} непрочитанных{suffix}")
    if len(summary.get("items") or []) > len(items):
        lines.append(f"… и ещё {len(summary['items']) - len(items)} пользователей.")
    lines.append("\nОткройте веб-панель → раздел «Сообщения».")
    text = "\n".join(lines)
    notification_markup = get_messages_notification_markup()
    # An acknowledged recipient must not receive the same summary again when
    # another chat failed. A new snapshot automatically starts a new set.
    recipients = {}
    for value in getattr(config, "ADMIN_IDS", []):
        if type(value) not in (str, int) or not str(value).isascii() or not str(value).isdecimal():
            continue
        if not 0 < len(str(value)) <= 19 or not (admin_id := int(value)):
            continue
        recipients[admin_id] = hashlib.sha256(f"{fingerprint}:{admin_id}".encode()).hexdigest()
    previous = state.get("delivered")
    delivered = {key for key in recipients.values() if isinstance(previous, list) and key in previous}
    for admin_id, key in recipients.items():
        if key in delivered:
            continue
        try:
            with message_journal.service_message():
                result = await bot.send_message(admin_id, text, reply_markup=notification_markup)
                if not result:
                    raise RuntimeError("Missing Telegram acknowledgement")
        except Exception as error:
            logger.warning("Сводка непрочитанных не доставлена (%s)", type(error).__name__)
            continue
        delivered.add(key)
        if len(delivered) < len(recipients):
            await asyncio.to_thread(_write_unread_notification_state, {**state, "delivered": sorted(delivered)})
    if recipients and len(delivered) == len(recipients):
        payload = {"last_sent_at": time.time(), "fingerprint": fingerprint}
        if state.get("version"):
            payload["version"] = state["version"]
        await asyncio.to_thread(_write_unread_notification_state, payload)


async def unread_admin_notification_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await check_unread_messages(bot)
        except Exception:
            logger.exception("Ошибка проверки уведомлений о непрочитанных сообщениях")


async def monitoring_loop():
    from services import monitor_history
    while True:
        try:
            for event in await asyncio.to_thread(monitor_history.collect):
                push_service.schedule_event("cascade-health", event["title"] + ". " + event["text"])
        except Exception as exc:
            logger.warning("Сбор истории мониторинга отложен (%s)", type(exc).__name__)
        await asyncio.sleep(monitor_history.INTERVAL_SECONDS)
