"""Network regression checks with synthetic counters, clocks and an authenticated ASGI client."""
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import psutil

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from services import network_metrics as network
from services import panel_metrics as history

START = 1_800_000_000
SCHEMA = """CREATE TABLE metrics(id INTEGER PRIMARY KEY, created_at TEXT, cpu, ram, disk,
    net_in, net_out, swap, online, xui_cpu, xui_net_down_bps, xui_net_up_bps)"""


def nic(rx=0, tx=0):
    return NS(bytes_recv=rx, bytes_sent=tx)


def raw(tx, rx=0):
    return {"nic": (tx, rx, 0, 0, 0, 0, 0, 0)}


def test_poll_windows_and_expired_baseline():
    # NET-02/03/09. The fallback covers embedded panels without a lifespan manager.
    for step in (0.100, 0.125, 0.500):
        sensor = NS(net_io_counters=Mock(side_effect=[nic(), nic(tx=int(step * 10_000_000))]))
        meter = network.NetworkSampler(sensor, 0)
        assert meter.snapshot(sensor, lambda step=step: step)["rates"] == (0, 10_000_000)
    sensor = NS(net_io_counters=Mock(side_effect=[nic(), nic(tx=30_000_000), nic(tx=60_000_000),
                                                 nic(tx=120_000_000), nic(tx=150_000_000)]))
    meter = network.NetworkSampler(sensor, 0)
    for t in (3, 3.01, 3.05, 3.099, 3.125, 3.5, 6):
        result = meter.snapshot(sensor, lambda t=t: t)
        assert result["rates"][1] == 10_000_000
        assert result["ts"] == (3 if t < 6 else 6)
    assert sensor.net_io_counters.call_count == 3
    assert meter.snapshot(sensor, lambda: 3606)["rates"] == (None, None)
    assert meter.snapshot(sensor, lambda: 3609)["rates"][1] == 10_000_000


def test_raw_direction_resets_and_device_changes(monkeypatch):
    # NET-04/05/06/16. Patch below public psutil, including its real wrap handling.
    indexes = {"nic": 1, "other": 2}
    monkeypatch.setattr(network.socket, "if_nametoindex", indexes.__getitem__)
    low = Mock(side_effect=[
        raw(10_000_000), raw(0, 12_500_000), raw(100, 0), raw(200, 200),
        dict(raw(300, 300), other=raw(500_000_000)["nic"]),
        dict(raw(400, 400), other=raw(500_000_100)["nic"]),
        dict(raw(0, 500), other=raw(500_010_000)["nic"]),
        raw(600, 600), raw(100_000, 100_000),
    ])
    monkeypatch.setattr(psutil._psplatform, "net_io_counters", low)
    meter = network.NetworkSampler(psutil, 0)
    samples = [meter.snapshot(psutil, lambda t=t: t) for t in range(1, 8)]
    indexes["nic"] = 3
    samples.append(meter.snapshot(psutil, lambda: 8))
    assert [s["rates"] for s in samples] == [
        (12_500_000, None), (None, 100), (200, 100),
        (None, None), (100, 200), (100, None), (None, None), (None, None),
    ]
    # A reset remains a gap in history even after an apparently valid net increase.
    assert history._history_rates(samples[3], samples[5]) == (100, None)


def test_delayed_history_read_cannot_poison_api_or_history(monkeypatch):
    # NET-07. The older raw value completes after a newer API read.
    taken, release = threading.Event(), threading.Event()
    tx = iter((1_000_000_000, 1_000_001_000, 1_000_002_000, 1_000_003_000))

    def platform_read():
        value = next(tx)
        if value == 1_000_001_000:
            taken.set()
            assert release.wait(5)
        return raw(value)

    monkeypatch.setattr(psutil._psplatform, "net_io_counters", platform_read)
    meter = network.NetworkSampler(psutil, 0)
    base = meter.cache["sample"]
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(network.read_counters, psutil)
        try:
            assert taken.wait(4)
            assert meter.snapshot(psutil, lambda: 2)["rates"] == (0, 1000)
        finally:
            release.set()
        assert history._rates(base, future.result(timeout=3), 1) == (0, 1000)
    assert meter.snapshot(psutil, lambda: 3)["rates"] == (0, 1000)


def test_running_sampler_owns_the_baseline_and_stops(monkeypatch):
    # In production the one-second sampler, not the viewer, advances the baseline.
    stopped = threading.Event()

    def hold(stop, sensor):
        if stop.wait(5):
            stopped.set()

    sensor = NS(net_io_counters=Mock(side_effect=[None, nic(500, 300)]))
    meter = network.NetworkSampler(sensor, 0)
    assert meter.cache["sample"] is None
    monkeypatch.setattr(meter, "_run", hold)
    with meter.collecting(sensor):
        t = meter.cache["ts"]
        with meter.lock:
            meter._publish(nic(600, 400), t + 1, 3)
        seen = meter.snapshot(sensor, lambda: t + 2.5)
        assert seen["rates"] == (100, 100) and seen["age"] == 1.5
        assert meter.snapshot(sensor, lambda: t + 5)["rates"] == (None, None)
        assert sensor.net_io_counters.call_count == 2
    assert stopped.wait(2)


def _history_run(stage):
    # NET-08/12/13. A new process opens the same DB with a fresh sensor baseline.
    base = (999_999, 100, 0)[stage]
    start = START + stage * 180
    timer = NS(now=0)
    history.time = NS(monotonic=lambda: timer.now, time=lambda: start + timer.now)
    stop = NS(is_set=lambda: timer.now >= 180,
              wait=lambda seconds: setattr(timer, "now", timer.now + seconds))
    info = NS(percent=50)
    samples = []

    with closing(sqlite3.connect("history.sqlite")) as db:
        if stage == 0:
            db.execute(SCHEMA)

        def read(**kwargs):
            samples.append(db.execute("SELECT COUNT(*) FROM metrics").fetchone()[0])
            return nic(base + timer.now * 10, base)

        history.psutil = NS(net_io_counters=read, cpu_percent=lambda: 15, virtual_memory=lambda: info,
                            disk_usage=lambda *_: info, swap_memory=lambda: info)
        history._collect(stop, lambda: db, NS(), lambda: 1, lambda: (10, 0, 9, str(start)))
        assert samples == [2 * stage, 2 * stage, 2 * stage + 1]
        rows = history.recent_metrics(db, start + 180)
        assert len(rows) == 2 * (stage + 1)
        assert [(p["net_down_bps"], p["net_up_bps"]) for p in rows] == [(10, 0)] * len(rows)
        assert [p["xui_net_down_bps"] for p in rows] == [0, None] * (stage + 1)


def test_history_across_processes(tmp_path):
    for stage in range(3):
        subprocess.run([sys.executable, "-B", __file__, str(stage)], cwd=tmp_path, check=True, timeout=30)


def _api_run():
    from test_panel_settings_551 import load_panel, panel_client

    with patch.object(psutil, "net_io_counters", side_effect=OSError("synthetic")):
        web = load_panel("")
    assert web.NET_CACHE["sample"] is None
    info = NS(percent=20, used=2, total=10, free=8)
    read = Mock(return_value=nic(10_000_000, 20_000_000))
    web.psutil = NS(net_io_counters=read, cpu_percent=lambda: 18, virtual_memory=lambda: info,
                    disk_usage=lambda *_: info, swap_memory=lambda: info, getloadavg=lambda: (1, 2, 3))
    clock = NS(t=10, wall=START)
    web.time = NS(monotonic=lambda: clock.t, time=time.time)
    web.NET_CACHE.update(ts=0, sample=nic())
    gate = threading.Barrier(32, timeout=20)

    def poll(_):
        c = panel_client(web)
        gate.wait()
        result = c.get("/api/metrics")
        assert result.status_code == 200
        return result.json()

    with ThreadPoolExecutor(32) as pool:
        responses = list(pool.map(poll, range(32)))
    assert read.call_count == 1
    assert {(p["net_down_bps"], p["net_up_bps"]) for p in responses} == {(1_000_000, 2_000_000)}
    assert len({p["network_sampled_at"] for p in responses}) == 1
    assert all(p["network_interval_seconds"] == 10 for p in responses)

    class ClockDate(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock.wall, tz)

    web.datetime = ClockDate
    client = panel_client(web)
    for fault in (None, OSError("synthetic")):
        read.side_effect = [fault, nic(1000, 1000), nic(2000, 1000)]
        for idx, expected in enumerate(((None, None), (None, None), (1000, 0))):
            clock.t += 1
            reply = client.get("/api/metrics")
            assert reply.status_code == 200 and "synthetic" not in reply.text
            row = reply.json()
            assert (row["cpu"], row["ram"], row["disk"]) == (18, 20, 20)
            assert (row["net_down_bps"], row["net_up_bps"]) == expected
            if idx < 2:
                assert row["net_down"] == row["net_up"] == "—"
            else:
                assert row["net_up"] == "0.0 Б/с"
    for idx, jump in enumerate((3600, -3600), 1):
        clock.t += 10
        clock.wall += jump
        read.side_effect = [nic(2000 + idx * 10000, 1000 + idx * 10000)]
        item = client.get("/api/metrics").json()
        assert item["net_up_bps"] == item["net_down_bps"] == 1000
        assert datetime.fromisoformat(item["sampled_at"]).timestamp() == clock.wall


def test_authenticated_api_concurrency_sensor_failures_and_clock_jumps(tmp_path):
    # NET-01/10/11/12/13/14. Keep the synthetic panel imports out of the parent pytest process.
    subprocess.run([sys.executable, "-B", __file__, "api"], cwd=tmp_path, check=True, timeout=60)


def test_network_units_and_history_rounding():
    # NET-15. Storage uses integer bytes/sec; the live API may include a fraction.
    assert network.rates(nic(), nic(tx=31_250_000), 1) == (0, 31_250_000)
    assert history._rates(nic(), nic(tx=1_875_000_000), 60) == (0, 31_250_000)
    assert history._rates(nic(), nic(1, 59), 60) == (0, 0)


if __name__ == "__main__":
    if sys.argv[1] == "api":
        _api_run()
    else:
        _history_run(int(sys.argv[1]))
