"""Read-only, local server counters for the bot. Keep only numbers in memory."""
from __future__ import annotations

from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import time


PROC = Path("/proc")
SLICE = Path("/sys/fs/cgroup/system.slice")
UNITS = ("x-ui.service", "3x-ui.service")
EVENTS = ("high", "max", "oom", "oom_kill")
CPU = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")
MAX_GAP = 20  # Two bot ticks. Never replay a backlog after downtime.
MAX_RESPONSE = 1024 * 1024
JOURNAL = "/usr/bin/journalctl"
JOURNAL_LIMIT = 1024 * 1024
JOURNAL_TIMEOUT = 2


def _counter(value):
    return value if type(value) is int and 0 <= value < 2**64 else None


def _delta(previous, current):
    if _counter(previous) is None or _counter(current) is None or current < previous:
        return None
    return current - previous


def _cpu(previous):
    # guest and guest_nice are already included in user and nice.
    result = dict(cpu_pct=None, iowait_pct=None, steal_pct=None)
    try:
        with (PROC / "stat").open("rb") as source:
            row = source.readline(1024).split()
        if len(row) < 9 or row[0] != b"cpu":
            return result
        ticks = {key + "_ticks": _counter(int(value)) for key, value in zip(CPU, row[1:])}
    except (OSError, ValueError):
        return result
    result.update(ticks)
    diff = [_delta(previous.get(key), value) for key, value in ticks.items()]
    if None not in diff and (total := sum(diff)):
        user, nice, system, idle, wait, irq, softirq, steal = diff
        result.update(cpu_pct=100 * (user + nice + system + irq + softirq) / total,
                      iowait_pct=100 * wait / total, steal_pct=100 * steal / total)
    return result


def _disk(previous):
    """Weighted await in ms for completed reads, writes and discards on the root device."""
    from services.monitor_history import root_diskstats

    sample = root_diskstats()
    if sample is None:
        return {}
    generation, fields = sample
    # /proc/diskstats has three leading identifiers. Older kernels omit discards.
    pairs = [(3, 6), (7, 10)]
    if len(fields) >= 18:
        pairs.append((14, 17))
    try:
        counters = {f"disk_{i}": _counter(int(fields[i])) for pair in pairs for i in pair}
    except ValueError:
        return {}
    if None in counters.values():
        return {}
    # Never export a boot identifier. The previous sample lives only in this process.
    identity = hash((generation, len(pairs)))
    point = dict(counters, disk_id=identity)
    if previous.get("disk_id") == identity:
        changes = [_delta(previous.get(k), v) for k, v in counters.items()]
        if None not in changes and (completed := sum(changes[::2])):
            point["disk_await_ms"] = sum(changes[1::2]) / completed
    return point


def _memstats():
    # A direct socket to the literal loopback address, no redirects or proxy discovery.
    connection = HTTPConnection("127.0.0.1", 11111, timeout=1.5)
    try:
        connection.request("GET", "/debug/vars")
        with connection.getresponse() as response:
            if response.status != 200:
                return None, None
            data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                return None, None
        stats = json.loads(data)["memstats"]
        if isinstance(stats, dict):
            return _counter(stats.get("NumGC")), _delta(stats.get("HeapReleased"), stats.get("Sys"))
    except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError):
        pass
    finally:
        connection.close()
    return None, None


def _group():
    for unit in UNITS:
        group = SLICE / unit
        try:
            return group, group.stat().st_ino
        except OSError:
            continue
    return SLICE / UNITS[0], None


def _events(group, group_id, previous):
    values = dict.fromkeys(EVENTS)
    try:
        for line in (group / "memory.events").read_bytes().splitlines():
            name, _, number = line.partition(b" ")
            key = name.decode("ascii")
            if key in values and number.isdigit():
                values[key] = _counter(int(number))
    except (OSError, ValueError):
        pass
    same = group_id is not None and group_id == previous.get("group_id")
    result = {"group_id": group_id}
    for key, value in values.items():
        result[key + "_total"] = value
        result[key + "_delta"] = _delta(previous.get(key + "_total"), value) if same else None
    return result


def _xray_process(group):
    # Restrict process inspection to the unit. Linux truncates comm to 15 bytes.
    found = None, None
    try:
        pids = (group / "cgroup.procs").read_bytes().split()
    except OSError:
        return found
    for pid in pids:
        if not pid.isdigit():
            continue
        process = PROC / pid.decode("ascii")
        try:
            head, _, fields = (process / "stat").read_bytes().rpartition(b")")
            name = head.partition(b"(")[2]
            if re.fullmatch(rb"xray(?:-linux-[a-z0-9_-]+)?", name, re.I):
                start = _counter(int(fields.split()[19]))  # Field 22, starttime.
                if found[0] is not None:  # Reload in progress: do not mix two processes.
                    return None, None
                found = process, start
        except (OSError, IndexError, ValueError):
            continue
    return found


def _run(*args):
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
    if args[0] != JOURNAL:
        return subprocess.run(list(args), timeout=2, **options)

    # Never spool journal data to disk. A timeout, warning or overflow invalidates
    # the whole interval, even when the last complete record happens to fit.
    deadline = time.monotonic() + JOURNAL_TIMEOUT
    with selectors.DefaultSelector() as selector, subprocess.Popen(args, **options) as proc:
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            output = bytearray()
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                for key, _ in selector.select(remaining):
                    stream = key.fileobj
                    chunk = stream.read1(min(65536, JOURNAL_LIMIT + 1 - len(output)))
                    if not chunk:
                        selector.unregister(stream)
                    elif stream is proc.stderr or len(output) + len(chunk) > JOURNAL_LIMIT:
                        return None
                    else:
                        output.extend(chunk)
            status = proc.wait(timeout=max(0, deadline - time.monotonic()))
            return subprocess.CompletedProcess(args, status, output, b"")
        finally:
            if proc.poll() is None:
                proc.kill()


def _limit_value(value):
    """Go accepts whole bytes or IEC units. Never infer a limit from heap size."""
    match = re.fullmatch(r"([0-9]{1,19})(B|KiB|MiB|GiB|TiB)?", value)
    if not match:
        return None
    power = ("B", "KiB", "MiB", "GiB", "TiB").index(match[2] or "B")
    size = int(match[1]) << (10 * power)
    return size if 0 < size < 2**63 else None


def _go_limit(process, unit):
    if process is not None:
        try:
            with (process / "environ").open("rb") as source:
                match = re.search(rb"(?:^|\0)GOMEMLIMIT=([0-9A-Za-z]{1,24})\0", source.read(131072))
            if match and (size := _limit_value(match[1].decode("ascii"))):
                return size
        except OSError:
            pass

    try:
        result = _run("/usr/bin/systemctl", "show", unit, "--property=Environment", "--value")
        if result.returncode == 0:
            for entry in shlex.split(result.stdout.decode("utf-8")):
                if entry.startswith("GOMEMLIMIT="):
                    return _limit_value(entry.partition("=")[2])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


# Filter candidates in journalctl. A single local pipe carries only matching
# records; parse JSON boundaries so a multiline error chain counts just once.
_RESOLVER = (
    r"\b(?:i/o timeout|timed? out|timeout|server misbehaving|servfail|RCodeServerFailure|"
    r"rcode\s*[:= ]\s*2|temporary failure in name resolution|context deadline exceeded)\b"
)
_INVALID_NAME = (
    r"\b(?:zero[- ]length (?:segment|label)|empty (?:segment|label)|non[- ]canonical name|"
    r"(?:segment|label|name|domain)(?: is)? too long|"
    r"(?:invalid|malformed|bad) (?:dns )?(?:domain|host(?:name)?|name|label|fqdn))\b"
)
_NEGATIVE_REPLY = (
    r"\b(?:NXDOMAIN|no such host|(?:rcode[:= ]*)?name[ _-]?error|"
    r"rcode\s*[:= ]\s*3|non[- ]?existent domain)\b"
)
_DNS_CONTEXT = r"\b(?:app/dns:|failed to pack dns query\b|packing question:\s*name:|lookup\b)"
_LOOKUP = (
    r"\b(?:failed to lookup\b|app/dns:\s*failed to (?:query|resolve|retrieve response|send (?:dns )?query)\b|"
    rf"(?:app/dns:|lookup\b).{{0,512}}?{_RESOLVER})"
)
DNS_CANDIDATES = (
    rf"(?is)(?:{_LOOKUP}|{_DNS_CONTEXT}.{{0,512}}?{_INVALID_NAME})"
)
DNS_ERRORS = rf"(?is)^(?!.*(?:{_NEGATIVE_REPLY}|{_INVALID_NAME}|failed to pack dns query)).*{_LOOKUP}"
DNS_INVALID = rf"(?is){_DNS_CONTEXT}.*?{_INVALID_NAME}"


def _dns_deltas(start, end):
    # journalctl includes both endpoints. Use disjoint half-open seconds [start, end).
    try:
        result = _run(
            JOURNAL, "--system", "--no-pager",
            *(f"--unit={unit}" for unit in UNITS),
            f"--since=@{start}", f"--until=@{end - 1}.999999",
            "--grep=" + DNS_CANDIDATES, "--output=json", "--output-fields=MESSAGE",
        )
        if result is None or result.stderr or len(result.stdout) > JOURNAL_LIMIT:
            return None, None
        if result.returncode in (0, 1) and result.stdout.strip() in (b"", b"-- No entries --"):
            return 0, 0  # --grep exits with code 1 for an empty selection.
        if result.returncode != 0 or not result.stdout.endswith(b"\n"):
            return None, None
        errors = invalid = 0
        for line in result.stdout.splitlines():
            message = json.loads(line)["MESSAGE"]
            if not isinstance(message, str):
                return None, None  # journalctl emits null for oversized fields.
            if re.search(DNS_INVALID, message):
                invalid += 1
            elif re.search(DNS_ERRORS, message):
                errors += 1
        return errors, invalid
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
        return None, None


def _dns_delta(start, end):
    """Compatibility for callers that only need DNS resolution failures."""
    return _dns_deltas(start, end)[0]


def collect(previous=None, *, now=None, limit_bytes=None, enabled=None):
    """Run in a worker thread every 10 s. Return this dict as previous on the next tick."""
    rules = {"CPU", "DISK", "GC", "GO", "MEMORY", "DNS", "DNS_INVALID"} if enabled is None else set(enabled)
    ts = int(time.time() if now is None else now)
    previous = previous if isinstance(previous, dict) else {}
    start = _counter(previous.get("ts"))
    if start is None or not 0 < ts - start <= MAX_GAP:
        previous, start = {}, None

    result = dict(ts=ts, cpu_pct=None, iowait_pct=None, steal_pct=None, disk_await_ms=None, xray_id=None,
                  gc_total=None, gc_delta=None, xray_bytes=None, limit_bytes=None,
                  dns_delta=None, dns_invalid_delta=None)
    result.update({key + "_delta": None for key in EVENTS})
    if "CPU" in rules:
        result.update(_cpu(previous))
    if "DISK" in rules:
        result.update(_disk(previous))
    if not rules.intersection(("MEMORY", "GC", "GO", "DNS", "DNS_INVALID")):
        return result

    group, group_id = _group()
    if "MEMORY" in rules:
        result.update(_events(group, group_id, previous))
    if not rules.intersection(("GC", "GO", "DNS", "DNS_INVALID")):
        return result

    # DNS also needs the process generation to reset its window after a restart.
    process, xray_id = _xray_process(group)
    result["xray_id"] = xray_id
    if start is not None and rules.intersection(("DNS", "DNS_INVALID")):
        errors, invalid = _dns_deltas(start, ts)
        if "DNS" in rules:
            result["dns_delta"] = errors
        if "DNS_INVALID" in rules:
            result["dns_invalid_delta"] = invalid
    if not rules.intersection(("GC", "GO")):
        return result

    gc_total, xray_bytes = _memstats()
    if "GC" in rules:
        result["gc_total"] = gc_total
        if xray_id is not None and xray_id == previous.get("xray_id"):
            result["gc_delta"] = _delta(previous.get("gc_total"), gc_total)
    if "GO" not in rules:
        return result

    # The initial process environment does not change on reload. Cache only the
    # extracted number, periodically retrying systemd if the process is hidden.
    checked = _counter(previous.get("checked_ts"))
    if checked is not None and 0 <= ts - checked < 60 and xray_id == previous.get("xray_id"):
        detected = _counter(previous.get("detected_bytes"))
    else:
        checked, detected = ts, _go_limit(process, group.name)
    fallback = limit_bytes if _counter(limit_bytes) and limit_bytes < 2**63 else None
    result.update(xray_bytes=xray_bytes, checked_ts=checked, detected_bytes=detected,
                  limit_bytes=detected or fallback)
    return result
