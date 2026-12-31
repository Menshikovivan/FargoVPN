"""One background sampler per panel service. Browsers only read the history."""
import logging
import math
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import psutil

from services import network_metrics

LOGGER = logging.getLogger(__name__)
_FIELDS = {"cpu": "cpu", "ram": "ram", "disk": "disk", "net_down_bps": "net_in",
           "net_up_bps": "net_out", "swap": "swap", "online": "online",
           "xui_cpu": "xui_cpu", "xui_net_down_bps": "xui_net_down_bps",
           "xui_net_up_bps": "xui_net_up_bps"}


def store_interval(config):
    return max(10, min(3600, int(getattr(config, "METRICS_STORE_INTERVAL_SECONDS", 60))))


def _number(value, percent=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or value > (100 if percent else 2**53 - 1):
        return None
    return round(value, 2)


def recent_metrics(connection, now):
    # At most one stored point every 10 seconds. Use the existing primary key,
    # then compare parsed timestamps instead of ordering textual timezone offsets.
    # Older restored rows lack swap/online. Export only the numeric allowlist.
    cursor = connection.execute("SELECT * FROM metrics ORDER BY id DESC LIMIT 361")
    rows = cursor.fetchall()
    if not rows:
        return []
    names = rows[0].keys() if hasattr(rows[0], "keys") else [col[0] for col in cursor.description]
    columns = {key: i for i, key in enumerate(names)}
    points = {}
    for row in rows:
        try:
            stamp = datetime.fromisoformat(str(row[columns["created_at"]]))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            ts = int(stamp.timestamp())
        except (ValueError, OverflowError, OSError):
            continue
        if ts in points or not now - 3600 <= ts <= now:
            continue
        point = {"ts": ts}
        for field, column in _FIELDS.items():
            if column not in columns:
                continue
            value = row[columns[column]]
            if field == "online" and type(value) is not int:
                value = None
            point[field] = _number(value, field in ("cpu", "ram", "disk", "swap", "xui_cpu"))
        points[ts] = point
    return [points[key] for key in sorted(points)]


def _save(connection, stamp, cpu, ram, disk, incoming, outgoing, swap, online, xui=(None, None, None)):
    row = connection.execute(
        "INSERT INTO metrics(created_at,cpu,ram,disk,net_in,net_out,swap,online,"
        "xui_cpu,xui_net_down_bps,xui_net_up_bps) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
         cpu, ram, disk, incoming, outgoing, swap, online, *xui),
    )
    # Keep the existing 5000-row target. Prune in batches, not on every tick.
    if row.lastrowid % 60 == 0:
        connection.execute(
            "DELETE FROM metrics WHERE id < (SELECT id FROM metrics ORDER BY id DESC LIMIT 1 OFFSET 4999)"
        )


def _rates(before, after, elapsed):
    return tuple(int(v) if v is not None else None for v in network_metrics.rates(before, after, elapsed))


def _history_rates(previous, current):
    rates = _rates(previous["sample"], current["sample"], current["ts"] - previous["ts"])
    return tuple(value if old == new else None for value, old, new in zip(
        rates, previous["generation"], current["generation"]
    ))


def _sensor(name, read, missing=None):
    """Keep independent readings when one OS counter or 3x-ui is unavailable."""
    try:
        return read()
    except Exception as error:
        LOGGER.debug("Metric %s unavailable (%s)", name, type(error).__name__)
        return missing


def _collect(stop, database, config, online_count, panel_status, network_snapshot=None):
    # psutil keeps its CPU baseline per thread. Keep it and the network baseline
    # independent of short browser polling intervals and concurrent viewers.
    previous = None
    last_panel_stamp = None
    while not stop.is_set():
        started = time.monotonic()
        interval = store_interval(config)
        try:
            cpu = _sensor("cpu", psutil.cpu_percent)
            # In production the panel's one-second sampler owns network reads.
            # A standalone history collector may also run without an HTTP service.
            if network_snapshot is None:
                current = dict(ts=started, sample=network_metrics.read_counters(psutil), generation=(0, 0))
            else:
                current = network_snapshot()
            baseline, previous = previous, current
            if baseline is not None:
                stamp = int(time.time())
                down, up = _sensor("rates", lambda: _history_rates(baseline, current),
                                   (None, None))
                ram = _sensor("ram", lambda: psutil.virtual_memory().percent)
                disk = _sensor("disk", lambda: psutil.disk_usage("/").percent)
                swap = _sensor("swap", lambda: psutil.swap_memory().percent)
                online = _sensor("online", online_count)
                if stop.is_set():
                    return
                xui = _sensor("xui", panel_status, (None, None, None))
                panel_stamp = None
                if len(xui) == 4:
                    panel_stamp = xui[3]
                    xui = xui[:3] if panel_stamp and panel_stamp != last_panel_stamp else (None, None, None)
                # Never hold a PostgreSQL connection while waiting for 3x-ui.
                if not stop.is_set():
                    with database() as connection:
                        _save(connection, stamp, cpu, ram, disk, down, up, swap, online, xui)
                    if panel_stamp:
                        last_panel_stamp = panel_stamp
        except Exception as error:
            LOGGER.warning("Server metrics sample unavailable (%s)", type(error).__name__)
        stop.wait(max(1, interval - (time.monotonic() - started)))


@contextmanager
def history_collector(database, config, online_count, panel_status, network_snapshot=None):
    # panel_runtime starts exactly one Uvicorn worker.
    stop = threading.Event()
    worker = threading.Thread(target=_collect, args=(stop, database, config, online_count, panel_status, network_snapshot),
                              name="panel-metrics", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=0.25)
