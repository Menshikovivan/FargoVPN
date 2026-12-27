"""Coalesce alternating state transitions into one bounded record per enabled rule."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from services.node_alerts import EXITS


LABELS = {
    "CPU": "Загрузка CPU", "GC": "Сборка мусора Xray", "GO": "Память Go в Xray",
    "MEMORY": "Ограничения памяти 3x-ui и Xray", "DNS": "Ошибки разрешения имён",
    "DNS_INVALID": "Некорректные запросы DNS", "NODE_POLL": "Опрос выходов 3x-ui",
    "NODE_OFFLINE": "Связь с выходом", "XRAY_DOWN": "Работа Xray",
    "NODE_HTTP405": "HTTP 405 при удалении клиента 3x-ui",
    "NODE_CONFIG": "Применение настроек", "TRAFFIC": "Загрузка канала",
    "CLIENT": "Расход трафика клиента",
    "CASCADE_RTT": "Задержка до выхода", "CASCADE_RETRANS": "Повторные передачи TCP",
}


def _when(stamp):
    # Use the same zone as the administration panel. Render the offset for
    # each event separately in case a delayed report crosses a clock change.
    try:
        from time_utils import from_timestamp
        local = from_timestamp(stamp)
    except (ModuleNotFoundError, ValueError):
        # Standalone checks may have no generated config.py.
        local = datetime.fromtimestamp(stamp, timezone.utc).astimezone()
    offset = local.strftime("%z")
    return f"{local:%d.%m %H:%M:%S} UTC{offset[:3]}:{offset[3:]}"


@dataclass
class Event:
    first: int
    last: int
    count: int
    alarm: bool
    detail: str = ""  # Immediate delivery only. Never deserialize free text.

    def summary(self, key, now):
        if self.detail and self.count == 1 and self.last == now:
            return f"{self.detail} · {_when(self.last)}"
        rule, _, code = key.partition(":")
        location = "Москва" if code == "msk" else EXITS.get(code)
        name = (location + ". " if location else "") + LABELS[rule]
        if rule == "CLIENT" and code:
            name += f" · метка {code[:8]}"
        last = "Предупреждение" if self.alarm else "Восстановление"
        if self.count == 1:
            return f"{name}. {last} {_when(self.last)}."
        first_alarm = self.alarm == bool(self.count % 2)
        first = "Предупреждение" if first_alarm else "Восстановление"
        total = f" Смен состояния — {self.count}." if self.count > 2 else ""
        return f"{name}. {first} {_when(self.first)} → {last} {_when(self.last)}.{total}"


class Outbox:
    """Keep acknowledged state separate from the latest observed state."""

    def __init__(self):
        self.pending = {}
        self.retry_after = {}
        self.failures = {}

    def observed(self, active):
        result = active.copy()
        for key, event in self.pending.items():
            if event.alarm:
                result.add(key)
            else:
                result.discard(key)
        return result

    def enqueue(self, updates, now):
        for key, (alarm, detail) in updates.items():
            prior = self.pending.get(key)
            if prior is None:
                self.pending[key] = Event(now, now, 1, alarm, detail)
            elif prior.alarm != alarm:
                # Even a complete outage followed by recovery during backoff
                # remains reportable. Memory and disk stay bounded during flapping.
                self.pending[key] = Event(prior.first, now, prior.count + 1, alarm)

    def batch(self, now, quiet):
        if now < self.retry_after.get(quiet, 0):
            return {}
        group = {}
        remaining = 3600  # Telegram's 4096 limit, leaving room for two headings.
        for key, event in self.pending.items():
            if (key == "DNS_INVALID") != quiet:
                continue
            text = event.summary(key, now)
            size = len(text.encode("utf-16-le")) // 2 + 4
            if key.startswith("CLIENT:"):
                # The private chat label is resolved only after batching.
                size += 112  # Includes optional Telegram text link.
            if size > remaining:
                break
            group[key] = event.alarm, text
            remaining -= size
        return group

    def defer(self, quiet, now, retry):
        self.failures[quiet] = min(5, self.failures.get(quiet, 0) + 1)
        delay = 60 * 2 ** (self.failures[quiet] - 1)
        if type(retry) is int and retry > 0:
            delay = max(delay, min(86400, retry))
        self.retry_after[quiet] = now + delay

    def ack(self, quiet, group):
        self.failures.pop(quiet, None)
        self.retry_after.pop(quiet, None)
        for key in group:
            self.pending.pop(key)

    def dump(self):
        return {
            "pending": {k: [e.first, e.last, e.count, e.alarm] for k, e in self.pending.items()},
            "retry": {str(int(k)): [self.failures[k], t] for k, t in self.retry_after.items()},
        }

    def restore(self, data, allowed, active):
        pending = data.get("pending")
        for key, row in pending.items() if isinstance(pending, dict) else ():
            if key not in allowed or not isinstance(row, list) or len(row) != 4:
                continue
            first, last, count, alarm = row
            if (type(first) is int and type(last) is int and 0 <= first <= last < 32_503_680_000
                    and type(count) is int and 1 <= count <= 2**31 and type(alarm) is bool
                    and alarm == ((key in active) != bool(count % 2))):
                self.pending[key] = Event(first, last, count, alarm)
        retry = data.get("retry")
        for quiet in {key == "DNS_INVALID" for key in self.pending}:
            row = retry.get(str(int(quiet))) if isinstance(retry, dict) else None
            if (isinstance(row, list) and len(row) == 2 and type(row[0]) is int and 1 <= row[0] <= 5
                    and type(row[1]) is int and 0 <= row[1] < 32_503_680_000):
                self.failures[quiet], self.retry_after[quiet] = row
