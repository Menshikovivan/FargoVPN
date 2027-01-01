"""Passive monitoring. Only the bot writes. Web requests never start a measurement."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
from statistics import median
import tempfile
import threading
import time

from services import speed_report


INTERVAL_SECONDS = 300
HOUR = 3600
DAY = 24 * HOUR
KEEP_DAYS = 30
STORE = Path("/var/lib/vpn-service/monitor-history")
SYS_BLOCK = Path("/sys/dev/block")
DISKSTATS = Path("/proc/diskstats")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
KEYS = ("by", "lv", "de")  # Stable on-disk order. Each pair is Moscow → exit, exit → Moscow.
_guard = threading.Lock()


def _root_device() -> tuple[str, str]:
    # Linux accounts flushes for whole devices, not individual partitions.
    dev = os.stat("/").st_dev
    entry = (SYS_BLOCK / f"{os.major(dev)}:{os.minor(dev)}").resolve(strict=True)
    if (entry / "partition").is_file():
        entry = entry.parent
    number = (entry / "dev").read_text().strip()
    sequence = entry / "diskseq"
    generation = sequence.read_text().strip() if sequence.is_file() else ""
    return number, f"{BOOT_ID.read_text().strip()}:{number}:{generation}"


def root_diskstats():
    """Return one whole-device row for both the history and the short alert sampler."""
    try:
        number, generation = _root_device()
        with DISKSTATS.open(encoding="ascii") as source:
            for line in source:
                fields = line.split()
                if len(fields) < 14 or ":".join(fields[:2]) != number:
                    continue
                return generation, fields
    except (OSError, ValueError, RuntimeError, AttributeError):
        pass  # A non-block root or an inaccessible procfs is a gap, never a guess.
    return None


def _counters():
    """Snapshot [generation, writes, write ticks, flushes, flush ticks]. Ticks are ms."""
    snapshot = root_diskstats()
    if snapshot is None:
        return None
    generation, fields = snapshot
    try:
        writes = [int(fields[7]), int(fields[10])]
        flushes = [int(fields[18]), int(fields[19])] if len(fields) >= 20 else [None, None]
    except ValueError:
        return None
    if all(value is None or value >= 0 for value in writes + flushes):
        return [generation, *writes, *flushes]
    return None


def _disk_sample(previous, current, elapsed):
    if current is None:
        return "unavailable", None, None
    if (not previous or previous[0] != current[0] or elapsed > 1.5 * INTERVAL_SECONDS
            or any(a is not None and b is not None and b < a for a, b in zip(previous[1:], current[1:]))):
        return "warming", None, None

    def average(i):
        if previous[i] is None or current[i] is None or previous[i] == current[i]:
            return None
        return round((current[i + 1] - previous[i + 1]) / (current[i] - previous[i]), 3)

    write, flush = average(1), average(3)
    if write is None and flush is None:
        return "idle", None, None
    return ("partial" if None in (write, flush) else "ok"), write, flush


@contextmanager
def _writer():
    with _guard:
        STORE.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "posix":  # Windows local tests
            yield
            return
        import fcntl
        fd = os.open(STORE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _valid_values(row, width):
    return (isinstance(row, list) and len(row) == width
            and all(v is None or (type(v) in (float, int) and 0 <= v < 2**63) for v in row))


def _read(day):
    """One bounded UTC day per file. Never pass arbitrary saved fields to the API."""
    path = STORE / f"{day}.json"
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return {}
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict):
            return {}
        for field, width in (("disk", 3), ("speed", 7)):
            data[field] = [row for row in data[field] if _valid_values(row, width)
                           and type(row[0]) is int and day * DAY - HOUR <= row[0] < (day + 1) * DAY + 15]
        counters = data.get("counters")
        if counters is not None and not (
                isinstance(counters, list) and len(counters) == 5 and isinstance(counters[0], str)
                and all(type(v) is int and v >= 0 for v in counters[1:3])
                and (counters[3:] == [None, None] or all(type(v) is int and v >= 0 for v in counters[3:]))):
            data["counters"] = None
        opened = data.get("degraded", {})
        data["degraded"] = {key: opened[key] for key in KEYS if key in opened
                            and _valid_values(opened[key], 2) and all(opened[key])}
        return data
    except (FileNotFoundError, KeyError, TypeError, ValueError, RecursionError):
        return {}


def _save(day, data):
    # An atomic rename publishes counters, open incidents and points together.
    # No extra synchronous flush on the device being monitored.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=STORE, delete=False) as handle:
            tmp = Path(handle.name)
            handle.write(json.dumps(data, separators=(",", ":"), allow_nan=False).encode("ascii"))
        tmp.replace(STORE / f"{day}.json")
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _speed_row(report):
    stamp = report.get("measured_at")
    if report["state"] not in ("ok", "partial", "unavailable") or type(stamp) is not int:
        return None
    nodes = {node["key"]: node for node in report["nodes"]}
    return [stamp, *(nodes.get(key, {}).get(d) for key in KEYS for d in speed_report.DIRECT)]


def _transitions(prior, row, opened):
    """At most one alert per node until a confirmed recovery against the same baseline."""
    if not prior:
        return []
    stamp = row[0]
    prev = prior[-1]
    if not HOUR // 2 <= stamp - prev[0] <= HOUR * 1.5 or stamp // HOUR != prev[0] // HOUR + 1:
        return []
    # Exclude both suspect hours. A single slow transfer must not move its own threshold.
    window = [r for r in prior[:-1] if r[0] >= prev[0] - 8 * HOUR]
    events = []
    for pos, key in enumerate(KEYS):
        i = 1 + 2 * pos
        country = speed_report.LABELS[key]
        if key in opened:
            baseline = opened[key]
            if not all(sample[i+d] is not None and sample[i+d] >= 0.75 * baseline[d]
                       for sample in (prev, row) for d in (0, 1)):
                continue
            del opened[key]
            kind = "recovered"
            title = f"Скорость восстановилась · {country}"
            text = "Два замера подряд в обе стороны достигли 75% обычной скорости или выше."
        else:
            series = [[r[j] for r in window if r[j] is not None][-6:] for j in (i, i+1)]
            if min(map(len, series)) < 4:
                continue
            baseline = [median(values) for values in series]
            slow = [d for d in (0, 1) if all(sample[i+d] is not None and sample[i+d] <= baseline[d] / 2
                                            for sample in (prev, row))]
            if not slow:
                continue
            opened[key] = baseline
            kind = "degraded"
            title = f"Скорость снизилась · {country}"
            d = slow[0]
            route = f"{country} → Москва" if d else f"Москва → {country}"
            text = (f"{route} · {row[i+d]:.1f} Мбит/с при обычных {baseline[d]:.1f} Мбит/с. "
                    "Два замера подряд не выше половины обычной скорости.")
        events.append(dict(kind=kind, key=key, measured_at=stamp, title=title, text=text,
                           event_id=f"cascade-{key}-{kind}-{stamp}"))
    return events


def collect() -> list[dict]:
    """Call at startup and once per five minutes. Return only newly committed transitions."""
    with _writer():
        now = int(time.time())
        day = now // DAY
        data = _read(day)
        fresh_day = not data
        if fresh_day:
            data = dict(disk=[], speed=[])
        last_day = _read(day - 1) if fresh_day else {}
        previous = last_day if fresh_day else data
        last = previous["disk"][-1][0] if previous.get("disk") else 0
        if now - last < INTERVAL_SECONDS:
            return []
        current = _counters()
        state, write, flush = _disk_sample(previous.get("counters"), current, now - last)
        row = _speed_row(speed_report.latest())
        prior = data["speed"]
        if row and len(prior) < 9 and (not prior or row[0] > prior[-1][0]):
            if not fresh_day:
                last_day = _read(day - 1)
            prior = last_day.get("speed", []) + prior
        opened = previous.get("degraded", {})
        events = []
        if row and (not prior or row[0] // HOUR > prior[-1][0] // HOUR):
            events = _transitions(prior, row, opened)
            data["speed"].append(row)
        elif current is None and not fresh_day and previous.get("disk_state") == "unavailable":
            # Keep the first gap. Do not rewrite it every five minutes.
            return []
        data["disk"].append([now, write, flush])
        data.update(counters=current, disk_state=state, degraded=opened)
        _save(day, data)
        if fresh_day:
            for path in STORE.glob("*.json"):
                if path.stem.isdigit() and int(path.stem) < day - KEEP_DAYS:
                    path.unlink(missing_ok=True)
        return events


def _speed_point(row):
    nodes = []
    for pos, key in enumerate(KEYS):
        nodes.append(dict(key=key, label=speed_report.LABELS[key],
                          to_exit_mbps=row[1 + 2*pos], to_moscow_mbps=row[2 + 2*pos]))
    return dict(measured_at=row[0], nodes=nodes)


def history(hours: int = 24) -> dict:
    """Read-only rolling window. Times are Unix seconds. Null means no observation."""
    now = int(time.time())
    hours = max(1, min(int(hours), KEEP_DAYS * 24))
    start = now - hours * HOUR
    disk, speed = [], []
    state = "unavailable"
    for day in range(start // DAY, now // DAY + 1):
        try:
            data = _read(day)
        except OSError:
            continue
        if not data:
            continue
        speed.extend(_speed_point(row) for row in data["speed"] if start < row[0] <= now)
        disk.extend(dict(measured_at=t, write_ms=w, flush_ms=f)
                    for t, w, f in data["disk"] if start < t <= now)
        if data.get("disk_state") in ("ok", "partial", "idle", "warming", "unavailable"):
            state = data["disk_state"]
    if not disk:
        state = "unavailable"
    elif state != "unavailable" and now - disk[-1]["measured_at"] > 2 * INTERVAL_SECONDS:
        state = "stale"
    report = speed_report.latest()
    row = _speed_row(report)
    # A new report may have been published between collector ticks.
    if (row and start < row[0] <= now
            and (not speed or row[0] // HOUR > speed[-1]["measured_at"] // HOUR)):
        speed.append(_speed_point(row))
    return dict(generated_at=now, hours=hours, interval_seconds=INTERVAL_SECONDS,
                disk_state=state, disk=disk, speed_state=report["state"], speed=speed)
