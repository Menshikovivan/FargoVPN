import db as database_adapter
# -*- coding: utf-8 -*-
import sys
import re
import logging
import asyncio
import html
import hashlib
import hmac
import sqlite3
import time
import json
import secrets
from pathlib import Path
from urllib.parse import quote
from datetime import datetime
from time_utils import format_subscription_expiry, now_local
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import BaseFilter, CommandStart, Command
from aiogram.types import (
    CallbackQuery,
    KeyboardButton,
    KeyboardButtonRequestUsers,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    UsersShared,
    MenuButtonDefault,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy.exc import DBAPIError

import config as config
import whitelist_help
import holiday_ui
from update_manager import current_version
import cabinet_service
import bot_devices
import bot_speed
import referral_codes
import referral_rewards
import rate_limit
import user_events
import message_journal
import push_service
import broadcast_manager
from init_db import migrate as migrate_database
from backup import request_backup_now
from services.xui_api import (
    bytes_to_gb,
    delete_client_sync,
    fetch_and_sync,
    fetch_snapshot_sync,
    inbound_ids_sync,
    current_subscription_url_sync,
)
from services.payment_notifications import payer_notice
from services.subscriptions import (
    adjust_subscription_days_sync as change_client_days_sync,
    approve_payment_sync,
    decline_payment_sync,
    ensure_subscription_sync,
    recover_user_identity_sync,
    bind_database_user_tg_id_sync,
    ensure_telegram_user_shell_sync,
)
from services.media import download_telegram_file
from services.telegram_events import (
    incoming_message_event_payload,
    safe_int,
    telegram_message_media,
)
from services.receipt_ocr import ReceiptAnalysis, analyze_payment_receipt, payment_amounts
from services.payment_submission import (
    cancel_purchase_quote_sync,
    get_purchase_quote_sync,
    open_purchase_quote_sync,
    record_quoted_receipt_sync,
)
from services import billing, subscription_report, subscriptions
from services.subscription_report import split_subscription_report
from services.subscription_status import has_subscription, has_active_subscription
from telegram_registration_middleware import InvitationAccessMiddleware, PendingInviteCodeFilter, send_registration_prompt
import registration_access
from user_identity import get_display_name, normalize_username
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)
from log_security import install_log_redaction
install_log_redaction()

INCY_APP_URL = str(
    getattr(config, "FAQ_INCY_URL", "https://apps.apple.com/ru/app/incy/id6756943388")
).strip() or "https://apps.apple.com/ru/app/incy/id6756943388"
IDENTITY_REFRESH_SECONDS = max(60, int(getattr(config, "BOT_IDENTITY_REFRESH_SECONDS", 600)))
APP_DIR = Path(__file__).resolve().parent

UNREAD_NOTIFICATION_STATE_PATH = str(getattr(
    config, "UNREAD_ADMIN_NOTIFICATION_STATE_PATH", "/var/lib/vpn-service/unread-admin-notification.json"
))


def _read_unread_notification_state() -> dict[str, Any]:
    path = Path(UNREAD_NOTIFICATION_STATE_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _unread_notification_due(fingerprint: str = "") -> bool:
    if not bool(getattr(config, "UNREAD_ADMIN_NOTIFICATION_ENABLED", True)):
        return False
    interval = max(60, int(getattr(config, "UNREAD_ADMIN_NOTIFICATION_INTERVAL_SECONDS", 60)))
    data = _read_unread_notification_state()
    last = float(data.get("last_sent_at") or 0)
    # Never spam the same unread state. A notification is emitted again only
    # after the state changed (for example, a new incoming message) and the
    # configured cooldown has elapsed. This prevents a persistent unread chat
    # from generating one Telegram message every minute forever.
    previous_fingerprint = str(data.get("fingerprint") or "")
    if fingerprint and fingerprint == previous_fingerprint:
        return False
    return (time.time() - last) >= interval


def _clear_unread_notification_fingerprint() -> None:
    """Forget which unread state was last announced without restarting the cooldown."""
    path = Path(UNREAD_NOTIFICATION_STATE_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = _read_unread_notification_state()
        payload = dict(previous)
        payload["fingerprint"] = ""
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except Exception as error:
        logger.warning("Не удалось сбросить состояние непрочитанных уведомлений: %s", error)


def _mark_unread_notification_sent(fingerprint: str = "") -> None:
    path = Path(UNREAD_NOTIFICATION_STATE_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = _read_unread_notification_state()
        payload = {"last_sent_at": time.time(), "fingerprint": str(fingerprint or "")}
        if previous.get("version"):
            payload["version"] = previous["version"]
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except Exception as error:
        logger.warning("Не удалось сохранить состояние уведомлений о непрочитанных: %s", error)



async def safe_callback_answer(call: CallbackQuery, *args: Any, **kwargs: Any) -> bool:
    try:
        await call.answer(*args, **kwargs)
        return True
    except TelegramBadRequest as error:
        if "query is too old" in str(error).lower() or "query id is invalid" in str(error).lower():
            logger.debug("Просроченный callback query %s проигнорирован: %s", getattr(call, "id", ""), error)
            return False
        raise
    except Exception as error:
        logger.debug("Не удалось ответить на callback %s: %s", getattr(call, "id", ""), error)
        return False
SUBSCRIPTION_DAYS = max(1, min(3650, int(getattr(config, "SUBSCRIPTION_DAYS", 30))))
_IDENTITY_REFRESHED_AT: dict[int, float] = {}

# Telegram keeps ReplyKeyboardMarkup on the client until the bot explicitly
# sends ReplyKeyboardRemove. Older FargoVPN releases used a persistent reply
# keyboard, therefore simply switching the code to inline keyboards is not
# enough: users can continue seeing the old fixed panel indefinitely.
_LEGACY_REPLY_KEYBOARD_CLEARED: set[int] = set()
_LEGACY_REPLY_KEYBOARD_IN_FLIGHT: set[int] = set()
_LEGACY_REPLY_KEYBOARD_DELETE_TASKS: set[asyncio.Task[Any]] = set()


def _event_chat_id(event: Any) -> int:
    """Return the chat where a legacy reply keyboard must be removed."""
    message = event if isinstance(event, Message) else getattr(event, "message", None)
    chat = getattr(message, "chat", None)
    try:
        chat_id = int(getattr(chat, "id", 0) or 0)
    except (TypeError, ValueError):
        chat_id = 0
    if chat_id:
        return chat_id
    from_user = getattr(event, "from_user", None)
    try:
        return int(getattr(from_user, "id", 0) or 0)
    except (TypeError, ValueError):
        return 0


async def _delete_legacy_keyboard_notice_later(
    bot_instance: Bot, chat_id: int, message_id: int
) -> None:
    """Keep the removal update long enough for Telegram clients, then tidy it."""
    await asyncio.sleep(1.0)
    try:
        await bot_instance.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as error:
        # Removal has already been delivered. A failed cosmetic delete must not
        # make the old keyboard return or interrupt the user's action.
        logger.debug(
            "Не удалось удалить служебное сообщение очистки клавиатуры в чате %s: %s",
            chat_id,
            error,
        )


async def ensure_legacy_reply_keyboard_removed(
    bot_instance: Bot, chat_id: int
) -> bool:
    """Hide the fixed keyboard left by old versions, once per chat/process.

    The cleanup message is sent through the base Bot implementation to avoid
    recursive interception, but it is still written to the web-panel journal.
    Inline keyboards are
    unaffected and remain the only visible navigation after cleanup.
    """
    try:
        normalized_chat_id = int(chat_id)
    except (TypeError, ValueError):
        return False
    if not normalized_chat_id:
        return False
    if (
        normalized_chat_id in _LEGACY_REPLY_KEYBOARD_CLEARED
        or normalized_chat_id in _LEGACY_REPLY_KEYBOARD_IN_FLIGHT
    ):
        return False

    _LEGACY_REPLY_KEYBOARD_IN_FLIGHT.add(normalized_chat_id)
    try:
        with message_journal.suppress():
            cleanup_message = await Bot.send_message(
                bot_instance,
                chat_id=normalized_chat_id,
                text="✅ Меню обновлено",
                reply_markup=ReplyKeyboardRemove(remove_keyboard=True),
                disable_notification=True,
            )
        _LEGACY_REPLY_KEYBOARD_CLEARED.add(normalized_chat_id)
        _actor_tg_id, _actor_username = message_journal.current_actor()
        message_journal.enqueue_outgoing(
            normalized_chat_id,
            username=_actor_username,
            event_type="legacy_keyboard_cleanup",
            text=str(getattr(cleanup_message, "text", "Меню обновлено") or "Меню обновлено"),
            actor="telegram_bot",
            success=True,
            message_kind="service",
            delivery_status="delivered",
            telegram_message_id=int(getattr(cleanup_message, "message_id", 0) or 0) or None,
        )
        task = asyncio.create_task(
            _delete_legacy_keyboard_notice_later(
                bot_instance, normalized_chat_id, int(cleanup_message.message_id)
            )
        )
        _LEGACY_REPLY_KEYBOARD_DELETE_TASKS.add(task)
        task.add_done_callback(_LEGACY_REPLY_KEYBOARD_DELETE_TASKS.discard)
        logger.info(
            "Старая фиксированная Telegram-клавиатура скрыта для чата %s",
            normalized_chat_id,
        )
        return True
    except Exception as error:
        # Do not block the requested bot action. The next interaction will retry.
        logger.warning(
            "Не удалось скрыть старую Telegram-клавиатуру в чате %s: %s",
            normalized_chat_id,
            error,
        )
        return False
    finally:
        _LEGACY_REPLY_KEYBOARD_IN_FLIGHT.discard(normalized_chat_id)


def incoming_event_payload(event: Any, source: Any | None = None) -> tuple[str, str, dict[str, Any]]:
    """Build a safe inbound journal record from Message or any Update child."""
    source = source or event
    if isinstance(source, CallbackQuery):
        message = getattr(source, "message", None)
        metadata = {
            "telegram_message_id": safe_int(getattr(message, "message_id", 0)),
            "callback_data": str(getattr(source, "data", "") or "")[:500],
        }
        return "telegram_callback", f"Нажата кнопка: {str(source.data or '')}", metadata
    if isinstance(source, Message):
        return incoming_message_event_payload(source)

    name = source.__class__.__name__ if source is not None else "Update"
    metadata: dict[str, Any] = {}
    field_map = {
        "InlineQuery": ("telegram_inline_query", "query"),
        "ChosenInlineResult": ("telegram_chosen_inline_result", "query"),
        "PreCheckoutQuery": ("telegram_pre_checkout_query", "invoice_payload"),
        "ShippingQuery": ("telegram_shipping_query", "invoice_payload"),
        "PollAnswer": ("telegram_poll_answer", "option_ids"),
        "MyChatMember": ("telegram_my_chat_member", "status"),
        "ChatMemberUpdated": ("telegram_chat_member", "new_chat_member"),
        "ChatJoinRequest": ("telegram_chat_join_request", "invite_link"),
        "BusinessConnection": ("telegram_business_connection", "user_chat_id"),
        "BusinessMessagesDeleted": ("telegram_business_messages_deleted", "message_ids"),
    }
    event_type, field = field_map.get(name, (f"telegram_{re.sub(r'(?<!^)(?=[A-Z])', '_', name).lower()}", ""))
    value = getattr(source, field, None) if field else None
    if isinstance(value, (list, tuple, dict)):
        preview = json.dumps(value, ensure_ascii=False, default=str)[:1000]
    else:
        preview = str(value or "").strip()[:1000]
    metadata["source_type"] = name
    return event_type, preview or f"[{name}]", metadata


class JournalBot(Bot):
    """Central Telegram transport journal. All message-producing Bot API calls pass here."""

    @staticmethod
    def _is_terminal_recipient_error(error: Exception) -> bool:
        message = str(error or "").casefold()
        return isinstance(error, TelegramForbiddenError) or (
            isinstance(error, TelegramBadRequest)
            and any(token in message for token in (
                "chat not found",
                "bot was blocked by the user",
                "user is deactivated",
                "user not found",
                "chat_id is empty",
                "have no access to the chat",
            ))
        )

    @staticmethod
    def _target_id(chat_id: Any) -> int:
        try:
            value = int(chat_id)
            return value if value != 0 else 0
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _message_like(api_name: str) -> bool:
        # Explicit allow-list excludes non-message Bot API
        # methods must not become fake "outgoing messages" in the journal.
        return api_name in {
            "sendMessage", "sendPhoto", "sendAudio", "sendDocument",
            "sendVideo", "sendAnimation", "sendVoice", "sendVideoNote",
            "sendMediaGroup", "sendLocation", "sendVenue", "sendContact",
            "sendPoll", "sendDice", "sendGame", "sendInvoice",
            "sendSticker", "sendPaidMedia", "sendChecklist",
            "copyMessage", "copyMessages", "forwardMessage", "forwardMessages",
        }

    @staticmethod
    def _service_like(api_name: str) -> bool:
        return api_name in {
            "answerCallbackQuery",
            "editMessageText", "editMessageCaption", "editMessageMedia", "editMessageReplyMarkup",
        }

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        api_name = str(getattr(method, "__api_method__", "") or "")
        message_like = self._message_like(api_name)
        service_like = self._service_like(api_name)
        target_id = self._target_id(getattr(method, "chat_id", 0))
        fallback_text = getattr(method, "text", None) or getattr(method, "caption", None) or ""

        # Preserve the old-kb cleanup behavior, but the cleanup notice itself is
        # intentionally suppressed from the conversation journal.
        if message_like and target_id and not message_journal.journaling_suppressed():
            await ensure_legacy_reply_keyboard_removed(self, target_id)

        try:
            result = await super().__call__(method, request_timeout=request_timeout)
        except Exception as error:
            if not message_journal.journaling_suppressed() and (message_like or service_like) and target_id:
                _tg_id, username = message_journal.current_actor()
                message_journal.enqueue_outgoing(
                    target_id,
                    username=username,
                    event_type=("bot_%s" % re.sub(r"[^a-z0-9]+", "_", api_name.casefold())).strip("_") or "bot_service",
                    text=fallback_text or f"[Не доставлено: {api_name}]",
                    actor="telegram_bot",
                    success=False,
                    message_kind="service" if service_like else None,
                    delivery_status="failed",
                    delivery_error=str(error),
                )
            if message_like and self._is_terminal_recipient_error(error):
                logger.warning("Telegram %s не доставлен; терминальная ошибка чата user_id=%s: %s", api_name or "message", target_id, error)
                return None
            raise

        if not message_journal.journaling_suppressed() and (message_like or service_like):
            actor_tg_id, username = message_journal.current_actor()
            target_for_service = target_id or actor_tg_id
            if service_like and target_for_service:
                message_journal.enqueue_outgoing(
                    target_for_service,
                    username=username,
                    event_type=("bot_%s" % re.sub(r"[^a-z0-9]+", "_", api_name.casefold())).strip("_") or "bot_service",
                    text=fallback_text or "[Служебное действие Telegram]",
                    actor="telegram_bot",
                    success=True,
                    message_kind="service",
                    delivery_status="delivered",
                    telegram_message_id=int(getattr(result, "message_id", 0) or 0) or None,
                )
            elif message_like:
                messages = message_journal._result_messages(result)
                if not messages and target_id:
                    message_journal.enqueue_outgoing(
                        target_id,
                        username=username,
                        event_type=("bot_%s" % re.sub(r"[^a-z0-9]+", "_", api_name.casefold())).strip("_") or "bot_message",
                        text=fallback_text or f"[{api_name}]",
                        actor="telegram_bot",
                        success=True,
                        delivery_status="delivered",
                    )
                else:
                    for sent_message in messages:
                        chat = getattr(sent_message, "chat", None)
                        actual_target = self._target_id(getattr(chat, "id", 0)) or target_id
                        if not actual_target:
                            continue
                        sent_media = telegram_message_media(sent_message)
                        message_journal.enqueue_outgoing(
                            actual_target,
                            username=username,
                            event_type=("bot_%s" % re.sub(r"[^a-z0-9]+", "_", api_name.casefold())).strip("_") or "bot_message",
                            text=message_journal._message_text(sent_message, fallback_text),
                            actor="telegram_bot",
                            success=True,
                            delivery_status="delivered",
                            telegram_message_id=int(getattr(sent_message, "message_id", 0) or 0) or None,
                            metadata={"media": sent_media} if sent_media else None,
                        )
        return result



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
    if username is _LABEL_UNSET:
        query_username = True
    else:
        query_username = False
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

def refresh_telegram_identity(tg_id: int, username: str | None, display_name: str | None = None) -> None:
    """Refresh Telegram identity with a low-cost throttle on every interaction."""
    tg_id = int(tg_id)
    if tg_id <= 0:
        return
    clean_username = normalize_username(username, tg_id)
    clean_display_name = re.sub(
        r"[\x00-\x1f\x7f]+", " ", str(display_name or "").strip()
    )[:160].strip()
    if clean_display_name.casefold() in {"none", "null", "undefined"}:
        clean_display_name = ""
    now = time.monotonic()
    due = now - _IDENTITY_REFRESHED_AT.get(tg_id, 0.0) >= IDENTITY_REFRESH_SECONDS
    with database_adapter.connect(config.DB_PATH, timeout=20) as connection:
        connection.execute("PRAGMA busy_timeout=20000")
        row = connection.execute("SELECT username,email,display_name FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        if row:
            stored_username = normalize_username(row[0], tg_id)
            stored_display_name = re.sub(r"[\x00-\x1f\x7f]+", " ", str(row[2] or "")).strip()
            if stored_display_name.casefold() in {"none", "null", "undefined"}:
                stored_display_name = ""
            # Update the username even when it becomes empty: Telegram users can
            # remove or change a handle, and an old handle must not live forever.
            if clean_username != stored_username or clean_display_name != stored_display_name:
                connection.execute(
                    """UPDATE users
                       SET username=?, display_name=?,
                           identity_source='telegram',identity_updated_at=CURRENT_TIMESTAMP
                       WHERE tg_id=?""",
                    (clean_username or None, clean_display_name or None, tg_id),
                )
    # Do not create a new local user merely because Telegram sent an update.
    # A new Telegram contact must pass referral registration from /start first.
    if not row:
        return
    if not due and row[1]:
        return
    try:
        if clean_username:
            recover_user_identity_sync(tg_id, clean_username, config.DB_PATH, False)
        _IDENTITY_REFRESHED_AT[tg_id] = now
    except Exception as error:
        logger.debug("Не удалось обновить Telegram-привязку %s: %s", tg_id, error)


async def _refresh_identity_background(
    tg_id: int, username: str | None, display_name: str | None = None
) -> None:
    try:
        await asyncio.to_thread(refresh_telegram_identity, tg_id, username, display_name)
    except Exception as error:
        logger.warning("Не удалось обновить Telegram-привязку %s в фоне: %s", tg_id, error)


class TelegramUpdateIdempotencyMiddleware(BaseMiddleware):
    """Prevent duplicate Telegram deliveries from reaching business handlers."""
    async def __call__(
        self,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        update_obj = event if getattr(event, "update_id", None) is not None else (data.get("event_update") or data.get("update"))
        raw_update_id = getattr(update_obj, "update_id", None) if update_obj is not None else None
        if raw_update_id is None:
            return await handler(event, data)
        update_id = int(raw_update_id)
        source = getattr(update_obj, "message", None)
        update_type = "message"
        if source is None:
            callback = getattr(update_obj, "callback_query", None)
            if callback is not None:
                source = getattr(callback, "message", None)
                update_type = "callback_query"
            else:
                edited = getattr(update_obj, "edited_message", None)
                if edited is not None:
                    source = edited
                    update_type = "edited_message"
        chat = getattr(source, "chat", None)
        chat_id = int(getattr(chat, "id", 0) or 0)
        message_id = int(getattr(source, "message_id", 0) or 0)
        dedup_message_id = message_id if update_type in {"message", "edited_message", "channel_post", "edited_channel_post"} else 0
        if update_id <= 0:
            return await handler(event, data)
        claimed = await asyncio.to_thread(
            user_events.claim_telegram_update,
            update_id,
            chat_id=chat_id,
            message_id=dedup_message_id,
            update_type=update_type,
            lease_seconds=int(getattr(config, "TELEGRAM_UPDATE_LEASE_SECONDS", 600)),
            db_path=config.DB_PATH,
        )
        if not claimed:
            logger.info(
                "telegram_duplicate_skipped update_id=%s chat_id=%s message_id=%s type=%s",
                update_id, chat_id, message_id, update_type,
            )
            return None
        data["telegram_update_id"] = update_id
        data["telegram_chat_id"] = chat_id
        data["telegram_message_id"] = message_id
        try:
            result = await handler(event, data)
        except Exception:
            await asyncio.to_thread(user_events.release_telegram_update, update_id, config.DB_PATH)
            raise
        await asyncio.to_thread(user_events.mark_telegram_update_processed, update_id, config.DB_PATH)
        return result


class EventJournalMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        middleware_started = time.monotonic()
        from_user = getattr(event, "from_user", None)
        source = event
        if from_user is None:
            for attr in (
                "message", "edited_message", "channel_post", "edited_channel_post",
                "business_message", "edited_business_message", "callback_query",
                "inline_query", "chosen_inline_result", "my_chat_member", "chat_member",
                "chat_join_request", "shipping_query", "pre_checkout_query",
                "poll_answer", "business_connection", "business_messages_deleted",
            ):
                candidate = getattr(event, attr, None)
                if candidate is None:
                    continue
                source = candidate
                from_user = getattr(candidate, "from_user", None) or getattr(candidate, "user", None)
                if from_user is not None:
                    break
        tg_id = int(getattr(from_user, "id", 0) or 0)
        username_for_journal = str(getattr(from_user, "username", "") or "")
        journal_actor_tokens = message_journal.set_actor(tg_id, username_for_journal)
        bot_instance = data.get("bot")
        # CallbackQuery must stay fast: any synchronous 3x-ui/SQLite work here can
        # make Telegram's callback token expire before the actual handler starts.
        is_callback = isinstance(source, CallbackQuery)
        is_message = isinstance(source, Message)
        if is_message and bot_instance is not None:
            chat_id = _event_chat_id(source) or tg_id
            if chat_id:
                _schedule_legacy_keyboard_cleanup(bot_instance, chat_id)
        if tg_id:
            username = str(getattr(from_user, "username", "") or "")
            display_name = str(getattr(from_user, "full_name", "") or "").strip()
            if is_message or is_callback:
                # Identity refresh may query 3x-ui when the local snapshot is stale.
                # It is maintenance work, not part of Telegram handler latency.
                _schedule_identity_refresh(tg_id, username, display_name)
            # Neither a draft nor its approval nonce belongs in chat history or a push.
            if (is_message and tg_id in config.ADMIN_IDS and
                    data.get("raw_state") in {FSMStates.wait_for_broadcast_msg.state, FSMStates.confirm_broadcast.state}):
                event_type, text, metadata = "admin_broadcast_input", "Подготовка рассылки", {}
            elif is_callback and str(source.data or "").startswith("broadcast:"):
                event_type, text, metadata = "admin_broadcast_action", "Проверка рассылки", {}
            elif (is_message and data.get("raw_state") == FSMStates.wait_for_holiday_guess.state
                  and re.fullmatch(r"[1-9]", (source.text or "").strip())):
                # Game moves are not new messages to support.
                event_type, text, metadata = "holiday_guess", "Ход в новогодней игре", {}
            else:
                event_type, text, metadata = incoming_event_payload(event, source)
            # Conversation history is useful but must not delay every Telegram
            # handler on a database round-trip.  Deduplication remains awaited
            # by the outer middleware; journaling is best-effort in background.
            _schedule_event_record(
                user_events.safe_record_event,
                tg_id,
                username=username,
                direction="in",
                event_type=event_type,
                text=text,
                actor=f"telegram:@{username}" if username else f"telegram:{tg_id}",
                metadata=metadata,
                db_path=config.DB_PATH,
                telegram_update_id=data.get("telegram_update_id"),
                telegram_chat_id=data.get("telegram_chat_id"),
                telegram_message_id=data.get("telegram_message_id"),
            )
            if is_message and str(event_type).startswith("telegram_"):
                try:
                    admin_username=str(getattr(config,"WEB_USERNAME","admin") or "admin").strip()
                    if admin_username:
                        _schedule_panel_push(
                            config.DB_PATH,
                            admin_username,
                            "Новое сообщение",
                            (text or f"Пользователь {tg_id}")[:500],
                            str(getattr(config, "WEB_PUBLIC_PREFIX", "") or "") + "/messages",
                            "incoming-message",
                            "high",
                        )
                except Exception as push_error:
                    logger.debug("Admin Web Push не отправлен: %s", push_error)
        handler_started = time.monotonic()
        outcome = "ok"
        try:
            return await handler(event, data)
        except Exception:
            outcome = "error"
            raise
        finally:
            threshold_ms = max(1, int(float(getattr(config, "SLOW_OPERATION_SECONDS", 1.0)) * 1000))
            handler_ms = int((time.monotonic() - handler_started) * 1000)
            total_ms = int((time.monotonic() - middleware_started) * 1000)
            handler_name = getattr(handler, "__qualname__", getattr(handler, "__name__", type(handler).__name__))
            if handler_ms >= threshold_ms:
                logger.warning(
                    "performance operation=telegram_handler handler=%s tg_id=%s event=%s duration_ms=%s outcome=%s",
                    handler_name, tg_id, type(event).__name__, handler_ms, outcome,
                )
            if total_ms >= threshold_ms:
                logger.warning(
                    "performance operation=telegram_update handler=%s tg_id=%s event=%s duration_ms=%s outcome=%s",
                    handler_name, tg_id, type(event).__name__, total_ms, outcome,
                )
            message_journal.reset_actor(journal_actor_tokens)


# Dispatcher must exist before decorators are evaluated at import time.
dp = Dispatcher(storage=MemoryStorage())
dp.update.outer_middleware(TelegramUpdateIdempotencyMiddleware())
dp.update.outer_middleware(EventJournalMiddleware())
dp.update.outer_middleware(InvitationAccessMiddleware())
bot: JournalBot | None = None

_panel_push_tasks: set[asyncio.Task] = set()
_event_journal_tasks: set[asyncio.Task] = set()
_background_identity_tasks: set[asyncio.Task] = set()
_background_identity_tg_ids: set[int] = set()
_legacy_keyboard_tasks: set[asyncio.Task] = set()

def _schedule_legacy_keyboard_cleanup(bot_instance: Bot, chat_id: int) -> None:
    async def runner():
        try:
            await ensure_legacy_reply_keyboard_removed(bot_instance, chat_id)
        except Exception as error:
            logger.debug("Не удалось фоново скрыть старую Telegram-клавиатуру %s: %s", chat_id, error)
    task = asyncio.create_task(runner())
    _legacy_keyboard_tasks.add(task)
    task.add_done_callback(_legacy_keyboard_tasks.discard)

def _schedule_identity_refresh(
    tg_id: int, username: str | None, display_name: str | None = None
) -> None:
    tg_id = int(tg_id or 0)
    if tg_id <= 0 or tg_id in _background_identity_tg_ids:
        return
    _background_identity_tg_ids.add(tg_id)
    async def runner():
        try:
            await _refresh_identity_background(tg_id, username, display_name)
        finally:
            _background_identity_tg_ids.discard(tg_id)
    task = asyncio.create_task(runner())
    _background_identity_tasks.add(task)
    task.add_done_callback(_background_identity_tasks.discard)

def _schedule_panel_push(*args) -> None:
    async def runner():
        try:
            await asyncio.to_thread(push_service.notify_panel, *args)
        except Exception as error:
            logger.debug("Admin Web Push task failed: %s", error)

    task = asyncio.create_task(runner())
    _panel_push_tasks.add(task)
    task.add_done_callback(_panel_push_tasks.discard)

def _schedule_event_record(function: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    async def runner() -> None:
        try:
            await asyncio.to_thread(function, *args, **kwargs)
        except Exception as error:
            logger.warning("Не удалось фоново записать событие Telegram: %s", error)

    task = asyncio.create_task(runner())
    _event_journal_tasks.add(task)
    task.add_done_callback(_event_journal_tasks.discard)

class FSMStates(StatesGroup):
    wait_for_holiday_guess = State()
    wait_for_receipt = State()
    wait_for_admin_msg = State()
    wait_for_user_support_msg = State()
    wait_for_broadcast_msg = State()
    confirm_broadcast = State()
    wait_for_manual_username = State()
    wait_for_referral_code = State()

MANUAL_USER_REQUEST_ID = 2704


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

def init_db():
    migrate_database()

init_db()

def db_get_user(tg_id: int) -> dict:
    conn = database_adapter.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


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
    if not path.startswith("/"): path = "/" + path
    prefix = cabinet_service.public_prefix()
    if prefix and (path == prefix or path.startswith(prefix + "/")): path = path[len(prefix):] or "/cabinet"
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


async def get_cabinet_markup_async(
    user_id: int,
    user: dict | None = None,
    username: str | None = None,
    display_name: str | None = None,
) -> Any:
    # The Telegram update contains fresher identity data than the DB can have
    # while a background refresh is still running. Synchronise it before the
    # personal cabinet URL is issued so the first cabinet page cannot show an
    # old/stale username (including a wrongly restored bot username).
    if username is not None or display_name is not None:
        try:
            await asyncio.to_thread(
                refresh_telegram_identity,
                int(user_id),
                username,
                display_name,
            )
        except Exception as error:
            logger.debug("Не удалось синхронно обновить identity кабинета %s: %s", user_id, error)
        user = await asyncio.to_thread(db_get_user, int(user_id))
    elif user is None:
        user = await asyncio.to_thread(db_get_user, int(user_id))
    return await asyncio.to_thread(get_cabinet_markup, int(user_id), user)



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

def new_year_greeting() -> str:
    """Resolve the current service-local theme on each screen, including after midnight."""
    from holiday_calendar import greeting
    return greeting(getattr(config, "BOT_NEW_YEAR_THEME", "auto"), now_local().date())


def new_year_garland() -> str:
    return "🔵 ─ ✧ ─ 🟢 ─ ✧ ─ 🔵"


def invitation_text(user_id: int) -> str:
    code = ensure_referral_code(int(user_id))
    icon = "❄️" if new_year_greeting() else "🎟"
    return f"{icon} <b>Ваш код приглашения</b>\n\n<code>{html.escape(code)}</code>\n\nПередайте этот 4-значный код знакомому для регистрации в боте.\n\n🎁 <b>Реферальная программа:</b> если приглашённый пользователь зарегистрируется по вашему коду и хотя бы один раз успешно оплатит подписку, вы получите <b>+10 бесплатных дней</b>. Бонус начисляется один раз за каждого приглашённого пользователя.\n\n⏱ <i>Код автоматически обновляется раз в 24 часа.</i> Старый код после обновления больше не подходит для новой регистрации."

def get_user_menu(user_id: int, user: dict | None = None, *, festive: bool | None = None,
                  speed_allowed: bool = False):
    """Render the menu, falling back to plain controls without a calendar provider."""
    if festive is None:
        calendar = globals().get("new_year_greeting")
        festive = bool(calendar and calendar())
    subscription_label = "🎄 Моя подписка" if festive else "📋 Моя подписка"
    active = has_active_subscription(user)
    special_term = bool(user and has_subscription(user) and user.get("expiry_time") not in (None, "")
                        and int(user["expiry_time"]) <= 0)
    builder = InlineKeyboardBuilder()
    if active or special_term:
        builder.button(text=subscription_label, style="primary", callback_data="menu:stats")
        if not special_term:
            builder.button(text="🔄 Продлить", style="success" if festive else None, callback_data="menu:buy")
    else:
        builder.button(text="💳 Купить подписку", style="primary", callback_data="menu:buy")
        builder.button(text=subscription_label, style="success" if festive else None, callback_data="menu:stats")
    # The subscription can belong to a family, but the daily turn is personal.
    game_mode = ""
    if festive and active and user and user.get("expiry_time") not in (None, "") and int(user["expiry_time"]) >= 0:
        game_mode = holiday_ui.offer(user_id)
        if game_mode:
            label = "🎄 Угадай число · VIP" if game_mode == "vip" else "🎁 Угадай число · +1 день"
            builder.button(text=label, callback_data=f"holiday:start:{now_local().date().isoformat()}")
    builder.button(text="📘 Подключение", callback_data="menu:faq")
    builder.button(text="🛜 Белые списки", callback_data="menu:whitelist")
    show_devices = bool(user and has_subscription(user))
    if show_devices:
        builder.button(text="📱 Устройства", callback_data="menu:devices")
    if user:
        builder.button(text="👥 Семья", callback_data="menu:family")
        builder.button(text="❄️ Пригласить" if festive else "🎟 Пригласить", callback_data="menu:invite")
    builder.button(text="🆘 Поддержка", callback_data="menu:support")
    personal_cabinet_url = get_personal_cabinet_url(user_id, user) if active else ""
    if personal_cabinet_url:
        builder.button(text="👤 Кабинет", url=personal_cabinet_url)
    if user_id in config.ADMIN_IDS:
        builder.button(text="🛠 Админ-панель", callback_data="menu:admin")
    show_speed = bool(speed_allowed and active and user and user.get("expiry_time") is not None
                      and int(user["expiry_time"]) >= 0)
    if show_speed:
        builder.button(text="Проверить скорость VPN", callback_data="menu:speed")
    community_url = str(getattr(config, "BOT_COMMUNITY_URL", "https://t.me/fargovpn") or "").strip()
    if community_url:
        builder.button(text="📣 Новости и сообщество", url=community_url)
    # Reserve a full row for the long community label, even with optional links.
    optional = int(show_devices) + int(bool(personal_cabinet_url)) + int(user_id in config.ADMIN_IDS)
    first = 2 if active and not special_term else 1
    pairs, single = divmod(5 - int(special_term) - first + 2 * bool(user) + optional, 2)
    builder.adjust(first, *([1] if game_mode else []),
                   *([2] * pairs + [1] * (single + int(show_speed) + bool(community_url))))
    return builder.as_markup()


def family_member_label(account: dict[str, Any]) -> str:
    """Return a useful display label even for older profile_accounts shapes."""
    tg_id = int(account.get("tg_id") or 0)
    label = str(account.get("label") or account.get("display_name") or "").strip()
    username = str(account.get("username") or "").strip().lstrip("@")
    if not label and username:
        label = f"@{username}"
    return (label or f"Telegram ID {tg_id}")[:40]


async def get_user_menu_async(
    user_id: int,
    user: dict | None = None,
    username: str | None = None,
    display_name: str | None = None,
    *,
    menu_client: dict | None = None,
):
    """Build a user keyboard while optionally synchronising the Telegram identity."""
    if username is not None or display_name is not None:
        try:
            await asyncio.to_thread(
                refresh_telegram_identity,
                int(user_id),
                username,
                display_name,
            )
        except Exception as error:
            logger.debug("Не удалось синхронно обновить identity меню %s: %s", user_id, error)
        profile_id = await asyncio.to_thread(billing.payment_profile_id, int(user_id), config.DB_PATH)
        saved = await asyncio.to_thread(db_get_user, profile_id)
        # A deferred deadline can exist only on the fresh 3x-ui card.
        if (saved and user and int(user.get("tg_id") or 0) == profile_id and user.get("email")
                and not user.get("expiry_snapshot_stale") and not user.get("stale")
                and user.get("email") == saved.get("email") and user.get("expiry_time") is not None):
            saved = {**saved, "expiry_time": user["expiry_time"]}
        user = saved
    elif user is None:
        profile_id = await asyncio.to_thread(billing.payment_profile_id, int(user_id), config.DB_PATH)
        user = await asyncio.to_thread(db_get_user, profile_id)
    speed_allowed = False
    if (user and user.get("email") and user.get("registration_status") == "active"
            and has_active_subscription(user)):
        if menu_client is None:
            menu_client = await get_client_from_panel(str(user["email"]))
        # A concurrent identity refresh may still hold the list lock on /start.
        # None asks allowed() to verify the owner's individual card, as on a tap.
        if not menu_client or menu_client.get("expiry_snapshot_stale") or menu_client.get("stale"):
            menu_client = None
        speed_allowed = await asyncio.to_thread(
            bot_speed.allowed, int(user_id), config.DB_PATH, menu_client=menu_client,
        )
    return await asyncio.to_thread(get_user_menu, int(user_id), user, speed_allowed=speed_allowed)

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


def admin_menu_text(*, festive: bool | None = None) -> str:
    """Short, structured entry screen for the Telegram admin keyboard."""
    if festive is None:
        calendar = globals().get("new_year_greeting")
        festive = bool(calendar and calendar())
    ornaments = "\n" + new_year_garland() if festive else ""
    icon = "🎄" if festive else "🛠"
    return (
        f"<b>{icon} Админ-панель · {html.escape(str(config.SERVICE_NAME))}</b>{ornaments}\n\n"
        "📊 Отчёты · пользователи и подписки\n"
        "💬 Коммуникации · сообщения и рассылка\n"
        "⚙️ Обслуживание · резервная копия и синхронизация с 3x-ui"
    )


def get_admin_menu(*, festive: bool | None = None):
    if festive is None:
        calendar = globals().get("new_year_greeting")
        festive = bool(calendar and calendar())
    builder = InlineKeyboardBuilder()
    builder.button(text="❄️ Сводка" if festive else "📊 Сводка", style="primary" if festive else None, callback_data="admin:summary")
    builder.button(text="👥 Пользователи", style="success" if festive else None, callback_data="admin:users")
    messages_url = get_messages_panel_url()
    if messages_url:
        builder.button(text="💬 Открыть сообщения", url=messages_url)
    builder.button(text="📋 Подписки", callback_data="admin:subscriptions")
    builder.button(text="🔑 Выдать доступ", callback_data="admin:grant")
    builder.button(text="✉ Рассылка", callback_data="admin:broadcast")
    builder.button(text="💾 Резервная копия", callback_data="admin:backup")
    builder.button(text="🔄 Синхронизация 3x-ui", callback_data="admin:sync")
    builder.button(text="🎄 Главное меню" if festive else "🏠 Главное меню", callback_data="menu:home")
    # Keep both long labels on their own rows on narrow Telegram clients.
    if messages_url:
        builder.adjust(2, 1, 2, 2, 1, 1)
    else:
        builder.adjust(2, 1, 1, 2, 1, 1)
    return builder.as_markup()


def get_whitelist_menu(*, platform: str = ""):
    builder = InlineKeyboardBuilder()
    if platform in whitelist_help.PLATFORMS:
        base = cabinet_service.public_web_base_url().rstrip("/")
        if base:
            apps = (("happ", "Happ"), ("incy", "Incy")) if platform == "ios" else (("happ", "Happ"),)
            for app_key, label in apps:
                for backup in (False, True):
                    if whitelist_help.subscription_url(config, platform, app_key, backup):
                        suffix = "?backup=1" if backup else ""
                        title = f"🛟 Запасная в {label}" if backup else f"⚡ Открыть в {label}"
                        builder.button(text=title, url=f"{base}/open-whitelist/{platform}/{app_key}{suffix}")
        app_url = whitelist_help.link(config, "WHITELIST_HAPP_URL")
        if app_url:
            builder.button(text="📲 Скачать Happ", url=app_url)
        if platform == "ios":
            incy_url = whitelist_help.link(config, "WHITELIST_INCY_URL")
            if incy_url:
                builder.button(text="📲 Скачать Incy", url=incy_url)
        builder.button(text="📱 Выбрать устройство", callback_data="menu:whitelist")
    else:
        for key, (label, _, _) in whitelist_help.PLATFORMS.items():
            builder.button(text=label, callback_data=f"whitelist:{key}")
    source = whitelist_help.link(config, "WHITELIST_SOURCE_URL")
    if source:
        builder.button(text="🔗 Источник подборок", url=source)
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(1)
    return builder.as_markup()


def get_connection_platform_menu():
    """Compact Telegram menu: choose device first, then native VPN client."""
    builder = InlineKeyboardBuilder()
    builder.button(text="🍎 iPhone / iPad", callback_data="connect:ios")
    builder.button(text="🤖 Android", callback_data="connect:android")
    builder.button(text="🛟 Если VPN не подключается", callback_data="faq:troubleshoot")
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(2, 1, 1)
    return builder.as_markup()

def _connection_app_markup(user_id: int, *, platform: str = ""):
    builder = InlineKeyboardBuilder()
    app_order = ([("incy", "🟢 INCY — открыть и импортировать"), ("happ", "⚡ HAPP — открыть и импортировать")]
                 if platform == "ios" else
                 [("happ", "⚡ HAPP — открыть и импортировать"), ("incy", "🟢 INCY — открыть и импортировать")])
    for app_key, label in app_order:
        launch_url = cabinet_service.make_app_launch_url(user_id, app_key)
        if launch_url:
            builder.button(text=label, url=launch_url)
    builder.button(text="📱 Выбрать устройство", callback_data="menu:faq")
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(1, 1, 2)
    return builder.as_markup()

def get_faq_menu():
    return get_connection_platform_menu()


def get_instruction_menu(*, include_store: bool = False):
    builder = InlineKeyboardBuilder()
    if include_store:
        builder.button(text="📲 Открыть Incy в App Store", url=INCY_APP_URL)
    builder.button(text="📚 Все инструкции", callback_data="menu:faq")
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(1)
    return builder.as_markup()


def home_text(*, first_visit: bool = False, summary: str = "") -> str:
    custom = str(getattr(config, "BOT_WELCOME_TEXT", "") or "").strip()
    if custom:
        rendered = custom.replace("{service}", str(config.SERVICE_NAME))
        return html.escape(rendered[:3500]) + ("\n\n" + summary if summary else "")
    intro = (
        f"👋 Добро пожаловать в <b>{html.escape(str(config.SERVICE_NAME))}</b>!"
        if first_visit else f"<b>🏠 {html.escape(str(config.SERVICE_NAME))}</b>"
    )
    greeting = new_year_greeting()
    if greeting:
        intro = f"<b>🎄 {html.escape(str(config.SERVICE_NAME))}</b>\n{greeting}\n{new_year_garland()}"
    return (
        intro + ("\n" + summary if summary else "") +
        "\n\nСсылка и срок — в разделе «Моя подписка»."
        "\nВыберите «Подключение» для настройки VPN."
        "\n\n<i>Работа зависит от вашей сети и доступности сервера.</i>"
    )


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


async def send_home(
    message: Message,
    user_id: int,
    username: str | None = None,
    display_name: str | None = None,
) -> None:
    profile_id = await asyncio.to_thread(billing.payment_profile_id, user_id, config.DB_PATH)
    user = await resolve_user(profile_id, None)
    summary = ""
    client = None
    if user:
        client = await get_client_from_panel(str(user.get("email") or ""))
        source = client or user
        expiry = int(source.get("expiry_time") or 0)
        enabled = bool(source.get("enable", True))
        now_ms = int(time.time() * 1000)
        label = billing.subscription_label({**user, **source}, now_ms)
        status = billing.subscription_status_emoji(label)
        if expiry > 0 and has_subscription(source):
            until = format_subscription_expiry(expiry)
            freshness = " · по последним данным" if not client or client.get("expiry_snapshot_stale") else ""
            summary = f"{status} {label} · до <code>{until}</code>{freshness}"
        else:
            summary = f"{status} {label}"
        if client:
            user = {**user, **client}
    else:
        summary = "🟡 Не зарегистрирован"
    await message.answer(
        home_text(summary=summary),
        parse_mode="HTML",
        reply_markup=await get_user_menu_async(
            user_id, user, username, display_name, menu_client=client or {},
        ),
    )


async def send_user_stats(
    message: Message,
    user_id: int,
    username: str | None,
    display_name: str | None = None,
) -> None:
    try:
        await asyncio.to_thread(
            refresh_telegram_identity, int(user_id), username, display_name
        )
    except Exception as error:
        logger.debug("Не удалось обновить identity перед кабинетом %s: %s", user_id, error)
    profile_id = await asyncio.to_thread(billing.payment_profile_id, user_id, config.DB_PATH)
    u = await resolve_user(profile_id, None)
    panel_client = await get_client_from_panel(str(u.get("email") or "")) if u else None
    source = panel_client or u
    status_label = billing.subscription_label(source)
    special_term = bool(has_subscription(source) and source.get("expiry_time") not in (None, "")
                        and int(source["expiry_time"]) <= 0)
    if not has_active_subscription(source):
        if special_term:
            await message.answer(f"{status_label}. Обратитесь в поддержку для проверки доступа. Платить не нужно.",
                                 reply_markup=payment_help_markup())
            return
        builder = InlineKeyboardBuilder()
        builder.button(text="💳 Купить подписку", callback_data="menu:buy")
        builder.button(text="🏠 Главное меню", callback_data="menu:home")
        builder.adjust(1)
        await message.answer(
            f"{billing.subscription_status_emoji(status_label)} {status_label}. "
            "Активной подписки нет. Сначала оплатите подписку, чтобы получить доступ к VPN.",
            reply_markup=builder.as_markup(),
        )
        return

    expiry = int(source.get("expiry_time") or 0)
    expiry_str = format_subscription_expiry(expiry)
    connection_status = "Ожидает первого подключения" if expiry < 0 else "🟢 Активен"
    freshness = " · по последним данным" if not panel_client or panel_client.get("expiry_snapshot_stale") else ""
    up_gb = bytes_to_gb(source.get("up", 0) or 0)
    down_gb = bytes_to_gb(source.get("down", 0) or 0)

    sub_id = str((panel_client or {}).get("sub_id") or u.get("sub_id") or "").strip()
    sub_url = (await asyncio.to_thread(current_subscription_url_sync, sub_id, fallback_base_url=str(getattr(config, "SUB_BASE_URL", "")))) if sub_id else ""
    total_tr = round(up_gb + down_gb, 2)
    subscription_line = (
        f"<code>{html.escape(sub_url)}</code>"
        if sub_url
        else "<i>Ссылка временно недоступна; обратитесь к администратору.</i>"
    )
    icon = "🎄" if new_year_greeting() else "📊"
    text = (
        f"<b>{icon} Подписка {html.escape(str(config.SERVICE_NAME))}</b>\n\n"
        f"📅 Срок до: <code>{html.escape(expiry_str)}</code>{freshness}\n"
        f"⚡ Статус: <b>{connection_status}</b>\n"
        f"📤 Отдано: <code>{up_gb} GB</code>\n"
        f"📥 Скачано: <code>{down_gb} GB</code>\n"
        f"🔄 Общий трафик: <code>{total_tr} GB</code>\n\n"
        f"🔗 <b>Ссылка подписки для Incy / HApp:</b>\n{subscription_line}"
    )
    builder = InlineKeyboardBuilder()
    builder.button(text="🍎 iPhone / iPad", callback_data="connect:ios")
    builder.button(text="🤖 Android", callback_data="connect:android")
    if not special_term:
        builder.button(text="🔄 Продлить", callback_data="menu:buy")
    else:
        builder.button(text="Поддержка", callback_data="menu:support")
    builder.button(text="📱 Устройства", callback_data="menu:devices")
    personal_cabinet_url = await asyncio.to_thread(get_personal_cabinet_url, user_id, u)
    if personal_cabinet_url:
        builder.button(text="👤 Кабинет на сайте", url=personal_cabinet_url)
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(2, 2, 1, 1)
    await message.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")


def payment_text() -> str:
    amount = int(round(float(getattr(config, "PAYMENT_PRICE", 0) or 0)))
    return payment_text_for_user(amount)


def purchase_cancel_markup(cancel_token: str):
    """Build a compact cancel button bound to one receipt-wait session."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✖️ Отменить ожидание чека",
        callback_data=f"purchase:cancel:{cancel_token}",
    )
    return builder.as_markup()


def purchase_cancel_token_matches(callback_data: str, current_token: str) -> bool:
    """Accept only the callback tied to the current receipt-wait session."""
    prefix = "purchase:cancel:"
    if not current_token or not callback_data.startswith(prefix):
        return False
    callback_token = callback_data[len(prefix):]
    return bool(callback_token) and secrets.compare_digest(callback_token, current_token)


async def start_purchase(
    message: Message,
    state: FSMContext,
    payer_tg_id: int | None = None,
) -> None:
    # CallbackQuery.message.from_user is the bot itself. For purchases opened
    # from an inline button, pass CallbackQuery.from_user.id explicitly.
    payer_id = int(payer_tg_id if payer_tg_id is not None else message.from_user.id)
    profile_id = await asyncio.to_thread(billing.payment_profile_id, payer_id, config.DB_PATH)
    # Older buttons and family members can reach this handler directly.
    profile = await asyncio.to_thread(db_get_user, profile_id)
    if profile and has_subscription(profile):
        live = await get_client_from_panel(str(profile["email"])) if profile.get("email") else None
        expiry = (live or profile).get("expiry_time")
        if expiry not in (None, "") and int(expiry) <= 0:
            notice = ("Срок начнётся при первом подключении." if int(expiry) < 0
                      else "У этой подписки нет даты окончания.")
            await message.answer(notice + " Продление не требуется. Если вы уже перевели деньги, "
                                 "напишите в поддержку и приложите чек.",
                                 reply_markup=payment_help_markup())
            return
    amount = await asyncio.to_thread(billing.expected_payment_amount, profile_id, config.DB_PATH)
    purchased_days = max(1, int(getattr(config, "SUBSCRIPTION_DAYS", 30) or 30))
    quote_data = await asyncio.to_thread(
        open_purchase_quote_sync, payer_id, profile_id, amount, purchased_days, config.DB_PATH
    )
    await state.set_state(FSMStates.wait_for_receipt)
    await message.answer(
        payment_text_for_user(quote_data["expected_amount"], quote_data["purchased_days"]),
        parse_mode="HTML",
        reply_markup=purchase_cancel_markup(quote_data["cancel_token"]),
    )


@dp.callback_query(F.data.startswith("purchase:cancel"))
async def cancel_receipt_wait(call: CallbackQuery, state: FSMContext):
    await safe_callback_answer(call)
    payer_id = int(call.from_user.id)
    quote_data = await asyncio.to_thread(get_purchase_quote_sync, payer_id, config.DB_PATH)
    current_token = str((quote_data or {}).get("cancel_token") or "")
    if not purchase_cancel_token_matches(str(call.data or ""), current_token):
        if call.message:
            await call.message.answer("Эта кнопка относится к предыдущему ожиданию чека. Текущая оплата не изменена.")
        return
    cancelled = await asyncio.to_thread(cancel_purchase_quote_sync, payer_id, current_token, config.DB_PATH)
    if not cancelled:
        if call.message:
            await call.message.answer("Ожидание чека уже завершено или отменено.")
        return
    if await state.get_state() == FSMStates.wait_for_receipt.state:
        await state.clear()
    if call.message:
        await call.message.answer(
            "Ожидание чека остановлено. Если вы уже отправили чек, он продолжит проверку. "
            "Если перевод уже сделан, обратитесь к администратору с чеком. "
            "Для нового перевода выберите покупку или продление подписки в меню.",
            reply_markup=payment_help_markup(),
        )


def purchase_quote_changed(
    previous_profile_id: int,
    previous_amount: int,
    current_profile_id: int,
    current_amount: int,
) -> bool:
    """Return whether payer ownership or the quoted subscription price changed."""
    return (
        int(previous_profile_id) != int(current_profile_id)
        or int(previous_amount) != int(current_amount)
    )


def payment_text_for_user(amount: int, days: int | None = None) -> str:
    quoted_days = max(1, int(SUBSCRIPTION_DAYS if days is None else days))
    return (
        f"<b>💳 Оплата подписки {html.escape(str(config.SERVICE_NAME))}</b>\n\n"
        f"• Цена: <code>{int(amount)}</code> ₽ / {quoted_days} дней\n"
        f"• Номер: <code>{html.escape(str(config.PAYMENT_PHONE))}</code>\n"
        f"• Банк: <b>{html.escape(str(config.PAYMENT_BANK))}</b>\n"
        f"• Получатель: <b>{html.escape(str(config.PAYMENT_RECEIVER))}</b>\n\n"
        "После перевода отправьте фото или скриншот чека в этот чат. Результат проверки придёт сюда."
    )


def payment_help_markup():
    builder = InlineKeyboardBuilder()
    builder.button(text="Поддержка", callback_data="menu:support")
    builder.button(text="Главное меню", callback_data="menu:home")
    return builder.as_markup()


async def start_support(message: Message, state: FSMContext) -> None:
    prompt = str(getattr(config, "BOT_SUPPORT_PROMPT", "") or "").strip()
    builder = InlineKeyboardBuilder()
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    await message.answer(
        prompt[:1500]
        or "💬 Напишите вопрос одним сообщением. Он появится у администратора и в истории веб-панели.",
        reply_markup=builder.as_markup(),
    )
    await state.set_state(FSMStates.wait_for_user_support_msg)

@dp.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    args = str(getattr(msg, "text", "") or "").split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else ""
    current_user = await asyncio.to_thread(db_get_user, int(msg.from_user.id))

    # A family invite can be accepted before the PIN check. Membership alone
    # grants no VPN entitlement; the existing registration gate remains in
    # force for all other bot features and linked-account broadcasts.
    if payload.startswith("family_"):
        try:
            if not current_user:
                await asyncio.to_thread(
                    registration_access.ensure_user_registration_state_sync,
                    int(msg.from_user.id),
                    getattr(msg.from_user, "username", None),
                    getattr(msg.from_user, "full_name", None),
                )
            owner = await asyncio.to_thread(
                billing.approve_profile_link_sync, payload[len("family_"):].strip(),
                int(msg.from_user.id), config.DB_PATH,
            )
            status = await asyncio.to_thread(
                registration_access.registration_state_sync, int(msg.from_user.id)
            )
            if status and status.status == registration_access.ACTIVE:
                answer = (
                    f"✅ Аккаунт добавлен к семейному профилю Telegram ID {owner}. "
                    "Регистрация завершена. Посмотрите статус общей подписки в разделе «Моя подписка» ниже."
                )
            else:
                answer = (
                    f"✅ Семейная привязка создана для профиля Telegram ID {owner}.\n\n"
                    "Чтобы завершить регистрацию, отправьте боту 4-значный код приглашения, "
                    "который вам передал уже зарегистрированный пользователь. Затем откройте «Моя подписка» "
                    "и проверьте статус общей подписки. Эту ссылку повторно открывать не нужно."
                )
            if status and status.status == registration_access.ACTIVE:
                await msg.answer(
                    answer,
                    reply_markup=await get_user_menu_async(
                        int(msg.from_user.id),
                        username=msg.from_user.username,
                        display_name=msg.from_user.full_name,
                    ),
                )
            else:
                await msg.answer(answer)
            try:
                await bot.send_message(owner, f"✅ К вашему семейному профилю привязан Telegram аккаунт {int(msg.from_user.id)}.")
            except Exception as notify_error:
                logger.info("Не удалось уведомить владельца о привязке семейного аккаунта: owner=%s error=%s", owner, notify_error)
        except Exception as error:
            await msg.answer(f"❌ Не удалось привязать аккаунт: {html.escape(str(error)[:300])}", parse_mode="HTML")
        return

    # The update-level invitation middleware is the authoritative access gate.
    # This defensive branch exists so a partially broken startup cannot turn
    # /start (including deep links) into an access bypass.
    if not current_user:
        await asyncio.to_thread(
            registration_access.ensure_user_registration_state_sync,
            int(msg.from_user.id),
            getattr(msg.from_user, "username", None),
            getattr(msg.from_user, "full_name", None),
        )
        await send_registration_prompt(bot, int(msg.chat.id))
        return
    registration_state = await asyncio.to_thread(
        registration_access.registration_state_sync, int(msg.from_user.id)
    )
    if not registration_state or registration_state.status != registration_access.ACTIVE:
        await send_registration_prompt(
            bot,
            int(msg.chat.id),
            blocked_until=int(registration_state.blocked_until) if registration_state else 0,
        )
        return

    if payload == "support":
        await state.clear()
        await start_support(msg, state)
        return
    if payload in {"renew", "buy", "purchase"}:
        await state.clear()
        await start_purchase(msg, state)
        return
    if payload.startswith("cablogin_"):
        token = payload[len("cablogin_"):].strip()
        try:
            active = await asyncio.to_thread(
                __import__("webapp")._cabinet_active_user, int(msg.from_user.id)
            )
        except Exception:
            active = None
        if not active:
            await msg.answer("❌ Личный кабинет доступен только пользователям с оформленной подпиской.")
            return
        try:
            ok = await asyncio.to_thread(
                __import__("webapp")._cabinet_resolve_login_request, token, int(msg.from_user.id)
            )
        except Exception as error:
            logger.warning("Ошибка подтверждения входа в кабинет: %s", error)
            ok = False
        if not ok:
            await msg.answer("❌ Запрос входа недействителен или уже использован.")
            return
        cabinet_url = get_cabinet_url()
        if cabinet_url:
            await msg.answer(
                "✅ Telegram подтверждён. Нажмите кнопку, чтобы открыть личный кабинет.",
                reply_markup=await get_cabinet_markup_async(
                    int(msg.from_user.id),
                    active,
                    msg.from_user.username,
                    msg.from_user.full_name,
                ),
            )
        else:
            await msg.answer("✅ Telegram подтверждён. Публичный адрес кабинета пока не настроен.")
        return
    if payload.startswith("bind_"):
        token = payload[5:].strip()
        def _load_bind_request():
            with database_adapter.connect(config.DB_PATH, timeout=20) as connection:
                return connection.execute(
                    "SELECT local_tg_id,expires_at,consumed_at FROM telegram_link_requests WHERE token=?",
                    (token,),
                ).fetchone()
        row = await asyncio.to_thread(_load_bind_request)
        if not row:
            await msg.answer("❌ Ссылка привязки недействительна или уже удалена.")
            return
        if row[2]:
            await msg.answer("ℹ️ Эта ссылка уже использовалась.")
            return
        if str(row[1]) < datetime.utcnow().replace(tzinfo=None).isoformat(timespec="seconds"):
            await msg.answer("❌ Срок действия ссылки истёк. Попросите администратора создать новую.")
            return
        try:
            bound = await asyncio.to_thread(
                bind_database_user_tg_id_sync,
                int(row[0]),
                int(msg.from_user.id),
                str(getattr(msg.from_user, "username", "") or ""),
                config.DB_PATH,
            )
            if not bound:
                raise RuntimeError("Не удалось привязать Telegram ID")
            await asyncio.to_thread(
                registration_access.authorize_admin_user_sync,
                int(msg.from_user.id),
                getattr(msg.from_user, "username", None),
                getattr(msg.from_user, "full_name", None),
                "telegram:bind",
            )
            def _consume_bind_request() -> None:
                with database_adapter.connect(config.DB_PATH, timeout=20) as connection:
                    connection.execute(
                        "UPDATE telegram_link_requests SET consumed_at=CURRENT_TIMESTAMP,resolved_tg_id=? WHERE token=?",
                        (int(msg.from_user.id), token),
                    )
                    connection.commit()
            await asyncio.to_thread(_consume_bind_request)
            await msg.answer(
                "✅ Telegram успешно привязан. Теперь администратор увидит ваш Telegram ID в панели."
            )
        except Exception as error:
            await msg.answer(
                f"❌ Не удалось выполнить привязку: {html.escape(str(error)[:400])}",
                parse_mode="HTML",
            )
        return
    await state.clear()
    await asyncio.to_thread(ensure_referral_code, int(msg.from_user.id))
    await send_home(
        msg,
        msg.from_user.id,
        msg.from_user.username,
        msg.from_user.full_name,
    )


@dp.message(PendingInviteCodeFilter())
async def process_referral_code(msg: Message, state: FSMContext):
    if not msg.from_user:
        return
    code = registration_access.normalize_invitation_code(str(msg.text or ""))
    if code is None:
        await send_registration_prompt(bot, int(msg.chat.id))
        return
    try:
        result = await asyncio.to_thread(
            registration_access.register_with_invitation_sync,
            int(msg.from_user.id),
            getattr(msg.from_user, "username", None),
            code,
            getattr(msg.from_user, "full_name", None),
        )
    except Exception:
        logger.exception(
            "Не удалось зарегистрировать пользователя по коду: tg_id=%s",
            int(msg.from_user.id),
        )
        await msg.answer(
            "❌ Временная ошибка регистрации. Попробуйте ввести код ещё раз через несколько секунд."
        )
        return

    if result.status == "blocked":
        await send_registration_prompt(
            bot, int(msg.chat.id), blocked_until=result.blocked_until
        )
        return
    if result.status == "already_active":
        await state.clear()
        await send_home(
            msg,
            int(msg.from_user.id),
            msg.from_user.username,
            msg.from_user.full_name,
        )
        return
    if result.registered:
        await state.clear()
        owner = result.owner or {}
        owner_label = get_display_name(owner, int(owner.get("tg_id") or 0))
        try:
            reply_markup = await get_user_menu_async(
                int(msg.from_user.id),
                username=msg.from_user.username,
                display_name=msg.from_user.full_name,
            )
        except Exception:
            logger.exception(
                "Не удалось построить меню после регистрации: tg_id=%s",
                int(msg.from_user.id),
            )
            reply_markup = None
        with message_journal.service_message():
            await msg.answer(
                f"Авторизация подтверждена, добро пожаловать в FargoVPN. Вы зарегистрированы по коду от {owner_label}",
                reply_markup=reply_markup,
            )
        _schedule_event_record(
            user_events.safe_record_event,
            int(msg.from_user.id),
            username=str(getattr(msg.from_user, "username", "") or ""),
            direction="system",
            event_type="referral_registered",
            text=f"Регистрация по приглашению пользователя {owner_label}",
            actor="telegram",
            metadata={
                "referral_code": code,
                "referred_by_tg_id": int(owner.get("tg_id") or 0),
            },
            db_path=config.DB_PATH,
        )
        _schedule_event_record(
            referral_rewards.register_referral_if_needed,
            int(msg.from_user.id),
            config.DB_PATH,
        )
        return

    if result.status == "invalid_code":
        try:
            attempt = await asyncio.to_thread(
                registration_access.record_failed_invitation_attempt_sync,
                int(msg.from_user.id),
            )
        except Exception:
            logger.exception(
                "Не удалось записать неудачную попытку кода: tg_id=%s",
                int(msg.from_user.id),
            )
            attempt = None
        if attempt and attempt.status == "blocked":
            for admin_id in getattr(config, "ADMIN_IDS", []):
                try:
                    await bot.send_message(
                        int(admin_id),
                        "⚠️ <b>Подозрительный перебор кода приглашения</b>\n\n"
                        f"Telegram ID: <code>{int(msg.from_user.id)}</code>\n"
                        f"Попыток: <b>{int(attempt.attempt_count)}</b>\n"
                        f"Блокировка до: <code>{int(attempt.blocked_until)}</code>",
                        parse_mode="HTML",
                    )
                except Exception as error:
                    logger.warning("Не удалось уведомить администратора о переборе: %s", error)
            await send_registration_prompt(
                bot, int(msg.chat.id), blocked_until=attempt.blocked_until
            )
            return
        await msg.answer(
            "❌ Такой код не найден. Попросите зарегистрированного пользователя дать вам свой личный 4-значный код."
        )
        return

    if result.status == "race_lost":
        await msg.answer("ℹ️ Регистрация уже обрабатывается. Отправьте /start ещё раз через несколько секунд.")
        return

    await send_registration_prompt(bot, int(msg.chat.id))

@dp.callback_query(F.data.startswith("holiday:"))
async def holiday_button(call: CallbackQuery, state: FSMContext):
    if await holiday_ui.handle_button(
        call, state, FSMStates.wait_for_holiday_guess, safe_callback_answer, new_year_greeting,
    ):
        await send_home(call.message, call.from_user.id)


@dp.callback_query(F.data.startswith("menu:"))
async def dynamic_user_menu(call: CallbackQuery, state: FSMContext):
    if not call.message:
        await safe_callback_answer(call)
        return
    action = str(call.data or "").split(":", 1)[-1]
    user_id = int(call.from_user.id)
    if action == "admin" and user_id not in config.ADMIN_IDS:
        await safe_callback_answer(call, "Недостаточно прав", show_alert=True)
        return
    await safe_callback_answer(call)
    if action == "speed":
        if call.message.chat.type != "private" or int(call.message.chat.id) != user_id:
            return
        text = await asyncio.to_thread(bot_speed.report, user_id, config.DB_PATH)
        await call.message.answer(text, reply_markup=bot_speed.back(), parse_mode="HTML")
        return
    if action == "devices":
        await state.clear()
        await send_device_list(call.message, user_id)
        return
    if action == "invite":
        user = await asyncio.to_thread(db_get_user, int(call.from_user.id))
        if not user:
            await call.message.answer("❌ Профиль ещё не зарегистрирован.")
        else:
            await call.message.answer(invitation_text(int(call.from_user.id)), parse_mode="HTML", reply_markup=await get_user_menu_async(
                int(call.from_user.id), user, call.from_user.username, call.from_user.full_name
            ))
        return
    if action == "family":
        profile_id = await asyncio.to_thread(billing.profile_owner, user_id, config.DB_PATH)
        if profile_id != user_id:
            await call.message.answer("Этот аккаунт уже использует семейную подписку. Управлять участниками может владелец профиля.")
            return
        accounts = await asyncio.to_thread(billing.profile_accounts, user_id, config.DB_PATH)
        builder = InlineKeyboardBuilder()
        if len(accounts) < 4:
            builder.button(text="➕ Создать ссылку · 30 мин", callback_data="family:create")
        for account in accounts:
            member_id = int(account["tg_id"])
            if member_id != user_id:
                member_name = family_member_label(account)
                builder.button(text=f"❌ Отвязать {member_name}", callback_data=f"family:remove:{member_id}")
        builder.button(text="🏠 Главное меню", callback_data="menu:home")
        builder.adjust(1)
        icon = "❄️" if new_year_greeting() else "👨‍👩‍👧‍👦"
        await call.message.answer(
            f"<b>{icon} Семейный доступ</b>\n\nВ профиле {len(accounts)} из 4 аккаунтов. Дополнительные аккаунты получают ту же подписку и рассылки FargoVPN.",
            parse_mode="HTML", reply_markup=builder.as_markup(),
        )
        return
    if action == "home":
        await state.clear()
        await send_home(
            call.message,
            user_id,
            call.from_user.username,
            call.from_user.full_name,
        )
    elif action == "stats":
        await state.clear()
        await send_user_stats(
            call.message,
            user_id,
            call.from_user.username,
            call.from_user.full_name,
        )
    elif action == "buy":
        await start_purchase(call.message, state, payer_tg_id=user_id)
    elif action == "support":
        await start_support(call.message, state)
    elif action == "faq":
        await state.clear()
        await call.message.answer(
            "<b>📘 Подключение</b>\n\n"
            "1. Откройте «Моя подписка», проверьте срок и скопируйте ссылку.\n"
            "2. Выберите устройство, затем приложение.\n"
            "3. Разрешите браузеру открыть приложение, сохраните подписку и выберите сервер.\n\n"
            "Если импорт не начался, скопируйте ссылку со страницы запуска и добавьте её в приложении вручную.\n"
            "Если подключение не удалось, откройте раздел «Если VPN не подключается».",
            parse_mode="HTML",
            reply_markup=get_faq_menu(),
        )
    elif action == "whitelist":
        await state.clear()
        await call.message.answer(
            whitelist_help.overview_text(),
            parse_mode="HTML",
            reply_markup=get_whitelist_menu(),
            disable_web_page_preview=True,
        )
    elif action == "admin":
        await state.clear()
        festive = bool(new_year_greeting())
        await call.message.answer(
            admin_menu_text(festive=festive),
            parse_mode="HTML",
            reply_markup=get_admin_menu(festive=festive),
        )


async def send_device_list(message: Message, actor_id: int, page: int = 1) -> None:
    if not message or not message.chat or message.chat.type != 'private' or int(message.chat.id) != int(actor_id):
        return
    try:
        owner, devices = await asyncio.to_thread(bot_devices.list_for_actor, actor_id, config.DB_PATH, db_get_user)
        text, markup = bot_devices.render_list(actor_id, owner, devices, page)
        await message.answer(text, parse_mode='HTML', reply_markup=markup)
    except PermissionError:
        await message.answer('Устройства доступны пользователям с оформленной подпиской.')
    except Exception as error:
        logger.warning('Не удалось получить список устройств (%s)', type(error).__name__)
        await message.answer('Не удалось загрузить устройства. Попробуйте позже.')


@dp.callback_query(F.data.startswith('device:'))
async def device_callbacks(call: CallbackQuery):
    if not call.message or not call.from_user or not call.message.chat or call.message.chat.type != 'private' or int(call.message.chat.id) != int(call.from_user.id):
        await safe_callback_answer(call, 'Откройте устройства в личном чате', show_alert=True)
        return
    actor = int(call.from_user.id)
    parts = str(call.data or '').split(':')
    if len(parts) != 3 or parts[1] not in {'page', 'ask', 'delete'} or not parts[2].isdigit():
        await safe_callback_answer(call, 'Некорректное действие', show_alert=True)
        return
    value = int(parts[2])
    if value < 1 or value > 2_147_483_647:
        await safe_callback_answer(call, 'Некорректное действие', show_alert=True)
        return
    await safe_callback_answer(call)
    try:
        if parts[1] == 'page':
            await send_device_list(call.message, actor, value)
            return
        if parts[1] == 'ask':
            owner, devices = await asyncio.to_thread(bot_devices.list_for_actor, actor, config.DB_PATH, db_get_user)
            if owner != actor:
                raise PermissionError('Только владелец может удалять устройства')
            matches = [item for item in devices if int(item.get('id') or 0) == value]
            if len(matches) != 1:
                raise ValueError('Устройство не найдено')
            await call.message.answer(bot_devices.render_confirmation(matches[0]), parse_mode='HTML', reply_markup=bot_devices.confirmation_keyboard(value))
            return
        await asyncio.to_thread(bot_devices.delete_for_actor, actor, value, config.DB_PATH, db_get_user)
        await call.message.answer('Запись устройства удалена. Оно может появиться снова при обновлении подписки.')
        await send_device_list(call.message, actor)
    except PermissionError:
        await call.message.answer('Удалять записи устройств может только владелец профиля.')
    except Exception as error:
        logger.warning('Не удалось выполнить действие с устройством (%s)', type(error).__name__)
        await call.message.answer('Не удалось выполнить действие. Обновите список устройств и попробуйте снова.')


@dp.callback_query(F.data.startswith("whitelist:"))
async def whitelist_platform_callbacks(call: CallbackQuery, state: FSMContext):
    await safe_callback_answer(call)
    if not call.message or not call.from_user:
        return
    await state.clear()
    platform = str(call.data or "").split(":", 1)[-1]
    if platform not in whitelist_help.PLATFORMS:
        await call.message.answer(
            whitelist_help.overview_text(), parse_mode="HTML",
            reply_markup=get_whitelist_menu(), disable_web_page_preview=True,
        )
        return
    await call.message.answer(
        whitelist_help.instruction_text(
            config, platform, auto_import=bool(cabinet_service.public_web_base_url())
        ), parse_mode="HTML",
        reply_markup=get_whitelist_menu(platform=platform), disable_web_page_preview=True,
    )


@dp.callback_query(F.data.startswith("connect:"))
async def connection_platform_callbacks(call: CallbackQuery, state: FSMContext):
    await safe_callback_answer(call)
    await state.clear()
    if not call.message or not call.from_user:
        return
    platform = str(call.data or "").split(":", 1)[-1]
    platform_label = {"ios": "🍎 iPhone / iPad", "android": "🤖 Android"}.get(platform, "📱 Устройство")
    profile_id = await asyncio.to_thread(billing.payment_profile_id, int(call.from_user.id), config.DB_PATH)
    user = await resolve_user(profile_id, None)
    if not user or not str(user.get("sub_id") or "").strip():
        await call.message.answer(
            "❌ Активная подписка не найдена. Сначала оформите или продлите VPN.",
            reply_markup=await get_user_menu_async(
                int(call.from_user.id), user, call.from_user.username, call.from_user.full_name
            ),
        )
        return
    await call.message.answer(
        f"<b>{platform_label}</b>\n\n"
        "Выберите приложение. Кнопка откроет страницу FargoVPN и передаст ссылку в клиент. "
        "Если браузер запросит разрешение, подтвердите переход. Сохраните подписку в приложении и выберите сервер. "
        "Если приложение не открылось, скопируйте ссылку на странице и добавьте её вручную.",
        parse_mode="HTML",
        reply_markup=await asyncio.to_thread(_connection_app_markup, int(call.from_user.id), platform=platform),
    )


@dp.callback_query(F.data.startswith("family:"))
async def family_callbacks(call: CallbackQuery):
    await safe_callback_answer(call)
    if not call.message or not call.from_user:
        return
    user_id = int(call.from_user.id)
    action = str(call.data or "").split(":")
    try:
        owner = await asyncio.to_thread(billing.profile_owner, user_id, config.DB_PATH)
        if owner != user_id:
            raise ValueError("Управлять семейным профилем может только его владелец")
        if len(action) >= 2 and action[1] == "create":
            token = await asyncio.to_thread(billing.create_profile_link_request_sync, user_id, config.DB_PATH, 1800)
            me = await bot.get_me()
            link = f"https://t.me/{me.username}?start=family_{token}"
            await call.message.answer(
                "🔗 Одноразовая ссылка привязки действует 30 минут. Отправьте её человеку, которого хотите добавить. "
                "После открытия ссылки ему нужно отдельно отправить боту 4-значный код приглашения от зарегистрированного пользователя. "
                "После проверки кода откройте «Моя подписка» и проверьте статус семейной подписки.\n\n" + link,
                disable_web_page_preview=True,
            )
            return
        if len(action) == 3 and action[1] == "remove" and action[2] == "cancel":
            await call.message.answer("Отвязка отменена. Участники семейного профиля не изменились.")
            return
        if len(action) == 3 and action[1] == "remove":
            member_id = int(action[2])
            accounts = await asyncio.to_thread(billing.profile_accounts, user_id, config.DB_PATH)
            member = next((item for item in accounts if int(item["tg_id"]) == member_id and member_id != user_id), None)
            if member is None:
                raise ValueError("Этот аккаунт не найден среди участников семейного профиля")
            label = family_member_label(member)[:60]
            builder = InlineKeyboardBuilder()
            builder.button(text="✅ Да, отвязать", callback_data=f"family:remove:confirm:{member_id}")
            builder.button(text="↩️ Отмена", callback_data="family:remove:cancel")
            builder.adjust(1)
            await call.message.answer(
                f"Отвязать аккаунт «{html.escape(label)}» от семейного профиля? "
                "Доступ к общей подписке у него прекратится.",
                reply_markup=builder.as_markup(),
                parse_mode="HTML",
            )
            return
        if len(action) == 4 and action[1:3] == ["remove", "confirm"]:
            member_id = int(action[3])
            await asyncio.to_thread(billing.unlink_profile_member_sync, user_id, member_id, config.DB_PATH)
            await call.message.answer(f"✅ Аккаунт {member_id} отвязан от семейного профиля.")
            try:
                await bot.send_message(member_id, "ℹ️ Владелец отвязал ваш Telegram аккаунт от семейного профиля FargoVPN.")
            except Exception as notify_error:
                logger.info("Не удалось уведомить отвязанного участника: member=%s error=%s", member_id, notify_error)
            accounts = await asyncio.to_thread(billing.profile_accounts, user_id, config.DB_PATH)
            builder = InlineKeyboardBuilder()
            if len(accounts) < 4:
                builder.button(text="➕ Создать ссылку · 30 мин", callback_data="family:create")
            for account in accounts:
                member = int(account["tg_id"])
                if member != user_id:
                    name = family_member_label(account)
                    builder.button(text=f"❌ Отвязать {name}", callback_data=f"family:remove:{member}")
            builder.button(text="🏠 Главное меню", callback_data="menu:home")
            builder.adjust(1)
            await call.message.answer(f"Участников: {len(accounts)} из 4.", reply_markup=builder.as_markup())
            return
        raise ValueError("Неизвестное действие семейного профиля")
    except Exception as error:
        await call.message.answer(f"❌ {html.escape(str(error)[:300])}", parse_mode="HTML")

@dp.callback_query(F.data.startswith("faq:"))
async def faq_callbacks(call: CallbackQuery, state: FSMContext):
    await safe_callback_answer(call)
    await state.clear()
    if not call.message:
        return
    action = str(call.data or "").split(":", 1)[-1]
    if action == "incy":
        text = (
            "<b>📱 Подключение через Incy</b>\n\n"
            "1. Проверьте срок в разделе «Моя подписка».\n"
            "2. Нажмите «INCY — открыть и импортировать» и разрешите браузеру перейти в приложение.\n"
            "3. Сохраните подписку, обновите список серверов, выберите сервер и нажмите подключение.\n\n"
            "Если Incy не открылся, скопируйте ссылку на странице FargoVPN и добавьте её в Incy через импорт по URL. "
            "При запросе iOS разрешите создание VPN-конфигурации."
        )
        await call.message.answer(
            text + "\n\n👇 Можно открыть приложение прямо сейчас:",
            parse_mode="HTML",
            reply_markup=await asyncio.to_thread(_connection_app_markup, int(call.from_user.id) if call.from_user else 0),
        )
    elif action == "happ":
        await call.message.answer(
            "<b>📘 Подключение через HApp</b>\n\n"
            "1. Проверьте срок в разделе «Моя подписка».\n"
            "2. Нажмите «HAPP — открыть и импортировать» и разрешите браузеру перейти в приложение.\n"
            "3. Сохраните подписку, обновите список серверов, выберите сервер и нажмите подключение.\n\n"
            "Если HApp не открылся, скопируйте ссылку на странице FargoVPN и добавьте её в приложении вручную по URL.",
            parse_mode="HTML",
            reply_markup=await asyncio.to_thread(_connection_app_markup, int(call.from_user.id) if call.from_user else 0),
        )
    elif action == "troubleshoot":
        await call.message.answer(
            "<b>🛟 Если VPN не подключается</b>\n\n"
            "1. В «Моя подписка» проверьте срок и статус.\n"
            "2. В приложении обновите подписку и убедитесь, что выбран её профиль.\n"
            "3. Попробуйте другой сервер или протокол. Отключите другой VPN; на iOS также проверьте Private Relay.\n"
            "4. Перезапустите приложение и проверьте интернет-соединение.\n\n"
            "Если ошибка остаётся, напишите в поддержку: модель и версию ОС, приложение и его версию, сервер и точный текст ошибки. "
            "Не отправляйте ссылку подписки или коды доступа.",
            parse_mode="HTML",
            reply_markup=get_instruction_menu(),
        )

@dp.callback_query(F.data == "show_instruction")
async def process_instruction(call: CallbackQuery):
    await safe_callback_answer(call)
    await call.message.answer(
        "<b>📘 Подключение через HApp</b>\n\n"
        "1. В «Моя подписка» проверьте срок и скопируйте ссылку.\n"
        "2. В HApp выберите добавление подписки по URL и вставьте ссылку.\n"
        "3. Сохраните подписку, обновите список серверов, выберите сервер и проверьте подключение.\n\n"
        "Если автоматический импорт не сработал, используйте копирование ссылки на странице запуска приложения.",
        parse_mode="HTML",
        reply_markup=get_instruction_menu(),
    )


async def prompt_admin_grant(msg: Message, state: FSMContext) -> None:
    keyboard = ReplyKeyboardMarkup(
        keyboard=[[
            KeyboardButton(
                text="🔎 Выбрать в Telegram",
                request_users=KeyboardButtonRequestUsers(
                    request_id=MANUAL_USER_REQUEST_ID,
                    user_is_bot=False,
                    max_quantity=1,
                    request_name=True,
                    request_username=True,
                ),
            )
        ], [KeyboardButton(text="✖ Отменить выдачу")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await msg.answer(
        f"<b>Выдать доступ на {SUBSCRIPTION_DAYS} дн.</b>\n\n"
        "Выберите человека в Telegram или пришлите ID и ник, например <code>123456789 ivan</code>.\n"
        "Для локального доступа без Telegram пришлите только ник, например <code>ivan</code>.\n\n"
        "Доступ будет выдан сразу. Для отмены нажмите /cancel.",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    await state.set_state(FSMStates.wait_for_manual_username)


async def prompt_admin_broadcast(msg: Message, state: FSMContext) -> None:
    builder = InlineKeyboardBuilder()
    builder.button(text="✖ Отменить рассылку", callback_data="admin:cancel")
    await state.clear()
    await state.set_state(FSMStates.wait_for_broadcast_msg)
    prompt = await msg.answer(
        "<b>Рассылка пользователям</b>\n\n"
        "Пришлите текст, фото, документ или видео. Перед отправкой бот покажет черновик и попросит подтверждение.",
        parse_mode="HTML", reply_markup=builder.as_markup(),
    )
    if prompt and await state.get_state() == FSMStates.wait_for_broadcast_msg.state:
        await state.set_data({"broadcast_prompt": prompt.message_id})


# A navigation tap on an older message must disarm the next-message admin forms.
@dp.callback_query.middleware()
async def leave_admin_form(handler, event: CallbackQuery, data: dict):
    raw_state = data.get("raw_state")
    action = event.data or ""
    navigation = ("admin:", "menu:", "crm_page:", "crmv_", "faq:", "connect:",
                  "whitelist:", "device:", "family:", "show_instruction")
    if raw_state == FSMStates.wait_for_holiday_guess.state and action.startswith(navigation):
        await data["state"].clear()
    if (
        raw_state in {FSMStates.wait_for_broadcast_msg.state, FSMStates.confirm_broadcast.state, FSMStates.wait_for_manual_username.state}
        and event.from_user.id in config.ADMIN_IDS and event.message
        and action != "admin:cancel" and action.startswith(navigation)
    ):
        await data["state"].clear()
        if raw_state == FSMStates.wait_for_manual_username.state:
            await event.message.answer("Выдача отменена.", reply_markup=ReplyKeyboardRemove())
    return await handler(event, data)


async def clear_admin_form(msg: Message, state: FSMContext) -> None:
    current = await state.get_state()
    if current == FSMStates.wait_for_holiday_guess.state:
        await state.clear()
        return
    if msg.from_user.id not in config.ADMIN_IDS:
        return
    if current in {FSMStates.wait_for_broadcast_msg.state, FSMStates.confirm_broadcast.state, FSMStates.wait_for_manual_username.state}:
        await state.clear()
        if current == FSMStates.wait_for_manual_username.state:
            await msg.answer("Выдача отменена.", reply_markup=ReplyKeyboardRemove())


# Register commands and old reply buttons before free-text form handlers.
@dp.message(FSMStates.wait_for_holiday_guess, Command("cancel"), F.chat.type == "private")
async def cancel_holiday_guess(msg: Message, state: FSMContext):
    await state.clear()
    await send_home(msg, msg.from_user.id)


@dp.message(Command("cancel"), F.from_user.id.in_(config.ADMIN_IDS))
@dp.message(F.text.in_({"✖ Отменить выдачу", "❌ Отмена рассылки"}), F.from_user.id.in_(config.ADMIN_IDS))
async def cancel_admin_input(msg: Message, state: FSMContext):
    current = await state.get_state()
    if current not in {FSMStates.wait_for_manual_username.state, FSMStates.wait_for_broadcast_msg.state, FSMStates.confirm_broadcast.state}:
        await msg.answer("Нет активной выдачи или рассылки.", reply_markup=ReplyKeyboardRemove())
        return
    await state.clear()
    if current == FSMStates.wait_for_manual_username.state:
        await msg.answer("Выдача отменена.", reply_markup=ReplyKeyboardRemove())
    label = "Админ-меню" if current == FSMStates.wait_for_manual_username.state else "Рассылка отменена."
    await msg.answer(label, reply_markup=get_admin_menu())


@dp.message(Command("backup"))
async def cmd_backup(msg: Message, state: FSMContext):
    if msg.from_user.id not in config.ADMIN_IDS:
        return
    await clear_admin_form(msg, state)
    await run_admin_backup(msg)


@dp.message(Command("cabinet"))
async def cmd_cabinet(msg: Message, state: FSMContext):
    await clear_admin_form(msg, state)
    if not get_cabinet_url() or not bool(getattr(config, "CABINET_ENABLED", True)):
        await msg.answer("❌ Личный кабинет сейчас недоступен.")
        return
    user = await resolve_user(msg.from_user.id, msg.from_user.username)
    if not user:
        await msg.answer("❌ Личный кабинет доступен только пользователям с оформленной подпиской.")
        return
    await msg.answer("👤 Откройте личный кабинет на сайте. Ссылка персональная — не пересылайте её другим:", reply_markup=await get_cabinet_markup_async(
        int(msg.from_user.id), user, msg.from_user.username, msg.from_user.full_name
    ))

@dp.message(lambda m: m.from_user and m.from_user.id in config.ADMIN_IDS and m.text and "Администратора" in m.text)
@dp.message(Command("admin"), F.from_user.id.in_(config.ADMIN_IDS))
async def cmd_admin_kb(msg: Message, state: FSMContext):
    if msg.from_user.id in config.ADMIN_IDS:
        if await state.get_state() == FSMStates.wait_for_manual_username.state:
            await msg.answer("Выдача отменена.", reply_markup=ReplyKeyboardRemove())
        await state.clear()
        festive = bool(new_year_greeting())
        await msg.answer(
            admin_menu_text(festive=festive),
            parse_mode="HTML",
            reply_markup=get_admin_menu(festive=festive),
        )

@dp.message(lambda m: m.from_user and m.from_user.id in config.ADMIN_IDS and m.text and "Синхронизация" in m.text)
async def cmd_sync_button(msg: Message, state: FSMContext):
    if msg.from_user.id not in config.ADMIN_IDS:
        return
    await clear_admin_form(msg, state)
    await run_admin_sync(msg)

@dp.message(lambda m: m.from_user and m.from_user.id in config.ADMIN_IDS and m.text and "Управление" in m.text)
async def crm_main(msg: Message, state: FSMContext):
    if msg.from_user.id not in config.ADMIN_IDS:
        return
    await clear_admin_form(msg, state)
    await send_crm_list(msg)

@dp.message(lambda m: m.text and "Выйти" in m.text)
async def back_to_user_menu(msg: Message, state: FSMContext):
    await clear_admin_form(msg, state)
    await send_home(
        msg,
        msg.from_user.id,
        msg.from_user.username,
        msg.from_user.full_name,
    )

@dp.message(lambda m: m.from_user and m.from_user.id in config.ADMIN_IDS and m.text and "Подписки и уведомления" in m.text)
async def admin_subscriptions_report(msg: Message, state: FSMContext):
    if msg.from_user.id not in config.ADMIN_IDS:
        return
    await clear_admin_form(msg, state)
    await send_subscription_report(msg)


@dp.message(lambda m: m.from_user and m.from_user.id in config.ADMIN_IDS and m.text and "Рассылка" in m.text)
async def broad_start(msg: Message, state: FSMContext):
    if msg.from_user.id in config.ADMIN_IDS:
        await prompt_admin_broadcast(msg, state)


@dp.message(lambda m: m.from_user and m.from_user.id in config.ADMIN_IDS and m.text and "вручную" in m.text)
async def manual_grant_start(msg: Message, state: FSMContext):
    if msg.from_user.id in config.ADMIN_IDS:
        await prompt_admin_grant(msg, state)


@dp.message(lambda m: m.text and ("Моя подписка" in m.text or "Статистика" in m.text))
async def user_stats(msg: Message, state: FSMContext):
    await clear_admin_form(msg, state)
    await send_user_stats(
        msg,
        msg.from_user.id,
        msg.from_user.username,
        msg.from_user.full_name,
    )

@dp.message(lambda m: m.text and "Купить" in m.text)
async def buy_vpn(msg: Message, state: FSMContext):
    await start_purchase(msg, state)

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


def mark_receipt_error(payment_id: int) -> None:
    conn = database_adapter.connect(config.DB_PATH)
    try:
        conn.execute(
            """UPDATE payments SET ocr_status='error', last_error=CONCAT_WS(' ', NULLIF(last_error,''), CAST(? AS TEXT))
               WHERE id=? AND COALESCE(status,'pending')='pending' AND ocr_status='checking'""",
            ("Чек не удалось загрузить или проверить. Сверьте поступление вручную.", int(payment_id)),
        )
        conn.commit()
    finally:
        conn.close()


async def notify_payment_payer(payer_id: int | None, owner_id: int, payment_id: int, approved: bool) -> None:
    push_service.schedule_event("payment-approved" if approved else "payment-declined")
    notice = payer_notice(payer_id, owner_id, payment_id, approved)
    if notice is None:
        return
    recipient, text = notice
    try:
        with message_journal.service_message():
            await bot.send_message(chat_id=recipient, text=text, reply_markup=None if approved else payment_help_markup())
    except Exception as error:
        logger.warning("Не доставлено уведомление плательщику по чеку %s (%s)", payment_id, type(error).__name__)


async def send_subscription_activated(user_id: int, subscription) -> str:
    expiry_date = format_subscription_expiry(subscription.expiry_time)
    action = "активирована" if subscription.created else "продлена"
    try:
        with message_journal.service_message():
            await bot.send_message(
                chat_id=user_id,
                text=(
                    f"🎉 Ваша подписка {html.escape(str(config.SERVICE_NAME))} успешно {action} до "
                    f"<code>{expiry_date}</code>!\nСсылка подписки доступна в разделе «📋 Моя подписка»."
                ),
                parse_mode="HTML",
            )
    except Exception as error:
        logger.warning("Подписка активирована, но уведомление пользователю %s не доставлено: %s", user_id, error)
    return expiry_date


async def send_referral_reward_notification(referral: dict | None) -> None:
    if not isinstance(referral, dict):
        return
    if referral.get("status") == referral_rewards.RECONCILE:
        for admin_id in getattr(config, "ADMIN_IDS", []):
            try:
                with message_journal.service_message():
                    await bot.send_message(chat_id=admin_id, text=("⚠️ Оплата подтверждена. Требуется ручная сверка реферального бонуса: "
                        f"пригласивший ID {int(referral.get('referrer_tg_id') or 0)}, приглашённый ID {int(referral.get('referred_tg_id') or 0)}. "
                        "Не начисляйте бонус повторно до проверки 3x-ui."))
            except Exception as error:
                logger.warning("Не доставлено уведомление о ручной сверке реферального бонуса администратору %s: %s", admin_id, error)
        return
    if referral.get("status") != referral_rewards.GRANTED or referral.get("already_processed"):
        return
    referrer_id = int(referral.get("referrer_tg_id") or 0)
    referred_id = int(referral.get("referred_tg_id") or 0)
    if referrer_id <= 0 or referrer_id == referred_id:
        return
    try:
        with message_journal.service_message():
            await bot.send_message(
                chat_id=referrer_id,
                text=(
                    "🎉 Новый реферал!\n\n"
                    "Приглашённый пользователь впервые успешно оплатил подписку.\n"
                    f"Вам начислено +{referral_rewards.REWARD_DAYS} бесплатных дней."
                ),
            )
    except Exception as error:
        logger.warning("Реферальный бонус начислен, но уведомление TG %s не доставлено: %s", referrer_id, error)


async def send_receipt_to_admin(msg: Message, admin_id: int, file_id: str, caption: str, reply_markup=None) -> None:
    with message_journal.service_message():
        if msg.photo:
            await bot.send_photo(
                chat_id=admin_id,
                photo=file_id,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        else:
            await bot.send_document(
                chat_id=admin_id,
                document=file_id,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )


class ActivePurchaseReceiptFilter(BaseFilter):
    async def __call__(self, msg: Message, state: FSMContext) -> bool | dict:
        if not msg.from_user or msg.chat.type != "private":
            return False
        active_state = await state.get_state()
        if active_state not in (None, FSMStates.wait_for_receipt.state, FSMStates.wait_for_holiday_guess.state):
            return False
        quote_data = await asyncio.to_thread(
            get_purchase_quote_sync, int(msg.from_user.id), config.DB_PATH,
            include_submitted=active_state == FSMStates.wait_for_receipt.state,
        )
        if quote_data or active_state == FSMStates.wait_for_receipt.state:
            return {"purchase_data": quote_data}
        return False


@dp.message(F.photo, ActivePurchaseReceiptFilter())
@dp.message(F.document, ActivePurchaseReceiptFilter())
async def process_receipt_photo(msg: Message, state: FSMContext, purchase_data: dict | None):
    if msg.photo:
        file_id = msg.photo[-1].file_id
    elif msg.document:
        filename = str(msg.document.file_name or "").lower()
        mime_type = str(msg.document.mime_type or "").lower()
        if not (mime_type.startswith("image/") or filename.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"))):
            await msg.answer("Этот файл не подходит для проверки. Пришлите фото чека или его скриншот в формате PNG или JPG.")
            return
        file_id = msg.document.file_id
    else:
        return

    if not purchase_data:
        await msg.answer("Срок действия реквизитов истёк. Если перевод уже сделан, обратитесь к администратору с чеком.")
        return

    purchase_token = str(purchase_data["purchase_token"])
    payer_id = int(msg.from_user.id)
    current_profile_id = await asyncio.to_thread(billing.payment_profile_id, payer_id, config.DB_PATH)
    current_amount = await asyncio.to_thread(billing.expected_payment_amount, current_profile_id, config.DB_PATH)
    billing_tg_id = int(purchase_data["billing_tg_id"])
    expected_amount = int(purchase_data["expected_amount"])
    purchased_days = int(purchase_data["purchased_days"])
    needs_manual_review = purchase_quote_changed(
        billing_tg_id, expected_amount, current_profile_id, current_amount
    )

    submit_limit = await asyncio.to_thread(
        rate_limit.consume,
        f"telegram:{int(msg.from_user.id)}",
        "receipt",
        int(getattr(config, "RECEIPT_SUBMIT_LIMIT", 5)),
        int(getattr(config, "RECEIPT_SUBMIT_WINDOW_SECONDS", 3600)),
    )
    if not submit_limit.allowed:
        await msg.answer(
            f"⏳ Слишком много чеков. Повторите через {max(1, submit_limit.retry_after // 60 + 1)} мин."
        )
        return

    ocr_enabled = bool(getattr(config, "RECEIPT_OCR_ENABLED", True))
    payment_id, created, review_reason = await asyncio.to_thread(
        record_quoted_receipt_sync, payer_id, purchase_token, msg.from_user.username or "",
        file_id, needs_manual_review, config.DB_PATH, ocr_required=ocr_enabled,
    )
    if not created:
        if payment_id:
            await msg.answer(review_reason or f"Чек №{payment_id} уже принят. Повторно отправлять его не нужно.",
                             reply_markup=payment_help_markup())
        else:
            await msg.answer("Реквизиты больше не действуют. Если перевод уже сделан, обратитесь к администратору с чеком.")
        return

    needs_manual_review = bool(review_reason)

    async def finish_receipt_wait() -> None:
        current_quote = await asyncio.to_thread(get_purchase_quote_sync, payer_id, config.DB_PATH)
        if ((current_quote or {}).get("purchase_token") == purchase_token
                and await state.get_state() == FSMStates.wait_for_receipt.state):
            await state.clear()

    # Receipt is durable. A failed Telegram reply must never cancel processing.
    acknowledged = False
    try:
        await msg.answer(f"Чек №{payment_id} сохранён и ждёт проверки. Повторно отправлять его не нужно.",
                         reply_markup=payment_help_markup())
        acknowledged = True
    except Exception as error:
        logger.warning("Не доставлен номер чека %s (%s)", payment_id, type(error).__name__)

    # Admin browser/PWA notification for every newly submitted payment.
    # Telegram receipt delivery remains unchanged and is handled below.
    try:
        admin_username = str(getattr(config, "WEB_USERNAME", "admin") or "admin").strip()
        price, receipt = payment_amounts(expected_amount, None, "checking" if ocr_enabled else "manual")
        payer_label = telegram_display_label(msg.from_user.id, msg.from_user.username)
        payment_url = str(getattr(config, "WEB_PUBLIC_PREFIX", "") or "") + "/payments"
        _schedule_panel_push(
            config.DB_PATH,
            admin_username,
            "Получен чек об оплате",
            f"Чек #{payment_id} от {payer_label} · По тарифу {price} · На чеке — {receipt}",
            payment_url,
            "payment-received",
            "high",
        )
    except Exception as push_error:
        logger.debug("Admin payment Web Push не отправлен: %s", push_error)

    analysis: ReceiptAnalysis | None = None
    approval = None
    activation_attempted = False
    if ocr_enabled:
        try:
            content, _media_type, _filename = await asyncio.to_thread(
                download_telegram_file,
                config.BOT_TOKEN,
                file_id,
                45.0,
            )
            analysis = await asyncio.to_thread(
                analyze_payment_receipt,
                config.DB_PATH,
                payment_id,
                content,
                **receipt_ocr_options(expected_amount),
            )
            if analysis.status == "ignored":
                # A moderator already closed the receipt or took over a stale OCR job.
                # Do not recreate actionable buttons or report a stale decision.
                await finish_receipt_wait()
                return
            if analysis.passed and not needs_manual_review and bool(getattr(config, "RECEIPT_AUTO_APPROVE", True)):
                activation_attempted = True
                approval = await asyncio.to_thread(
                    approve_payment_sync,
                    payment_id,
                    "ocr:auto",
                    SUBSCRIPTION_DAYS,
                    config.DB_PATH,
                )
        except Exception as error:
            # Media transport exceptions may contain a private download URL.
            logger.warning("Ошибка обработки чека %s (%s)", payment_id, type(error).__name__)
            if analysis is None:
                await asyncio.to_thread(mark_receipt_error, payment_id)

    automatically_approved = bool(approval and approval.success and not approval.already_processed and approval.subscription)
    if approval and approval.success and approval.already_processed:
        await finish_receipt_wait()
        return
    needs_reconciliation = False
    if activation_attempted and not automatically_approved:
        # A failed response can follow an applied extension. Only a pending
        # receipt may receive a new approval/decline keyboard.
        try:
            current = await asyncio.to_thread(_payment_review_row, payment_id)
        except Exception as error:
            logger.warning("Статус чека %s не подтверждён (%s)", payment_id, type(error).__name__)
            current = None
        if current and current.get("status") in {"approved", "declined"}:
            await finish_receipt_wait()
            return
        needs_reconciliation = not current or (current.get("status") or "pending") != "pending"
        needs_manual_review = needs_manual_review or bool(current and current.get("quote_needs_review"))
    if automatically_approved:
        push_service.schedule_event("payment-approved")
        subscription = approval.subscription
        if int(subscription.tg_id) != payer_id:
            await send_subscription_activated(int(subscription.tg_id), subscription)
        await send_referral_reward_notification(approval.referral)
        expiry_date = format_subscription_expiry(subscription.expiry_time)
        action = "активирована" if subscription.created else "продлена"
        user_reply = (
            f"✅ Чек распознан и подтверждён автоматически. Подписка {action} до "
            f"<code>{expiry_date}</code>. Выдано {purchased_days} дней по выбранному тарифу."
        )
    else:
        push_service.schedule_event("payment-review")
        user_reply = f"⏳ Чек №{payment_id} сохранён и ждёт проверки. Повторно отправлять его не нужно."
        if needs_reconciliation:
            user_reply = (f"Чек №{payment_id} сохранён. Пока не удалось подтвердить срок подписки. "
                          "Администратор сверит данные. Повторно платить или отправлять чек не нужно.")

    receipt_user_label = html.escape(telegram_display_label(msg.from_user.id, msg.from_user.username))
    price, receipt = payment_amounts(expected_amount, analysis.amount if analysis else None,
                                     analysis.status if analysis else "manual")
    amounts = f"По тарифу <b>{price}</b>\nНа чеке <b>{receipt}</b>"
    user_info = (
        f"📑 Чек #{payment_id} от {receipt_user_label} "
        f"(ID: <code>{msg.from_user.id}</code>)\n{amounts}"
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
            f"📑 Чек #{payment_id} · ID <code>{msg.from_user.id}</code>\n{amounts}\n\n"
            + ("✅ Подтверждено автоматически. " if automatically_approved else "")
            + "Откройте подробности проверки в веб-панели."
        )
    for admin_id in config.ADMIN_IDS:
        try:
            await send_receipt_to_admin(msg, admin_id, file_id, admin_caption, builder)
        except Exception as error:
            logger.error("Ошибка отправки чека админу %s: %s", admin_id, error)
    if needs_reconciliation:
        await msg.answer(user_reply, reply_markup=payment_help_markup())
    elif automatically_approved or not acknowledged:
        await msg.answer(user_reply, reply_markup=await get_user_menu_async(
            msg.from_user.id, username=msg.from_user.username, display_name=msg.from_user.full_name
        ), parse_mode="HTML")
    await finish_receipt_wait()

@dp.message(lambda m: m.text and "Связь" in m.text)
async def support_request(msg: Message, state: FSMContext):
    await start_support(msg, state)

@dp.message(FSMStates.wait_for_user_support_msg)
async def process_support_msg(msg: Message, state: FSMContext):
    support_text = str(msg.text or msg.caption or "").strip()
    media = telegram_message_media(msg)
    if not support_text and not media:
        await msg.answer("Пожалуйста, отправьте текст, фотографию или видео.")
        return
    support_limit = await asyncio.to_thread(
        rate_limit.consume,
        f"telegram:{int(msg.from_user.id)}",
        "support",
        int(getattr(config, "SUPPORT_MESSAGE_LIMIT", 10)),
        int(getattr(config, "SUPPORT_MESSAGE_WINDOW_SECONDS", 600)),
    )
    if not support_limit.allowed:
        await msg.answer(
            f"⏳ Слишком много обращений. Повторите через {max(1, support_limit.retry_after // 60 + 1)} мин."
        )
        return
    await asyncio.to_thread(
        user_events.safe_record_event,
        msg.from_user.id,
        username=msg.from_user.username,
        direction="in",
        event_type="support_forwarded",
        text=support_text or (f"[{media.get('kind')}]" if media else "Обращение без текста"),
        actor="telegram_user",
        metadata={"media": media} if media else None,
        db_path=config.DB_PATH,
    )
    media_label = ""
    if media:
        media_label = "фотографию" if media.get("kind") == "photo" else "видео" if media.get("kind") == "video" else "файл"
    delivered_admins = 0
    for admin_id in config.ADMIN_IDS:
        try:
            heading = (
                f"📬 Поддержка от {telegram_display_label(msg.from_user.id, msg.from_user.username)} "
                f"(ID: {msg.from_user.id})"
            )
            if media_label:
                heading += f" прислал(а) {media_label}."
            if support_text and not media:
                heading += f":\n\n{support_text}"
            await bot.send_message(chat_id=admin_id, text=heading)
            if media:
                await bot.copy_message(
                    chat_id=admin_id,
                    from_chat_id=msg.chat.id,
                    message_id=msg.message_id,
                )
            delivered_admins += 1
        except Exception as error:
            logger.warning("Не удалось доставить обращение админу %s: %s", admin_id, error)
    if delivered_admins:
        delivery_text = f"✅ Сообщение доставлено администраторам ({delivered_admins}). Ответ придёт в этот чат."
    else:
        delivery_text = "⚠️ Не удалось доставить обращение администраторам. Попробуйте позже."
    await msg.answer(delivery_text, reply_markup=await get_user_menu_async(
        msg.from_user.id, username=msg.from_user.username, display_name=msg.from_user.full_name
    ))
    await state.clear()


async def send_crm_list(message: Message, page_no: int = 1, edit: bool = False) -> None:
    page_no = max(1, int(page_no))
    page_size = 10
    def _load_crm_users():
        with database_adapter.connect(config.DB_PATH, timeout=20) as connection:
            return connection.execute(
                """SELECT tg_id,
                          COALESCE(u.username,'') AS username,
                          display_name,enable,expiry_time,uuid,email,sub_id,
                          registration_status,COALESCE(notes,'') AS notes
                     FROM users u
                    ORDER BY LOWER(COALESCE(NULLIF(u.username,''),NULLIF(u.notes,''),NULLIF(u.display_name,''),'')),u.tg_id
                    LIMIT ? OFFSET ?""", (page_size + 1, (page_no - 1) * page_size)
            ).fetchall()
    rows = await asyncio.to_thread(_load_crm_users)
    if not rows:
        await message.answer("Пользователей пока нет.", reply_markup=get_admin_menu())
        return
    has_next = len(rows) > page_size
    rows = rows[:page_size]
    family_profiles = await asyncio.to_thread(
        billing.family_profile_map, config.DB_PATH, telegram_ids=[int(row[0]) for row in rows]
    )
    builder = InlineKeyboardBuilder()
    for tg_id, username, display_name, enabled, expiry, uuid_value, email, sub_id, registration, notes in rows:
        account = {
            "tg_id": int(tg_id),
            "username": str(username or ""),
            "display_name": str(display_name or ""),
            "registration_status": str(registration or "active"),
            "enable": bool(enabled),
            "expiry_time": int(expiry or 0),
            "uuid": str(uuid_value or ""),
            "email": str(email or ""),
            "sub_id": str(sub_id or ""),
            "notes": str(notes or ""),
        }
        account.update(family_profiles.get(int(tg_id), {}))
        state = billing.subscription_label(account)
        icon = billing.subscription_status_emoji(state)
        label = billing.telegram_identity_label(int(tg_id), account["username"], account["display_name"], str(notes or ""))
        builder.button(text=f"{icon} {label} · {state}"[:48], callback_data=f"crmv_{tg_id}")
    if page_no > 1:
        builder.button(text="← Назад", callback_data=f"crm_page:{page_no - 1}")
    if has_next:
        builder.button(text="Далее →", callback_data=f"crm_page:{page_no + 1}")
    builder.button(text="← Админ-меню", callback_data="menu:admin")
    paging = int(page_no > 1) + int(has_next)
    builder.adjust(*([1] * len(rows)), *([paging] if paging else []), 1)
    text = f"<b>👥 Пользователи · страница {page_no}</b>\n\nПоказано: {len(rows)}. Нажмите на пользователя, чтобы открыть карточку."
    if edit and hasattr(message, 'edit_text'):
        try:
            await message.edit_text(text, reply_markup=builder.as_markup(), parse_mode='HTML')
            return
        except TelegramBadRequest:
            pass
    await message.answer(text, reply_markup=builder.as_markup(), parse_mode='HTML')


async def run_admin_sync(message: Message) -> None:
    await message.answer("⏳ Получаю актуальные данные из 3x-ui…")
    success = await sync_panel_to_db()
    await message.answer(
        "✅ Пользователи и трафик синхронизированы."
        if success
        else "❌ Синхронизация не выполнена. Проверьте доступность и токен 3x-ui.",
        reply_markup=get_admin_menu(),
    )


def admin_summary_text() -> str:
    """Compact operational snapshot for the Telegram admin menu."""
    now_ms = int(time.time() * 1000)
    week_ms = now_ms + 7 * 86_400_000
    with database_adapter.connect(config.DB_PATH, timeout=20) as connection:
        total, active, expiring = connection.execute(
            """SELECT COUNT(*),
            SUM(CASE WHEN enable=1 AND COALESCE(registration_status,'active')='active'
                AND (COALESCE(uuid,'')<>'' OR COALESCE(email,'')<>'' OR COALESCE(sub_id,'')<>'')
                AND (expiry_time<=0 OR expiry_time>?) THEN 1 ELSE 0 END),
            SUM(CASE WHEN enable=1 AND COALESCE(registration_status,'active')='active'
                AND (COALESCE(uuid,'')<>'' OR COALESCE(email,'')<>'' OR COALESCE(sub_id,'')<>'')
                AND expiry_time>? AND expiry_time<=? THEN 1 ELSE 0 END)
            FROM users""",
            (now_ms, now_ms, week_ms),
        ).fetchone()
        pending = connection.execute("SELECT COUNT(*) FROM payments WHERE status='pending'").fetchone()[0]
    unread = 0
    try:
        unread = user_events.unread_summary(db_path=config.DB_PATH)["messages"]
    except DBAPIError:
        logger.warning("Не удалось прочитать счётчик непрочитанных сообщений для сводки")
    return (
        "<b>📊 СВОДКА СЕРВИСА</b>\n"
        f"<code>Версия {html.escape(current_version())}</code>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "<b>👥 Пользователи и подписки</b>\n"
        f"• Всего пользователей: <b>{int(total or 0)}</b>\n"
        f"• Активных подписок: <b>{int(active or 0)}</b>\n"
        f"• Истекают за 7 дней: <b>{int(expiring or 0)}</b>\n\n"
        "<b>💳 Платежи</b>\n"
        f"• Ожидают проверки: <b>{int(pending or 0)}</b>\n\n"
        "<b>💬 Коммуникации</b>\n"
        f"• Непрочитанных сообщений: <b>{int(unread or 0)}</b>\n"
        "━━━━━━━━━━━━━━━━━━"
    )


def subscription_report_text(page_no: int = 1, filter_key: str = "all") -> str:
    with database_adapter.connect(config.DB_PATH, timeout=20) as connection:
        return subscription_report.render(connection, page_no, filter_key)


def subscription_report_keyboard(page_no: int, total_pages: int, filter_key: str = 'all'):
    """Create compact page navigation without adding buttons to a single-page list."""
    builder = InlineKeyboardBuilder()
    for label, key in [('Все','all'),('Скоро','soon'),('Активные','active'),('Истекли','expired'),('Отключены','disabled'),('Без подписки','unpaid')]:
        builder.button(text=('✓ ' if filter_key == key else '') + label, callback_data=f'admin:subscriptions:filter:{key}:1')
    nav_count = 0
    if page_no > 1:
        builder.button(text="◀", callback_data=f"admin:subscriptions:filter:{filter_key}:{page_no - 1}")
        nav_count += 1
    if total_pages > 1:
        builder.button(text=f"{page_no}/{total_pages}", callback_data=f"admin:subscriptions:filter:{filter_key}:{page_no}")
        nav_count += 1
    if page_no < total_pages:
        builder.button(text="▶", callback_data=f"admin:subscriptions:filter:{filter_key}:{page_no + 1}")
        nav_count += 1
    builder.button(text="← Админ-меню", callback_data="menu:admin")
    builder.adjust(*([3, 3] + ([nav_count] if nav_count else []) + [1]))
    return builder.as_markup()

async def send_subscription_report(message: Message, page_no: int = 1, edit: bool = False, filter_key: str = 'all') -> None:
    # Keep the synchronous PostgreSQL query off the Telegram event loop.
    text = await asyncio.to_thread(subscription_report_text, page_no, filter_key)
    match = re.search(r"Страница\s+(\d+)/(\d+)", text)
    current_page, total_pages = (int(match.group(1)), int(match.group(2))) if match else (1, 1)
    chunks = split_subscription_report(text, max_length=3900)
    for index, chunk in enumerate(chunks):
        last = index == len(chunks) - 1
        keyboard = subscription_report_keyboard(current_page, total_pages, filter_key) if last else None
        if edit and len(chunks) == 1 and hasattr(message, "edit_text"):
            try:
                await message.edit_text(chunk, parse_mode="HTML", reply_markup=keyboard)
            except TelegramBadRequest as error:
                if 'message is not modified' not in str(error).lower():
                    raise
        else:
            await message.answer(
                chunk,
                parse_mode="HTML",
                reply_markup=keyboard,
            )


async def run_admin_backup(message: Message) -> None:
    """Request the single systemd backup service without blocking the bot loop."""
    try:
        detail = await asyncio.to_thread(request_backup_now)
        logger.info("Manual backup requested via single service: %s", detail)
        await message.answer(
            "💾 <b>Резервная копия запущена</b>\n\n"
            "Архивирование и отправка выполняются единой службой vpn-service-backup. "
            "Прогресс: откройте «Журналы» и выберите «Процесс бэкапа · live».",
            parse_mode="HTML",
            reply_markup=get_admin_menu(),
        )
    except Exception as error:  # noqa: BLE001
        logger.exception("Ошибка запуска ручной резервной копии")
        await message.answer("Не удалось запустить резервную копию. Проверьте журнал службы.", reply_markup=get_admin_menu())


@dp.callback_query(F.data.startswith("admin:"))
async def dynamic_admin_menu(call: CallbackQuery, state: FSMContext):
    if call.from_user.id not in config.ADMIN_IDS:
        await safe_callback_answer(call, "Недостаточно прав", show_alert=True)
        return
    action = str(call.data or "").split(":", 1)[-1]
    subscription_page = None
    subscription_filter = 'all'
    filter_match = re.fullmatch(r'subscriptions:filter:(all|soon|active|expired|disabled|unpaid):([1-9][0-9]{0,4})', action)
    if filter_match:
        subscription_filter = filter_match.group(1)
        subscription_page = int(filter_match.group(2))
        action = 'subscriptions:page'
    page_match = re.fullmatch(r"subscriptions:page:(current|[1-9][0-9]{0,4})", action)
    if page_match:
        if page_match.group(1) == "current":
            await safe_callback_answer(call)
            return
        subscription_page = 1 if page_match.group(1) == "current" else int(page_match.group(1))
        action = "subscriptions:page"
    if action in {"subscriptions", "subscriptions:page"}:
        await safe_callback_answer(call, "Формирую отчёт подписок…")
    else:
        await safe_callback_answer(call)
    if not call.message:
        return
    if action == "summary":
        await call.message.answer(await asyncio.to_thread(admin_summary_text), parse_mode="HTML", reply_markup=get_admin_menu())
    elif action == "users":
        await send_crm_list(call.message)
    elif action == "sync":
        await run_admin_sync(call.message)
    elif action == "subscriptions" or action == "subscriptions:page":
        try:
            if subscription_page is None:
                await send_subscription_report(call.message)
            else:
                await send_subscription_report(call.message, subscription_page, edit=True, filter_key=subscription_filter)
        except Exception:
            logger.exception("Не удалось отправить отчёт подписок из Telegram-админки")
            try:
                await call.message.answer(
                    "❌ Не удалось сформировать или отправить отчёт подписок. "
                    "Проверьте журнал бота и повторите попытку.",
                    reply_markup=get_admin_menu(),
                )
            except Exception:
                logger.exception("Не удалось отправить администратору уведомление об ошибке отчёта")
    elif action == "backup":
        await run_admin_backup(call.message)
    elif action == "broadcast":
        await prompt_admin_broadcast(call.message, state)
    elif action == "grant":
        await prompt_admin_grant(call.message, state)
    elif action == "cancel":
        if (
            await state.get_state() != FSMStates.wait_for_broadcast_msg.state
            or (await state.get_data()).get("broadcast_prompt") != call.message.message_id
        ):
            await call.message.answer("Эта кнопка устарела. Для отмены текущего действия нажмите /cancel.")
            return
        await state.clear()
        await call.message.answer("Рассылка отменена.", reply_markup=get_admin_menu())
    else:
        await call.message.answer("Эта кнопка устарела. Выберите раздел.", reply_markup=get_admin_menu())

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


@dp.callback_query(F.data.startswith("review:back:"))
async def cancel_payment_review(call: CallbackQuery):
    await payment_review(call, "back")


@dp.callback_query(F.data.startswith("review:approve:"))
@dp.callback_query(F.data.startswith("approve_"))
async def handle_pay_approve_callback(call: CallbackQuery):
    try:
        payment_id = await payment_review(call, "approve")
        if not payment_id:
            return
        result = await asyncio.to_thread(
            approve_payment_sync,
            payment_id,
            str(call.from_user.id),
            SUBSCRIPTION_DAYS,
            config.DB_PATH,
        )
        if not result.success:
            await call.message.answer(f"❌ Платёж не подтверждён: {result.message}")
            return
        if result.already_processed:
            await call.message.answer("ℹ️ Этот чек уже был подтверждён ранее; повторное продление не выполнено.")
            await send_referral_reward_notification(result.referral)
            return

        subscription = result.subscription
        if not subscription:
            raise RuntimeError("Результат активации подписки отсутствует")
        user_id = int(subscription.tg_id)
        action = "активирована" if subscription.created else "продлена"
        expiry_date = await send_subscription_activated(user_id, subscription)
        await notify_payment_payer(getattr(result, "payer_tg_id", None), user_id, payment_id, True)
        await send_referral_reward_notification(result.referral)
        await asyncio.to_thread(
            user_events.safe_record_event,
            user_id,
            username=subscription.username,
            direction="system",
            event_type="payment_approved",
            text=f"Платёж #{payment_id} подтверждён; доступ продлён на {result.purchased_days or SUBSCRIPTION_DAYS} дн.",
            actor=f"admin:{call.from_user.id}",
            metadata={"payment_id": payment_id, "expiry_time": subscription.expiry_time},
            db_path=config.DB_PATH,
        )
        caption = (call.message.caption or "Чек") + f"\n\n✅ Одобрено. Подписка {action} до {expiry_date}"
        await call.message.edit_caption(caption=caption, reply_markup=None)
    except Exception as err:
        logger.exception("Ошибка модерации чека")
        await call.message.answer(f"❌ Ошибка модерации чека: {err}")

@dp.callback_query(F.data.startswith("review:decline:"))
@dp.callback_query(F.data.startswith("decline_"))
async def handle_pay_decline_callback(call: CallbackQuery):
    try:
        payment_id = await payment_review(call, "decline")
        if not payment_id:
            return
        payment = await asyncio.to_thread(
            decline_payment_sync,
            payment_id,
            str(call.from_user.id),
            config.DB_PATH,
        )
        if payment.get("already_processed"):
            await call.message.answer("ℹ️ Этот чек уже отклонён.")
            return
        user_id = int(payment["tg_id"])
        await notify_payment_payer(payment.get("payer_tg_id"), user_id, payment_id, False)
        await asyncio.to_thread(
            user_events.safe_record_event,
            user_id,
            username=str(payment.get("username") or ""),
            direction="system",
            event_type="payment_declined",
            text=f"Платёж #{payment_id} отклонён администратором",
            actor=f"admin:{call.from_user.id}",
            metadata={"payment_id": payment_id},
            db_path=config.DB_PATH,
        )
        try:
            with message_journal.service_message():
                await bot.send_message(chat_id=user_id, text=f"Чек №{payment_id} отклонён. Если перевод прошёл, напишите в поддержку.",
                                       reply_markup=payment_help_markup())
        except Exception as error:
            logger.warning("Не удалось уведомить пользователя %s об отклонении: %s", user_id, error)
        await call.message.edit_caption(caption=(call.message.caption or "Чек") + "\n\n❌ Отклонено администратором.", reply_markup=None)
    except Exception as error:
        await call.message.answer(f"❌ Не удалось отклонить чек: {error}")

@dp.message(FSMStates.confirm_broadcast, F.text.startswith("/"))
@dp.message(FSMStates.wait_for_broadcast_msg, F.text.startswith("/"))
@dp.message(FSMStates.wait_for_manual_username, F.text.startswith("/"))
async def unknown_admin_command(msg: Message, state: FSMContext):
    await state.clear()
    if msg.from_user.id in config.ADMIN_IDS:
        await msg.answer("Команда не распознана. Действие отменено. Откройте /admin.",
                         reply_markup=ReplyKeyboardRemove())


# Only the in-process MemoryStorage holds this per-user, per-chat draft.
_broadcast_claim_lock = asyncio.Lock()


@dp.message(FSMStates.wait_for_broadcast_msg)
@dp.message(FSMStates.confirm_broadcast)
async def prepare_broadcast(msg: Message, state: FSMContext):
    if msg.from_user.id not in config.ADMIN_IDS:
        await state.clear()
        return
    if msg.photo:
        kind, file_id = "photo", msg.photo[-1].file_id
    elif msg.document:
        kind, file_id = "document", msg.document.file_id
    elif msg.video:
        kind, file_id = "video", msg.video.file_id
    elif msg.text:
        kind, file_id = "text", None
    else:
        await msg.answer("Пришлите текст, фото, видео или документ. Для отмены нажмите /cancel.")
        return
    body = msg.caption if file_id else msg.text
    token = secrets.token_urlsafe(12)
    draft = dict(token=token, actor=msg.from_user.id, chat=msg.chat.id, kind=kind,
                 file_id=file_id, body=body, expires=time.monotonic() + 600)
    async with _broadcast_claim_lock:
        if await state.get_state() not in {FSMStates.wait_for_broadcast_msg.state, FSMStates.confirm_broadcast.state}:
            return
        await state.set_data({"broadcast_draft": draft})
        await state.set_state(FSMStates.confirm_broadcast)
    builder = InlineKeyboardBuilder()
    builder.button(text="Отменить", callback_data=f"broadcast:cancel:{token}")
    builder.button(text="Отправить всем", callback_data=f"broadcast:send:{token}", style="primary")
    builder.adjust(2)
    sample = (body or "")[:360]
    if len(body or "") > len(sample):
        sample += "…"
    label = {"photo": "Фото", "video": "Видео", "document": "Документ", "text": "Текст"}[kind]
    preview = f"<b>Черновик рассылки · {label}</b>\n"
    if sample:
        preview += "\n" + html.escape(sample) + "\n"
    preview += (
        "\nПолучатели — все доступные пользователи рассылки. Пока никому не отправлено.\n"
        "Подтвердите в течение 10 минут или пришлите новое сообщение взамен."
    )
    with message_journal.suppress():
        await msg.reply(preview, parse_mode="HTML", reply_markup=builder.as_markup(),
                        disable_web_page_preview=True)


@dp.callback_query(F.data.startswith("broadcast:"))
async def broad_proc(call: CallbackQuery, state: FSMContext):
    if call.from_user.id not in config.ADMIN_IDS or not call.message:
        await safe_callback_answer(call, "Недостаточно прав", show_alert=True)
        return
    msg = call.message
    match = re.fullmatch(r"broadcast:(send|cancel):([A-Za-z0-9_-]{16})", call.data or "")
    # Consume before acknowledging or fetching recipients. Never hold the lock over network I/O.
    async with _broadcast_claim_lock:
        draft = (await state.get_data()).get("broadcast_draft") or {}
        valid = (
            match and await state.get_state() == FSMStates.confirm_broadcast.state
            and draft.get("actor") == call.from_user.id and draft.get("chat") == msg.chat.id
            and secrets.compare_digest(match[2], draft.get("token", ""))
        )
        if valid:
            await state.clear()
    if not valid or time.monotonic() >= draft["expires"]:
        await safe_callback_answer(call, "Черновик закрыт или устарел. Откройте /admin.", show_alert=True)
        return
    if not await safe_callback_answer(call):
        await msg.edit_text("Подтверждение не получено. Ничего не отправлено.", reply_markup=get_admin_menu())
        return
    if match[1] == "cancel":
        await msg.edit_text("Рассылка отменена. Ничего не отправлено.", reply_markup=get_admin_menu())
        return
    # Only a consumed, confirmed draft may enter the same durable queue as the panel.
    # Do not edit the progress message after launch: the worker may already have finished.
    try:
        await msg.edit_text("Передаю рассылку в очередь… Итог появится здесь.")
        await asyncio.to_thread(
            broadcast_manager.start_broadcast,
            actor=f"admin:{call.from_user.id}",
            message=draft["body"] or "",
            kind=draft["kind"],
            telegram_file_id=draft.get("file_id") or "",
            admin_chat_id=msg.chat.id,
            admin_message_id=msg.message_id,
        )
    except Exception:
        logger.exception("Не удалось подтвердить запуск рассылки из Telegram")
        await msg.edit_text(
            "Запуск не подтверждён. Перед повторной отправкой проверьте статус в разделе «Рассылка» веб-панели.",
            reply_markup=get_admin_menu(),
        )


@dp.callback_query(F.data.startswith("crm_page:"))
async def crm_page_callback(call: CallbackQuery):
    if call.from_user.id not in config.ADMIN_IDS:
        await safe_callback_answer(call, "Недостаточно прав", show_alert=True)
        return
    try:
        page_no = int(str(call.data).split(":", 1)[1])
        if not 1 <= page_no <= 1_000_000:
            raise ValueError
    except (TypeError, ValueError, IndexError):
        await safe_callback_answer(call, "Некорректная страница", show_alert=True)
        return
    await safe_callback_answer(call)
    await send_crm_list(call.message, page_no, edit=True)


@dp.callback_query(F.data.startswith("crmv_"))
async def crmview_card(call: CallbackQuery):
    if call.from_user.id not in config.ADMIN_IDS:
        await safe_callback_answer(call, "Недостаточно прав", show_alert=True)
        return
    await safe_callback_answer(call)
    tg_id = int(call.data.split("_")[-1])
    u = await asyncio.to_thread(db_get_user, tg_id)
    if not u:
        await call.message.answer("Пользователь не найден.", reply_markup=get_admin_menu())
        return
    builder = InlineKeyboardBuilder()
    builder.button(text=f"+{SUBSCRIPTION_DAYS} дн. · продлить", callback_data=f"crmmod_{SUBSCRIPTION_DAYS}_{tg_id}")
    builder.button(text=f"−{SUBSCRIPTION_DAYS} дн. · сократить", callback_data=f"crmmod_-{SUBSCRIPTION_DAYS}_{tg_id}")
    builder.button(text="🗑 Удалить пользователя", callback_data=f"crmdel_{tg_id}")
    builder.button(text="← Пользователи", callback_data="admin:users")
    builder.button(text="Админ-меню", callback_data="menu:admin")
    builder.adjust(2, 1, 2)
    date_str = billing.subscription_label(u)
    if billing.has_subscription(u) and int(u.get("expiry_time") or 0) > 0:
        date_str += " · " + format_subscription_expiry(u["expiry_time"])
    amount = await asyncio.to_thread(billing.expected_payment_amount, tg_id, config.DB_PATH)
    linked = await asyncio.to_thread(billing.linked_count, tg_id, config.DB_PATH)
    client_label = html.escape(get_display_name(u, tg_id))
    card = f"<b>👤 Карточка пользователя</b>\n\n🆔 Telegram ID: <code>{tg_id}</code>\n👤 Имя: <code>{client_label}</code>\n📧 Email: <code>{html.escape(str(u.get('email') or '—'))}</code>\n📅 Подписка: <code>{html.escape(date_str)}</code>\n👨‍👩‍👧 Telegram-аккаунтов: <code>{linked}</code>\n💳 Оплата за период: <code>{amount}</code> ₽"
    await call.message.answer(card, reply_markup=builder.as_markup(), parse_mode="HTML")

@dp.callback_query(F.data.startswith("crmmod_"))
async def crm_mod_proc(call: CallbackQuery):
    if call.from_user.id not in config.ADMIN_IDS:
        await safe_callback_answer(call, "Недостаточно прав", show_alert=True)
        return
    await safe_callback_answer(call, "Изменение...")
    parts = call.data.split("_")
    days = int(parts[1])
    tg_id = int(parts[-1])
    u = await asyncio.to_thread(db_get_user, tg_id)
    if not u:
        await call.message.answer("Пользователь не найден.", reply_markup=get_admin_menu())
        return

    panel_client = await update_client_in_panel(
        u["email"], u["uuid"], u["sub_id"], days, tg_id=tg_id
    )
    if panel_client:
        new_expiry_ts = int(panel_client["expiry_time"])
        new_expiry_str = format_subscription_expiry(new_expiry_ts)
        if panel_client.get("local_warning"):
            new_expiry_str += "\nЛокальная запись требует сверки. Не повторяйте действие."
        await asyncio.to_thread(
            user_events.safe_record_event,
            tg_id,
            username=str(u.get("username") or ""),
            direction="system",
            event_type="subscription_days_changed",
            text=f"Срок изменён администратором на {days:+d} дн.",
            actor=f"admin:{call.from_user.id}",
            metadata={"expiry_time": new_expiry_ts},
            db_path=config.DB_PATH,
        )
        await call.message.answer(f"✅ Срок подписки изменён на {days:+d} дн. Новая дата: {new_expiry_str}", reply_markup=get_admin_menu())
    else:
        await call.message.answer("Изменение срока не подтверждено. Сверьте профиль и срок в 3x-ui перед повтором.", reply_markup=get_admin_menu())

def _delete_crm_user_sync(tg_id: int, actor: str) -> bool:
    with subscriptions._subscription_identity_lock_sync(tg_id, config.DB_PATH):
        with database_adapter.connect(config.DB_PATH) as connection:
            # Subscription identity lock already owns session family lock 495.
            family = connection.execute("SELECT COUNT(*) FROM telegram_profile_links WHERE (profile_tg_id=? AND telegram_id<>?) OR (telegram_id=? AND profile_tg_id<>?)", (tg_id, tg_id, tg_id, tg_id)).fetchone()
            if family and int(family[0]):
                raise ValueError("Сначала явно отвяжите семейные аккаунты; их данные не удаляются автоматически")
            user = db_get_user(tg_id)
            if not user:
                return False
            email = str(user.get("email") or "").strip()
            if email:
                delete_client_sync(email, keep_traffic=False)
            from services.xui_api import mark_panel_change
            mark_panel_change(connection)
            connection.execute("DELETE FROM users WHERE tg_id=?", (tg_id,))
        user_events.safe_record_event(tg_id, username=str(user.get("username") or ""), direction="system", event_type="user_deleted", text="Пользователь удалён администратором через Telegram-бота; история сохранена", actor=actor, metadata={"email":email}, db_path=config.DB_PATH)
        return True


@dp.callback_query(F.data.startswith("crmdel_"))
async def crm_delete_proc(call: CallbackQuery):
    if call.from_user.id not in config.ADMIN_IDS:
        await safe_callback_answer(call, "Недостаточно прав", show_alert=True)
        return
    match = re.fullmatch(r"crmdel_(?:(confirm|cancel)_)?(-?[0-9]{1,19})", call.data or "")
    if not match:
        await safe_callback_answer(call, "Некорректная кнопка", show_alert=True)
        return
    action, raw_id = match.groups()
    tg_id = int(raw_id)
    if action == "cancel":
        await safe_callback_answer(call)
        await call.message.edit_text("Удаление отменено.", reply_markup=get_admin_menu())
        return
    if action is None:
        await safe_callback_answer(call)
        user = await asyncio.to_thread(db_get_user, tg_id)
        if not user:
            await call.message.answer("Пользователь не найден.", reply_markup=get_admin_menu())
            return
        builder = InlineKeyboardBuilder()
        builder.button(text="Отмена", callback_data=f"crmdel_cancel_{tg_id}")
        builder.button(text="Да, удалить", callback_data=f"crmdel_confirm_{tg_id}", style="danger")
        builder.adjust(2)
        label = html.escape(get_display_name(user, tg_id))
        await call.message.answer(
            f"Удалить пользователя <b>{label}</b> (ID <code>{tg_id}</code>) из FargoVPN и 3x-ui? "
            "Пользователь потеряет доступ к VPN. История событий сохранится.",
            reply_markup=builder.as_markup(), parse_mode="HTML",
        )
        return
    await safe_callback_answer(call, "Удаление…")
    try:
        deleted = await asyncio.to_thread(_delete_crm_user_sync, tg_id, f"admin:{call.from_user.id}")
    except Exception as error:
        await call.message.answer("❌ Удаление не завершено: " + html.escape(str(error)) + ". Проверьте состояние профиля и повторите.", reply_markup=get_admin_menu(), parse_mode="HTML")
        return
    if not deleted:
        await call.message.answer("Пользователь не найден.", reply_markup=get_admin_menu())
        return
    await call.message.answer("🗑 Пользователь удалён из базы бота и 3x-ui. История сохранена.", reply_markup=get_admin_menu())
    await call.message.delete()

@dp.message(F.users_shared, FSMStates.wait_for_manual_username)
async def manual_grant_from_shared_user(msg: Message, state: FSMContext):
    if msg.from_user.id not in config.ADMIN_IDS:
        await state.clear()
        return
    shared = msg.users_shared
    if shared is None or not shared.user_ids:
        await msg.answer("❌ Telegram не передал выбранного пользователя.")
        return
    tg_id = int(shared.user_ids[0])
    username = ""
    try:
        selected = shared.users[0] if shared.users else None
        username = str(getattr(selected, "username", "") or "").strip().lstrip("@")
        if not username:
            first_name = str(getattr(selected, "first_name", "") or "").strip()
            last_name = str(getattr(selected, "last_name", "") or "").strip()
            username = " ".join(x for x in (first_name, last_name) if x)
    except Exception:
        username = ""
    if not username:
        username = f"tg_{tg_id}"
    await state.clear()
    try:
        subscription = await asyncio.to_thread(
            ensure_subscription_sync,
            tg_id,
            username,
            SUBSCRIPTION_DAYS,
            config.DB_PATH,
        )
    except Exception as error:
        logger.exception("Ошибка выдачи по выбранному Telegram пользователю %s", tg_id)
        await msg.answer(
            f"❌ Не удалось создать или продлить подписку: <code>{html.escape(str(error)[:500])}</code>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    full_sub_url = await asyncio.to_thread(current_subscription_url_sync, subscription.sub_id, fallback_base_url=str(getattr(config, "SUB_BASE_URL", "")))
    action = "создана" if subscription.created else "продлена"
    try:
        await asyncio.to_thread(
            user_events.safe_record_event,
            subscription.tg_id,
            username=subscription.username,
            direction="system",
            event_type="subscription_granted",
            text=f"Администратор выдал доступ на {SUBSCRIPTION_DAYS} дн.",
            actor=f"admin:{msg.from_user.id}",
            metadata={"expiry_time": subscription.expiry_time, "source": "telegram_user_picker"},
            db_path=config.DB_PATH,
        )
    except Exception:
        pass
    with message_journal.service_message():
        await msg.answer(
            f"✅ Подписка {action} для <b>@{html.escape(username)}</b>.\n"
            f"Telegram ID: <code>{tg_id}</code>\n"
            f"Ссылка подписки:\n<code>{html.escape(full_sub_url)}</code>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )


@dp.message(FSMStates.wait_for_manual_username)
async def manual_grant_process(msg: Message, state: FSMContext):
    if msg.from_user.id not in config.ADMIN_IDS:
        await state.clear()
        return
    parts = (msg.text or "").strip().split(maxsplit=1)
    raw_first = parts[0] if parts else ""
    target_tg_id = 0
    target_username = ""
    try:
        parsed_id = int(raw_first)
        if parsed_id > 0:
            target_tg_id = parsed_id
            target_username = parts[1].strip().lstrip("@") if len(parts) > 1 else ""
        else:
            raise ValueError
    except (ValueError, IndexError):
        target_username = (msg.text or "").strip().lstrip("@")[:80]

    if not target_username:
        await msg.answer(
            "❌ Укажите ник. Примеры: <code>123456789 ivan</code> или просто <code>ivan</code>.",
            parse_mode="HTML",
        )
        return
    await state.clear()
    try:
        subscription = await asyncio.to_thread(
            ensure_subscription_sync,
            target_tg_id,
            target_username,
            SUBSCRIPTION_DAYS,
            config.DB_PATH,
        )
    except Exception as error:
        logger.exception("Ошибка ручной выдачи для Telegram ID %s", target_tg_id)
        await msg.answer(
            f"❌ Не удалось создать или продлить подписку: <code>{html.escape(str(error)[:500])}</code>",
            parse_mode="HTML",
            reply_markup=get_admin_menu(),
        )
        return

    full_sub_url = await asyncio.to_thread(current_subscription_url_sync, subscription.sub_id, fallback_base_url=str(getattr(config, "SUB_BASE_URL", "")))
    action = "создана" if subscription.created else "продлена"
    await asyncio.to_thread(
        user_events.safe_record_event,
        subscription.tg_id,
        username=subscription.username,
        direction="system",
        event_type="subscription_granted",
        text=f"Администратор выдал доступ на {SUBSCRIPTION_DAYS} дн.",
        actor=f"admin:{msg.from_user.id}",
        metadata={"expiry_time": subscription.expiry_time},
        db_path=config.DB_PATH,
    )
    delivery_note = ""
    if subscription.tg_id > 0:
        try:
            delivered = await bot.send_message(
                subscription.tg_id,
                "✅ Администратор активировал вашу VPN-подписку.\n\n"
                f"Ссылка подписки:\n<code>{html.escape(full_sub_url)}</code>",
                parse_mode="HTML",
            )
            delivery_note = (
                "\n📨 Ссылка отправлена пользователю в Telegram."
                if delivered is not None
                else "\n⚠️ Бот не смог написать пользователю; передайте ссылку вручную."
            )
        except Exception as error:
            logger.info("Не удалось отправить ручную подписку пользователю %s: %s", subscription.tg_id, error)
            delivery_note = "\n⚠️ Бот не смог написать пользователю; передайте ссылку вручную."
        target_label = f"TG ID <code>{subscription.tg_id}</code>"
    else:
        target_label = f"локальный пользователь <b>{html.escape(subscription.username)}</b>"
        delivery_note = "\nℹ️ Telegram-привязки нет, ссылку нужно передать пользователю вручную."
    await msg.answer(
        f"✅ Подписка {action} для {target_label}.\n"
        f"Ссылка подписки:\n<code>{html.escape(full_sub_url)}</code>{delivery_note}",
        parse_mode="HTML",
        reply_markup=get_admin_menu(),
    )

@dp.message(FSMStates.wait_for_holiday_guess, F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def holiday_guess(msg: Message, state: FSMContext):
    await holiday_ui.handle_guess(msg, state, FSMStates.wait_for_holiday_guess, new_year_greeting)


async def recheck_holiday_awards():
    try:
        import holiday_game
        await asyncio.to_thread(holiday_game.recheck_pending)
    except Exception as error:
        logger.warning("Не удалось сверить новогодние выигрыши (%s)", type(error).__name__)


async def monitoring_loop():
    from services import monitor_history
    while True:
        try:
            for event in await asyncio.to_thread(monitor_history.collect):
                push_service.schedule_event("cascade-health", event["title"] + ". " + event["text"])
        except Exception as exc:
            logger.warning("Сбор истории мониторинга отложен (%s)", type(exc).__name__)
        await asyncio.sleep(monitor_history.INTERVAL_SECONDS)


async def main():
    global bot
    token = str(getattr(config, "BOT_TOKEN", "") or "").strip()
    if not token:
        logger.error("BOT_TOKEN не задан. Telegram-бот не запускается.")
        return
    bot = JournalBot(token=token)
    await asyncio.to_thread(
        user_events.prune_events,
        keep_days=max(1, int(getattr(config, "USER_EVENT_KEEP_DAYS", 365))),
        max_rows=max(1_000, int(getattr(config, "USER_EVENT_MAX_ROWS", 250_000))),
        db_path=config.DB_PATH,
    )
    try:
        await asyncio.to_thread(
            user_events.prune_telegram_update_dedup,
            keep_days=max(1, int(getattr(config, "TELEGRAM_UPDATE_DEDUP_KEEP_DAYS", 7))),
            db_path=config.DB_PATH,
        )
    except Exception as error:
        logger.warning("Не удалось обслужить Telegram update dedup ledger: %s", error)
    inbound_ids = await get_all_inbound_ids()
    if inbound_ids: logger.info(f"{config.SERVICE_NAME}: Связь с 3X-UI установлена! Доступно {len(inbound_ids)} инбаундов.")
    else: logger.warning("⚠ ВНИМАНИЕ: Список инбаундов пуст при старте.")
    await sync_panel_to_db()
    async def unread_admin_notification_loop():
        # Проверяем чаще, чем пользовательский интервал, чтобы изменение
        # настройки вступало в силу без лишней задержки. Само уведомление
        # отправляется не чаще указанного интервала.
        while True:
            await asyncio.sleep(60)
            if not _unread_notification_due():
                continue
            try:
                summary = await asyncio.to_thread(
                    user_events.unread_messages_summary, db_path=config.DB_PATH
                )
                total = int(summary.get("total") or 0)
                if total <= 0:
                    # Clear the previous fingerprint so the next genuinely new
                    # message starts a fresh notification cycle.
                    if _read_unread_notification_state().get("fingerprint"):
                        _clear_unread_notification_fingerprint()
                    continue
                items_all = list(summary.get("items") or [])
                fingerprint_parts = [
                    f"{int(item.get('tg_id') or 0)}:{int(item.get('count') or 0)}:{str(item.get('last_event_id') or '')}"
                    for item in items_all
                ]
                fingerprint = hashlib.sha256("|".join(sorted(fingerprint_parts)).encode("utf-8")).hexdigest()
                if not _unread_notification_due(fingerprint):
                    continue
                items = items_all[:20]
                lines = [
                    f"📨 Непрочитанные сообщения в панели: {total} от {int(summary.get('users') or 0)} пользователей.",
                    "",
                ]
                for item in items:
                    username = str(item.get("username") or "").strip()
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
                admin_ids = list(getattr(config, "ADMIN_IDS", []))
                sent_count = 0
                for admin_id in admin_ids:
                    try:
                        with message_journal.service_message():
                            await bot.send_message(int(admin_id), text, reply_markup=notification_markup)
                        sent_count += 1
                    except Exception as error:
                        logger.warning("Не удалось отправить уведомление админу %s: %s", admin_id, error)
                if admin_ids and sent_count == len(admin_ids):
                    _mark_unread_notification_sent(fingerprint)
            except Exception:
                logger.exception("Ошибка проверки уведомлений о непрочитанных сообщениях")

    async def auto_sync_loop():
        maintenance_runs = 0
        while True:
            await asyncio.sleep(max(300, int(getattr(config, "BOT_SYNC_INTERVAL_SECONDS", 3600))))
            await sync_panel_to_db()
            maintenance_runs += 1
            if maintenance_runs % 24 == 0:
                await asyncio.to_thread(
                    user_events.prune_events,
                    keep_days=max(1, int(getattr(config, "USER_EVENT_KEEP_DAYS", 365))),
                    max_rows=max(1_000, int(getattr(config, "USER_EVENT_MAX_ROWS", 250_000))),
                    db_path=config.DB_PATH,
                )
    asyncio.create_task(auto_sync_loop())
    asyncio.create_task(unread_admin_notification_loop())
    try:
        me = await bot.get_me()
        username = str(me.username or "").strip()
        if username:
            setattr(config, "BOT_USERNAME", username)
        # The persistent Telegram menu button must not launch a WebView.  The
        # ordinary bot keyboard issues a user-specific website link instead.
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except Exception:
        logger.exception("Не удалось сбросить кнопку Telegram Mini App")
    await bot.delete_webhook(drop_pending_updates=True)
    # Keep one strong reference for the lifetime of polling. There is no periodic retry.
    awards = asyncio.create_task(recheck_holiday_awards()) if new_year_greeting() else None
    from services import car_memes
    workers = [asyncio.create_task(monitoring_loop()), asyncio.create_task(car_memes.run(bot))]
    from services import holiday_notifications, server_alerts
    workers.append(asyncio.create_task(server_alerts.run(bot, config)))
    workers.append(asyncio.create_task(holiday_notifications.run(bot, config)))
    try:
        await dp.start_polling(bot)
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if awards is not None:
            await awards
        await message_journal.shutdown()
        await bot.session.close()

if __name__ == '__main__':
    asyncio.run(main())

