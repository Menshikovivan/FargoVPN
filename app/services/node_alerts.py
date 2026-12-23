"""Telegram incident detection from the fleet's existing aggregate samples."""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from contextlib import closing
import logging
import math
from pathlib import Path
import sqlite3
import time


log = logging.getLogger(__name__)
THRESHOLDS = {
    "SERVER_ALERT_NODE_CONFIG_SECONDS": (300, 30, 3600),
    "SERVER_ALERT_TRAFFIC_PERCENT": (80, 1, 100),
    "SERVER_ALERT_TRAFFIC_SECONDS": (300, 30, 3600),
    "SERVER_ALERT_TRAFFIC_BY_MBIT": (250, 0, 100000),
    "SERVER_ALERT_TRAFFIC_LV_MBIT": (250, 0, 100000),
    "SERVER_ALERT_TRAFFIC_DE_MBIT": (250, 0, 100000),
    "SERVER_ALERT_CLIENT_GIB": (10, 1, 100000),
    "SERVER_ALERT_CLIENT_MINUTES": (15, 1, 60),
}
RULES = ("NODE_CONFIG", "TRAFFIC", "CLIENT")
SWITCHES = tuple(f"SERVER_ALERT_{rule}_ENABLED" for rule in RULES)
# Never put an API-supplied label, address or error message in Telegram or on disk.
EXITS = {"by": "Беларусь", "lv": "Латвия", "de": "Германия"}
POLL_SECONDS = 30
MAX_NODE_GAP = 75
MAX_CLIENT_GAP = 90
GIB = 2**30


def enabled(config, key):
    return getattr(config, key, True) in (True, 1)


def setting(config, key):
    default, minimum, maximum = THRESHOLDS[key]
    value = getattr(config, key, default)
    return value if type(value) is int and minimum <= value <= maximum else default


def _number(value):
    return type(value) in (int, float) and 0 <= value < 2**64 and math.isfinite(value)


class Tracker:
    """Track one incident per exit and rule. Only distinct heartbeats advance a window."""

    def __init__(self, config):
        self.capacity = {
            code: setting(config, f"SERVER_ALERT_TRAFFIC_{code.upper()}_MBIT")
            for code in EXITS
        }
        self.keys = tuple(
            (rule, code, f"{rule}:{code}")
            for rule, switch in zip(RULES, SWITCHES)
            if rule != "CLIENT" and enabled(config, switch)
            for code in EXITS
            if rule != "TRAFFIC" or self.capacity[code]
        )
        self.enabled = {key for _, _, key in self.keys}
        if enabled(config, "SERVER_ALERT_CLIENT_ENABLED"):
            self.enabled.add("CLIENT")
        self.config_seconds = setting(config, "SERVER_ALERT_NODE_CONFIG_SECONDS")
        self.percent = setting(config, "SERVER_ALERT_TRAFFIC_PERCENT")
        self.traffic_seconds = setting(config, "SERVER_ALERT_TRAFFIC_SECONDS")
        self.samples = {}

    def _configuration(self, row, ts):
        dirty = row.get("config_dirty")
        running = row.get("xray_state") == "running"
        error = row.get("xray_error")
        if running and error is True:
            return True, "Xray сообщает об ошибке применения конфигурации", ts
        if dirty is True:
            # configDirtyAt survives a lost poll. Never count that gap as observed time.
            return True, "Ожидается применение конфигурации", ts
        if dirty is False and running and error is False:
            return False, "Задержки применения конфигурации больше нет. Xray работает", ts
        return None

    def _traffic(self, row, ts, capacity):
        up, down = row.get("net_up"), row.get("net_down")
        if not (_number(up) and _number(down)):
            return None
        # 3x-ui netUp/netDown are bytes per second, not accumulated byte counts.
        tx, rx = up / 125000, down / 125000
        alarm = max(up, down) * 100 > capacity * 125000 * self.percent
        if not alarm and (row.get("xray_state") != "running" or row.get("xray_error") is not False):
            # A stopped core can report zero throughput while its panel is still online.
            return None
        detail = (f"Приём {rx:.1f}, передача {tx:.1f} Мбит/с. "
                  f"Порог {self.percent}% от {capacity} Мбит/с")
        return alarm, detail, ts

    def changes(self, point, active, clear_seconds):
        now = point["ts"]
        updates = {}
        if "CLIENT" in self.enabled and "client_window" in point:
            sample = point["client_window"]
            if sample is None:
                self.samples.pop("CLIENT", None)
            else:
                ts, alarm, detail = sample
                if 0 <= now - ts <= MAX_CLIENT_GAP:
                    if self._confirmed("CLIENT", ts, alarm, 0 if alarm else clear_seconds, MAX_CLIENT_GAP):
                        if alarm != ("CLIENT" in active):
                            updates["CLIENT"] = (alarm, detail)
                else:
                    self.samples.pop("CLIENT", None)
        if "nodes" not in point:
            return updates
        rows = point["nodes"]
        nodes = {}
        for row in rows if isinstance(rows, (list, tuple)) else ():
            code = row.get("key") if isinstance(row, dict) else None
            if isinstance(code, str) and code in EXITS:
                # Ambiguous input is not evidence that an incident has cleared.
                nodes[code] = None if code in nodes else row
        for rule, code, key in self.keys:
            row = nodes.get(code) or {}
            ts = row.get("ts")
            if row.get("status") != "online" or not _number(ts) or not 0 < ts <= now <= ts + MAX_NODE_GAP:
                self.samples.pop(key, None)
                continue
            config = rule == "NODE_CONFIG"
            sample = self._configuration(row, ts) if config else self._traffic(row, ts, self.capacity[code])
            if sample is None:
                self.samples.pop(key, None)
                continue
            alarm, detail, ts = sample
            duration = self.config_seconds if config else self.traffic_seconds
            if not self._confirmed(key, ts, alarm, duration if alarm else clear_seconds, MAX_NODE_GAP):
                continue
            if alarm == (key in active):
                continue
            elapsed = int(ts - self.samples[key][2])
            suffix = f" уже {elapsed} с." if config and alarm else "."
            if alarm and not config:
                suffix = f". Превышение длится {elapsed} с."
            updates[key] = (alarm, f"{EXITS[code]}. {detail}{suffix}")
        return updates

    def _confirmed(self, key, ts, alarm, duration, max_gap):
        previous = self.samples.get(key)
        start = ts
        if previous:
            last, before, since = previous
            if last == ts:
                return False
            if 0 < ts - last <= max_gap and before == alarm:
                start = since
        self.samples[key] = (ts, alarm, start)
        return ts - start >= duration


class ClientWindow:
    """Keep anonymous byte deltas in RAM only. No baseline includes pre-start traffic."""

    def __init__(self, config):
        self.minutes = setting(config, "SERVER_ALERT_CLIENT_MINUTES")
        self.limit = setting(config, "SERVER_ALERT_CLIENT_GIB")
        self.reset()

    def reset(self):
        self.previous = {}
        self.deltas = deque()
        self.used = Counter()
        self.last = self.since = None

    def sample(self, ts, rows):
        counters = {}
        for key, up, down in rows:
            if (not all(type(v) is int and 0 <= v < 2**63 for v in (key, up, down))
                    or not key or key in counters):
                self.reset()
                return None
            counters[key] = up, down
        if not counters or self.last is None or not 0 < ts - self.last <= MAX_CLIENT_GAP:
            self.reset()
            if counters:
                self.last = self.since = ts
                self.previous = counters
            return None

        # A reset, deletion or a newly created row cannot contribute past usage.
        delta = {}
        for key, (up, down) in self.previous.items():
            new = counters.get(key)
            if new is None or new[0] < up or new[1] < down:
                self.since = ts
                self.used.pop(key, None)
                for _, _, prior in self.deltas:
                    prior.pop(key, None)
                continue
            amount = new[0] - up + new[1] - down
            if amount:
                delta[key] = amount
        self.used.update(delta)
        self.deltas.append((self.last, ts, delta))
        self.previous, self.last = counters, ts
        boundary = ts - self.minutes * 60
        while self.deltas and self.deltas[0][1] <= boundary:
            _, _, expired = self.deltas.popleft()
            self.used.subtract(expired)
            for key in expired:
                if not self.used[key]:
                    del self.used[key]
        # A sampling interval straddling the boundary cannot prove how much of
        # its traffic was inside. Confirm alerts using the lower bound and
        # recoveries using the upper bound. Never interpolate a rate spike.
        edge = self.deltas[0][2] if self.deltas and self.deltas[0][0] < boundary else {}
        limit = self.limit * GIB
        count = peak = 0
        for key, total in self.used.items():
            known = total - edge.get(key, 0)
            if known > limit:
                count += 1
                peak = max(peak, known)
        if count:
            return ts, True, (f"Клиентов с расходом более {self.limit} ГиБ за {self.minutes} мин — "
                              f"{count}. Наибольший подтверждённый расход — {peak / GIB:.2f} ГиБ.")
        if self.since <= boundary and max(self.used.values(), default=0) <= limit:
            return ts, False, (f"Расход каждого клиента за {self.minutes} мин "
                               f"не превышает {self.limit} ГиБ.")
        return None


def _client_sample(config, window, ts):
    # Same counters as 3x-ui ClientTrafficCounters. One primary key per traffic
    # record, already aggregated across inbounds. No user fields and no joins.
    from services import xui_api
    query = "SELECT id, up, down FROM client_traffics"
    dsn = xui_api._xui_postgres_dsn()
    if dsn:
        import psycopg
        dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
        with psycopg.connect(dsn, connect_timeout=2, options=(
            "-c default_transaction_read_only=on -c lock_timeout=1000 -c statement_timeout=3000"
        )) as conn:
            rows = conn.execute(query).fetchall()
    else:
        path = Path(getattr(config, "XUI_DB_PATH", "/etc/x-ui/x-ui.db")).expanduser().resolve()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            deadline = time.monotonic() + 3
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            rows = conn.execute(query).fetchall()
    return window.sample(ts, rows)


def _read_nodes():
    from services import node_performance, xui_api
    try:
        raw = xui_api.request_json_sync("GET", "panel/api/nodes/list", timeout=5.0).get("obj")
    except Exception:
        raw = []
    if not node_performance.record_nodes(raw if isinstance(raw, list) else []):
        return []
    return node_performance.current()


async def poll(config, clients, pending):
    """One reader for the fleet history and Telegram. Never block local CPU or DNS checks."""
    window = ClientWindow(config) if clients else None
    next_tick = time.monotonic()
    sample_clients = True
    warn_after = 0
    while True:
        if window and sample_clients:
            try:
                pending["client_window"] = await asyncio.to_thread(_client_sample, config, window, int(time.time()))
            except Exception:
                window.reset()
                pending["client_window"] = None
                if time.monotonic() >= warn_after:
                    log.warning("Счётчики трафика 3x-ui временно недоступны")
                    warn_after = time.monotonic() + 300
        sample_clients = not sample_clients
        try:
            pending["nodes"] = await asyncio.to_thread(_read_nodes)
        except Exception:
            pending["nodes"] = []
        next_tick += POLL_SECONDS
        if next_tick <= time.monotonic():
            next_tick = time.monotonic() + POLL_SECONDS
        await asyncio.sleep(next_tick - time.monotonic())
