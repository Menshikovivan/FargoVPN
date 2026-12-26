"""Real monitoring DOM and poller, with intercepted requests and no running server."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

import pytest

from test_layout_551 import APP, CONTROL, MEASURE, METRICS, pages


def test_atlas_monitor(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def responses(now):
    tcp = dict(connections=5, sampled=3, rtt_ms=32, segments=305, retransmits=1)
    reverse = dict(tcp, rtt_ms=38, measured_at=now, interval_s=9)
    speed = dict(key="lv", label="Латвия", to_exit_mbps=156, to_moscow_mbps=82)
    node = dict(key="lv", label="Латвия", cpu_pct=5, mem_pct=34, utilization_pct=15,
                net_up=750000, net_down=250000, samples=60, stability_pct=95, eligible=True,
                ts=now, status="online", history=[])
    return {
        "/api/metrics": dict(METRICS, net_down_bps=128849018, net_up_bps=53687091),
        "/api/xui-telemetry": CONTROL,
        "/api/online-metrics": {"count": 4},
        "/api/monitoring/cascades": dict(
            ok=True, state="ok", interval_s=10, measured_at=now,
            nodes=[dict(tcp, label="Латвия", reverse=reverse), dict(tcp, label="<img src=x>")],
            speed=dict(state="ok", measured_at=now, nodes=[speed]),
            node_performance=dict(nodes=[node], recommendation=dict(key="lv", reason="Стабилен.")),
        ),
        "/api/monitoring/history": dict(
            hours=24, interval_seconds=300, generated_at=now, disk=[],
            speed=[dict(measured_at=now-3600, nodes=[dict(speed, to_exit_mbps=84)]),
                   dict(measured_at=now, nodes=[speed])],
        ),
        "/api/monitoring/routing": dict(state="ok", current="2026.01.01", published="2026.01.01",
                                        last=now-60, next=now+3600, checked=now),
    }


def exercise():
    from playwright.sync_api import sync_playwright
    now = int(time.time()) - 2
    data = responses(now)
    html = next(body for name, _, body in pages() if name == "monitoring").decode()
    seed = [dict(ts=now-delta, cpu=cpu, ram=32, disk=11, net_down_bps=7654321, net_up_bps=123456)
            for delta, cpu in [(1200, 3), (1140, 4), (120, 10), (60, 12)]]
    html = re.sub(r'(id="atlas-history-seed"[^>]*>).*?(</script>)',
                  lambda m: m[1]+json.dumps(seed)+m[2], html)
    requests, errors = [], []

    def local(route):
        path = urlsplit(route.request.url).path
        if path == "/monitoring":
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if path.startswith("/static/"):
            asset = (APP / path.lstrip("/")).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
        if path in data:
            requests.append(path)
            return route.fulfill(json=data[path])
        return route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
        page.set_default_timeout(4500)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", local)
        page.clock.install()
        page.goto("https://testserver/monitoring")
        q = page.locator
        q(".net-route .net-wave svg").first.wait_for()
        assert q(".net-tab").count() == 4
        assert q(".net-route").count() == 2  # TCP labels, speed and load keys coalesce.
        assert not q(".net-route img").count()
        assert q(".net-name").last.inner_text() == "<img src=x>"
        assert q(".fv-health .metric").count() == 7
        assert q(".fv-health .fv-spark svg").count() == 5
        assert q(".fv-health .fv-spark path").first.get_attribute("d").count("M") == 2
        assert all(requests.count(path) == 1 for path in data), requests
        for width in (320, 390, 768, 1440):
            page.set_viewport_size({"width":width,"height":900})
            layout = page.evaluate(MEASURE)
            assert not any(layout.values()), (width, layout)
        first = q(".net-route").first
        first.locator("summary").click()
        assert "38 мс" in first.inner_text() and "6 Мбит/с" in first.inner_text()
        assert "Стабилен." in q(".net-notes").text_content()
        page.clock.fast_forward(11000)
        q(".fv-health .fv-spark svg").nth(6).wait_for()
        assert first.evaluate("el=>el.open")
        q(".net-history-link").click()
        assert q("#mon-history").is_visible()
        q("#net-btn-1").press("ArrowRight")
        assert q("#net-btn-2").get_attribute("aria-selected") == "true"
        q("#net-btn-2").press("End")
        assert q(".sys-health").is_visible()
        q(".sys-route summary").click()
        assert q(".sys-route").inner_text().count("2026.01.01") == 1
        q(".sys-tools button").last.click()
        q("#monitor-speed-chart svg").wait_for()
        assert not q("#monitor-chart").is_visible()
        for selector in (".mon-processes", "#mon-xui-nodes-card"):
            q(selector + " summary").click()
            assert q(selector + " table").is_visible()
        data["/api/monitoring/cascades"] = dict(
            ok=True, state="unavailable", nodes=[],
            speed=dict(state="stale", measured_at=now-7200, nodes=[dict(label="Латвия", to_exit_mbps=999)]))
        data["/api/metrics"] = {"cpu": None, "ram": 0}
        data["/api/online-metrics"] = {"stale": True, "count": 3}
        data["/api/xui-telemetry"] = {"status": {}, "nodes": []}
        q("#net-btn-0").click()
        page.clock.fast_forward(11000)
        q(".net-route").first.wait_for(state="detached")
        page.wait_for_function("document.querySelector('#mon-online').textContent === '—'")
        assert "999" not in q("#net-section-0").inner_text()
        assert "часа" in q(".net-alert").inner_text()
        assert q("#mon-cpu").text_content() == "—"
        assert q("#mon-ram").text_content() == "0%"
        assert q("#mon-bytes-in").text_content() == "—"
        q("#net-btn-3").click()
        assert q("#mon-xui-tcp").text_content() == "—"
        assert not q("#monitor-speed-chart").is_visible()
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    exercise()
