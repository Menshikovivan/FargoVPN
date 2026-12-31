"""Short-lived, pseudonymous traffic windows for the Telegram monitor."""
from __future__ import annotations

from collections import deque
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
from typing import NamedTuple


log = logging.getLogger(__name__)
STATE = Path("/var/lib/vpn-service/server-alerts/client-window.json")
MAX_BYTES = 8 * 1024 * 1024
MAX_GAP = 90
GIB = 2**30


def client_key(key):
    # Keep accepting old checkpoints and queued events, without identifying them.
    return isinstance(key, str) and re.fullmatch(r"CLIENT:[0-9a-f]{24}(?::u?[0-9a-f]{24})?", key) is not None


def counter_key(key):
    return key[:31]  # CLIENT: + the complete 96-bit row fingerprint


def verified(key):
    return client_key(key) and len(key) == 56


class Reading(NamedTuple):
    ts: int
    alarm: bool
    high: dict[str, int]
    clear: set[str]
    all_clear: bool
    # None means that inventory completeness was not established.
    bindings: frozenset[str] | None = None


class Window:
    """Keep only counter samples spanning the interval plus one left endpoint."""

    def __init__(self, config, minutes, limit, path=None):
        self.minutes = minutes
        self.limit = limit
        secret = str(getattr(config, "BOT_TOKEN", "") or "").encode()
        # A standalone reader without a bot has no stable private key. Never
        # fall back to a public hash of low-entropy traffic record numbers.
        self.path = Path(path) if path is not None and secret else None
        owner = getattr(config, "SERVER_ALERT_ADMIN_ID", 0) or getattr(config, "ADMIN_IDS", ())
        scope = repr((owner, getattr(config, "XUI_DB_PATH", ""), getattr(config, "XUI_POSTGRES_DSN", ""))).encode()
        self._tags = hmac.digest(secret or secrets.token_bytes(32), b"client-tag-v1", "sha256")
        self._sign = hmac.digest(secret, b"client-window-v1" + scope, "sha256")
        self._warn_after = 0
        self.previous = {}
        self.history = {}
        self.refine = False
        self.loaded = False
        self.observation = None
        self._readonly = False

    def _tag(self, key, uid=None, email=None, sub_id=None, tg_id=None):
        counter = "CLIENT:" + hmac.digest(self._tags, str(key).encode(), "sha256")[:12].hex()
        if not uid or not email:
            # Use every available reassignment hint without treating it as proof
            # of identity. Keep ID-only and alias-only formats when no other
            # hint is available, including both numeric and textual zero IDs.
            fields = [key, str(uid or ""), email or ""]
            contact = str(tg_id or 0)
            if sub_id or contact != "0":
                fields.extend((sub_id or "", contact))
            elif not uid and not email:
                return counter
            hint = json.dumps(fields, separators=(",", ":"))
            return counter + ":u" + hmac.digest(self._tags, b"hint-v1:" + hint.encode(), "sha256")[:12].hex()
        # The counter ID can survive a reassignment. Bind its window and queued
        # event to the profile seen in the same SQL snapshot as the counters.
        owner = json.dumps([key, str(uid), email, sub_id or "", str(tg_id or 0)], separators=(",", ":"))
        digest = hmac.digest(self._tags, b"binding-v1:" + owner.encode(), "sha256")
        return counter + ":" + digest[:12].hex()

    def _restore(self, ts):
        try:
            info = self.path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES
                    or os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
                raise ValueError("unsafe client window")
            signature, payload = json.loads(self.path.read_bytes())
            if not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature):
                raise ValueError("unrecognized client window")
            expected = hmac.digest(self._sign, payload.encode(), "sha256").hex()
            minutes, last, rows = json.loads(payload)
            if not isinstance(rows, dict) or type(minutes) is not int or type(last) is not int:
                raise ValueError("unknown history format")
            if not hmac.compare_digest(signature, expected):
                # A rotated token/recipient must start fresh and be able to
                # checkpoint again. Never consume rows from the other scope.
                log.info("Подпись окна расхода не совпала. Начато новое окно")
                return
            for tag, history in rows.items():
                if (not client_key(tag) or not isinstance(history, list) or not history
                        or any(not isinstance(row, list) or len(row) != 3 or
                               any(type(v) is not int or not 0 <= v < 2**63 for v in row) for row in history)
                        or history[-1][0] != last
                        or any(a[0] >= b[0] or a[1] > b[1] or a[2] > b[2] for a, b in zip(history, history[1:]))):
                    raise ValueError("invalid history row")
            if minutes == self.minutes and 0 <= ts - last <= minutes * 60:
                self.history = {key: deque(history) for key, history in rows.items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            self._readonly = True
            log.warning("Не удалось восстановить историю расхода трафика. Исходный файл сохранён")

    def _save(self, ts):
        try:
            data = [self.minutes, ts, {key: list(q) for key, q in self.history.items()}]
            payload = json.dumps(data, separators=(",", ":"))
            signature = hmac.digest(self._sign, payload.encode(), "sha256").hex()
            encoded = json.dumps([signature, payload]).encode()
            if len(encoded) > MAX_BYTES:
                raise ValueError("window too large")
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
            tmp = Path(handle.name)
            try:
                with handle:
                    handle.write(encoded)
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)
        except (OSError, ValueError):
            if time.monotonic() >= self._warn_after:
                log.warning("История расхода трафика пока хранится только в памяти")
                self._warn_after = time.monotonic() + 300

    def _bounds(self, q, boundary):
        while len(q) > 1 and q[1][0] <= boundary:
            q.popleft()
        # Unknown traffic in the boundary interval and across polling outages
        # cannot establish a spike. Neither can a gap establish a recovery.
        previous, up, down = q[0]
        complete = previous <= boundary
        upper = q[-1][1] + q[-1][2] - up - down
        lower = 0
        for stamp, new_up, new_down in q:
            if stamp - previous > MAX_GAP:
                complete = False
            elif previous >= boundary:
                lower += new_up - up + new_down - down
            previous, up, down = stamp, new_up, new_down
        return lower, upper, complete

    def sample(self, ts, rows):
        self.observation = None
        if type(ts) is not int or ts < 0:
            return None
        counters, tags = {}, {}
        for key, up, down, *binding in rows:
            if (not all(type(v) is int and 0 <= v < 2**63 for v in (key, up, down))
                    or not key or key in counters):
                return None
            counters[key] = up, down
            tags[key] = self._tag(key, *binding)
        if self.path and not self.loaded:
            self._restore(ts)
            self.loaded = True
        if self.history and ts <= next(iter(self.history.values()))[-1][0]:
            return None

        boundary = ts - self.minutes * 60
        limit = self.limit * GIB
        high, clear, current = {}, set(), {}
        self.refine = False
        legacy = {key for key in self.history if counter_key(key) == key}
        if legacy and any(tag != counter_key(tag) and counter_key(tag) in legacy for tag in tags.values()):
            log.info("Для уточнённых привязок начато новое окно расхода. Старые показания не суммируются")
        for key, (up, down) in counters.items():
            tag = tags[key]
            q = self.history.get(tag)
            if not q or up < q[-1][1] or down < q[-1][2] or q[-1][0] < boundary - MAX_GAP:
                q = deque()
            q.append((ts, up, down))
            current[tag] = q
            lower, upper, complete = self._bounds(q, boundary)
            if lower > limit:
                high[tag] = lower
            elif complete and upper <= limit:
                clear.add(tag)
            # At 100 Mbit/s, 14 full 61-second polls fit in 15 minutes but
            # fall just short of 10 GiB. Refine near the limit instead of
            # assuming uniform throughput in a partially observed interval.
            if lower <= limit and upper * 5 >= limit * 4:
                self.refine = True
        self.previous = counters
        self.history = current
        if self.path and not self._readonly:
            self._save(ts)
        self.observation = Reading(ts, bool(high), high, clear,
                                   bool(counters) and len(clear) == len(counters), frozenset(current))
        if high or clear:
            return self.observation
        return None
