"""Passive Moscow → exit TCP alarms. No test transfers, destinations or client data."""
from __future__ import annotations

import asyncio
from collections import deque
import logging
import time

from services import cascade_monitor


log = logging.getLogger(__name__)
THRESHOLDS = {
    "SERVER_ALERT_CASCADE_RTT_MS": (150, 1, 10000),
    "SERVER_ALERT_CASCADE_RTT_SECONDS": (120, 30, 3600),
    "SERVER_ALERT_CASCADE_RETRANS_PERCENT": (3, 1, 100),
    "SERVER_ALERT_CASCADE_RETRANS_SECONDS": (120, 30, 3600),
}
RULES = ("CASCADE_RTT", "CASCADE_RETRANS")
SWITCHES = tuple(f"SERVER_ALERT_{rule}_ENABLED" for rule in RULES)
POLL_SECONDS = 10
MAX_AGE = 25
MIN_RTT_SEGMENTS = 10
MIN_RETRANS_SEGMENTS = 100


def enabled(config, key):
    return getattr(config, key, True) in (True, 1)


def setting(config, key):
    default, minimum, maximum = THRESHOLDS[key]
    value = getattr(config, key, default)
    return value if type(value) is int and minimum <= value <= maximum else default


def _measurements(row):
    """Only matched, active sockets. In particular, idle cached RTT cannot clear an alarm."""
    data = {}
    sampled, segments = row.get("sampled"), row.get("segments")
    connections = row.get("connections")
    if not (type(connections) is int and type(sampled) is int and 0 < sampled <= connections
            and type(segments) is int and MIN_RTT_SEGMENTS <= segments < 2**63):
        return data
    rtt, repeats = row.get("rtt_ms"), row.get("retransmits")
    if type(rtt) in (float, int) and 0 < rtt <= 120000:
        data["CASCADE_RTT"] = rtt
    if segments >= MIN_RETRANS_SEGMENTS and type(repeats) is int and 0 <= repeats <= segments:
        data["CASCADE_RETRANS"] = 100 * repeats / segments
    return data


class Tracker:
    """The monitor's active set and outbox own delivery state across restarts."""

    def __init__(self, config):
        self.keys = tuple(
            (rule, label, f"{rule}:{code}")
            for rule, switch in zip(RULES, SWITCHES) if enabled(config, switch)
            for code, label in cascade_monitor.LABELS.items()
        )
        self.enabled = {key for _, _, key in self.keys}
        self.threshold = {"CASCADE_RTT": setting(config, "SERVER_ALERT_CASCADE_RTT_MS"),
                          "CASCADE_RETRANS": setting(config, "SERVER_ALERT_CASCADE_RETRANS_PERCENT")}
        self.duration = {rule: setting(config, f"SERVER_ALERT_{rule}_SECONDS") for rule in RULES}
        self.samples = {}
        self.last = None

    def _rows(self, report, ts):
        rows = {}
        if report.get("ok") is not True or report.get("state") != "ok":
            return rows
        interval = report.get("interval_s")
        if type(interval) not in (int, float) or not 8 <= interval <= 20:
            return rows
        nodes = report.get("nodes")
        for row in nodes if isinstance(nodes, list) else ():
            name = row.get("label") if isinstance(row, dict) else None
            if name in cascade_monitor.LABELS.values():
                # The reverse report has a different time base. Never mix the directions.
                rows[name] = _measurements(row) if name not in rows and row.get("measured_at") == ts else {}
        return rows

    def changes(self, point, active, clear_seconds, *, now=None):
        now = point["ts"] if now is None else now
        updates = {}
        for report in point.get("cascade_samples", ()):
            ts = report.get("measured_at") if isinstance(report, dict) else None
            if not (type(ts) is int and 0 < ts <= now <= ts + MAX_AGE):
                continue
            if self.last is not None and ts <= self.last:
                continue
            self.last = ts
            rows = self._rows(report, ts)
            for rule, name, key in self.keys:
                value = rows.get(name, {}).get(rule)
                previous = self.samples.get(key)
                if value is None:
                    # Preserve a short alarm gap without counting it as observed time.
                    # Recovery always requires fresh, uninterrupted evidence.
                    if previous and (not previous[1] or ts - previous[0] > MAX_AGE):
                        self.samples.pop(key)
                    continue
                limit = self.threshold[rule]
                alarm = value > limit
                elapsed = 0
                if previous and previous[1] == alarm:
                    gap = ts - previous[0]
                    if gap <= report["interval_s"] + 1:
                        elapsed = previous[2] + gap
                    elif alarm and gap <= MAX_AGE:
                        elapsed = previous[2]
                self.samples[key] = (ts, alarm, elapsed)
                if elapsed < (self.duration[rule] if alarm else clear_seconds) or alarm == (key in active):
                    continue
                metric = (f"RTT {value:.1f} мс" if rule == "CASCADE_RTT"
                          else f"Повторы TCP {value:.2f}%")
                threshold = f"{limit} мс" if rule == "CASCADE_RTT" else f"{limit}%"
                state = "Выше порога" if alarm else "В пределах порога"
                updates[key] = alarm, f"Москва → {name}. {metric}. {state} {threshold} уже {elapsed} с."
        return updates


async def poll(pending):
    """The local socket scan must never block the bot or the node API worker."""
    next_tick = time.monotonic()
    warn_after = 0
    while True:
        try:
            report = await asyncio.to_thread(cascade_monitor.sample_for_alerts)
        except Exception as exc:
            report = {"measured_at": int(time.time()), "state": "unavailable"}
            if time.monotonic() >= warn_after:
                log.warning("Пассивные замеры TCP недоступны (%s)", type(exc).__name__)
                warn_after = time.monotonic() + 300
        # A dispatch tick may consume two reports after a slow Telegram response.
        pending.setdefault("cascade_samples", deque(maxlen=4)).append(report)
        next_tick += POLL_SECONDS
        if next_tick <= time.monotonic():
            next_tick = time.monotonic() + POLL_SECONDS
        await asyncio.sleep(next_tick - time.monotonic())
