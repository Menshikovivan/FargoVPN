"""Verify a completed 3x-ui change without retrying the original mutation."""

import logging
from collections.abc import Callable, Mapping
from typing import Any


LOGGER = logging.getLogger(__name__)


def refresh_warning(
    refresh: Callable[[], Mapping[str, Any]],
    *,
    email: str,
    enabled: bool,
    expiry_time: int | None = None,
) -> str:
    """Return only safe, actionable text for the signed panel session."""
    try:
        snapshot = refresh()
        if snapshot.get("stale") or snapshot.get("error"):
            reason = "нет свежих данных"
        else:
            client = snapshot["by_email"].get(email.strip().lower())
            if not client:
                reason = "профиль отсутствует в новом списке"
            elif client.get("enable") is not enabled:
                reason = "статус в новом списке отличается"
            elif expiry_time is not None and client.get("expiry_time") != expiry_time:
                reason = "срок в новом списке отличается"
            else:
                return ""
    except Exception:
        # A transport/DB exception may contain a private URL or client data.
        reason = "не удалось обновить данные"
    LOGGER.warning("Сверка после записи в 3x-ui не завершена (%s)", reason)
    return (
        f" 3x-ui приняла запрос, но результат не подтверждён ({reason}). "
        "Не повторяйте действие. Обновите список и проверьте профиль."
    )
