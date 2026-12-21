"""Personal preferences for administrative Web Push. No Telegram identifiers."""
from __future__ import annotations

import json

# Keys are stable across upgrades. The last field is the lock-screen text.
EVENTS = {
    "holiday-win": ("Выигрыши в игре", "Начислен бонусный день или VIP-игрок угадал число", "/logs/holiday", "В игре «Угадай число» есть победитель."),
    "cascade-health": ("Состояние каскадов", "Устойчивое снижение скорости и восстановление", "/monitoring", "Изменилось состояние каскада."),
    "incoming-message": ("Сообщения", "Входящие обращения в Telegram", "/messages", "Поступило новое сообщение."),
    "payment-received": ("Новые чеки", "Все полученные чеки до проверки", "/payments", "Получен чек об оплате."),
    "payment-review": ("Нужна проверка", "Чеки, по которым нужно решение", "/payments", "Проверьте чек в панели."),
    "payment-approved": ("Оплата подтверждена", "После успешной выдачи подписки", "/payments", "Оплата подтверждена."),
    "payment-declined": ("Оплата отклонена", "После решения администратора", "/payments", "Чек отклонён."),
    "broadcast-complete": ("Итоги рассылок", "Завершение отправки и итоговые счётчики", "/broadcast", "Рассылка завершена."),
    "backup-ok": ("Копия создана", "Успешная резервная копия", "/backups", "Резервная копия создана."),
    "backup-error": ("Проблемы с копиями", "Не удалось создать или доставить копию", "/backups", "Проверьте резервное копирование."),
}
DEFAULTS = {k: k in ("incoming-message", "payment-received", "holiday-win") for k in EVENTS}
DEFAULTS["private"] = True


def validate(values):
    if (type(values) is not dict or values.keys() != DEFAULTS.keys()
            or any(type(v) is not bool for v in values.values())):
        raise ValueError("Ожидается полный набор переключателей уведомлений")
    return dict(values)


def read(conn, account):
    row = conn.execute("SELECT preferences FROM panel_push_preferences WHERE username=?", (account,)).fetchone()
    if not row:
        return DEFAULTS.copy()
    try:
        data = json.loads(row[0])
        if not isinstance(data, dict):
            raise ValueError
        return {k: (data[k] if type(data.get(k)) is bool else default) for k, default in DEFAULTS.items()}
    except (ValueError, TypeError):
        # A damaged configuration must not reveal message previews.
        return DEFAULTS.copy()


def write(conn, account, values):
    if not account.strip():
        raise ValueError("Требуется вход в панель")
    clean = validate(values)
    conn.execute(
        """INSERT INTO panel_push_preferences (username,preferences) VALUES (?,?)
           ON CONFLICT(username) DO UPDATE SET preferences=excluded.preferences""",
        (account, json.dumps(clean, separators=(",", ":"))),
    )
    conn.commit()
    return clean
