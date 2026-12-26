"""Run the real prefixed panel in a browser with intercepted delivery and feeds."""
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from test_panel_settings_551 import APP, PREFIX, load_panel, panel_client


def test_atlas_chat(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def check_chat():
    from playwright.sync_api import sync_playwright

    web = load_panel(PREFIX)
    web.update_banner = lambda: ""
    users = [dict(tg_id=i, username=f"reader_{i}", incoming_events=2, outgoing_events=1, last_event_id=41)
             for i in range(10, 25)]
    events = [dict(id=41, tg_id=10, text="Проверка", direction="in", message_kind="message",
                   created_at="2026-12-15 17:10:00", event_type="telegram_message", delivery_status="received")]
    reads, posts, errors = [], [], []
    web.user_events.conversation_users = lambda **kw: users
    web.user_events.count_events = lambda **kw: len(events)
    web.user_events.all_events = lambda **kw: events
    web.user_events.mark_messages_read = lambda user, **kw: reads.append(user)
    client = panel_client(web)
    root = "https://testserver" + PREFIX + "/messages"
    listing = client.get(PREFIX + "/messages")
    assert listing.status_code == 200 and not reads
    thread = client.get(PREFIX + "/messages?tg_id=10")
    assert thread.status_code == 200 and reads == [10]

    def local(route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path.removeprefix(PREFIX)
        if path == "/messages":
            doc = thread if "tg_id" in parse_qs(url.query) else listing
            return route.fulfill(content_type="text/html; charset=utf-8", body=doc.content)
        if path.startswith("/static/"):
            asset = (APP / path.lstrip("/")).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
            return route.abort()
        if req.method == "POST":
            posts.append((url.path, req.headers.get("x-csrf-token")))
            if path == "/users/10/message" and posts.count(posts[-1]) == 1:
                return route.fulfill(status=503, json={"detail": "Повторите отправку"})
        return route.fulfill(json={"ok": True, "data": {"ok": True}, "events": [],
                                   "dialogs": [], "unread": {"items": []}})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
        page.set_default_timeout(4000)
        page.route("**/*", local)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(root)
        # Wait for the first selected-feed callback, which must not mark the hidden thread read.
        with page.expect_response("**/api/panel/messages/chat-feed?*"):
            page.locator("#messages-dialog-filter").fill("reader_10")
        page.locator(".message-user-row:visible").first.wait_for()
        assert page.locator(".message-user-row:visible").count() == 1
        assert not page.locator(".messages-history").is_visible() and not posts
        page.locator(".message-user-row:visible .message-user-open").click()
        back = page.locator(".atlas-chat-back")
        assert back.inner_text() == "К диалогам · 15" and back.get_attribute("href") == root
        assert not page.locator(".messages-users").is_visible()
        assert page.locator(".chat-head a[href$='/users/id/10']").is_visible()
        assert page.locator(".chat-head a[href^='https://t.me/']").is_visible()
        assert page.evaluate("document.documentElement.scrollHeight <= innerHeight")
        page.locator(".atlas-chat-tools summary").click()
        page.locator("[name=q]").fill("найти")
        page.locator("[name=direction]").select_option("in")
        page.locator("[name=message_kind]").select_option("message")
        page.locator("[name=per_page]").select_option("25")
        page.locator(".messages-toolbar button").click()
        assert page.url.startswith(root + "?")
        assert parse_qs(urlsplit(page.url).query) == {
            "tg_id": ["10"], "q": ["найти"], "direction": ["in"], "message_kind": ["message"], "per_page": ["25"]}
        page.locator("#messages-compose-text").fill("Ответ")
        page.locator(".chat-attachment input").set_input_files(
            {"name": "sample.png", "mimeType": "image/png", "buffer": b"local fixture"})
        page.locator("#messages-compose-send").click()
        page.locator("#messages-compose-retry").wait_for()
        assert page.locator("#messages-compose-text").input_value() == "Ответ"
        assert page.locator(".chat-attachment span").inner_text() == "sample.png"
        page.locator("#messages-compose-retry").click()
        page.wait_for_function("document.querySelector('#messages-compose-text').value === ''")
        assert "sample.png" not in page.locator(".chat-attachment span").inner_text()
        assert [p for p in posts if p[0].endswith("/message")] == [(PREFIX + "/users/10/message", "fixture")] * 2
        back.click()
        page.locator("#messages-dialog-filter").wait_for()
        page.set_viewport_size({"width": 1440, "height": 768})
        page.locator("#messages-compose-send").wait_for()
        assert page.evaluate("""() => {
            const bounds = selector => document.querySelector(selector).getBoundingClientRect();
            const users = bounds('.messages-users'), chat = bounds('.messages-history');
            return users.top === chat.top && users.bottom === chat.bottom && chat.bottom <= innerHeight &&
                bounds('#messages-compose-send').bottom <= innerHeight && chat.height > 400;
        }""")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    check_chat()
