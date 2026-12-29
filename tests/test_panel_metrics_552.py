"""Persistent resource charts, with no browser, network or real host counters."""
import importlib.util
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from services import panel_metrics as metrics

APP = Path(__file__).resolve().parents[1] / "app"
START = 1_800_000_000
SCHEMA = """CREATE TABLE metrics(id INTEGER PRIMARY KEY, created_at TEXT, cpu, ram, disk,
            net_in, net_out, swap, online, xui_cpu, xui_net_down_bps, xui_net_up_bps,
            extra TEXT DEFAULT 'never-export-this')"""


def test_closed_browser_restart_and_gaps(tmp_path, monkeypatch):
    file = tmp_path / "history.sqlite"

    @contextmanager
    def database():
        with closing(sqlite3.connect(file)) as db, db:
            yield db

    with database() as db:
        db.execute(SCHEMA)

    clock = SimpleNamespace(now=START, end=START + 62 * 60)
    stop = SimpleNamespace(is_set=lambda: clock.now > clock.end,
                           wait=lambda seconds: setattr(clock, "now", clock.now + seconds))
    monkeypatch.setattr(metrics, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: clock.now))
    monkeypatch.setattr(metrics, "psutil", SimpleNamespace(
        cpu_percent=lambda: 17.5, virtual_memory=lambda: SimpleNamespace(percent=30),
        swap_memory=lambda: SimpleNamespace(percent=0),
        disk_usage=lambda _: SimpleNamespace(percent=28),
        net_io_counters=lambda: SimpleNamespace(bytes_recv=(clock.now - START) * 55,
                                               bytes_sent=(clock.now - START) * 87)))
    config = SimpleNamespace(METRICS_STORE_INTERVAL_SECONDS=60)
    metrics._collect(stop, database, config, lambda: 3, lambda: (22, 53, 89))
    with database() as db:
        points = metrics.recent_metrics(db, clock.end)
        assert len(points) == 61 and points[0]["ts"] == clock.end - 3600
        assert points[-1] == dict(ts=clock.end, cpu=17.5, ram=30, disk=28, swap=0,
                                  net_down_bps=55, net_up_bps=87, online=3, xui_cpu=22,
                                  xui_net_down_bps=53, xui_net_up_bps=89)

    # A new collector must not use a previous process's baseline. 3x-ui can be
    # unavailable without turning CPU into zero or losing the other readings.
    clock.end = clock.now + 120
    metrics._collect(stop, database, config, Mock(side_effect=[OSError(), 0]),
                     Mock(side_effect=[(1, 2, 3), OSError()]))
    with database() as db:
        db.row_factory = sqlite3.Row
        tail = metrics.recent_metrics(db, clock.end)[-3:]
        assert [p["online"] for p in tail] == [3, None, 0]
        assert [p["xui_net_down_bps"] for p in tail] == [53, 2, None]
        assert [p["ts"] for p in tail] == [clock.end - 180, clock.end - 60, clock.end]
        assert tail[1]["cpu"] == 17.5 and tail[1]["net_up_bps"] == 87


def test_missing_swap_and_other_sensor_errors_preserve_independent_readings(monkeypatch):
    clock = SimpleNamespace(now=START)
    stop = SimpleNamespace(is_set=lambda: clock.now > START + 240,
                           wait=lambda seconds: setattr(clock, "now", clock.now + seconds))
    monkeypatch.setattr(metrics, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: clock.now))
    sample = SimpleNamespace(percent=23)
    def net(n):
        return SimpleNamespace(bytes_recv=n * 60, bytes_sent=n * 120)

    monkeypatch.setattr(metrics, "psutil", SimpleNamespace(
        cpu_percent=Mock(side_effect=[0, 5, RuntimeError(), 6, 8]),
        virtual_memory=Mock(side_effect=[sample, OSError(), sample, sample]),
        disk_usage=Mock(side_effect=[sample, OSError(), sample, sample]),
        swap_memory=Mock(side_effect=[RuntimeError("PDH"), sample, sample, sample]),
        net_io_counters=Mock(side_effect=[net(0), net(1), RuntimeError(), net(3), net(4)])))
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(SCHEMA)
        metrics._collect(stop, lambda: db, SimpleNamespace(), lambda: 3, lambda: (5, 6, 7))
        points = metrics.recent_metrics(db, clock.now)
    assert len(points) == 4
    assert points[0]["swap"] is None and points[0]["cpu"] == 5 and points[0]["ram"] == 23
    assert points[1]["swap"] == 23
    assert points[1]["cpu"] is points[1]["disk"] is points[1]["ram"] is None
    assert [p["net_up_bps"] for p in points] == [2, None, None, 2]
    assert all(p["online"] == 3 and p["xui_net_down_bps"] == 6 for p in points)


def test_missing_swap_does_not_break_monitoring_or_live_metrics(tmp_path):
    # Keep the synthetic panel imports, authentication and mocks out of other tests.
    script = """
import sys
from unittest.mock import Mock
sys.path.insert(0, sys.argv[1])
import test_layout_551 as fixture
make_client = fixture.panel_client
def panel_client(web):
    web.psutil.swap_memory = Mock(side_effect=RuntimeError("PDH"))
    web.NET_CACHE.update(ts=web.time.monotonic() - 10, sample=fixture.NS(bytes_recv=0, bytes_sent=0))
    client = make_client(web)
    response = client.get("/api/metrics")
    assert response.status_code == 200
    data = response.json()
    assert data["swap"] is data["swap_used"] is data["swap_total"] is None
    assert data["cpu"] == 18 and data["net_down_bps"] > 0 and data["net_up_bps"] > 0
    return client
fixture.panel_client = panel_client
fixture.PAGES = {"monitoring": "/monitoring"}
_, _, page = next(fixture.pages())
assert 'id="mon-swap" class="value">\u2014</div>' in page.decode()
"""
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script,
                    str(Path(__file__).resolve().parent)], cwd=tmp_path, check=True, timeout=30)


def test_live_network_rates_close_polls_share_sample(tmp_path):
    script = """
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
sys.path.insert(0, sys.argv[1])
from test_panel_settings_551 import load_panel
with patch("psutil.net_io_counters", return_value=NS(bytes_recv=0, bytes_sent=0)):
    web = load_panel("")
now = 0.01
web.time = NS(monotonic=lambda: now)
web.NET_CACHE.update(ts=0)
read = Mock(side_effect=[
    NS(bytes_recv=10_000_000, bytes_sent=20_000_000),
    NS(bytes_recv=11_000_000, bytes_sent=22_000_000),
    NS(bytes_recv=1, bytes_sent=22_000_000),
])
web.psutil = NS(net_io_counters=read)
assert web._live_network_rates() == (None, None)
now = 10
expected = (1_000_000, 2_000_000)
with ThreadPoolExecutor(max_workers=4) as pool:
    assert list(pool.map(lambda _: web._live_network_rates(), range(8))) == [expected] * 8
now = 10.01
assert web._live_network_rates() == expected
assert web.NET_CACHE["ts"] == 10 and read.call_count == 1
now = 11
assert web._live_network_rates() == expected
now = 12
assert web._live_network_rates() == (None, 0)
"""
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script,
                    str(Path(__file__).resolve().parent)], cwd=tmp_path, check=True, timeout=30)


def test_retention_and_reset_counters():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(SCHEMA)
        db.executemany("INSERT INTO metrics(id) VALUES (?)", ((i,) for i in range(1, 5040)))
        metrics._save(db, START, 1, 2, 3, 0, None, 101, -5)
        assert db.execute("SELECT COUNT(*) FROM metrics").fetchone()[0] == 5000
        point, = metrics.recent_metrics(db, START)
        assert point["online"] is point["swap"] is point["net_up_bps"] is None
        assert point["net_down_bps"] == 0
    before = SimpleNamespace(bytes_recv=2500, bytes_sent=0)
    after = SimpleNamespace(bytes_recv=1, bytes_sent=220)
    assert metrics._rates(before, after, 10) == (None, 22)


def test_collector_lifecycle(monkeypatch):
    started, ended = threading.Event(), threading.Event()

    def worker(stop, *_):
        started.set()
        if stop.wait(3):
            ended.set()

    monkeypatch.setattr(metrics, "_collect", worker)
    with metrics.history_collector(None, None, None, None):
        assert started.wait(2)
    assert ended.wait(1)


def test_online_count_uses_cache_or_one_small_request(monkeypatch):
    spec = importlib.util.spec_from_file_location("config", APP / "config.example.py")
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    monkeypatch.setitem(sys.modules, "config", config)
    from services import xui_api as api

    cache = dict(stale=False, ts=START, online={"example"}, online_available=True)
    monkeypatch.setattr(api, "_panel_cache_locked", lambda: cache)
    monkeypatch.setattr(api, "time", SimpleNamespace(time=lambda: START))
    request = Mock(side_effect=[{"obj": ["entry", {"email": "Entry"}]}, {"obj": []},
                                {"obj": None}, OSError()])
    monkeypatch.setattr(api, "request_json_sync", request)
    assert api.online_count_sync() == 1
    request.assert_not_called()
    cache["stale"] = True
    assert api.online_count_sync() == 1
    request.assert_called_once_with("POST", "panel/api/clients/onlines", timeout=3)
    assert api.online_count_sync() == 0
    assert api.online_count_sync() is None
    assert api.online_count_sync() is None

    status = {"cpu": 22.5, "netTraffic": {"sent": 12345, "recv": 23456},
              "netIO": {"up": 81, "down": 22}}
    monkeypatch.setattr(api, "_CONTROL_CACHE", dict(panel=api._panel_key(), ts=START,
                        status=api._normalize_server_status(status)))
    request.reset_mock()
    assert api.chart_status_sync() == (22.5, 22, 81)
    request.assert_not_called()
    api._CONTROL_CACHE["ts"] = 0
    request.side_effect = [{"obj": {"cpu": 0}}]
    assert api.chart_status_sync() == (0, None, None)
    request.assert_called_once_with("GET", "panel/api/server/status", timeout=3)

    # Counter-only versions require two valid observations. Resets, partial
    # counters and unavailable gauges must never be shown as an idle server.
    clock = iter([1.0, 3.0, 6.0])
    monkeypatch.setattr(api, "_SERVER_TRAFFIC_SAMPLE", {})
    monkeypatch.setattr(api.time, "monotonic", lambda: next(clock), raising=False)
    request.side_effect = [
        {"obj": {"netTraffic": {"sent": 10, "recv": 50}}},
        {"obj": {"netTraffic": {"sent": 14, "recv": 70}}},
        {"obj": {"netTraffic": {"sent": 15, "recv": 1}}},
        {"obj": {"netTraffic": {"sent": 15}}},
        {"obj": {**status, "unavailableMetrics": ["cpu", "netIO"]}},
    ]
    assert api.chart_status_sync() == (None, None, None)
    assert api.chart_status_sync() == (None, 10, 2)
    for _ in range(3):
        assert api.chart_status_sync() == (None, None, None)
