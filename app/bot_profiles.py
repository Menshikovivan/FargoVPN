"""Bot-facing 3x-ui operations, local profiles, referrals and cabinet links."""

import asyncio
import logging
import sqlite3
from datetime import datetime
from typing import Any

from aiogram.utils.keyboard import InlineKeyboardBuilder

import cabinet_service
import config
import db as database_adapter
import referral_codes
import registration_access
from services.subscriptions import (
    adjust_subscription_days_sync as change_client_days_sync,
    recover_user_identity_sync,
)
from services.xui_api import (
    delete_client_sync,
    fetch_and_sync,
    fetch_snapshot_sync,
    inbound_ids_sync,
)
from user_identity import get_display_name, normalize_username

logger = logging.getLogger(__name__)


_LABEL_UNSET = object()


def telegram_display_label(tg_id: int, username: Any = _LABEL_UNSET, display_name: Any = "") -> str:
    """Resolve one label using the current event username and stored operator comment."""
    try:
        numeric_id = int(tg_id)
    except (TypeError, ValueError, OverflowError):
        numeric_id = 0
    if numeric_id <= 0:
        return "Пользователь"
    stored_username = ""
    comment = ""
    query_username = username is _LABEL_UNSET
    try:
        with database_adapter.connect(config.DB_PATH, timeout=10) as connection:
            row = connection.execute(
                "SELECT username,notes FROM users WHERE tg_id=?", (numeric_id,)
            ).fetchone()
        if row:
            if query_username:
                stored_username = str(row[0] or "")
            comment = str(row[1] or "")
    except Exception as error:
        logger.debug("Не удалось загрузить комментарий пользователя %s: %s", numeric_id, error)
    candidate = stored_username if query_username else username
    return get_display_name({"tg_id": numeric_id, "username": candidate, "notes": comment})


async def get_all_inbound_ids() -> list[int]:
    try:
        return await asyncio.to_thread(inbound_ids_sync)
    except Exception as error:
        logger.error("Ошибка сбора инбаундов: %s", error)
        return []


async def get_client_from_panel(email: str) -> dict | None:
    """Return the normalized current 3x-ui client snapshot."""
    try:
        snapshot = await asyncio.to_thread(fetch_snapshot_sync, False)
        client = snapshot.get("by_email", {}).get(email.lower().strip())
        if client and snapshot.get("stale"):
            return {**client, "expiry_snapshot_stale": True}
        return client
    except Exception as error:
        logger.error("Ошибка получения клиента (email): %s", error)
        return None


async def update_client_in_panel(
    client_email: str,
    _client_uuid: str,
    _sub_id: str,
    days_increment: int,
    tg_id: int = 0,
) -> dict | None:
    try:
        days_increment = int(days_increment)
        return await asyncio.to_thread(
            change_client_days_sync,
            int(tg_id),
            days_increment,
            expected_user={"email": client_email, "uuid": _client_uuid, "sub_id": _sub_id},
            db_path=config.DB_PATH,
        )
    except Exception as error:
        logger.error("Ошибка update_client_in_panel: %s", error)
        return None


async def delete_client_from_panel(client_email: str) -> bool:
    try:
        await asyncio.to_thread(delete_client_sync, client_email, False)
        return True
    except Exception as error:
        logger.error("Ошибка удаления %s: %s", client_email, error)
        return False


async def sync_panel_to_db() -> bool:
    try:
        snapshot = await asyncio.to_thread(fetch_and_sync, True, config.DB_PATH)
        if snapshot.get("stale"):
            logger.error("Синхронизация 3x-ui не выполнена: %s", snapshot.get("error"))
            return False
        return True
    except Exception as error:
        logger.error(f"Ошибка синхронизации: {error}")
        return False


def db_get_user(tg_id: int) -> dict | None:
    conn = database_adapter.connect(config.DB_PATH)
    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def db_upsert_user(tg_id: int, username: str | None, uuid_str: str, email: str, expiry_time: int, sub_id: str, is_active: int = 1, reminder_days: int = -1):
    """Upsert subscription fields without treating synthetic labels as Telegram usernames.

    A missing username in this helper means subscription data arrived without a
    new Telegram identity signal. The dedicated contact refresh path owns explicit
    username removal, so an unrelated subscription update must not erase a valid
    handle (nor overwrite it with an email-derived ``id_<id>`` value).
    """
    numeric_id = int(tg_id)
    if numeric_id > 0:
        clean_name = normalize_username(username, numeric_id) or None
    else:
        clean_name = str(username or "").replace("@", "").strip() or None
    conn = database_adapter.connect(config.DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO users
                   (tg_id, username, uuid, email, expiry_time, enable, sub_id, last_online, last_reminder_days)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tg_id) DO UPDATE SET
                   username=CASE WHEN excluded.username IS NOT NULL THEN excluded.username ELSE users.username END,
                   uuid=excluded.uuid, email=excluded.email, expiry_time=excluded.expiry_time,
                   enable=excluded.enable, sub_id=excluded.sub_id,
                   last_online=excluded.last_online, last_reminder_days=excluded.last_reminder_days""",
            (numeric_id, clean_name, uuid_str, email, int(expiry_time), is_active, sub_id,
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"), reminder_days),
        )
        conn.commit()
    finally:
        conn.close()


def get_cabinet_url() -> str:
    if not bool(getattr(config, "CABINET_ENABLED", True)):
        return ""
    base = cabinet_service.public_web_base_url().rstrip("/")
    path = str(getattr(config, "CABINET_PATH", "/cabinet") or "/cabinet").strip()
    if not path.startswith("/"):
        path = "/" + path
    prefix = cabinet_service.public_prefix()
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        path = path[len(prefix):] or "/cabinet"
    return base + path if base else ""


def get_personal_cabinet_url(user_id: int, user: dict | None = None) -> str:
    if int(user_id) <= 0 or not bool(getattr(config, "CABINET_ENABLED", True)):
        return ""
    if user is None:
        user = db_get_user(int(user_id))
    if not user:
        return ""
    try:
        return cabinet_service.personal_url(int(user_id))
    except Exception:
        return ""


def get_cabinet_markup(user_id: int, user: dict | None = None) -> Any:
    url = get_personal_cabinet_url(user_id, user)
    if not url or not bool(getattr(config, "CABINET_ENABLED", True)):
        return None
    builder = InlineKeyboardBuilder()
    builder.button(text="👤 Личный кабинет на сайте", url=url)
    return builder.as_markup()


def ensure_referral_code(user_id: int) -> str:
    return referral_codes.ensure_referral_code(config.DB_PATH, int(user_id))


def referral_owner(code: str) -> dict | None:
    return registration_access.lookup_active_referral_owner_sync(code)


def register_referral_user(
    user_id: int,
    username: str | None,
    code: str,
    display_name: str | None = None,
) -> bool:
    result = registration_access.register_with_invitation_sync(
        int(user_id), username, code, display_name
    )
    return result.registered


async def resolve_user(user_id: int, username: str | None) -> dict | None:
    try:
        return await asyncio.to_thread(
            recover_user_identity_sync,
            user_id,
            username,
            config.DB_PATH,
            False,
        )
    except Exception as error:
        logger.error("Ошибка восстановления пользователя %s: %s", user_id, error)
        return await asyncio.to_thread(db_get_user, user_id)
