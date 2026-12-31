"""Panel network counters. A single time series per worker, without psutil's wrap cache."""
import logging
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

import psutil

_LOG = logging.getLogger(__name__)
_PERIOD = 1.0
_STALE = 3 * _PERIOD
_EMPTY = (None, None)


@dataclass(frozen=True)
class Counters:
    bytes_recv: int
    bytes_sent: int
    interfaces: dict


def _index(name):
    try:
        return socket.if_nametoindex(name)
    except (AttributeError, OSError, ValueError):
        # Some systems expose display names only. A name change still breaks the series.
        return None


def read_counters(sensor):
    """Fetch one raw snapshot. Ignore neither a lost NIC nor a reset masked by another NIC."""
    try:
        try:
            rows = sensor.net_io_counters(pernic=True, nowrap=False)
        except TypeError as error:
            # Older, aggregate-only sensor adapters do not take psutil keywords.
            if "unexpected keyword argument" not in str(error):
                raise
            rows = sensor.net_io_counters()
        if not rows:
            return None
        if not isinstance(rows, dict):
            rows = {"": rows}
        interfaces = {}
        for name, row in rows.items():
            values = row.bytes_recv, row.bytes_sent
            if any(type(value) is not int or value < 0 for value in values):
                return None
            interfaces[(name, _index(name) if name else None)] = values
        return Counters(sum(v[0] for v in interfaces.values()), sum(v[1] for v in interfaces.values()),
                        interfaces)
    except (ArithmeticError, AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError, psutil.Error) as error:
        _LOG.debug("Network counters unavailable (%s)", type(error).__name__)
        return None


def rates(before, after, elapsed):
    if before is None or after is None or elapsed <= 0:
        return _EMPTY
    left, right = getattr(before, "interfaces", None), getattr(after, "interfaces", None)
    if left is not None and right is not None and left.keys() != right.keys():
        return _EMPTY

    def direction(index, field):
        if left is not None and right is not None and any(right[k][index] < left[k][index] for k in left):
            return None
        delta = getattr(after, field) - getattr(before, field)
        return delta / elapsed if delta >= 0 else None

    return direction(0, "bytes_recv"), direction(1, "bytes_sent")


class NetworkSampler:
    """The worker reads once per second. Browser requests only copy its latest snapshot."""

    def __init__(self, sensor, now):
        self.lock = threading.Lock()
        self.running = False
        self.cache = {
            "ts": now, "sample": read_counters(sensor), "rates": _EMPTY, "interval": None,
            "sampled_at": datetime.now(UTC).isoformat(), "generation": (0, 0),
        }

    def _publish(self, sample, now, max_age):
        previous = self.cache
        elapsed = now - previous["ts"]
        pair = rates(previous["sample"], sample, elapsed) if 0 < elapsed <= max_age else _EMPTY
        # History may span many ticks. A reset or outage between its endpoints
        # invalidates just that direction, even if its counter has already recovered.
        generation = tuple(g + (r is None) for g, r in zip(previous["generation"], pair))
        previous.update(ts=now, sample=sample, rates=pair, generation=generation,
                        interval=elapsed if pair != _EMPTY else None,
                        sampled_at=datetime.now(UTC).isoformat())

    def snapshot(self, sensor, monotonic):
        with self.lock:
            now = monotonic()
            age = now - self.cache["ts"]
            # A panel embedded without ASGI lifespan still works on demand.
            # Allow a short first measurement, then coalesce polls for one second.
            interval = _PERIOD if self.cache["rates"] != _EMPTY else 0.1
            if not self.running and age >= interval:
                self._publish(read_counters(sensor), now, 30)
                age = 0
            if age < 0 or age > _STALE:
                return dict(self.cache, rates=_EMPTY, sample=None, interval=None,
                            sampled_at=None, age=None)
            return dict(self.cache, age=age)

    def _run(self, stop, sensor):
        while not stop.wait(_PERIOD):
            sample = read_counters(sensor)
            with self.lock:
                if stop.is_set():
                    return
                self._publish(sample, time.monotonic(), _STALE)

    @contextmanager
    def collecting(self, sensor):
        stop = threading.Event()
        worker = threading.Thread(target=self._run, args=(stop, sensor), name="network-sampler", daemon=True)
        with self.lock:
            if self.running:
                raise RuntimeError("Network sampler already running")
            self._publish(read_counters(sensor), time.monotonic(), 0)
            self.running = True
        try:
            worker.start()
            yield
        finally:
            stop.set()
            with self.lock:
                self.running = False
            if worker.is_alive():
                worker.join(timeout=0.25)
