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
from urllib.parse import urlsplit


log = logging.getLogger(__name__)
THRESHOLDS = {
    "SERVER_ALERT_NODE_OFFLINE_SECONDS": (90, 30, 3600),
    "SERVER_ALERT_XRAY_DOWN_SECONDS": (30, 30, 3600),
    "SERVER_ALERT_NODE_CONFIG_SECONDS": (300, 30, 3600),
    "SERVER_ALERT_TRAFFIC_PERCENT": (80, 1, 100),
    "SERVER_ALERT_TRAFFIC_SECONDS": (300, 30, 3600),
    "SERVER_ALERT_TRAFFIC_BY_MBIT": (250, 0, 100000),
    "SERVER_ALERT_TRAFFIC_LV_MBIT": (250, 0, 100000),
    "SERVER_ALERT_TRAFFIC_DE_MBIT": (250, 0, 100000),
    "SERVER_ALERT_CLIENT_GIB": (10, 1, 100000),
    "SERVER_ALERT_CLIENT_MINUTES": (15, 1, 60),
}
RULES = ("NODE_OFFLINE", "XRAY_DOWN", "NODE_CONFIG", "TRAFFIC", "CLIENT")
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
    """Track each rule independently. Availability needs polls, metrics need heartbeats."""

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
        if enabled(config, "SERVER_ALERT_NODE_OFFLINE_ENABLED"):
            self.enabled.add("NODE_POLL")
        if enabled(config, "SERVER_ALERT_XRAY_DOWN_ENABLED"):
            self.enabled.add("XRAY_DOWN:msk")
        if enabled(config, "SERVER_ALERT_CLIENT_ENABLED"):
            self.enabled.add("CLIENT")
        self.duration = {
            rule: setting(config, f"SERVER_ALERT_{rule}_SECONDS") for rule in RULES if rule != "CLIENT"
        }
        self.percent = setting(config, "SERVER_ALERT_TRAFFIC_PERCENT")
        self.samples = {}
        self.last_poll = None
        self.heartbeats = {}

    def _xray(self, row, ts):
        state = row.get("xray_state")
        error = row.get("xray_error")
        if state in ("stop", "stopped"):
            return True, "Xray остановлен", ts
        if state in ("error", "failed") or error is True:
            return True, "Xray сообщает об ошибке", ts
        if state == "running" and error is False:
            return False, "Xray снова работает без ошибок", ts
        return None

    def _configuration(self, row, ts):
        dirty = row.get("config_dirty")
        running = row.get("xray_state") == "running"
        error = row.get("xray_error")
        if running and error is True:
            return True, "Xray сообщает об ошибке применения конфигурации", ts
        if dirty is True:
            # Never backdate the incident to an unverified configDirtyAt.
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

    def _unknown(self, key, now):
        # A single missing poll is not a clean sample. Retain the start of an
        # alarm across a short gap, but require a new unbroken recovery series.
        prior = self.samples.get(key)
        if prior and (not prior[1] or now - prior[0] > MAX_NODE_GAP):
            self.samples.pop(key)

    def _poll_timeout(self, point, now, active, updates):
        # A blocked worker cannot even submit an empty list. The local metrics
        # loop still ticks. It can flag silence but cannot confirm recovery.
        since = self.last_poll if self.last_poll is not None else point.get("node_watch_since")
        prior = self.samples.get("NODE_POLL")
        if prior and prior[1]:
            since = prior[2]
        if ("NODE_POLL" in self.enabled and _number(since)
                and now - since >= self.duration["NODE_OFFLINE"]):
            self.samples["NODE_POLL"] = (now, True, since)
            if "NODE_POLL" not in active:
                updates["NODE_POLL"] = (True, "Нет новых ответов 3x-ui. Доступность выходов неизвестна.")

    def changes(self, point, active, clear_seconds, *, now=None):
        now = point["ts"] if now is None else now
        updates = {}
        key = "XRAY_DOWN:msk"
        if key in self.enabled and "local_xray_down" in point:
            ts, alarm = point.get("local_xray_ts"), point["local_xray_down"]
            if type(alarm) is not bool or not _number(ts) or not 0 < ts <= now <= ts + MAX_NODE_GAP:
                self._unknown(key, now)
            elif (self._confirmed(key, ts, alarm, self.duration["XRAY_DOWN"] if alarm else clear_seconds,
                                  MAX_NODE_GAP) and alarm != (key in active)):
                elapsed = int(ts - self.samples[key][2])
                detail = (f"Москва. Xray остановлен или сообщает об ошибке уже {elapsed} с."
                          if alarm else "Москва. 3x-ui подтверждает работу Xray.")
                updates[key] = (alarm, detail)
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
        poll = point.get("node_poll_ts", point["ts"])
        if ("nodes" not in point or not _number(poll) or not 0 <= now - poll <= MAX_NODE_GAP
                or self.last_poll is not None and poll <= self.last_poll):
            self._poll_timeout(point, now, active, updates)
            return updates
        self.last_poll = poll
        rows = point["nodes"]
        nodes = {}
        for row in rows if isinstance(rows, (list, tuple)) else ():
            code = row.get("key") if isinstance(row, dict) else None
            if isinstance(code, str) and code in EXITS:
                # Ambiguous input is not evidence that an incident has cleared.
                nodes[code] = None if code in nodes else row
        # A failed request is one telemetry incident, never three exit outages.
        valid = {}
        for code, row in nodes.items():
            if not row or row.get("status") not in ("online", "offline", "stale"):
                continue
            ts = row.get("ts")
            if not _number(ts) or not 0 < ts <= poll or ts < self.heartbeats.get(code, 0):
                continue
            self.heartbeats[code] = ts
            valid[code] = row
        if "NODE_POLL" in self.enabled:
            lost = not valid
            seconds = self.duration["NODE_OFFLINE"] if lost else clear_seconds
            if (self._confirmed("NODE_POLL", poll, lost, seconds, MAX_NODE_GAP)
                    and lost != ("NODE_POLL" in active)):
                msg = ("Нет данных 3x-ui по выходам. Доступность выходов неизвестна."
                       if lost else "Список выходов 3x-ui снова поступает.")
                updates["NODE_POLL"] = (lost, msg)
        for rule, code, key in self.keys:
            row = valid.get(code)
            # Missing from a partial response differs from a fleet-wide
            # telemetry outage. Never assume every installation has all exits.
            missing = rule == "NODE_OFFLINE" and valid and code in self.heartbeats and not row
            if not row and not missing:
                self._unknown(key, poll)
                continue
            ts = row["ts"] if row else None
            online = row and row["status"] == "online" and poll - ts <= MAX_NODE_GAP
            # An offline exit no longer sends heartbeats. Use only a distinct,
            # successful poll for the outage clock. Never infer recovery that way.
            if missing:
                sample = True, "Нет данных о выходе в списке 3x-ui", poll
            elif rule == "NODE_OFFLINE" and not online:
                detail = "Выход недоступен" if row["status"] == "offline" else "Нет свежего сигнала от выхода"
                sample = True, detail, poll
            elif not online or now - ts > MAX_NODE_GAP:
                sample = None
            elif rule == "NODE_OFFLINE":
                sample = False, "Выход снова на связи с 3x-ui", ts
            elif rule == "XRAY_DOWN":
                sample = self._xray(row, ts)
            elif rule == "NODE_CONFIG":
                sample = self._configuration(row, ts)
            else:
                sample = self._traffic(row, ts, self.capacity[code])
            if sample is None:
                self._unknown(key, poll)
                continue
            alarm, detail, ts = sample
            duration = self.duration[rule]
            if not self._confirmed(key, ts, alarm, duration if alarm else clear_seconds, MAX_NODE_GAP):
                continue
            if alarm == (key in active):
                continue
            elapsed = int(ts - self.samples[key][2])
            suffix = f" уже {elapsed} с." if alarm else "."
            if alarm and rule == "TRAFFIC":
                suffix = f". Превышение длится {elapsed} с."
            updates[key] = (alarm, f"{EXITS[code]}. {detail}{suffix}")
        return updates

    def _confirmed(self, key, ts, alarm, duration, max_gap):
        previous = self.samples.get(key)
        start = ts
        if previous:
            last, before, since = previous
            if last >= ts:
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


def _read_local_xray():
    """Only explicit local 3x-ui state, never infer a stop from missing PID or metrics."""
    from services import xui_api
    base = xui_api._base_url()
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "::1"):
        return None
    data = xui_api.request_json_sync("GET", "panel/api/server/status", timeout=3.0, local_base_url=base)
    status = data.get("obj")
    if not isinstance(status, dict) or data.get("success") is not True:
        return None
    unavailable = status.get("unavailableMetrics")
    if unavailable is not None and (not isinstance(unavailable, list) or any(
        not isinstance(field, str) or field.lower().startswith("xray") for field in unavailable
    )):
        return None
    xray = status.get("xray")
    if not isinstance(xray, dict):
        return None
    state = xray.get("state")
    if state in ("stop", "stopped", "failed", "error"):
        return True
    if state == "running" and not xray.get("error") and not xray.get("errorMsg"):
        return False
    return None


async def poll_local_xray(pending):
    """A slow status endpoint must not hold up the exit or counter polls."""
    while True:
        try:
            pending["local_xray_down"] = await asyncio.to_thread(_read_local_xray)
        except Exception:
            pending["local_xray_down"] = None
        pending["local_xray_ts"] = int(time.time())
        await asyncio.sleep(POLL_SECONDS)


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
        pending["node_poll_ts"] = int(time.time())
        next_tick += POLL_SECONDS
        if next_tick <= time.monotonic():
            next_tick = time.monotonic() + POLL_SECONDS
        await asyncio.sleep(next_tick - time.monotonic())
