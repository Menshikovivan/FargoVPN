"""Verify the map against the real poller and HTML, with all requests intercepted."""
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit

import pytest

from test_atlas_monitor_551 import responses
from test_layout_551 import APP, MEASURE, pages


def test_atlas_map(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def exercise():
    from playwright.sync_api import sync_playwright
    html = next(body for name, _, body in pages() if name == "monitoring")
    data = responses(int(time.time()))
    path = "/api/monitoring/cascades"
    # This endpoint supplies country labels without keys. Use a different order from the map.
    data[path]["nodes"] = [
        dict(label="Германия", rtt_ms=None, reverse=dict(rtt_ms=98)),
        dict(label="Беларусь", rtt_ms=0),
        dict(label="Латвия", rtt_ms=12.4),
    ]
    errors, requests = [], []

    def local(route):
        url = urlsplit(route.request.url)
        assert url.netloc == "testserver"
        if url.path == "/monitoring":
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if url.path.startswith("/static/"):
            asset = (APP / url.path.lstrip("/")).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
        requests.append(url.path)
        return route.fulfill(json=data.get(url.path, {}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = browser.new_page(viewport={"width":320,"height":800}, has_touch=True, service_workers="block")
        page.set_default_timeout(3900)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", local)
        page.clock.install()
        page.goto("https://testserver/monitoring")
        q = page.locator
        card = q("#net-section-2 #fv-atlas-routes")
        buttons = card.locator("[data-fva-pick]:visible")
        assert not card.is_visible()
        q("#net-btn-2").tap()
        card.locator("output").wait_for()
        assert buttons.all_inner_texts() == ["Латвия\n12,4 мс", "Беларусь\n0 мс", "Германия\nНет RTT"]
        assert not card.locator(".fva-note").is_visible()

        def selected(country):
            assert card.locator("[aria-pressed=true]:visible span").all_text_contents() == [country]
            assert card.locator("[data-fva-city].fva-on:visible text").all_text_contents() == [country]
            line = card.locator("[data-fva-line].fva-on:visible")
            assert line.count() == 1
            assert line.get_attribute("data-fva-line") == card.locator(
                "[aria-pressed=true]:visible").get_attribute("data-fva-pick")
            assert card.locator("output").inner_text() == "Москва → " + country

        for width in (320,390,768,1440):
            page.set_viewport_size({"width":width,"height":844})
            layout = page.evaluate(MEASURE)
            assert not any(layout.values()), (width,layout)
            assert all(button.bounding_box()["height"] >= 44 for button in buttons.all())
            assert card.locator("[data-fva-city] text").evaluate_all(
                "labels => labels.every(n => n.getBBox().width <= n.previousElementSibling.getBBox().width - 10)"
            )
            for i,country in enumerate(["Латвия","Беларусь","Германия"]):
                buttons.nth(i).tap()
                selected(country)
            card.locator('[data-fva-city="1"] text').tap()
            selected("Беларусь")
        page.set_viewport_size({"width":390,"height":844})
        q("#net-btn-2").press("ArrowLeft")
        assert q("#mon-history").is_visible() and not card.is_visible()
        q("#net-btn-1").press("ArrowRight")
        selected("Беларусь")
        assert all(requests.count(endpoint) == 1 for endpoint in data), requests

        def update(nodes, state="ok"):
            data[path] = dict(ok=True, state=state, nodes=nodes)
            page.clock.fast_forward(11000)

        # A response while another pane is active must preserve the selection and update its RTT.
        q("#net-btn-0").tap()
        update([dict(label="Рига", rtt_ms=10), dict(label="Беларусь", rtt_ms=43)])
        card.locator('[data-fva-pick="1"] small', has_text="43 мс").wait_for(state="attached")
        q("#net-btn-2").tap()
        selected("Беларусь")
        assert buttons.count() == 2 and requests.count(path) == 2
        update([dict(key="lv", rtt_ms=-1), dict(label="<img src=x>", rtt_ms=5)])
        card.locator(".fva-note").wait_for()
        selected("Латвия")
        assert buttons.count() == 1 and buttons.locator("small").inner_text() == "Нет RTT"
        assert not q("#fv-atlas-routes img, .net-route img").count()
        assert card.locator("[data-fva-city]:visible").count() == 1
        update([dict(label="Германия", rtt_ms=44)], "unavailable")
        card.locator('[data-fva-pick="2"]').wait_for()
        selected("Германия")
        assert buttons.locator("small").inner_text() == "Нет RTT"
        update([dict(label="Латвия"), dict(key="lv"), dict(label="Неизвестный")])
        card.locator(".fva-body").wait_for(state="hidden")
        assert "однозначного" in card.inner_text()
        update([])
        card.locator(".fva-note", has_text="Пока нет").wait_for()
        assert not buttons.count() and requests.count(path) == 6
        update([dict(label="Германия", rtt_ms=17)])
        card.locator("output").wait_for()
        selected("Германия")
        assert buttons.locator("small").inner_text() == "17 мс"
        assert requests.count(path) == 7 and card.count() == 1
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    exercise()
