"""Passive exit telemetry. Consume the existing nodes/list poll. Never contact an exit."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time

from services import node_alerts, speed_report


STORE = Path("/var/lib/vpn-service/monitor-history/exit-load")
LATEST = "node-current-v1.json"
STEP = 300
DAY = 24 * 3600
SLOTS = DAY // STEP
KEEP_DAYS = 30
FRESH = node_alerts.MAX_NODE_GAP
WINDOW = 6
MIN_SAMPLES = 3
KEYS = ("by", "lv", "de")
ALIASES = {
    "by": {"by", "belarus", "minsk", "беларусь", "белоруссия", "минск", "🇧🇾"},
    "lv": {"lv", "latvia", "riga", "латвия", "рига", "🇱🇻"},
    "de": {"de", "germany", "frankfurt", "berlin", "германия", "франкфурт", "берлин", "🇩🇪"},
}
STATES = ("unknown", "online", "offline", "stale")
XRAY = ("unknown", "running", "stopped", "error", "failed", "stop")
FIELDS = ("ts", "status", "cpu_pct", "mem_pct", "latency_ms", "net_up", "net_down",
          "config_dirty", "config_dirty_at", "xray_state", "xray_error")
_guard = threading.Lock()


def _now(value):
    return int(time.time() if value is None else value)


def _number(value, maximum):
    if type(value) in (float, int) and 0 <= value <= maximum:
        return round(value, 3)
    return None


def _integer(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _key(row):
    """Match only unambiguous labels. Do not retain node names, IDs, IPs or errors."""
    words = set()
    for field in ("name", "remark", "outboundTag"):
        value = row.get(field)
        if isinstance(value, str):
            words.update(re.findall("[a-zа-яё]+|🇧🇾|🇱🇻|🇩🇪", value[:256].casefold()))
    matches = [key for key, aliases in ALIASES.items() if words & aliases]
    return matches[0] if len(matches) == 1 else None


def _empty(status="unknown", ts=None):
    return dict.fromkeys(FIELDS) | dict(ts=ts, status=status, xray_state="unknown")


def normalize_node(row, now):
    """Use identical freshness and availability rules in history and the live table."""
    if row.get("enable", row.get("enabled", True)) is not True:
        return _empty()
    heartbeat = _integer(row.get("lastHeartbeat"))
    if not heartbeat or heartbeat > now or row.get("status") not in ("online", "offline"):
        return _empty()
    if now - heartbeat > FRESH:
        return _empty("stale", heartbeat)
    if row.get("status") != "online":
        return _empty("offline" if row.get("status") == "offline" else "unknown", heartbeat)
    unavailable = row.get("unavailableMetrics", [])
    if unavailable is None:
        unavailable = []
    if not isinstance(unavailable, list) or not all(isinstance(s, str) for s in unavailable):
        return _empty("unknown", heartbeat)
    blocked = {s.lower().replace("_", "") for s in unavailable}

    def metric(name, *aliases):
        if blocked.intersection((name.lower(), *aliases)):
            return None
        return row.get(name)

    dirty = metric("configDirty", "config")
    dirty_ms = _integer(row.get("configDirtyAt"))
    dirty_at = dirty_ms // 1000 if dirty is True and dirty_ms and 0 < dirty_ms // 1000 <= now else None
    state = metric("xrayState", "xray")
    state = state.lower() if isinstance(state, str) else "unknown"
    error = metric("xrayError", "xray")
    return dict(ts=heartbeat, status="online",
                cpu_pct=_number(metric("cpuPct", "cpu"), 100),
                mem_pct=_number(metric("memPct", "mem", "memory"), 100),
                latency_ms=_integer(metric("latencyMs", "latency")) or None,
                net_up=_integer(metric("netUp", "net", "network")),
                net_down=_integer(metric("netDown", "net", "network")),
                config_dirty=dirty if type(dirty) is bool else None, config_dirty_at=dirty_at,
                xray_state=state if state in XRAY else "unknown",
                xray_error=bool(error.strip()) if isinstance(error, str) else None)


def _encode(rows, now):
    indexed = {}
    for row in rows if isinstance(rows, list) else ():
        # 3x-ui assigns the master's parentGuid to direct nodes as well.
        # Only the transitive flag marks descendants. False is omitted in JSON.
        if (not isinstance(row, dict) or row.get("enable", row.get("enabled")) is not True
                or row.get("transitive", False) is not False):
            continue
        key = _key(row)
        if key:
            indexed[key] = None if key in indexed else row
    values = [normalize_node(indexed.get(key) or {}, now) for key in KEYS]
    return [now, *[[row[k] for k in FIELDS] for row in values]]


def _decode(raw, now):
    """Treat local files as untrusted. Only bounded numbers and known flags leave the reader."""
    if not isinstance(raw, list) or len(raw) != len(FIELDS):
        return _empty()
    row = dict(zip(FIELDS, raw))
    ts = _integer(row["ts"])
    if not ts or ts > now:
        return _empty()
    if now - ts > FRESH:
        return _empty("stale", ts)
    if row["status"] != "online":
        return _empty(row["status"] if row["status"] in STATES else "unknown", ts)
    row["cpu_pct"] = _number(row["cpu_pct"], 100)
    row["mem_pct"] = _number(row["mem_pct"], 100)
    for k in ("latency_ms", "net_up", "net_down", "config_dirty_at"):
        row[k] = _integer(row[k])
    if not row["latency_ms"]:
        row["latency_ms"] = None
    for k in ("config_dirty", "xray_error"):
        if type(row[k]) is not bool:
            row[k] = None
    if row["config_dirty"] is not True or not row["config_dirty_at"] or row["config_dirty_at"] > now:
        row["config_dirty_at"] = None
    if row["xray_state"] not in XRAY:
        row["xray_state"] = "unknown"
    return row


def _secure(info):
    return (os.name != "posix" or (info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022))


def _read(name):
    try:
        path = STORE / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _secure(info)
                or info.st_size > (2048 if name == LATEST else 256 * 1024)
                or STORE.resolve() != STORE or not _secure(STORE.stat())):
            return []
        rows = json.loads(path.read_bytes())
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError, RecursionError, RuntimeError):
        return []


@contextmanager
def _writer():
    with _guard:
        STORE.mkdir(parents=True, mode=0o700, exist_ok=True)
        if STORE.resolve() != STORE or not _secure(STORE.stat()):
            raise OSError("unsafe telemetry directory")
        if os.name != "posix":
            yield
            return
        import fcntl
        fd = os.open(STORE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _publish(name, rows):
    # No extra disk flush on a monitored host. Readers always see a whole snapshot.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=STORE, delete=False) as handle:
            tmp = Path(handle.name)
            handle.write(json.dumps(rows, separators=(",", ":"), allow_nan=False).encode("ascii"))
        tmp.replace(STORE / name)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _valid(row):
    return (isinstance(row, list) and len(row) == len(KEYS) + 1 and _integer(row[0])
            and all(isinstance(item, list) and len(item) == len(FIELDS) for item in row[1:]))


def _day(day):
    return f"load-{day}.json"


def _slots(now, count):
    result = {}
    bucket = now // STEP
    for day in range((bucket - count + 1) // SLOTS, bucket // SLOTS + 1):
        for row in _read(_day(day))[-SLOTS:]:
            if (_valid(row) and row[0] // DAY == day and row[0] <= now
                    and bucket - count < row[0] // STEP <= bucket):
                result[row[0] // STEP] = row
    return result


def _archive(previous, now):
    day = previous[0] // DAY
    if day < now // DAY - KEEP_DAYS:
        return
    # Never carry untrusted extra fields from a damaged file into a later publication.
    indexed = {}
    for row in [*_read(_day(day))[-SLOTS:], previous]:
        if _valid(row) and row[0] // DAY == day and row[0] <= previous[0]:
            values = [_decode(item, row[0]) for item in row[1:]]
            indexed[row[0] // STEP] = [row[0], *[[v[k] for k in FIELDS] for v in values]]
    _publish(_day(day), [indexed[i] for i in sorted(indexed)])


def record_nodes(rows, *, now=None):
    """Record the raw obj from a completed nodes/list request. Pass [] on errors."""
    stamp = _now(now)
    try:
        sample = _encode(rows, stamp)
        with _writer():
            previous = _read(LATEST)
            if _valid(previous) and previous[0] <= stamp + FRESH:
                if previous[0] > stamp:
                    return False
                if previous[1:] == sample[1:]:
                    return True  # A repeated heartbeat cannot refresh or multiply a sample.
                if previous[0] // STEP != stamp // STEP:
                    _archive(previous, stamp)
            _publish(LATEST, sample)
            if not _valid(previous) or stamp // DAY != previous[0] // DAY:
                for path in STORE.glob("load-*.json"):
                    day = path.stem[5:]
                    if day.isascii() and day.isdigit() and int(day) < stamp // DAY - KEEP_DAYS:
                        path.unlink(missing_ok=True)
        return True
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
        return False


def _current(latest, stamp):
    fresh = _valid(latest) and latest[0] <= stamp
    nodes = []
    for i, key in enumerate(KEYS, 1):
        row = _decode(latest[i], stamp) if fresh else _empty()
        if row["ts"] and row["ts"] > latest[0]:
            row = _empty()
        nodes.append(dict(key=key, label=speed_report.LABELS[key], **row))
    return nodes


def current(*, now=None):
    """Low-cost read for alerts. net_up/net_down are bytes/s. Timestamps are Unix seconds."""
    return _current(_read(LATEST), _now(now))


def _health(row):
    if row["status"] == "offline":
        return False
    if row["status"] != "online":
        return None
    if (row["xray_error"] or row["config_dirty"]
            or row["xray_state"] in ("failed", "stopped", "stop", "error")):
        return False
    if (row["xray_state"] != "running" or row["xray_error"] is None
            or row["config_dirty"] is None):
        return None
    return True


def _history(slots, pos, stamp):
    if not slots:
        return []
    points, seen = [], set()
    for bucket in range(min(slots), stamp // STEP + 1):
        row = slots.get(bucket)
        ts = row[0] if row else bucket * STEP
        item = _decode(row[pos], ts) if row else _empty()
        if item["ts"] is not None and item["ts"] in seen:
            item = _empty()
        seen.add(item["ts"])
        points.append(dict(ts=ts, online=_health(item), cpu_pct=item["cpu_pct"],
                           mem_pct=item["mem_pct"], net_up=item["net_up"], net_down=item["net_down"],
                           samples=int(item["status"] in ("online", "offline"))))
    return points


def _aggregate(points, seconds):
    if seconds == STEP:
        return points
    result = []
    width = seconds // STEP
    for i in range(len(points), 0, -width):
        batch = points[max(0, i - width):i]
        checks = [row["online"] for row in batch]
        summary = dict(ts=batch[-1]["ts"], samples=sum(row["samples"] for row in batch),
                       online=False if False in checks else None if None in checks else True)
        for field in ("cpu_pct", "mem_pct", "net_up", "net_down"):
            values = [point[field] for point in batch if point[field] is not None]
            summary[field] = round(sum(values) / len(values), 3) if values else None
        result.append(summary)
    return result[::-1]


def _speeds(speed, stamp):
    if not isinstance(speed, dict) or speed.get("state") not in ("ok", "partial"):
        return None, {}
    ts = _integer(speed.get("measured_at"))
    if not ts or not 0 <= stamp - ts <= 3600 or not isinstance(speed.get("nodes"), list):
        return None, {}
    rows = {}
    for row in speed["nodes"]:
        if not isinstance(row, dict) or row.get("key") not in KEYS:
            continue
        key = row["key"]
        rows[key] = {} if key in rows else {
            direction: _number(row.get(direction), 1_000_000) or None for direction in speed_report.DIRECT
        }
    return ts, rows


def _channel(node, config):
    capacity = node_alerts.setting(config, f"SERVER_ALERT_TRAFFIC_{node['key'].upper()}_MBIT")
    percent = node_alerts.setting(config, "SERVER_ALERT_TRAFFIC_PERCENT")
    up, down = node["net_up"], node["net_down"]
    node.update(capacity_mbit=capacity, utilization_pct=None, saturated=None)
    if capacity and up is not None and down is not None:
        # Full-duplex link. A single saturated direction is sufficient.
        used = max(up, down) * 100
        node.update(utilization_pct=round(used / (capacity * 125000), 2),
                    saturated=used >= percent * capacity * 125000)


def _assess(node, points):
    # A gap starts a fresh observation series. Never count an unknown check as success.
    good = []
    for sample in reversed(points[-WINDOW:]):
        if sample["online"] is None:
            break
        good.append(sample["online"])
    node["samples"] = len(good)
    node["stability_pct"] = round(100 * sum(good) / len(good), 1) if len(good) >= MIN_SAMPLES else None
    if node["status"] != "online":
        node["stability_pct"] = None
        return None, {"offline": "Узел недоступен.", "stale": "Данные узла устарели."}.get(
            node["status"], "Нет свежего состояния узла.")
    if _health(node) is not True:
        return None, "Нет подтверждения работы Xray или синхронизации настроек."
    if node["stability_pct"] is None:
        return None, "Мало разных проверок или есть пропуски."
    if not all(good):
        return None, "В последних проверках были сбои."
    if node["cpu_pct"] is None or node["mem_pct"] is None:
        return None, "Нет полной оценки нагрузки CPU и памяти."
    if node["cpu_pct"] >= 85 or node["mem_pct"] >= 90:
        return None, "Высокая нагрузка на процессор или память."
    if node["saturated"] is None:
        return None, "Неизвестна ёмкость канала или нет замера нагрузки в обе стороны."
    if node["saturated"]:
        return None, "Загрузка канала достигла порога."
    values = [node[k] for k in speed_report.DIRECT]
    if None in values:
        return None, "Нет свежего замера в обе стороны."
    # A weak direction limits the route. Penalize the busier resource without
    # conflating the panel heartbeat or NIC counters with a user speed test.
    bottleneck = min(values)
    headroom = 1 - max(node["cpu_pct"], node["mem_pct"]) / 100
    free_channel = 1 - max(node["net_up"], node["net_down"]) / (node["capacity_mbit"] * 125000)
    return bottleneck * headroom * free_channel, "Проверки пройдены, замер в обе стороны свежий."


def report(speed=None, *, now=None, history=True, hours=24, config=None):
    """Return sanitized exit data for the web panel and bot. This function performs no polling."""
    if config is None:
        try:
            import config
        except ModuleNotFoundError as exc:
            if exc.name != "config":
                raise
    stamp = _now(now)
    latest = _read(LATEST)
    nodes = _current(latest, stamp)
    hours = max(1, min(int(hours), 24 * KEEP_DAYS))
    interval = STEP if hours <= 24 else 1800 if hours <= 168 else 7200
    count = hours * 3600 // STEP if history else WINDOW
    slots = _slots(stamp, count)
    if _valid(latest) and stamp // STEP - count < latest[0] // STEP and latest[0] <= stamp:
        slots[latest[0] // STEP] = latest
    measured, rates = _speeds(speed_report.latest() if speed is None else speed, stamp)
    ranked = []
    for pos, node in enumerate(nodes, 1):
        points = _history(slots, pos, stamp)
        node["history"] = _aggregate(points, interval) if history else []
        for field in speed_report.DIRECT:
            node[field] = rates.get(node["key"], {}).get(field)
        _channel(node, config)
        score, node["reason"] = _assess(node, points)
        for private in ("config_dirty", "config_dirty_at", "xray_state", "xray_error"):
            node.pop(private)
        node["eligible"] = score is not None
        if score is not None:
            ranked.append((score, node["key"], node["label"]))
    ranked.sort(reverse=True)
    choice = None
    if len(ranked) >= 2 and ranked[0][0] > ranked[1][0]:
        _, key, label = ranked[0]
        choice = dict(key=key, label=label,
                      reason="Проверки успешны. Учтены обе скорости и загрузка канала, CPU и памяти.")
    return dict(nodes=nodes, recommendation=choice, measured_at=measured, generated_at=stamp,
                interval_seconds=interval, hours=hours, source="3x-ui nodes/list",
                note="Скорость измерена между Москвой и выходом. На вашем устройстве она может отличаться.")
