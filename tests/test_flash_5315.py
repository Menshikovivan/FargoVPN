"""Protect the one-time warning when the admin saves a profile via fetch."""
import os
from pathlib import Path

import pytest


def test_panel_follows_one_local_redirect_and_keeps_warning():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    script = (Path(__file__).resolve().parents[1] / "app/static/panel.js").read_text("utf-8")
    calls = []

    def respond(route):
        req = route.request
        url = req.url
        if url.endswith("/panel/start"):
            route.fulfill(content_type="text/html", body=(
                '<meta name="fargovpn-csrf-token" content="fixture">'
                '<form method="post" action="/panel/save"><button>Save</button></form>'
                '<script src="/panel/panel.js"></script>'))
        elif url.endswith("/panel/panel.js"):
            route.fulfill(content_type="application/javascript", body=script)
        elif url.endswith("/panel/save"):
            calls.append((req.method, req.headers.get("x-csrf-token"), req.headers.get("x-fargo-navigate")))
            route.fulfill(status=200, headers={"X-Fargo-Location": "/panel/users?page=2"}, body="")
        elif url.endswith("/panel/users?page=2"):
            calls.append(req.method)
            route.fulfill(content_type="text/html", body='<div class="toast warn-toast">Check status</div>')
        else:
            route.fulfill(content_type="application/json", body="{}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("FARGOVPN_CHROMIUM", "/usr/bin/chromium"))
        page = browser.new_page()
        page.route("**/*", respond)
        page.goto("https://example.invalid/panel/start")
        page.locator("button").click(timeout=5000)
        page.locator(".warn-toast").wait_for(timeout=5000)
        assert page.url == "https://example.invalid/panel/users?page=2"
        assert calls == [("POST", "fixture", "1"), "GET"]
        browser.close()
