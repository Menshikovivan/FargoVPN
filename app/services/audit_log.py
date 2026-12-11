"""Shared filters and human-readable audit fields for the panel and its JSON API."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, NamedTuple
from zoneinfo import ZoneInfoNotFoundError

from time_utils import format_subscription_expiry, from_timestamp as panel_from_timestamp, local_tz


class AuditFilter(NamedTuple):
    actor: str
    action: str
    query: str
    limit: int

    @classmethod
    def from_request(cls, actor: str, action: str, query: str, limit: int) -> AuditFilter:
        return cls(
            str(actor or "").strip()[:128],
            str(action or "").strip()[:128],
            str(query or "").strip()[:300],
            max(25, min(int(limit), 1000)),
        )


def read_audit_entries(connection: Any, filters: AuditFilter) -> list:
    """Preserve the panel's substring filters and newest-first ordering."""
    clauses = []
    params = []
    if filters.actor:
        clauses.append("actor LIKE ?")
        params.append(f"%{filters.actor}%")
    if filters.action:
        clauses.append("action LIKE ?")
        params.append(f"%{filters.action}%")
    if filters.query:
        clauses.append("(details LIKE ? OR actor LIKE ? OR action LIKE ?)")
        params.extend([f"%{filters.query}%"] * 3)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return connection.execute(
        f"SELECT id,created_at,actor,action,details FROM audit_log{where} ORDER BY id DESC LIMIT ?",
        (*params, filters.limit),
    ).fetchall()


AUDIT_ACTION_LABELS = {
    "login_blocked": "Вход заблокирован",
    "login_success": "Вход выполнен",
    "login_failure": "Неудачная попытка входа",
    "identity_import_preview": "Предпросмотр импорта привязок",
    "identity_import_apply": "Импорт привязок выполнен",
    "identity_manual_update": "Привязка Telegram ID изменена",
    "create_user": "Пользователь создан",
    "adjust_user_days": "Срок подписки изменён",
    "bind_telegram_id": "Telegram ID привязан",
    "toggle_user": "Статус пользователя изменён",
    "delete_user": "Пользователь удалён",
    "message_user": "Сообщение отправлено пользователю",
    "web_broadcast_started": "Рассылка запущена",
    "approve_payment": "Оплата подтверждена",
    "decline_payment": "Оплата отклонена",
    "backup_create": "Резервная копия создана",
    "backup_delete": "Резервная копия удалена",
    "backup_restore": "Резервная копия восстановлена",
    "settings_update": "Настройки панели изменены",
    "github_settings_saved": "Настройки GitHub сохранены",
    "publish_update": "Обновление опубликовано",
    "manual_update_uploaded": "Архив обновления загружен",
    "apply_update": "Обновление установлено",
    "force_downgrade": "Запущено принудительное понижение версии",
    "rollback_update": "Выполнен откат версии",
    "fix_duplicate_services": "Исправлены дубли служб",
    "restart_service": "Служба перезапущена",
    "reminder_sent": "Напоминание отправлено",
    "reminders": "Напоминания",
    "payment_received": "Получена оплата",
    "payment_created": "Создан платёж",
    "payment_pending": "Платёж ожидает проверки",
    "payment_rejected": "Платёж отклонён",
    "reminders_started": "Напоминания запущены",
    "reminders_finished": "Напоминания завершены",
    "backup": "Резервное копирование",
    "update": "Обновление",
    "telegram": "Telegram",
    "web": "Веб-панель",
    "backup_failed": "Ошибка резервного копирования",
    "broadcast_completed": "Рассылка завершена",
    "broadcast_cancelled": "Рассылка отменена",
    "update_check": "Проверка обновлений выполнена",
}

AUDIT_DETAIL_LABELS = {
    "ip": "IP-адрес",
    "retry": "Повтор через, сек.",
    "blocked": "Заблокирован",
    "tg_id": "Telegram ID",
    "username": "Пользователь",
    "days": "Срок напоминания, дней",
    "expiry_time": "Подписка до",
    "job_id": "ID задачи",
    "version": "Версия",
    "sha256": "SHA-256",
    "path": "Путь",
    "name": "Имя",
    "target": "Служба",
    "selected_rows": "Выбрано записей",
    "payment_id": "Платёж",
    "amount": "Сумма",
    "currency": "Валюта",
    "status": "Статус",
    "reason": "Причина",
    "error": "Ошибка",
    "service": "Сервис",
    "detail": "Подробности",
    "email": "Email",
    "days_added": "Добавлено дней",
    "days_removed": "Удалено дней",
    "old_expiry": "Старый срок",
    "new_expiry": "Новый срок",
    "old_state": "Старый статус",
    "new_state": "Новый статус",
    "count": "Количество",
    "total": "Всего",
    "result": "Результат",
    "mode": "Режим",
    "type": "Тип",
    "filename": "Файл",
    "size": "Размер",
    "message": "Сообщение",
    "source": "Источник",
    "operation": "Операция",
}


def _format_audit_detail_value(key: str, value: Any) -> str:
    text = str(value if value is not None else "")
    if key == "blocked":
        return "да" if text.lower() in {"1", "true", "yes"} else "нет"
    if key == "days":
        try:
            days = int(text)
            if days == 0:
                return "сегодня"
            number = abs(days)
            if 11 <= number % 100 <= 14:
                return f"{days} дней"
            if number % 10 == 1:
                return f"{days} день"
            if 2 <= number % 10 <= 4:
                return f"{days} дня"
            return f"{days} дней"
        except ValueError:
            return text
    if key in {"status", "state", "old_state", "new_state"}:
        return {
            "active": "активен", "inactive": "неактивен", "enabled": "включено",
            "disabled": "выключено", "pending": "ожидает", "approved": "подтверждено",
            "declined": "отклонено", "completed": "завершено", "failed": "ошибка",
            "cancelled": "отменено", "blocked": "заблокирован",
        }.get(text.strip().lower(), text)
    if key == "amount":
        try:
            amount = float(text.replace(",", "."))
            return f"{amount:,.2f} ₽".replace(",", " ").replace(".00", "")
        except ValueError:
            return text
    if key == "expiry_time":
        try:
            value_int = int(float(text))
            if value_int <= 0:
                return format_subscription_expiry(value_int)
            if value_int > 10_000_000_000:
                value_int //= 1000
            return panel_from_timestamp(value_int).strftime("%d.%m.%Y %H:%M")
        except (ValueError, OSError, OverflowError, ZoneInfoNotFoundError):
            return text
    return text


def format_audit_details(details: Any) -> str:
    """Backward-compatible audit detail formatter used by dashboard activity rows."""
    return audit_details_label(details)


def audit_details_label(details: Any, action: Any = "") -> str:
    raw = str(details or "").strip()
    if not raw:
        return "—"
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parts = []
            for key, value in parsed.items():
                label = AUDIT_DETAIL_LABELS.get(str(key), str(key).replace("_", " ").capitalize())
                parts.append(f"{label}: {_format_audit_detail_value(str(key), value)}")
            return " · ".join(parts)
    except Exception:
        pass
    # Common legacy key=value details are rendered without technical noise.
    parts = []
    for chunk in raw.split("; "):
        if "=" in chunk:
            key, value = chunk.split("=", 1)
            label = AUDIT_DETAIL_LABELS.get(key.strip(), key.strip().replace("_", " ").capitalize())
            parts.append(f"{label}: {_format_audit_detail_value(key.strip(), value.strip())}")
        else:
            parts.append(chunk.replace("_", " ").replace("->", "→"))
    return " · ".join(parts)


def audit_action_label(action: Any) -> str:
    key = str(action or "").strip()
    return AUDIT_ACTION_LABELS.get(key, key.replace("_", " ").capitalize())


def fmt_audit_timestamp(value: Any) -> str:
    """Convert stored UTC audit timestamps to the panel's local timezone."""
    raw = str(value or "").strip()
    if not raw:
        return "—"
    try:
        candidate = raw.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(local_tz()).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        return raw
