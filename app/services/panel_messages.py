"""Static rendering helpers for the messages page. Inputs come from the selected snapshot."""
from __future__ import annotations

import html
from dataclasses import dataclass
from urllib.parse import urlencode


@dataclass(frozen=True)
class MessageLinks:
    selected: int
    direction: str
    message_kind: str
    q: str
    per_page: int

    def url(self, next_page: int = 1, **changes) -> str:
        params = {
            "tg_id": self.selected,
            "direction": self.direction,
            "message_kind": self.message_kind,
            "q": self.q,
            "page_no": next_page,
            "per_page": self.per_page,
        }
        params.update(changes)
        return "/messages?" + urlencode(params)

    def filters(self) -> tuple[list[str], list[str]]:
        direction_filters = []
        for key, label in (("all", "Все направления"), ("in", "Входящие"), ("out", "Исходящие"), ("system", "Система")):
            cls = "" if self.direction == key else "secondary"
            direction_filters.append(
                f'<a class="button small {cls}" href="{self.url(1, direction=key)}">{label}</a>'
            )
        type_filters = []
        for key, label in (("all", "Все типы"), ("message", "Обычные"), ("service", "Служебные")):
            cls = "" if self.message_kind == key else "secondary"
            type_filters.append(
                f'<a class="button small {cls}" href="{self.url(1, message_kind=key)}">{label}</a>'
            )
        return direction_filters, type_filters

    def pagination(self, page_no: int, total_pages: int) -> list[str]:
        pagination = []
        if page_no > 1:
            pagination.append(f'<a class="button secondary small" href="{self.url(page_no - 1)}">← Новее</a>')
        if page_no < total_pages:
            pagination.append(f'<a class="button secondary small" href="{self.url(page_no + 1)}">Старее →</a>')
        return pagination


def event_row(event, *, user_link_html: str, timestamp: str, media_html: str, bot_reaction: str | None = None) -> str:
    """The link and media are rendered by the panel. Escape raw event text here."""
    css = str(event.get("direction") or "system")
    kind_css = str(event.get("message_kind") or "message")
    label = {"in": "← Входящее", "out": "→ Исходящее", "system": "• Система"}.get(css, css)
    status = str(event.get("delivery_status") or "unknown")
    status_label = {
        "delivered": "доставлено",
        "failed": "ошибка доставки",
        "received": "получено",
        "unknown": "статус неизвестен",
    }.get(status, status)
    text = html.escape(str(event.get("text") or "").strip())
    at = html.escape(timestamp)
    error_note = html.escape(str(event.get("delivery_error") or ""))
    status_class = "failed" if status == "failed" else ""
    status_html = f'<span class="message-status {status_class}">{html.escape(status_label)}</span>'
    if error_note and status == "failed":
        status_html += f' <span class="muted">{error_note[:240]}</span>'
    reaction_attr = f' data-reaction-group="{int(event.get("telegram_message_id") or 0)}" data-bot-reaction="{html.escape(bot_reaction, quote=True)}"' if bot_reaction is not None else ""
    kind_label = "служебное" if kind_css == "service" else "сообщение"
    return (
        f'<div class="chat-message {html.escape(css)} {html.escape(kind_css)} {status_class}" '
        f'data-event-id="{int(event.get("id") or 0)}"{reaction_attr}><div class="muted">{html.escape(label)} · '
        f'{kind_label} · {user_link_html} · {at} · #{int(event.get("id") or 0)} · {status_html}</div>'
        f'{media_html}<div class="chat-message-text">{text}</div></div>'
    )
