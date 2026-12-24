"""Read the installed routing manifest and compare it with the public feed.

This observer never installs data or restarts services. The two compiled copies
are checked against the receiver's digests, not the public input hashes.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
from datetime import datetime


STATE = Path("/var/lib/fargo-routing")
COPIES = (Path("/usr/local/x-ui/bin"), Path("/etc/x-ui/fargo-geodata"))
NAMES = ("geosite_fargo.dat", "geoip_fargo.dat")
FEED = "/Menshikovivan/FargoVPN/main/routing/public/server.json"
GRACE = 30 * 60


def _local_file(path, limit):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022
            or info.st_size > limit or not info.st_size):
        raise ValueError("untrusted routing file")
    return path.read_bytes()


def installed():
    if (STATE / "pending.json").exists():
        return None, "pending"
    try:
        raw = _local_file(STATE / "current.json", 8192)
    except FileNotFoundError:
        return None, "off"
    data = json.loads(raw, object_pairs_hook=_unique)
    stamp = data["timestamp"]
    if type(stamp) is not int or not 1_000_000_000 <= stamp < 10_000_000_000:
        raise ValueError("invalid version")
    for folder in COPIES:
        hashes = [hashlib.sha256(_local_file(folder / name, 16 << 20)).hexdigest() for name in NAMES]
        if hashes != data["digests"]:
            return stamp, "drift"
    if (STATE / "pending.json").exists() or _local_file(STATE / "current.json", 8192) != raw:
        return None, "pending"
    return stamp, "ok"


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def _version(doc):
    if (type(doc) is not dict or set(doc) != {"version", "timestamp", "profile", "geoip", "geosite"}
            or type(doc["version"]) is not int or doc["version"] != 1
            or not isinstance(doc["timestamp"], str)
            or not re.fullmatch(r"[1-9][0-9]{9}", doc["timestamp"])):
        return None
    for category in ("profile", "geoip", "geosite"):
        asset = doc[category]
        if (type(asset) is not dict or set(asset) != {"file", "sha256"}
                or not isinstance(asset["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", asset["sha256"])):
            return None
        name = "profile.json" if category == "profile" else f"{category}-{asset['sha256'][:32]}.dat"
        if asset["file"] != name:
            return None
    return int(doc["timestamp"])


def published():
    conn = http.client.HTTPSConnection("raw.githubusercontent.com", timeout=4)
    try:
        conn.request("GET", FEED, headers={"User-Agent": "FargoVPN-routing-monitor"})
        response = conn.getresponse()
        raw = response.read(8193)
        if response.status != 200 or len(raw) > 8192:
            return None
        try:
            return _version(json.loads(raw, object_pairs_hook=_unique))
        except (ValueError, RecursionError):
            return None
    finally:
        conn.close()


def _time(raw):
    if not raw or raw == "n/a":
        return None
    if re.fullmatch(r"@[0-9]{10}", raw):
        return int(raw[1:])
    # systemd still formats timer calendar properties in local time on Ubuntu 24.
    if re.search(r" [+-]\d\d$", raw):
        raw += "00"
    try:
        return int(datetime.strptime(raw.replace(" UTC", " +0000"), "%a %Y-%m-%d %H:%M:%S %z").timestamp())
    except ValueError:
        return None


def schedule():
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", "--timestamp=unix", "fargo-routing.timer", "fargo-routing.service",
         "-p", "Id,LoadState,ActiveState,Result,LastTriggerUSec,NextElapseUSecRealtime,ExecMainExitTimestamp"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, check=True,
    )
    units = {}
    for block in result.stdout.strip().split("\n\n"):
        obj = dict(s.split("=", 1) for s in block.splitlines() if "=" in s)
        units[obj["Id"]] = obj
    timer, job = units["fargo-routing.timer"], units["fargo-routing.service"]
    return dict(timer=timer["ActiveState"] == "active" and job["LoadState"] == "loaded",
                running=job["ActiveState"] in ("activating", "active", "reloading"),
                failed=job["Result"] != "success" or job["ActiveState"] == "failed",
                last=_time(job.get("ExecMainExitTimestamp")),
                trigger=_time(timer.get("LastTriggerUSec")),
                next=_time(timer.get("NextElapseUSecRealtime")))


def classify(local, source, status, clock, now):
    if clock.get("running"):
        return "running"
    if status != "ok":
        return status
    if not clock:
        return "unknown"
    if clock["failed"]:
        return "failed"
    if not clock["timer"]:
        return "disabled"
    if source is None:
        return "unavailable"
    if local == source:
        return "ok"
    if local > source:
        return "ahead"
    # Allow for a newer publication between the last nightly run and now.
    trigger = clock.get("trigger")
    if not trigger or not clock.get("next"):
        return "unknown"
    if source <= trigger and now >= trigger + GRACE:
        return "late"
    return "waiting"


_lock = threading.Lock()
_cached = {}
_expires = 0.0


def snapshot():
    """Called only on the authenticated monitoring page, at most once per 5 min per worker."""
    global _cached, _expires
    with _lock:
        if _cached and time.monotonic() < _expires:
            return dict(_cached)
        try:
            local, status = installed()
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            local, status = None, "corrupt"
        source, clock = None, {}
        if status != "off":
            try:
                clock = schedule()
            except (OSError, subprocess.SubprocessError, KeyError, ValueError, OverflowError):
                pass
            try:
                source = published()
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                pass
        now = int(time.time())
        state = classify(local, source, status, clock, now)
        _cached = dict(state=state, current=local, published=source, checked=now,
                       last=clock.get("last"), next=clock.get("next"), failed=clock.get("failed"))
        _expires = time.monotonic() + (300 if state in ("ok", "waiting", "off") else 60)
        return dict(_cached)
