"""The dashboard must receive messages on its existing unread poll without navigation."""
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "app" / "static" / "panel.js"


def test_first_message_counters_and_recovery_without_reload():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    html = """<meta name="fargovpn-sw-scope" content="/ops/">
      <body class="panel-page"><strong data-dashboard-messages-today>0</strong>
      <span data-dashboard-unread>0</span><span data-unread-total hidden></span>
      <div data-dashboard-messages><div class="empty-mini">Новых сообщений пока нет.</div></div>
      <script src="/ops/static/panel.js"></script></body>"""
    status = 200
    snapshot = {"total": 0, "overview": {"today": 0, "items": []}}
    polls = []
    navigations = []
    url = "https://panel.example.test/ops/"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("FARGOVPN_CHROMIUM") or pw.chromium.executable_path)
        page = browser.new_page()
        def serve(route):
            request_url = urlsplit(route.request.url)
            if request_url.path == "/ops/":
                navigations.append(route.request.url)
                return route.fulfill(content_type="text/html; charset=utf-8", body=html)
            if request_url.path == "/ops/static/panel.js":
                return route.fulfill(path=SCRIPT)
            if request_url.path == "/ops/api/panel/messages/unread":
                polls.append(request_url.query)
                return route.fulfill(status=status, json=snapshot)
            return route.fulfill(json={"total": 0})
        page.route("**/*", serve)
        page.clock.install()
        page.goto(url)
        assert page.locator(".empty-mini").count() == 1
        snapshot["overview"] = {"today": 2, "items": [{
            "id": 8, "tg_id": 321, "name": "Demo", "preview": "<em>Привет</em>",
            "initials": "D", "time": "14:01",
        }]}
        snapshot["total"] = 1
        page.clock.fast_forward(16000)
        page.locator(".dash-message").wait_for()
        assert page.locator(".dash-message").get_attribute("href") == "/ops/messages?tg_id=321"
        assert page.locator(".dash-message small").inner_text() == "<em>Привет</em>"
        assert page.locator(".dash-message em").count() == 0
        assert page.locator("[data-dashboard-messages-today]").inner_text() == "2"
        assert page.locator("[data-dashboard-unread]").inner_text() == "1"
        assert page.locator("[data-unread-total]").is_visible()
        status = 503
        with page.expect_response(lambda r: "/messages/unread" in r.url and r.status == 503):
            page.clock.fast_forward(16000)
        assert page.locator(".dash-message").count() == 1
        status = 200
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', {configurable:true, value:true});
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        before = len(polls)
        page.clock.fast_forward(31000)
        assert len(polls) == before
        snapshot["total"] = 0
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', {configurable:true, value:false});
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_function("document.querySelector('[data-dashboard-unread]').textContent==='0'")
        assert page.locator("[data-unread-total]").is_hidden()
        assert all(q == "overview=true" for q in polls)
        assert navigations == [url]
        browser.close()
