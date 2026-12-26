"""The first paint uses the server clock, stored network series and exit labels."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

import pytest

from test_atlas_monitor_551 import responses
from test_layout_551 import APP, WIDTHS, pages


def test_stored_history_and_country_labels(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def exercise():
    from playwright.sync_api import sync_playwright

    # The browser clock is years ahead. The server has one gap in sampling.
    now = 1700000000
    points = [
        dict(ts=now-delta, cpu=cpu, ram=32, disk=11, swap=0, online=132,
             net_down_bps=763212, net_up_bps=1200, xui_cpu=20,
             xui_net_down_bps=33, xui_net_up_bps=2200)
        for delta, cpu in [(3700, 5), (1200, 3), (1140, 4), (120, 10), (60, 12)]
    ]
    documents = {}
    for name, path, body in pages():
        if name in {"overview", "monitoring"}:
            page = re.sub(r'data-now="\d+"', f'data-now="{now}"', body.decode())
            documents[path] = re.sub(r'(id="atlas-history-seed"[^>]*>).*?(</script>)',
                                     lambda m: m[1]+json.dumps(points)+m[2], page)
    data = responses(now)
    cascades = data["/api/monitoring/cascades"]
    cascades["nodes"] = [
        dict(label="Рига", rtt_ms=17), dict(label="Минск", rtt_ms=25),
        dict(label="Берлин", rtt_ms=38), dict(key="x-test", label="Мой узел", rtt_ms=0)
    ]
    errors = []

    def local(route):
        url = urlsplit(route.request.url)
        assert url.netloc == "testserver"
        if url.path in documents:
            return route.fulfill(content_type="text/html; charset=utf-8", body=documents[url.path])
        if url.path.startswith("/static/"):
            asset = (APP / url.path.lstrip("/")).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
        return route.fulfill(json=data.get(url.path, {}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = browser.new_page(service_workers="block")
        page.set_default_timeout(3900)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", local)
        q = page.locator
        page.goto("https://testserver/")
        q("#dashboard-traffic svg").wait_for()
        assert q("#dashboard-traffic").get_attribute("aria-valuemax") == "3"
        assert q(".fv-spark svg").count() == 3
        page.goto("https://testserver/monitoring")
        q(".net-route").first.wait_for()
        assert q(".fv-health .fv-spark svg").count() == 7
        assert "132" in q(".fv-health .fv-spark").nth(4).get_attribute("title")
        assert "%" not in q(".fv-health .fv-spark").nth(4).get_attribute("title")
        assert q(".net-name span").all_text_contents() == ["Латвия", "Беларусь", "Германия", "Мой узел"]
        assert q(".net-advice").inner_text() == "Рекомендуем · Латвия"
        assert q(".net-more h3").first.text_content() == "Латвия · Москва / выход"
        for width in WIDTHS:
            page.set_viewport_size({"width":width,"height":844})
            split = q(".net-name span").evaluate_all("""names => names.slice(0,3).filter(n =>
                n.offsetHeight > 1.5 * parseFloat(getComputedStyle(n).lineHeight)).map(n=>n.textContent)""")
            assert not split, (width, split)
        q("#net-btn-3").click()
        q("#monitor-chart svg").wait_for()
        for field in ("cpu", "xui_cpu", "xui_net_down_bps", "xui_net_up_bps"):
            path = q(f'.sys-chart [data-metric="{field}"]').get_attribute("d")
            assert "NaN" not in path and path.count("M") == 2, (field, path)
        assert q('.sys-chart [data-metric="cpu"]').get_attribute("d") != q(
            '.sys-chart [data-metric="xui_cpu"]').get_attribute("d")
        q(".sys-tools button").last.click()
        q("#monitor-speed-chart svg").wait_for()
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    exercise()
