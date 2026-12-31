"""Health alerts. Resolve client labels only for the designated private chat."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import stat
import tempfile
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

from services import alert_identity, cascade_alerts, node_alerts
from services.alert_outbox import Outbox

log = logging.getLogger(__name__)
THRESHOLDS = {
    "SERVER_ALERT_CPU_PERCENT": (80, 1, 99),
    "SERVER_ALERT_CPU_SECONDS": (60, 10, 3600),
    "SERVER_ALERT_GC_COUNT": (100, 1, 1000000),
    "SERVER_ALERT_GO_PERCENT": (90, 1, 100),
    "SERVER_ALERT_MEMORY_EVENTS": (1, 1, 1000000),
    "SERVER_ALERT_DNS_COUNT": (20, 1, 1000000),
    "SERVER_ALERT_DNS_INVALID_COUNT": (100, 1, 1000000),
}
RULES = ("CPU", "GC", "GO", "MEMORY", "DNS", "DNS_INVALID")
SWITCHES = tuple(f"SERVER_ALERT_{name}_ENABLED" for name in RULES)
STATE = Path("/var/lib/vpn-service/server-alerts/active.json")
INTERVAL = 10
CLEAR_SECONDS = 30


def _id(value):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdecimal():
        return None
    return int(value) if len(str(value)) <= 19 else None


def recipient(config):
    """Never infer ownership from order or fall back from an invalid explicit ID."""
    admins = getattr(config, "ADMIN_IDS", ())
    if not isinstance(admins, (list, tuple, set)):
        return None
    valid = {uid for value in admins if (uid := _id(value))}
    selected = _id(getattr(config, "SERVER_ALERT_ADMIN_ID", 0))
    if selected == 0 and len(valid) == 1:
        return next(iter(valid))
    return selected if selected in valid else None


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def enabled(config, key):
    fallback = getattr(config, "SERVER_ALERT_DNS_ENABLED", True) if key == "SERVER_ALERT_DNS_INVALID_ENABLED" else True
    return getattr(config, key, fallback) in (True, 1)


def setting(config, key):
    default, minimum, maximum = THRESHOLDS[key]
    value = getattr(config, key, default)
    return value if type(value) is int and minimum <= value <= maximum else default


class Monitor:
    def __init__(self, config, path=STATE):
        self.config = config
        self.target = recipient(config)
        self.enabled = {
            rule for rule, key in zip(RULES, SWITCHES)
            if enabled(config, key)
        }
        self.nodes = node_alerts.Tracker(config)
        self.cascades = cascade_alerts.Tracker(config)
        self.limits = {k.removeprefix("SERVER_ALERT_"): setting(config, k) for k in THRESHOLDS}
        self.path = Path(path)
        self.owner = hashlib.sha256(str(self.target).encode()).hexdigest()
        secret = str(getattr(config, "BOT_TOKEN", "") or "").encode()
        self.client_scope = hmac.digest(secret, b"alert-client-scope-v1", "sha256")[:12].hex()
        self.active = set()
        self.healthy = {}
        self.outbox = Outbox()
        self.last = None
        self.xray = None
        self.cpu_since = None
        self.windows = {}
        self.dirty = False
        try:
            info = self.path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_size <= 1024 * 1024 and info.st_nlink == 1
                    and (os.name != "posix" or (info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022))):
                data = json.loads(self.path.read_bytes())
                if not isinstance(data.get("active"), list):
                    raise ValueError("invalid active keys")
                if data.get("owner") == self.owner and self.target:
                    allowed = self.enabled | self.nodes.enabled | self.cascades.enabled
                    if "CLIENT" in self.nodes.enabled and data.get("client_scope") == self.client_scope:
                        allowed.update(k for k in data["active"] if node_alerts.client_key(k))
                        if isinstance(data.get("pending"), dict):
                            allowed.update(k for k in data["pending"] if node_alerts.client_key(k))
                    # The pre-split DNS incident may have been caused by either category.
                    if data.get("dns_schema") != 2:
                        allowed.difference_update(("DNS", "DNS_INVALID"))
                    self.active = allowed.intersection(data["active"])
                    self.outbox.restore(data, allowed, self.active)
                self.dirty = (set(data["active"]) != self.active or data.get("owner") != self.owner
                              or any(data.get(k, {}) != v for k, v in self.outbox.dump().items()))
        except FileNotFoundError:
            pass
        except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError):
            log.warning("Не удалось прочитать состояние предупреждений сервера")

    def persist(self):
        if not self.dirty:
            return
        dest = self.path
        dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = {"owner": self.owner, "active": sorted(self.active), "dns_schema": 2,
                   "client_scope": self.client_scope, **self.outbox.dump()}
        handle = tempfile.NamedTemporaryFile(dir=dest.parent, delete=False)
        tmp = Path(handle.name)
        try:
            with handle:
                handle.write(json.dumps(payload).encode())
                handle.flush()
                os.fsync(handle.fileno())
            tmp.replace(dest)
            if os.name == "posix":
                fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)
        self.dirty = False

    async def checkpoint(self):
        if self.dirty and time.monotonic() >= getattr(self, "_retry_write", 0):
            try:
                await asyncio.to_thread(self.persist)
            except OSError:
                self._retry_write = time.monotonic() + 300
                log.warning("Состояние предупреждений пока хранится только в памяти")

    def _sum(self, key, value, seconds, now, start, threshold):
        """A short window can prove an incident, but cannot prove recovery."""
        samples = self.windows.setdefault(key, deque(maxlen=32))
        if start is None or not _number(value):
            samples.clear()
            return None
        samples.append((start, value))
        while samples and now - samples[0][0] > seconds + 1:
            samples.popleft()
        total = sum(v for _, v in samples)
        if total >= threshold or (samples and now - samples[0][0] >= seconds - 1):
            return total
        return None

    def conditions(self, point):
        """Return {rule: (alarm, detail)}. Unknown data never resolves an incident."""
        limits = self.limits
        now = point["ts"]
        start = self.last
        if start is None or not 0 < now - start <= 2 * INTERVAL:
            start = None
            self.healthy.clear()
            self.windows.clear()
            self.cpu_since = None
        self.last = now
        result = {}
        cpu = point.get("cpu_pct")
        if start is not None and _number(cpu) and cpu <= 100:
            if cpu > limits["CPU_PERCENT"]:
                if self.cpu_since is None:
                    self.cpu_since = start
                if now - self.cpu_since >= limits["CPU_SECONDS"]:
                    result["CPU"] = (True, f"CPU {cpu:.1f}%. Выше {limits['CPU_PERCENT']}% уже {int(now - self.cpu_since)} с.")
            else:
                self.cpu_since = None
                result["CPU"] = (False, f"CPU {cpu:.1f}%.")
        else:
            self.cpu_since = None

        same_process = point.get("xray_id") == self.xray
        self.xray = point.get("xray_id")
        if not same_process:
            for rule in ("GO", "GC", "DNS", "DNS_INVALID"):
                self.healthy.pop(rule, None)
        gc = self._sum("GC", point.get("gc_delta") if same_process else None, 30,
                       now, start, limits["GC_COUNT"] + 1)
        if gc is not None:
            result["GC"] = (gc > limits["GC_COUNT"],
                            f"Сборки мусора Xray за 30 с — {gc}. Порог {limits['GC_COUNT']}.")
        used, cap = point.get("xray_bytes"), point.get("limit_bytes")
        if _number(used) and _number(cap) and cap:
            pct = 100 * used / cap
            result["GO"] = (pct >= limits["GO_PERCENT"],
                            f"Память Go в Xray — {used / 2**20:.0f} из {cap / 2**20:.0f} МиБ"
                            f" ({pct:.1f}%). Порог {limits['GO_PERCENT']}%.")
        events = {key: self._sum(key, point.get(key + "_delta"), 60, now, start, limits["MEMORY_EVENTS"])
                  for key in ("high", "max", "oom", "oom_kill")}
        tripped = [k for k, count in events.items() if count is not None and count >= limits["MEMORY_EVENTS"]]
        if tripped:
            labels = {"high": "замедления", "max": "жёсткий лимит",
                      "oom": "нехватка памяти", "oom_kill": "остановки из-за нехватки памяти"}
            details = ", ".join(f"{labels[k]} — {events[k]}" for k in tripped)
            result["MEMORY"] = (True, f"Память 3x-ui и Xray за минуту. {details}. Порог {limits['MEMORY_EVENTS']}.")
        elif all(n is not None for n in events.values()):
            result["MEMORY"] = (False, "Ограничения памяти 3x-ui и Xray ниже порога.")
        for rule, counter, label in (
            ("DNS", "dns_delta", "Ошибки разрешения имён в Xray"),
            ("DNS_INVALID", "dns_invalid_delta", "Некорректные имена в DNS-запросах"),
        ):
            threshold = limits[rule + "_COUNT"]
            count = self._sum(rule, point.get(counter) if same_process else None, 60,
                              now, start, threshold)
            if count is not None:
                alarm = count >= threshold
                detail = f"{label} за минуту — {count}. Порог {threshold}."
                if rule == "DNS_INVALID" and alarm:
                    detail += " Xray не смог сформировать запросы. Это само по себе не означает сбой DNS."
                result[rule] = (alarm, detail)
        return result

    def changes(self, point):
        now = point["ts"]
        values = self.conditions(point)
        active = self.outbox.observed(self.active)
        updates = self.nodes.changes(point, active, CLEAR_SECONDS, now=point.get("observed_at", now))
        # Preserve retries across restarts. Only retire acknowledged incidents.
        for key in self.nodes.retired_clients:
            if key not in self.outbox.pending:
                self.active.discard(key)
                self.dirty = True
        updates.update(self.cascades.changes(point, active, CLEAR_SECONDS, now=point.get("observed_at", now)))
        for rule in RULES:
            if rule not in self.enabled or rule not in values:
                self.healthy.pop(rule, None)
                continue
            alarm, detail = values[rule]
            if alarm:
                self.healthy.pop(rule, None)
                if rule not in active:
                    updates[rule] = (True, detail)
            elif rule in active:
                if now - self.healthy.setdefault(rule, now) >= CLEAR_SECONDS:
                    updates[rule] = (False, detail)
        return updates

    async def dispatch(self, bot, point):
        if not self.target or recipient(self.config) != self.target or not (
                self.enabled or self.nodes.enabled or self.cascades.enabled):
            return
        updates = self.changes(point)
        now = int(point.get("observed_at", point["ts"]))
        if updates:
            self.outbox.enqueue(updates, now)
            for rule in updates:
                self.healthy.pop(rule, None)
            self.dirty = True
        # Write ahead of Telegram. A crash before the acknowledgement may
        # duplicate the message, but cannot turn it into a silent recovery.
        await self.checkpoint()
        sent = False
        for quiet in (False, True):
            group = self.outbox.batch(now, quiet)
            if not group:
                continue
            if sent:
                # Avoid two deliveries to the same private chat within one second.
                await asyncio.sleep(1.05)
            sent = await self._send_group(bot, group, now, quiet)

    async def _send_group(self, bot, updates, now, quiet):
        if not self.target or recipient(self.config) != self.target:
            return False
        keys = {key for key in updates if node_alerts.client_key(key)}
        labels, contacts = {}, {}
        if keys:
            try:
                labels, contacts = await asyncio.wait_for(
                    asyncio.to_thread(alert_identity.resolve, self.config, keys), timeout=5,
                )
            except Exception:  # noqa: BLE001 - never include lookup errors or SQL parameters in logs
                # A failed lookup must not delay other alarms or log SQL parameters.
                labels, contacts = {}, {}
            if recipient(self.config) != self.target:
                return False
        lines, entities = [], []
        title_alarm = ("ℹ️ FargoVPN · Некорректные запросы" if quiet
                       else "⚠️ FargoVPN · Предупреждение сервера")
        title_ok = ("✅ FargoVPN · Некорректные запросы ниже порога" if quiet
                    else "✅ FargoVPN · Восстановление")
        for alarm, title in ((True, title_alarm), (False, title_ok)):
            details = [(key, text) for key, (state, text) in updates.items() if state is alarm]
            if not details:
                continue
            if lines:
                lines.append("")
            lines.append(title)
            for key, text in details:
                detail = alert_identity.render(key, text, labels) if key in keys else text
                lines.append("• " + detail)
                if key in contacts:
                    from aiogram.types import MessageEntity
                    lines[-1] += " · Telegram"
                    offset = len("\n".join(lines).encode("utf-16-le")) // 2 - len("Telegram")
                    entities.append(MessageEntity(type="text_link", offset=offset, length=len("Telegram"),
                                                  url=f"tg://user?id={contacts[key]}"))
        import message_journal
        try:
            with message_journal.suppress():
                options = {"disable_notification": True} if quiet else {}
                if entities:
                    options["entities"] = entities
                sent = await asyncio.wait_for(
                    bot.send_message(self.target, "\n".join(lines), parse_mode=None, **options),
                    timeout=8,
                )
                if not sent:
                    raise RuntimeError("Telegram did not acknowledge the alert")
        except Exception as exc:
            self.outbox.defer(quiet, now, getattr(exc, "retry_after", 0))
            self.dirty = True
            await self.checkpoint()
            log.warning("Предупреждения сервера. Telegram недоступен (%s)", type(exc).__name__)
            return False
        self.outbox.ack(quiet, updates)
        for rule, (alarm, _) in updates.items():
            if alarm:
                self.active.add(rule)
            else:
                self.active.discard(rule)
        self.dirty = True
        await self.checkpoint()
        return True


async def run(bot, config):
    """Keep collecting exit history independently of Telegram delivery settings."""
    monitor = Monitor(config)
    pending = {}
    clients = bool(monitor.target and "CLIENT" in monitor.nodes.enabled)
    worker = asyncio.create_task(node_alerts.poll(config, clients, pending))
    network = None
    if monitor.target and monitor.cascades.enabled:
        network = asyncio.create_task(cascade_alerts.poll(pending))
    local = None
    if monitor.target and "XRAY_DOWN:msk" in monitor.nodes.enabled:
        local = asyncio.create_task(node_alerts.poll_local_xray(pending))
    try:
        await monitor.checkpoint()
        if monitor.target and (monitor.enabled or monitor.nodes.enabled or monitor.cascades.enabled):
            await _watch(bot, monitor, pending)
        else:
            await worker
    finally:
        worker.cancel()
        if network:
            network.cancel()
            with suppress(asyncio.CancelledError):
                await network
        if local:
            local.cancel()
            with suppress(asyncio.CancelledError):
                await local
        with suppress(asyncio.CancelledError):
            await worker


async def _watch(bot, monitor, pending):
    from services import server_metrics
    previous = None
    node_watch_since = int(time.time())
    next_tick = time.monotonic()
    report_after = 0
    while True:
        try:
            await monitor.checkpoint()
            point = await asyncio.to_thread(server_metrics.collect, previous, enabled=monitor.enabled)
            previous = point
            sample = {**point, **pending, "observed_at": int(time.time()), "node_watch_since": node_watch_since}
            pending.clear()
            await monitor.dispatch(bot, sample)
        except Exception as exc:
            if time.monotonic() >= report_after:
                log.warning("Мониторинг сервера. Ошибка проверки (%s)", type(exc).__name__)
                report_after = time.monotonic() + 300
        next_tick += INTERVAL
        if next_tick <= time.monotonic():
            next_tick = time.monotonic() + INTERVAL
        await asyncio.sleep(next_tick - time.monotonic())
