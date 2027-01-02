"""Health alerts. Resolve client labels only for the designated private chat."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

from services import alert_identity, alert_state, cascade_alerts, node_alerts
from services.alert_outbox import Outbox

log = logging.getLogger(__name__)
THRESHOLDS = {
    "SERVER_ALERT_CPU_PERCENT": (80, 1, 99),
    "SERVER_ALERT_CPU_SECONDS": (60, 10, 3600),
    "SERVER_ALERT_DISK_MS": (100, 1, 60000),
    "SERVER_ALERT_DISK_SECONDS": (300, 5, 3600),
    "SERVER_ALERT_GC_COUNT": (100, 1, 1000000),
    "SERVER_ALERT_GO_PERCENT": (90, 1, 100),
    "SERVER_ALERT_MEMORY_EVENTS": (1, 1, 1000000),
    "SERVER_ALERT_DNS_COUNT": (20, 1, 1000000),
    "SERVER_ALERT_DNS_INVALID_COUNT": (100, 1, 1000000),
}
RULES = ("CPU", "DISK", "GC", "GO", "MEMORY", "DNS", "DNS_INVALID")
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
        self.disk_since = None
        self.disk_last = None
        self.windows = {}
        self.dirty = False
        self._readonly = False
        try:
            data = alert_state.load(self.path)
            if data.get("alert_schema", 1) not in (1, 2):
                raise ValueError("unknown alert schema")
            if data.get("owner") == self.owner and self.target:
                allowed = self.enabled | self.nodes.enabled | self.cascades.enabled
                if "CLIENT" in self.nodes.enabled and data.get("client_scope") == self.client_scope:
                    allowed.update(k for k in data["active"] if node_alerts.client_key(k))
                    for field in ("pending", "archive_v1"):
                        rows = data.get(field)
                        if isinstance(rows, dict):
                            allowed.update(key for k in rows if node_alerts.client_key(key := k.partition("@")[0]))
                elif data.get("client_scope") not in (None, self.client_scope):
                    # Preserve the oldest unscoped aggregate, not a rotated bot's queue.
                    allowed.discard("CLIENT")
                if data.get("dns_schema") != 2:
                    allowed.difference_update(("DNS", "DNS_INVALID"))
                self.active = allowed.intersection(data["active"])
                self.outbox.restore(data, allowed, self.active)
                absent = data.get("absent")
                observed = self.outbox.observed(self.active)
                for key, span in absent.items() if isinstance(absent, dict) else ():
                    if (key in observed and node_alerts.client_key(key) and isinstance(span, list)
                            and len(span) == 2 and all(type(t) is int for t in span)
                            and 0 <= span[0] <= span[1] < 32_503_680_000
                            and span[1] - span[0] < node_alerts.MISSING_SECONDS):
                        self.nodes.absent[key] = tuple(span)
            self.dirty = (set(data["active"]) != self.active or data.get("owner") != self.owner
                          or any(data.get(k, {}) != v for k, v in self.outbox.dump().items()))
        except FileNotFoundError:
            pass
        except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError):
            self._readonly = True
            log.warning("Не удалось прочитать состояние предупреждений сервера. Исходный файл сохранён")

    def persist(self):
        if not self.dirty:
            return
        if self._readonly:
            raise OSError("unreadable earlier alert snapshot")
        payload = {"owner": self.owner, "active": sorted(self.active), "dns_schema": 2,
                   "alert_schema": 2, "absent": self.nodes.absent,
                   "client_scope": self.client_scope, **self.outbox.dump()}
        alert_state.save(self.path, payload)
        self.dirty = False

    async def checkpoint(self):
        if self.dirty and time.monotonic() >= getattr(self, "_retry_write", 0):
            try:
                await asyncio.to_thread(self.persist)
            except OSError:
                self._retry_write = time.monotonic() + 30
                log.warning("Изменения предупреждений пока только в памяти. Повтор записи через 30 с")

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

    def disk_conditions(self, point):
        """Own clock for disk-only samples. A missing interval is not a recovery."""
        now = point["ts"]
        start, self.disk_last = self.disk_last, now
        limits = self.limits
        result = {}
        if start is None or not 0 < now - start <= 2 * min(INTERVAL, limits["DISK_SECONDS"]):
            start = None
            self.healthy.pop("DISK", None)
        delay = point.get("disk_await_ms")
        if start is None or not _number(delay):
            self.disk_since = None
        elif delay > limits["DISK_MS"]:
            if self.disk_since is None:
                self.disk_since = start
            elapsed = int(now - self.disk_since)
            if elapsed >= limits["DISK_SECONDS"]:
                detail = (f"Задержка системного диска — {delay:.1f} мс. "
                          f"Выше {limits['DISK_MS']} мс уже {elapsed} с.")
                result["DISK"] = (True, detail)
        else:
            self.disk_since = None
            result["DISK"] = (False, f"Задержка системного диска — {delay:.1f} мс.")

        return result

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

        if not point.get("_skip_disk"):
            result.update(self.disk_conditions(point.get("_disk_sample", point)))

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
        active = self.outbox.observed(self.active)
        if point.get("_disk_only"):
            return self.rule_changes(("DISK",), self.disk_conditions(point), active, now)
        values = self.conditions(point)
        absent = self.nodes.absent.copy()
        updates = self.nodes.changes(point, active, CLEAR_SECONDS, now=point.get("observed_at", now))
        if absent != self.nodes.absent:
            self.dirty = True
        for key in self.nodes.retired_clients:
            self.outbox.retire(key, key in self.active)
            self.active.discard(key)
            self.dirty = True
        updates.update(self.cascades.changes(point, active, CLEAR_SECONDS, now=point.get("observed_at", now)))
        rules = (r for r in RULES if r != "DISK" or not point.get("_skip_disk"))
        updates.update(self.rule_changes(rules, values, active, now))
        return updates

    def rule_changes(self, rules, values, active, now):
        updates = {}
        for rule in rules:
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
            # A recovery already queued for A cannot close a new A after a
            # round trip through B. Deliver both incidents independently.
            for key, (alarm, _) in updates.items():
                prior = self.outbox.pending.get(key)
                if node_alerts.client_key(key) and alarm and prior and not prior.alarm:
                    self.outbox.retire(key, key in self.active)
                    self.active.discard(key)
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
        keys = {key for key in updates if node_alerts.client_key(key) and key not in self.outbox.retired}
        labels, contacts = {}, {}
        if keys:
            try:
                labels, contacts = await asyncio.wait_for(
                    asyncio.to_thread(alert_identity.resolve, self.config, keys), timeout=5,
                )
                alert_identity.check_delivery(self.config, self.outbox, keys, labels, contacts, now)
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
        for alarm, title in ((False, title_ok), (True, title_alarm)):
            details = [(key, text) for key, (state, text) in updates.items() if state is alarm]
            if not details:
                continue
            if lines:
                lines.append("")
            lines.append(title)
            for key, text in details:
                if key in self.outbox.retired:
                    detail = alert_identity.render(key.partition("@")[0], text, {})
                else:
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
        for rule, (alarm, _) in updates.items():
            if rule in self.outbox.retired:
                continue
            if alarm:
                self.active.add(rule)
            else:
                self.active.discard(rule)
        self.outbox.ack(quiet, updates)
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
    # Only the disk needs short samples. Do not double Xray, DNS or node polling.
    short = "DISK" in monitor.enabled and monitor.limits["DISK_SECONDS"] < INTERVAL
    regular_rules = monitor.enabled - {"DISK"} if short else monitor.enabled
    disk_step = monitor.limits["DISK_SECONDS"]
    disk_previous = None
    next_disk = next_tick
    while True:
        now = time.monotonic()
        regular_due = now >= next_tick
        disk_due = short and now >= next_disk
        try:
            await monitor.checkpoint()
            if disk_due:
                try:
                    disk_previous = await asyncio.to_thread(
                        server_metrics.collect, disk_previous, enabled={"DISK"},
                    )
                except Exception as exc:
                    disk_previous = {"ts": int(time.time()), "disk_await_ms": None}
                    if time.monotonic() >= report_after:
                        log.warning("Мониторинг диска. Ошибка проверки (%s)", type(exc).__name__)
                        report_after = time.monotonic() + 300
            if regular_due:
                try:
                    point = await asyncio.to_thread(server_metrics.collect, previous, enabled=regular_rules)
                except Exception:
                    if disk_due:
                        await monitor.dispatch(bot, {**disk_previous, "_disk_only": True, "observed_at": int(time.time())})
                    raise
                previous = point
                sample = {**point, **pending, "observed_at": int(time.time()), "node_watch_since": node_watch_since}
                pending.clear()
                if short:
                    if disk_due:
                        sample["_disk_sample"] = disk_previous
                    else:
                        sample["_skip_disk"] = True
                await monitor.dispatch(bot, sample)
            elif disk_due:
                await monitor.dispatch(bot, {**disk_previous, "_disk_only": True, "observed_at": int(time.time())})
        except Exception as exc:
            if time.monotonic() >= report_after:
                log.warning("Мониторинг сервера. Ошибка проверки (%s)", type(exc).__name__)
                report_after = time.monotonic() + 300
        now = time.monotonic()
        if regular_due:
            next_tick += INTERVAL
            if next_tick <= now:
                next_tick = now + INTERVAL
        if disk_due:
            next_disk += disk_step
            if next_disk <= now:
                next_disk = now + disk_step
        wake = min(next_disk, next_tick) if short else next_tick
        await asyncio.sleep(max(0, wake - now))
