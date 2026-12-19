"""Only local pipes and synthetic endpoints. No external traffic or secrets."""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path
import subprocess
import sys
import types

import pytest

from test_pay01_handler import app
import cascade_speed as speed
from services import cascade_monitor as cm, speed_report as report


def test_measure_both_directions():
    command = """import sys
src,dst=sys.stdin.buffer,sys.stdout.buffer
dst.write(b'READY\\n')
dst.flush()
b=src.read(8388608)
if len(b)!=8388608: raise ValueError()
dst.write(b'OK\\n'+b)
dst.flush()
"""
    with subprocess.Popen([sys.executable, "-I", "-B", "-c", command],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        result = speed.measure(proc, b"a" * speed.LENGTH)
        assert speed.LENGTH == 8388608
        assert set(result) == set(report.DIRECT)
        assert min(result.values()) > 0


@pytest.mark.parametrize("reply", [b"", b"READY\n", b"READY\nOK\n", b"READY\nOK\nbad"])
def test_failed_measurement(reply, monkeypatch):
    from io import BytesIO
    monkeypatch.setattr(speed, "LENGTH", 3)
    with pytest.raises(ValueError):
        speed.measure(types.SimpleNamespace(stdout=BytesIO(reply), stdin=BytesIO()), b"XYZ")


@pytest.mark.parametrize("key", speed.KEYS)
def test_safe_connection(key):
    cmd = speed.ssh_command(key)
    assert cmd[-2:] == ["fargo-" + key, "fargo-speed-8"]
    assert {"Compression=no", "StrictHostKeyChecking=yes", "fargometric",
            "PasswordAuthentication=no", "ClearAllForwardings=yes"} <= set(cmd)
    with pytest.raises(ValueError):
        speed.ssh_command("other")


@pytest.fixture
def root_files(monkeypatch, tmp_path):
    # Simulate the root-owned 0600 files on Windows and unprivileged CI workers.
    real = Path.lstat
    def read_stat(path):
        actual = real(path)
        if path.parent != tmp_path or path.suffix != ".json":
            return actual
        return types.SimpleNamespace(st_mode=0o100600, st_uid=0, st_size=actual.st_size)
    monkeypatch.setattr(Path, "lstat", read_stat)


def test_report_and_bot(app, monkeypatch, tmp_path, root_files):
    tested = []
    def measured(key):
        tested.append(key)
        if key == "lv":
            raise TimeoutError
        return dict(to_exit_mbps=74.1, to_moscow_mbps=58.6, internal="do-not-echo")
    monkeypatch.setattr(speed, "run_one", measured)
    monkeypatch.setattr(report, "REPORT", tmp_path/"speed.json")
    monkeypatch.setattr(report, "CONFIG", tmp_path/"cfg")
    assert report.latest()["state"] == "off"
    raw = speed.collect()
    speed.publish(report.REPORT, raw)
    fresh = report.latest()
    assert fresh["state"] == "partial"
    assert fresh["nodes"][1]["to_exit_mbps"] is None
    assert "do-not-echo" not in repr(fresh)
    assert tested == list(speed.KEYS)
    bot = app[0].bot_speed
    monkeypatch.setattr(bot, "allowed", lambda *args: True)
    monkeypatch.setitem(sys.modules, "services.speed_report", report)
    for _ in range(2):
        text = bot.report(1, "dummy")
        assert "74,1" in text and "58,6" in text and "Латвия" in text
        assert "do-not-echo" not in text
    assert tested == list(speed.KEYS)
    raw["nodes"]["lv"] = raw["nodes"]["by"]
    speed.publish(report.REPORT, raw)
    assert report.latest()["state"] == "ok"
    monkeypatch.setattr(report, "time", types.SimpleNamespace(time=lambda: raw["measured_at"]+3601))
    assert report.latest()["state"] == "stale"
    assert report.latest()["nodes"] == []
    report.REPORT.write_bytes(b"partial")
    assert report.latest()["state"] == "unavailable"


def test_tcp_deltas():
    ip = ipaddress.ip_address("192.0.2.1")
    def snap(details):
        data = "0 0 192.0.2.2:34123 192.0.2.1:443 sk:aa rtt:24.1/9 " + details
        return cm.parse_sockets(data, ip, 443)
    first, later = snap("segs_out:100"), snap("segs_out:112 retrans:0/3")
    result = cm.summarize(first, later, 10, 200)
    assert result["retransmits"] == 3 and result["segments"] == 12 and result["rtt_ms"] == 24.1
    assert cm.summarize(later, first, 10, 210)["retransmits"] is None
    assert cm.summarize({}, first, 10, 200)["segments"] is None
    assert cm.summarize(first, first, 10, 200)["retransmits"] == 0


def test_cache_no_addresses(monkeypatch, tmp_path, root_files):
    source = tmp_path / "synthetic.json"
    cfg = {"outbounds": [{"tag": "cascade-" + key + "-demo", "protocol": "vless",
                           "settings": {"address": key+".invalid", "port":443}}
                          for key in ["belarus","de","lv"]]}
    source.write_text(json.dumps(cfg))
    monkeypatch.setattr(cm, "SOURCES", [source])
    monkeypatch.setattr(cm, "REVERSE", tmp_path)
    monkeypatch.setattr(cm, "_last", None)
    monkeypatch.setattr(cm, "_snapshot", {})
    monkeypatch.setattr(cm, "_previous", {})
    moment = [0]
    monkeypatch.setattr(cm, "time", types.SimpleNamespace(time=lambda:200+moment[0],
                                                       monotonic=lambda:moment[0]))
    calls = []
    def lookup(endpoints):
        calls.append(endpoints)
        return {"secret": (24.1, 200+moment[0], 3)}
    monkeypatch.setattr(cm, "_sockets", lookup)
    assert cm.snapshot()["state"] == "warming"
    assert cm.snapshot()["interval_s"] is None
    assert len(calls) == 3
    moment[0] += 10
    current = cm.snapshot()
    assert current["state"] == "ok" and len(current["nodes"]) == 3
    assert current["nodes"][0]["segments"] == 10
    assert "secret" not in repr(current) and "invalid" not in repr(current)
    moment[0] += 90
    assert cm.snapshot()["state"] == "warming"
