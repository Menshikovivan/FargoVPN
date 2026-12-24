"""Passive measurements of actual Xray uplinks. Never expose peer addresses."""
from __future__ import annotations

import ipaddress
import json
import math
from pathlib import Path
import re
import socket
import stat
import statistics
import subprocess
import tempfile
import threading
import time

LABELS = {"by": "Беларусь", "lv": "Латвия", "de": "Германия"}
SOURCES = (Path("/usr/local/x-ui/bin/config.json"), Path("/etc/x-ui/config.json"))
REVERSE = Path("/run/fargovpn-cascades")
SHARED = Path("/run/vpn-service/cascades.json")
_guard = threading.Lock()
_previous = {}
_snapshot = {}
_last = None


def _safe_file(path, limit):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > limit or st.st_uid or st.st_mode & 0o022:
        raise ValueError("configuration unavailable")
    return json.loads(path.read_bytes())


def extract(config):
    groups = {}
    for outbound in config.get("outbounds", []):
        if outbound.get("protocol") != "vless":
            continue
        tag = str(outbound.get("tag", "")).casefold()
        parts = re.split("[^a-z]+", tag)
        keys = [k for k, aliases in (("by", ("by","belarus","minsk")),
                                    ("de", ("de","germany","frankfurt")),
                                    ("lv", ("lv","latvia","riga")))
                if any(a in parts for a in aliases)]
        if len(keys) != 1:
            continue
        settings = outbound.get("settings") or {}
        for destination in settings.get("vnext") or [settings]:
            host = str(destination.get("address") or "").strip("[]")
            port = int(destination.get("port") or 443)
            if host and 0 < port < 65536:
                groups.setdefault(keys[0], set()).add((host, port))
    return groups


FIELDS = frozenset(("connections", "rtt_ms", "retransmits", "sampled", "segments", "interval_s", "measured_at"))
ADDR = re.compile(r"^\s*(?:ESTAB\s+)?\d+\s+\d+\s+(\S+)\s+(\S+)\s+(.+)$")
RTT = re.compile(r"(?:^|\s)rtt:([0-9]+(?:\.[0-9]+)?)(?:/|\s|$)")
RETRANS = re.compile(r"(?:^|\s)retrans:\d+/(\d+)(?:\s|$)")
SEGS = re.compile(r"(?:^|\s)segs_out:(\d+)(?:\s|$)")
COOKIE = re.compile(r"(?:^|\s)sk:([a-fA-F0-9]+)(?:\s|$)")


def canonical_address(value):
    parsed = ipaddress.ip_address(value.strip("[]"))
    return getattr(parsed, "ipv4_mapped", None) or parsed


def parse_sockets(text, peer, port):
    """Идентификаторы сокетов используются только в RAM и не попадают в результат."""
    result = {}
    seen_twice = set()
    for line in text.splitlines():
        match = ADDR.match(line)
        if not match:
            continue
        local, remote, details = match.groups()
        try:
            if int(remote.rsplit(":", 1)[1]) != port:
                continue
            if canonical_address(remote.rsplit(":", 1)[0]) != peer:
                continue
        except (ValueError, IndexError):
            continue
        cookie = COOKIE.search(details)
        identity = (local, remote, cookie[1] if cookie else None)
        if identity in result:
            seen_twice.add(identity)
            continue
        rtt = RTT.search(details)
        segs = SEGS.search(details)
        retrans = RETRANS.search(details)
        # iproute2 обычно не выводит нулевой retrans. Некорректное поле оставляем неизвестным.
        retries = int(retrans[1]) if retrans else (0 if segs and "retrans:" not in details else None)
        result[identity] = (
            float(rtt[1]) if rtt else None,
            int(segs[1]) if segs else None,
            retries,
        )
    for key in seen_twice:
        del result[key]
    return result


def summarize(first, second, interval, stamp, *, active_rtt=False):
    rtts = [] if active_rtt else [r for r, _, _ in second.values() if r is not None and math.isfinite(r)]
    sampled = segments = retransmits = 0
    for key in first.keys() & second.keys():
        _, seg0, ret0 = first[key]
        rtt, seg1, ret1 = second[key]
        if None in (seg0, ret0, seg1, ret1) or seg1 < seg0 or ret1 < ret0:
            continue
        # Stale estimates from idle sockets must not mask a slow active connection.
        if active_rtt and seg1 > seg0 and rtt is not None and math.isfinite(rtt) and rtt > 0:
            rtts.append(rtt)
        sampled += 1
        segments += seg1 - seg0
        retransmits += ret1 - ret0
    return {
        "connections": len(second),
        "rtt_ms": round(float(statistics.median(rtts)), 3) if rtts else None,
        "retransmits": retransmits if sampled else None,
        "sampled": sampled,
        "segments": segments if sampled else None,
        "interval_s": round(interval, 3),
        "measured_at": int(stamp),
    }


def validated(report, now):
    if not isinstance(report, dict) or set(report) != FIELDS:
        raise ValueError
    for key in ("connections", "sampled", "measured_at", "segments", "retransmits"):
        value = report[key]
        if key in ("segments", "retransmits") and value is None:
            continue
        if type(value) is not int or not 0 <= value < 2**63:
            raise ValueError
    if not 0 <= report["sampled"] <= report["connections"] <= 1_000_000:
        raise ValueError
    if any((report[field] is None) != (report["sampled"] == 0) for field in ("segments", "retransmits")):
        raise ValueError
    if not now - 240 <= report["measured_at"] <= now + 30:
        raise ValueError
    for key, minimum, maximum in (("rtt_ms", 0, 120000), ("interval_s", 9.5, 20)):
        value = report[key]
        if key == "rtt_ms" and value is None:
            continue
        if type(value) not in (float, int) or not minimum <= value <= maximum:
            raise ValueError
        report[key] = float(value)
    return report




def _remote(key):
    try:
        return validated(_safe_file(REVERSE / (key + ".json"), 4096), time.time())
    except (OSError, ValueError, OverflowError, TypeError, RecursionError, KeyError):
        return None


def _sockets(endpoints):
    current = {}
    seen = set()
    for name, port in endpoints:
        addresses = socket.getaddrinfo(name, port, socket.AF_INET, socket.SOCK_STREAM)
        for info in addresses:
            peer = ipaddress.ip_address(info[4][0])
            if (peer, port) in seen:
                continue
            seen.add((peer, port))
            proc = subprocess.run(
                ["/usr/bin/ss", "-HntOie", "state", "established", "dst", str(peer),
                 "dport", "=", ":" + str(port)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, timeout=3, check=True,
                encoding="utf-8", errors="replace",
            )
            current.update(parse_sockets(proc.stdout, peer, port))
    return current


def _collect(now, previous, interval):
    source = next((p for p in SOURCES if p.is_file()), None)
    if source is None:
        return "unconfigured", [], {}
    groups = extract(_safe_file(source, 16 * 1024 * 1024))
    if not groups:
        return "unconfigured", [], {}
    nodes, current = [], {}
    for key, label in LABELS.items():
        if key not in groups:
            continue
        try:
            current[key] = _sockets(groups[key])
        except (OSError, ValueError, subprocess.SubprocessError):
            nodes.append(dict(label=label, connections=None, rtt_ms=None, retransmits=None,
                              sampled=0, segments=None, reverse=_remote(key)))
            continue
        row = summarize(previous.get(key, {}), current[key], interval or 0, now, active_rtt=True)
        row.update(label=label, reverse=_remote(key))
        nodes.append(row)
    if not current:
        return "unavailable", nodes, {}
    return "ok" if interval and set(current).intersection(previous) else "warming", nodes, current


def _local_snapshot():
    global _last, _previous, _snapshot
    with _guard:
        moment = time.monotonic()
        interval = moment - _last if _last is not None else None
        if interval is not None and 0 <= interval < 8:
            return dict(_snapshot)
        if interval is None or not 0 < interval <= 40:
            interval, _previous = None, {}
        stamp = int(time.time())
        try:
            state, nodes, _previous = _collect(stamp, _previous, interval)
        except (OSError, KeyError, ValueError, TypeError, RecursionError, AttributeError, OverflowError):
            state, nodes, _previous = "unavailable", [], {}
        _last = moment
        _snapshot = dict(ok=True, measured_at=stamp, state=state,
                         interval_s=round(interval, 2) if interval and _previous else None, nodes=nodes)
        return dict(_snapshot)


def _shared_directory():
    info = SHARED.parent.lstat()
    return stat.S_ISDIR(info.st_mode) and not info.st_uid and not info.st_mode & 0o022


def sample_for_alerts():
    """Share only aggregate measurements in /run so an open panel need not run ss again."""
    data = _local_snapshot()
    try:
        if data["state"] != "ok" or not _shared_directory():
            return data
        # NamedTemporaryFile creates private files. A cache miss is harmless on bot-only hosts.
        with tempfile.NamedTemporaryFile(dir=SHARED.parent, delete=False) as handle:
            path = Path(handle.name)
            try:
                handle.write(json.dumps(data, allow_nan=False).encode("ascii"))
                handle.close()
                path.replace(SHARED)
            finally:
                path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
    return data


def snapshot():
    """Fall back to the original web-only collector if the bot is disabled or late."""
    try:
        if _shared_directory():
            data = _safe_file(SHARED, 8192)
            stamp = data["measured_at"]
            if (data["ok"] is True and data["state"] == "ok" and type(stamp) is int
                    and 0 <= time.time() - stamp <= 20 and isinstance(data["nodes"], list)):
                return data
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return _local_snapshot()
