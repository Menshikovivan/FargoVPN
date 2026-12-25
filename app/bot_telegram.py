"""Telegram delivery deduplication and callback acknowledgement."""

import asyncio
import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message

import config
import user_events

logger = logging.getLogger(__name__)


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
