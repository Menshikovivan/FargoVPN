"""No live connections, processes, logs, service manager or host counters."""
from __future__ import annotations

from io import BytesIO
import json
from pathlib import PurePosixPath
import re
import subprocess
from types import SimpleNamespace

import pytest

from services import monitor_history, server_metrics as metrics


def _process(start):
    return b"42 (xray-linux-amd6) S " + b"0 " * 18 + str(start).encode() + b" 1\n"


def _journal(*messages):
    rows = (json.dumps({"MESSAGE": message}).encode() + b"\n" for message in messages)
    return SimpleNamespace(stdout=b"".join(rows), stderr=b"", returncode=0)


@pytest.fixture
def host(monkeypatch):
    data = SimpleNamespace(
        groups={"/slice/x-ui.service": 19}, commands=[], requests=[], reads=[],
        files={
            "/proc/stat": b"cpu 100 10 50 200 30 10 10 40 1 1\ncpu0 0\n",
            "/slice/x-ui.service/memory.events": b"low 5\nhigh 40\nmax 11\noom 7\noom_kill 4\n",
            "/slice/x-ui.service/cgroup.procs": b"41\n42\n",
            "/proc/41/stat": b"41 (x-ui) S",
            "/proc/42/stat": _process(501),
            "/proc/42/environ": b"OTHER=private\0GOMEMLIMIT=512MiB\0KEY=private\0",
        },
        status=200, stats={"Sys": 390, "HeapReleased": 70, "NumGC": 123},
        service=b'OTHER="private GOMEMLIMIT=90" GOMEMLIMIT=1GiB\n',
        journal=_journal("app/dns: failed to lookup ip", "lookup private.invalid: i/o timeout"),
    )

    class File(PurePosixPath):
        def stat(self):
            data.reads.append(str(self))
            if str(self) in data.groups:
                return SimpleNamespace(st_ino=data.groups[str(self)])
            raise FileNotFoundError

        def read_bytes(self):
            data.reads.append(str(self))
            if str(self) in data.files:
                return data.files[str(self)]
            raise PermissionError

        def open(self, mode):
            assert mode == "rb"
            return BytesIO(self.read_bytes())

    class LocalHTTP:
        def __init__(self, address, port, timeout):
            assert (address, port) == ("127.0.0.1", 11111) and 0 < timeout <= 2

        def request(self, method, path):
            assert (method, path) == ("GET", "/debug/vars")
            data.requests.append(path)

        def getresponse(self):
            if not data.status:
                raise TimeoutError
            body = json.dumps({"memstats": data.stats, "cmdline": ["private"]}).encode()
            response = BytesIO(body)
            response.status = data.status
            return response

        def close(self):
            pass

    def run(*args):
        args = list(args)
        data.commands.append(args)
        if args[0] == "/usr/bin/systemctl":
            if data.service is None:
                raise PermissionError
            return SimpleNamespace(stdout=data.service, returncode=0)
        assert args[0] == "/usr/bin/journalctl"
        assert "--output=json" in args and "--output-fields=MESSAGE" in args
        if data.journal is None:
            raise subprocess.TimeoutExpired(args, 2)
        return data.journal

    monkeypatch.setattr(metrics, "PROC", File("/proc"))
    monkeypatch.setattr(monitor_history, "root_diskstats", lambda: None)
    monkeypatch.setattr(metrics, "SLICE", File("/slice"))
    monkeypatch.setattr(metrics, "HTTPConnection", LocalHTTP)
    monkeypatch.setattr(metrics, "_run", run)
    return data


def test_enabled_rules_skip_disabled_sources(host):
    del host.files["/proc/42/environ"]  # GO alone would require a systemctl fallback.

    def sample(*rules):
        host.reads.clear()
        host.requests.clear()
        host.commands.clear()
        result = metrics.collect({"ts": 100}, now=110, enabled=set(rules))
        assert bool(host.requests) == bool({"GC", "GO"}.intersection(rules))
        assert any(cmd[0].endswith("systemctl") for cmd in host.commands) == ("GO" in rules)
        journal = [cmd for cmd in host.commands if cmd[0].endswith("journalctl")]
        assert len(journal) == int(bool({"DNS", "DNS_INVALID"}.intersection(rules)))
        assert ("/proc/42/environ" in host.reads) == ("GO" in rules)
        assert ("/proc/stat" in host.reads) == ("CPU" in rules)
        assert ("/slice/x-ui.service/memory.events" in host.reads) == ("MEMORY" in rules)
        return result

    sample()
    assert not host.reads
    sample("CPU")
    assert host.reads == ["/proc/stat"]
    assert sample("MEMORY")["high_total"] == 40
    assert host.reads == ["/slice/x-ui.service", "/slice/x-ui.service/memory.events"]
    dns = sample("DNS")
    assert dns["dns_delta"] == 2 and dns["dns_invalid_delta"] is None
    malformed = sample("DNS_INVALID")
    assert malformed["dns_invalid_delta"] == 0 and malformed["dns_delta"] is None
    gc = sample("GC")
    assert gc["gc_total"] == 123 and gc["xray_bytes"] is gc["limit_bytes"] is None
    go = sample("GO")
    assert go["limit_bytes"] == 2**30 and go["gc_total"] is None
    sample("GO", "GC", "MEMORY", "CPU", "DNS", "DNS_INVALID")
    assert len(host.requests) == 1


def test_cpu_memory_go_and_bounded_journal_window(host):
    first = metrics.collect(now=100, limit_bytes=90)
    assert first["xray_id"] == 501 and first["limit_bytes"] == 512 * 2**20
    assert first["gc_total"] == 123 and first["xray_bytes"] == 320
    assert not host.commands
    assert all(first[key] is None for key in ("cpu_pct", "gc_delta", "dns_delta", "dns_invalid_delta", "high_delta"))
    # Guest time is included in user/nice and must not be added a second time.
    host.files["/proc/stat"] = b"cpu 125 15 65 220 40 15 15 55 900 899\n"
    host.files["/slice/x-ui.service/memory.events"] = b"high 47\nmax 14\noom 9\noom_kill 5\noom_group_kill 8\n"
    host.stats["NumGC"] = 130
    result = metrics.collect(first, now=110)
    assert [result[k] for k in ("cpu_pct", "iowait_pct", "steal_pct")] == [55, 10, 15]
    assert [result[k + "_delta"] for k in metrics.EVENTS] == [7, 3, 2, 1]
    assert result["gc_delta"] == 7 and result["dns_delta"] == 2
    assert all(v is None or type(v) in (int, float) for v in result.values())
    assert "private" not in repr(result)
    args, = host.commands
    assert "--since=@100" in args and "--until=@109.999999" in args
    assert "--unit=x-ui.service" in args and "--unit=3x-ui.service" in args
    assert "--grep=" + metrics.DNS_CANDIDATES in args
    host.journal = SimpleNamespace(stdout=b"", stderr=b"", returncode=1)
    following = metrics.collect(result, now=120)
    assert following["dns_delta"] == following["dns_invalid_delta"] == 0
    assert following["gc_delta"] == following["oom_delta"] == 0
    assert "--since=@110" in host.commands[-1]


def test_resets_gaps_and_missing_counter_are_unknown(host):
    first = metrics.collect(now=100)
    host.stats["NumGC"] = 1
    host.files["/proc/stat"] = b"cpu 90 10 50 220 30 10 10 40\n"
    host.files["/slice/x-ui.service/memory.events"] = b"high 2\nmax 12\noom 8\n"
    second = metrics.collect(first, now=110)
    assert all(second[k] is None for k in ("gc_delta", "cpu_pct", "high_delta", "oom_kill_delta"))
    assert second["max_delta"] == second["oom_delta"] == 1
    host.files["/proc/42/stat"] = _process(601)
    host.stats["NumGC"] = 180
    host.groups["/slice/x-ui.service"] = 20
    third = metrics.collect(second, now=120)
    assert third["xray_id"] == 601
    assert third["gc_delta"] is third["oom_delta"] is None
    host.commands.clear()
    for now in (119, 120, 141):
        result = metrics.collect(third, now=now)
        assert result["gc_delta"] is result["dns_delta"] is result["dns_invalid_delta"] is result["max_delta"] is None
    assert not host.commands


def test_systemd_fallback_cached_then_use_live_panel_limit(host):
    del host.files["/proc/42/environ"]
    first = metrics.collect(now=100, limit_bytes=88)
    assert first["limit_bytes"] == 2**30
    assert host.commands[0][1:] == ["show", "x-ui.service", "--property=Environment", "--value"]
    assert metrics.collect(first, now=110)["limit_bytes"] == 2**30
    assert sum(cmd[0].endswith("systemctl") for cmd in host.commands) == 1
    host.service = None
    host.files["/proc/42/stat"] = _process(701)
    second = metrics.collect(first, now=120, limit_bytes=123)
    assert second["limit_bytes"] == 123
    assert metrics.collect(second, now=130, limit_bytes=456)["limit_bytes"] == 456
    assert metrics.collect(second, now=140)["limit_bytes"] is None


def test_absent_sources_and_journal_permission_are_not_zero(host, capsys):
    host.files.clear()
    host.groups.clear()
    host.status = None
    host.service = None
    host.journal = SimpleNamespace(stdout=b"", stderr=b"private", returncode=1)
    result = metrics.collect({"ts": 100}, now=110)
    assert all(result[k] is None for k in (
        "cpu_pct", "gc_total", "gc_delta", "xray_id", "xray_bytes", "limit_bytes",
        "high_delta", "oom_kill_delta", "dns_delta", "dns_invalid_delta",
    ))
    host.journal = None
    missing = metrics.collect(result, now=120)
    assert missing["dns_delta"] is missing["dns_invalid_delta"] is None
    assert capsys.readouterr() == ("", "")


def test_http_redirect_oversize_and_invalid_values(host):
    host.status = 302
    assert metrics._memstats() == (None, None)
    assert host.requests == ["/debug/vars"]
    host.status = 200
    host.stats["padding"] = "x" * metrics.MAX_RESPONSE
    assert metrics._memstats() == (None, None)
    host.stats = {"Sys": 1, "HeapReleased": 2, "NumGC": True}
    assert metrics._memstats() == (None, None)
    host.stats = {"NumGC": 0}
    assert metrics._memstats() == (0, None)


def test_strict_limit_and_dns_filter():
    assert metrics._limit_value("1024") == metrics._limit_value("1KiB") == 1024
    for value in ("0", "1.5GiB", "-8", "1GB", "30 MiB", "off", "8MiB\n", str(2**63)):
        assert metrics._limit_value(value) is None
    errors = re.compile(metrics.DNS_ERRORS)
    assert errors.search("app/dns: failed to lookup ip")
    assert errors.search("Xray: failed to lookup example.invalid")
    assert errors.search("lookup example.invalid on local resolver: i/o timeout")
    assert not errors.search("app/dns: query succeeded")
    assert not errors.search("failed to dial tcp: i/o timeout")


def test_dns_counters_are_disjoint_and_private(host, capsys, caplog):
    bad_query = "app/dns: failed to pack dns query > packing Question: Name: zero length segment"
    invalid = [bad_query] * 58 + [
        "app/dns: failed to lookup ip for private.invalid > " + bad_query,
        "app/dns: failed to pack dns query > packing Question: Name: segment too long",
        "packing Question: Name: non-canonical name",
        "app/dns: failed to lookup ip > invalid domain name",
    ]
    failures = [
        "app/dns: failed to lookup ip for private.invalid",
        "lookup private.invalid on local resolver: i/o timeout",
        "app/dns: failed to query > SERVFAIL",
        "lookup private.invalid: server misbehaving",
        "app/dns: failed to lookup ip\nlookup private.invalid: context deadline exceeded",
    ]
    ignored = [
        "app/dns: failed to lookup ip > NXDOMAIN",
        "app/dns: failed to lookup ip > RCodeNameError",
        "app/dns: failed to lookup ip > rcode: 3",
        "failed to lookup private.invalid: no such host",
        "app/dns: query succeeded",
        "failed to dial tcp: i/o timeout",
        "invalid domain name on unrelated web form",
    ]
    for messages, expected in ((invalid, (False, True)), (failures, (True, False)), (ignored, (False, False))):
        for message in messages:
            assert tuple(bool(re.search(p, message)) for p in (metrics.DNS_ERRORS, metrics.DNS_INVALID)) == expected
            if any(expected):
                assert re.search(metrics.DNS_CANDIDATES, message)

    host.journal = _journal(*(m for m in invalid + failures + ignored if re.search(metrics.DNS_CANDIDATES, m)))
    point = metrics.collect({"ts": 100}, now=110, enabled={"DNS", "DNS_INVALID"})
    assert (point["dns_delta"], point["dns_invalid_delta"]) == (5, 62)
    assert len(host.commands) == 1
    assert all(v is None or type(v) in (int, float) for v in point.values())
    assert "private.invalid" not in repr(host.commands) + caplog.text
    assert capsys.readouterr() == ("", "")
    host.journal = _journal(*([bad_query] * 58))
    assert metrics._dns_deltas(110, 120) == (0, 58)
    assert metrics._dns_delta(110, 120) == 0
    host.journal = _journal(*ignored)
    assert metrics._dns_deltas(120, 130) == (0, 0)


def test_dns_incomplete_window_never_returns_zero_or_partial_counts(host, capsys, caplog):
    valid = host.journal.stdout
    for suffix in (b"partial", b"private.invalid\n", b'{"MESSAGE":null}\n', b"{}\n",
                   b"x" * metrics.JOURNAL_LIMIT + b"\n"):
        host.journal.stdout = valid + suffix
        assert metrics._dns_deltas(100, 110) == (None, None)
    host.journal.stdout = valid
    host.journal.returncode = 1
    assert metrics._dns_deltas(100, 110) == (None, None)
    assert "private.invalid" not in caplog.text
    assert capsys.readouterr() == ("", "")


def test_journal_reader_stops_on_overflow_stderr_or_deadline(monkeypatch):
    class Selector:
        def __enter__(self):
            self.streams = []
            return self

        def __exit__(self, *exc):
            pass

        def register(self, stream, mask):
            self.streams.append(stream)

        def get_map(self):
            return self.streams

        def unregister(self, stream):
            self.streams.remove(stream)

        def select(self, timeout):
            assert 0 < timeout <= metrics.JOURNAL_TIMEOUT
            return [(SimpleNamespace(fileobj=s), 1) for s in self.streams]

    class Process:
        def __init__(self, args, **kw):
            assert args[0] == "/usr/bin/journalctl" and not kw.get("shell")
            assert kw["stdout"] == kw["stderr"] == subprocess.PIPE
            self.stdout, self.stderr = BytesIO(output), BytesIO(warning)
            self.killed, self.status = False, None
            children.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def wait(self, timeout):
            assert 0 < timeout <= metrics.JOURNAL_TIMEOUT
            self.status = 0
            return self.status

        def poll(self):
            return self.status

        def kill(self):
            self.killed = True

    children = []
    monkeypatch.setattr(metrics.selectors, "DefaultSelector", Selector)
    monkeypatch.setattr(metrics.subprocess, "Popen", Process)
    output, warning = _journal("app/dns: failed to lookup ip").stdout, b""
    limit = len(output)
    monkeypatch.setattr(metrics, "JOURNAL_LIMIT", limit)
    assert metrics._dns_deltas(100, 110) == (1, 0)
    assert not children[-1].killed
    output *= 2
    assert metrics._dns_deltas(100, 110) == (None, None)
    assert children[-1].killed and children[-1].stdout.tell() == limit + 1
    output, warning = b"", b"permission denied"
    assert metrics._dns_deltas(100, 110) == (None, None)
    assert children[-1].killed
    warning = b""
    monkeypatch.setattr(metrics, "time", SimpleNamespace(monotonic=iter([0, 10]).__next__))
    assert metrics._dns_deltas(100, 110) == (None, None)
    assert children[-1].killed
