"""Coalesce alternating state transitions into one bounded record per enabled rule."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re

from services.node_alerts import EXITS, client_key


LABELS = {
    "CPU": "Загрузка CPU", "GC": "Сборка мусора Xray", "GO": "Память Go в Xray",
    "DISK": "Задержка системного диска",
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
        # Retired entries retain their original parity base, but no longer
        # participate in the current incident or its acknowledgements.
        self.retired = {}
        self.witness = {}
        self.started = {}
        self.retry_after = {}
        self.failures = {}

    def observed(self, active):
        result = active.copy()
        for key, event in self.pending.items():
            if key in self.retired:
                continue
            if event.alarm:
                result.add(key)
            else:
                result.discard(key)
        return result

    def retire(self, key, was_active):
        if key in self.pending and key not in self.retired:
            self.retired[key] = was_active
            self.witness.pop(key, None)
        elif key not in self.pending:
            self.started.pop(key, None)

    def enqueue(self, updates, now):
        for key, (alarm, detail) in updates.items():
            if key in self.retired:
                # Returning A after A -> B. Its new notification must not
                # coalesce with the unacknowledged alarm of the old generation.
                archived = f"{key}@{self.pending[key].first}"
                self.pending[archived] = self.pending.pop(key)
                self.retired[archived] = self.retired.pop(key)
                self.started[archived] = self.started.pop(key, self.pending[archived].first)
            prior = self.pending.get(key)
            if prior is None:
                self.pending[key] = Event(now, now, 1, alarm, detail)
                if client_key(key):
                    self.started.setdefault(key, now)
            elif prior.alarm != alarm:
                # Even a complete outage followed by recovery during backoff
                # remains reportable. Memory and disk stay bounded during flapping.
                self.pending[key] = Event(prior.first, now, prior.count + 1, alarm)

    def batch(self, now, quiet):
        if now < self.retry_after.get(quiet, 0):
            return {}
        group = {}
        remaining = 3600  # Telegram's 4096 limit, leaving room for two headings.
        for key in sorted(self.pending, key=lambda k: (k not in self.retired, self.pending[k].last)):
            event = self.pending[key]
            if (key == "DNS_INVALID") != quiet:
                continue
            source = key.partition("@")[0]
            text = event.summary(source, now)
            if client_key(source):
                code = hashlib.sha256(f"{source}:{self.started.get(key, event.first)}".encode()).hexdigest()[:10]
                text += f" · Инцидент #{code}"
                if key in self.retired:
                    text += " · Архив"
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
            event = self.pending.pop(key)
            if key in self.retired or not event.alarm:
                self.started.pop(key, None)
            self.witness.pop(key, None)
            self.retired.pop(key, None)

    def dump(self):
        return {
            "pending": {k: [e.first, e.last, e.count, e.alarm]
                        for k, e in self.pending.items() if k not in self.retired},
            "archive_v1": {k: [e.first, e.last, e.count, e.alarm, self.retired[k]]
                           for k, e in self.pending.items() if k in self.retired},
            "witness": dict(self.witness),
            "started": dict(self.started),
            "retry": {str(int(k)): [self.failures[k], t] for k, t in self.retry_after.items()},
        }

    def restore(self, data, allowed, active):
        for archived, field in ((False, "pending"), (True, "archive_v1")):
            pending = data.get(field)
            for key, row in pending.items() if isinstance(pending, dict) else ():
                if not isinstance(row, list) or len(row) != 4 + archived or key in self.pending:
                    continue
                first, last, count, alarm = row[:4]
                base = row[4] if archived else key in active
                if (type(first) is not int or type(last) is not int or not 0 <= first <= last < 32_503_680_000
                        or type(count) is not int or not 1 <= count <= 2**31 or type(alarm) is not bool
                        or type(base) is not bool or alarm != (base != bool(count % 2))):
                    continue
                if archived:
                    source = key.partition("@")[0]
                    if (not client_key(source) or source not in allowed or key in active
                            or key not in (source, f"{source}@{first}")):
                        continue
                    self.retired[key] = base
                elif key not in allowed:
                    continue
                self.pending[key] = Event(first, last, count, alarm)
        started = data.get("started")
        for key, stamp in started.items() if isinstance(started, dict) else ():
            if (client_key(key.partition("@")[0]) and type(stamp) is int and 0 <= stamp < 32_503_680_000
                    and (key in self.pending and stamp <= self.pending[key].first
                         or key in active and key not in self.pending)):
                self.started[key] = stamp
        witnesses = data.get("witness")
        for key, tag in witnesses.items() if isinstance(witnesses, dict) else ():
            if (key in self.pending and key not in self.retired and client_key(key)
                    and isinstance(tag, str) and re.fullmatch(r"[a-f0-9]{32}", tag)):
                self.witness[key] = tag
        retry = data.get("retry")
        for quiet in {key == "DNS_INVALID" for key in self.pending}:
            row = retry.get(str(int(quiet))) if isinstance(retry, dict) else None
            if (isinstance(row, list) and len(row) == 2 and type(row[0]) is int and 1 <= row[0] <= 5
                    and type(row[1]) is int and 0 <= row[1] < 32_503_680_000):
                self.failures[quiet], self.retry_after[quiet] = row
