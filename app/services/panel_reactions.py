"""One Telegram bot reaction on a verified incoming private message."""
from __future__ import annotations

import json
import threading
from typing import Any

import httpx

EMOJIS = ("👍", "❤", "🔥", "😁", "👏", "🎉", "🤔", "🙏")
_INCOMING = frozenset({
    "telegram_message", "telegram_photo", "telegram_video", "telegram_document",
    "telegram_voice", "telegram_audio", "telegram_sticker",
})
_FIELD = "panel_bot_reaction"
# Bound lock memory and never wait for an in-flight call from a double click.
_LOCKS = tuple(threading.Lock() for _ in range(127))


class ReactionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _positive_id(value: Any) -> int:
    return value if type(value) is int and 0 < value < 2**53 else 0


def reaction_for(event: dict[str, Any], tg_id: int) -> str | None:
    """None forbids reacting, an empty string means no stored reaction."""
    if (not _positive_id(tg_id) or _positive_id(event.get("tg_id")) != tg_id
            or _positive_id(event.get("telegram_chat_id")) != tg_id
            or not _positive_id(event.get("telegram_message_id"))
            or not _positive_id(event.get("id"))
            or event.get("direction") != "in" or event.get("event_type") not in _INCOMING
            or event.get("message_kind", "message") != "message"
            or not event.get("success", True)):
        return None
    meta = event.get("metadata") or {}
    if not isinstance(meta, dict) or "raw" in meta or "value" in meta:
        return None
    reaction = meta.get(_FIELD)
    return reaction if reaction in EMOJIS else ""


def _apply(token: str, chat_id: int, message_id: int, emoji: str) -> None:
    if not token:
        raise ReactionError(503, "Токен бота не настроен.")
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/setMessageReaction",
            json={
                "chat_id": chat_id, "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": emoji}] if emoji else [],
            },
            timeout=8, trust_env=False, follow_redirects=False,
        )
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise ReactionError(502, "Telegram не подтвердил изменение. Повторите выбор.") from None
    if response.status_code == 429:
        raise ReactionError(429, "Telegram просит подождать. Попробуйте позже.")
    if (response.status_code != 200 or not isinstance(result, dict)
            or result.get("ok") is not True or result.get("result") is not True):
        raise ReactionError(502, "Telegram не принял реакцию. Сообщение может быть недоступно.")


def change(database, token: str, tg_id: int, event_id: int, emoji: str) -> str:
    if emoji != "" and emoji not in EMOJIS:
        raise ReactionError(400, "Выберите реакцию из списка.")
    if not _positive_id(tg_id) or not _positive_id(event_id):
        raise ReactionError(404, "Сообщение не найдено.")
    lock = _LOCKS[tg_id % len(_LOCKS)]
    if not lock.acquire(blocking=False):
        raise ReactionError(409, "Предыдущая реакция ещё отправляется.")
    try:
        # Never hold a database transaction during a Telegram request.
        with database() as connection:
            row = connection.execute(
                "SELECT id,tg_id,direction,event_type,message_kind,success,telegram_chat_id,"
                "telegram_message_id,metadata FROM user_events WHERE id=? AND tg_id=?",
                (event_id, tg_id),
            ).fetchone()
        if row is None:
            raise ReactionError(404, "Сообщение не найдено.")
        event = dict(row)
        original = event.get("metadata")
        try:
            meta = json.loads(original or "{}")
        except (ValueError, TypeError):
            meta = None
        event["metadata"] = meta
        if not isinstance(meta, dict) or reaction_for(event, tg_id) is None:
            raise ReactionError(409, "Для этого сообщения реакции недоступны.")
        _apply(token, tg_id, event["telegram_message_id"], emoji)
        # Telegram may publish edits under other event IDs for the same message.
        # Mark all visible copies atomically without overwriting media or unrelated fields.
        failure = "Telegram изменил реакцию, но панель не сохранила результат. Повторите выбор."
        try:
            with database() as connection:
                rows = connection.execute(
                    "SELECT id,tg_id,direction,event_type,message_kind,success,telegram_chat_id,"
                    "telegram_message_id,metadata FROM user_events WHERE telegram_chat_id=? "
                    "AND telegram_message_id=? AND tg_id=? AND direction='in'",
                    (tg_id, event["telegram_message_id"], tg_id),
                ).fetchall()
                updated = set()
                for other in rows:
                    copy = dict(other)
                    previous = copy["metadata"] or ""
                    try:
                        data = json.loads(previous or "{}")
                    except (ValueError, TypeError):
                        continue
                    copy["metadata"] = data
                    if not isinstance(data, dict) or reaction_for(copy, tg_id) is None:
                        continue
                    if emoji:
                        data[_FIELD] = emoji
                    else:
                        data.pop(_FIELD, None)
                    changed = connection.execute(
                        "UPDATE user_events SET metadata=? WHERE id=? AND tg_id=? "
                        "AND telegram_chat_id=? AND telegram_message_id=? AND direction='in' "
                        "AND COALESCE(metadata,'')=?",
                        (json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                         copy["id"], tg_id, tg_id, event["telegram_message_id"], previous),
                    ).rowcount
                    if changed != 1:
                        raise ReactionError(409, failure)
                    updated.add(copy["id"])
                if event_id not in updated:
                    raise ReactionError(409, failure)
        except ReactionError:
            raise
        except Exception:
            raise ReactionError(503, failure) from None
        return emoji
    finally:
        lock.release()
