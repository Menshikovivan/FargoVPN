"""Isolated test of the dashboard graph against the resource section of the real page."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
STATIC = APP / "static"


def render(seed):
    source = (APP / "webapp.py").read_text(encoding="utf-8")
    marker = '<div class="card dash-card server-resources-main">'
    body = source[source.index(marker):source.index('<div class="card dash-card system-card">')]
    body = body.format(cpu=12, ram=36, disk=49).replace('href="/monitoring"', 'href="/own/monitoring"')
    return (
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        '<meta name="fargovpn-sw-scope" content="/own/"><body class="panel-page">'
        '<main><div class="panel-matrix">' + body + '</div></main>'
        '<script id="atlas-history-seed" type="application/json" data-interval="15">'
        + json.dumps(seed) + '</script></body>'
    )


def test_dashboard_network_and_resource_history():
    playwright = pytest.importorskip("playwright.sync_api")
    now = int(time.time()) - 25
    def point(ts, **kwargs):
        return dict({"ts": ts, "cpu": 12, "ram": 36, "disk": 49,
                     "net_down_bps": 1048576, "net_up_bps": 512}, **kwargs)

    seed = [
        point(now - 3700), point(now - 75), point(now - 60, cpu=None, net_down_bps=None),
        point(now - 45, disk=50), point(now - 15), point(now, net_up_bps=0),
    ]
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM"))
        page = browser.new_page(viewport={"width":390, "height":844}, offline=True,
                                service_workers="block", timezone_id="UTC")
        errors, requests = [], []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("request", lambda req: requests.append(req.url))

        def load(rows):
            page.set_content(render(rows))
            for name in ("panel", "console-grid", "console-mobile", "atlas"):
                page.add_style_tag(content=(STATIC / f"{name}.css").read_text(encoding="utf-8"))
            page.add_script_tag(content=(STATIC / "atlas-dashboard.js").read_text(encoding="utf-8"))

        def live(ts, **kwargs):
            payload = None
            if ts:
                payload = point(ts, sampled_at=datetime.fromtimestamp(ts, timezone.utc).isoformat(), **kwargs)
                del payload["ts"]
            page.evaluate("d => document.dispatchEvent(new CustomEvent('fv:dashboard', {detail:d}))", payload)

        def path(name):
            return page.locator(f'path[data-metric="{name}"]').get_attribute("d")

        load(seed)
        chart = page.locator("#dashboard-traffic")
        assert chart.get_attribute("aria-valuemax") == "4"
        assert "Отдача 0 Б/с" in chart.get_attribute("aria-valuetext")
        assert page.locator(".fv-spark svg").count() == 3
        assert not page.locator(".resource-bar:visible").count()
        assert path("net_down_bps").count("M") == path("cpu").count("M") == 3
        assert path("net_up_bps").count("M") == path("disk").count("M") == 2
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        chart.press("Home")
        assert "Приём 1 МБ/с" in chart.inner_text()
        assert "Отдача 512 Б/с" in chart.inner_text()
        chart.press("ArrowRight")
        assert "Приём нет замера" in chart.inner_text()
        live(now + 3)
        assert chart.get_attribute("aria-valuenow") == "1"
        live(None)
        live(now + 6, net_up_bps=None)
        assert path("net_down_bps").count("M") == 4
        live(now + 15)
        assert path("net_down_bps").count("M") == 5
        chart.press("End")
        assert chart.get_attribute("aria-valuenow") == "7"
        live(now + 15)
        live(now + 10)
        assert chart.get_attribute("aria-valuemax") == "7"
        page.set_viewport_size({"width":1440, "height":768})
        chart.hover(position={"x": 1, "y": 45})
        assert chart.get_attribute("aria-valuenow") == "0"
        assert page.locator(".readout").is_visible()
        assert page.locator(".server-resources-main a").get_attribute("href") == "/own/monitoring"

        page.reload()
        load([])
        assert page.locator(".resource-bar:visible").count() == 3
        assert not chart.locator("svg").count()
        assert "два замера" in chart.inner_text()
        live(now, cpu=110, ram=-1, net_up_bps=None)
        assert not chart.locator("svg").count()
        live(now + 3)
        assert chart.get_attribute("role") == "slider"
        assert page.locator(".fv-spark svg").count() == 1
        assert "NaN" not in chart.inner_html()
        assert not errors and not requests
        browser.close()
