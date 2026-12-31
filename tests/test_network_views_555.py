"""Synthetic panel measurements only. No broker, host traffic, 3x-ui or real database."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
NOW = 1_800_000_000


@pytest.fixture
def api(monkeypatch):
    spec = importlib.util.spec_from_file_location("config", APP / "config.example.py")
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    monkeypatch.setitem(sys.modules, "config", config)
    from services import xui_api

    monkeypatch.setattr(xui_api, "_SERVER_TRAFFIC_SAMPLE", {})
    monkeypatch.setattr(xui_api, "_panel_key", lambda: "test")
    monkeypatch.setattr(xui_api, "time", SimpleNamespace(time=lambda: NOW))
    return xui_api


def test_counter_baseline_does_not_move_on_rapid_poll(api):
    times = iter((1, 2, 2.125, 3, 3.5, 4))
    api.time.monotonic = lambda: next(times)

    def speeds(tx, rx):
        data = api._normalize_server_status({"netTraffic": {"sent": tx, "recv": rx}})
        return data["net_up_speed"], data["net_down_speed"]

    assert speeds(100, 100) == (None, None)
    assert speeds(200, 200) == (100, 100)
    assert speeds(200, 200) == (100, 100)
    assert speeds(300, 300) == (100, 100)
    assert speeds(50, 350) == (None, 100)
    assert speeds(50, 350) == (0, 0)
    data = api._normalize_server_status({"netTraffic": {"sent": 500, "recv": 1500},
                                         "netIO": {"up": 0, "down": 12},
                                         "unavailableMetrics": ["netDown"]})
    assert data["net_up_speed"] == 0 and data["net_down_speed"] is None


def test_unavailable_counter_cannot_become_a_zero_baseline(api):
    clock = iter(range(4))
    api.time.monotonic = lambda: next(clock)

    def rates(tx, rx, unavailable=()):
        data = api._normalize_server_status({"netTraffic": {"sent": tx, "recv": rx},
                                             "unavailableMetrics": list(unavailable)})
        return data["net_up_speed"], data["net_down_speed"]

    assert rates(8000, 100) == (None, None)
    assert rates(0, 150, ["netUp"]) == (None, 50)
    assert rates(8100, 200) == (None, 50)
    assert rates(8150, 250) == (50, 50)


def test_live_table_and_history_use_the_same_node_samples(api):
    from services import node_performance as nodes

    row = dict(name="de", status="online", enable=True, lastHeartbeat=NOW, netDown=10)
    for extra, expected in [
        ({}, (None, 10)), (dict(netUp=0), (0, 10)),
        (dict(netUp=125000, unavailableMetrics=["network"]), (None, None)),
        (dict(netUp=125000, unavailableMetrics=["netUp"]), (None, 10)),
        (dict(netUp=125000, unavailableMetrics=["netDown"]), (125000, None)),
        (dict(netUp=125000, status="offline"), (None, None)),
        (dict(netUp=125000, lastHeartbeat=NOW-nodes.FRESH-1), (None, None)),
        (dict(netUp=125000, lastHeartbeat=NOW+1), (None, None)),
        (dict(netUp=-1), (None, 10)), (dict(netUp=True), (None, 10)),
        (dict(netUp=float("inf")), (None, 10)), (dict(netUp=float("nan")), (None, 10)),
    ]:
        raw = row | extra
        live = api._normalize_node_summaries([raw])[0]
        history = nodes.normalize_node(raw, NOW)
        for sample in (live, history):
            assert (sample["net_up"], sample["net_down"]) == expected
            assert sample["latency_ms"] is None

    cache = dict(nodes=api._normalize_node_summaries([row]))
    api.time.time = lambda: NOW + nodes.FRESH + 1
    expired = api._copy_control_snapshot(cache)["nodes"][0]
    assert expired["status"] == "stale" and expired["net_down"] is None
    assert "_heartbeat" not in expired and cache["nodes"][0]["net_down"] == 10


def test_resource_graphs(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def exercise():
    from playwright.sync_api import sync_playwright

    def trace(key):
        line = page.locator(f'path[data-metric="{key}"]')
        d = line.get_attribute("d") or ""
        return "".join(cmd for cmd in d if cmd in "ML")

    def open_charts(points, interval):
        page.set_content(f"""
            <script type="application/json" id="atlas-history-seed" data-interval="{interval}"
                    data-now="{NOW}">{json.dumps(points)}</script>
            <div class="server-resources-main"><div class="resource-box network"></div></div>
            <div id="monitor-speed-chart"></div><div id="monitor-chart"></div>
            <div id="mon-speed-scale"></div><div id="mon-xui-speed"></div>
            <div id="mon-xui-error"></div><table><tbody id="mon-xui-nodes"></tbody></table>
        """)
        page.evaluate("""now => {
          window.stamp = t => new Date(1000*(now+t)).toISOString();
          window.polls = new Set();
          window.setTimeout = (fn, delay) => { if (delay === 10000) polls.add(fn); return fn; };
          window.clearTimeout = fn => polls.delete(fn);
          window.advance = async (delta, error = 0) => {
            window.delta = delta; window.err = error;
            if (polls.size !== 1) throw Error('Expected one polling timer');
            const [next] = polls;
            polls.clear(); await next();
          };
          window.fetch = async path => {
            if (path.endsWith('xui-telemetry')) {
              if (window.err === -1) throw new DOMException('timeout', 'AbortError');
              if (window.err) return {ok:false, status:err};
              return {ok:true, json:async () => ({
                sampled_at:stamp(window.delta ?? -40), response_at:stamp(0), cache_seconds:45,
                status:{net_up_speed:0, net_down_speed:420, cpu:4},
                nodes:[{status:'online', net_up:0, net_down:null}]
              })};
            }
            return {ok:true,json:async()=>({cpu:10, sampled_at:stamp(0)})};
          };
        }""", NOW)
        for script in ("atlas-dashboard.js", "monitoring.js"):
            page.add_script_tag(content=(APP / "static" / script).read_text(encoding="utf-8"))

    def sample(offset, tx, rx=17):
        return dict(ts=NOW-offset, net_up_bps=tx, net_down_bps=rx,
                    xui_net_up_bps=tx, xui_net_down_bps=rx)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        errors = []
        for interval, zone in [(60, "UTC"), (15, "Asia/Yekaterinburg"), (60, "Asia/Tokyo")]:
            page = browser.new_page(offline=True, service_workers="block", timezone_id=zone)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(3000)
            open_charts([sample(2*interval, 0), sample(0, 20)], interval)
            for key in ("net_up_bps", "xui_net_up_bps"):
                assert trace(key) == "MM"
            page.close()
        page = browser.new_page(offline=True, service_workers="block")
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(3000)
        open_charts([sample(120, 0), sample(60, None, 10**9), sample(0, 20)], 60)
        for prefix in ("", "xui_"):
            assert trace(prefix + "net_up_bps") == "MM"
            assert trace(prefix + "net_down_bps") == "MLL"
        chart = page.locator("#monitor-speed-chart")
        scale = page.locator("#mon-speed-scale")
        chart.press("Home")
        assert "17 Б/с" in scale.inner_text()
        chart.press("ArrowRight")
        assert "МБ/с" in scale.inner_text() and "—" in scale.inner_text()
        chart.press("End")
        assert "20 Б/с" in scale.inner_text()
        page.close()

        page = browser.new_page(offline=True, service_workers="block")
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(3000)
        open_charts([], 60)
        for _ in range(3):
            page.evaluate("advance(-40)")
        assert trace("xui_net_up_bps") == "M"
        assert "40 с назад" in page.locator("#mon-speed-scale").inner_text()
        assert page.locator("#mon-xui-nodes td").all_inner_texts()[4:6] == ["—", "0 Б/с"]
        page.evaluate("advance(-10)")
        assert trace("xui_net_up_bps") == "ML"
        for code in (500, -1):
            page.evaluate("code => advance(0,code)", code)
            assert page.locator("#mon-xui-speed").inner_text() == "—"
            assert "Нет свежего замера" in page.locator("#mon-speed-scale").inner_text()
        page.evaluate("advance(0)")
        assert trace("xui_net_up_bps") == "MLM"
        for delta in (-90, 7200):
            page.evaluate("delta => advance(delta)", delta)
            assert trace("xui_net_up_bps") == "MLM"
            assert page.locator("#mon-xui-speed").inner_text() == "—"
        page.evaluate("""async () => {
          window.dispatchEvent(new Event('pagehide'));
          if (polls.size) throw Error('Polling in background');
          window.dispatchEvent(new Event('pageshow'));
          window.dispatchEvent(new Event('pageshow'));
        }""")
        assert page.evaluate("polls.size") == 1
        assert not errors
        browser.close()


if __name__ == "__main__":
    exercise()
