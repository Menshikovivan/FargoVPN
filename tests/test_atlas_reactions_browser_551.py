"""Verify the prefixed messages page with a local journal and no Telegram traffic."""
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from test_panel_settings_551 import APP, PREFIX, load_panel, panel_client


def test_atlas_reactions_browser(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def open_menu(page, event_id, selected=""):
    trigger = page.locator(f'[data-event-id="{event_id}"] .fv-react-toggle')
    trigger.scroll_into_view_if_needed()
    trigger.click()
    menu = page.locator("#fv-react-menu")
    menu.wait_for()
    assert trigger.get_attribute("aria-expanded") == "true"
    assert menu.get_by_text("От имени бота").is_visible()
    assert menu.locator("button:visible").count() == (9 if selected else 8)
    heart = menu.locator('[data-value="❤"]')
    assert heart.text_content() == "❤️"
    assert menu.locator('button[data-value="👏"]').evaluate(
        "b => getComputedStyle(b).backgroundColor") == "rgba(0, 0, 0, 0)"
    if selected:
        assert menu.locator('[aria-pressed="true"]').get_attribute("data-value") == selected
    assert menu.evaluate("""menu => {
        const rect = menu.getBoundingClientRect();
        if (rect.left < 0 || rect.top < 0 || rect.right > innerWidth || rect.bottom > innerHeight ||
            menu.scrollWidth > menu.clientWidth || menu.scrollHeight > menu.clientHeight) return false;
        return [...menu.querySelectorAll('button:not([hidden])')].every(button => {
            const b = button.getBoundingClientRect();
            const top = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
            return b.top >= rect.top && b.left >= rect.left && b.bottom <= rect.bottom &&
                b.right <= rect.right && b.height >= 44 && button.contains(top);
        });
    }""")
    return menu


def check_browser():
    from playwright.sync_api import sync_playwright

    web = load_panel(PREFIX)
    web.update_banner = lambda: ""
    web._current_identity_fields = lambda uid: {"display_username": "reader"}
    web.user_events.conversation_users = lambda **kw: [
        dict(tg_id=42, username="reader", incoming_events=4, outgoing_events=1, last_event_id=9)]
    web.user_events.mark_messages_read = lambda *a, **kw: None
    incoming = dict(tg_id=42, text="Проверка", direction="in", message_kind="message",
                    event_type="telegram_message", telegram_message_id=88, telegram_chat_id=42,
                    delivery_status="received", created_at="2026-12-15 17:10:00", success=True)
    events = [
        dict(incoming, id=9), dict(incoming, id=8),
        dict(incoming, id=7, event_type="telegram_callback"),
        dict(incoming, id=6, telegram_chat_id=None),
        dict(incoming, id=5, direction="system", message_kind="service"),
        dict(incoming, id=4, direction="out"),
    ]
    web.user_events.all_events = lambda **kw: events
    web.user_events.count_events = lambda **kw: len(events)
    web.user_events.recent_events = lambda *a, **kw: [
        events[0], dict(incoming, id=10, telegram_message_id=89, text="Из опроса")]
    client = panel_client(web)
    document = client.get(PREFIX + "/messages?tg_id=42")
    feed = client.get(PREFIX + "/api/panel/messages/chat-feed?tg_id=42&after_id=9")
    assert document.status_code == feed.status_code == 200
    posts, errors = [], []

    def local(route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path.removeprefix(PREFIX)
        if path == "/messages":
            return route.fulfill(content_type="text/html; charset=utf-8", body=document.content)
        if path.startswith("/static/"):
            asset = (APP / path.lstrip("/")).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
            return route.abort()
        if path.endswith("/reaction"):
            data = parse_qs(req.post_data or "", keep_blank_values=True)
            posts.append((req.method, url.path, req.headers.get("x-csrf-token"), data))
            if data == {"emoji": ["🤔"]}:
                return route.fulfill(status=502, json={"detail": "Telegram не принял реакцию."})
            return route.fulfill(json={"ok": True, "reaction": data["emoji"][0]})
        if path == "/api/panel/messages/chat-feed":
            return route.fulfill(json=feed.json())
        return route.fulfill(json={"ok": True, "dialogs": [], "unread": {"items": []}})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        for width, height in ((320, 640), (1440, 768)):
            page = browser.new_page(viewport={"width": width, "height": height}, service_workers="block",
                                    is_mobile=width == 320, has_touch=width == 320)
            page.set_default_timeout(4000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/*", local)
            page.goto("https://testserver" + PREFIX + "/messages?tg_id=42")
            page.locator('[data-event-id="10"] .fv-react-toggle').wait_for()
            ids = page.locator(".fv-react-toggle").evaluate_all(
                "buttons => buttons.map(b => b.closest('[data-event-id]').dataset.eventId)")
            assert ids == ["8", "9", "10"], ids
            copies = page.locator('[data-reaction-group="88"] .fv-react-toggle')
            assert copies.count() == 2 and copies.locator("svg").count() == 2
            assert copies.first.evaluate(
                "b => getComputedStyle(b).backgroundColor") == "rgba(0, 0, 0, 0)"
            if width == 320:
                open_menu(page, 9).get_by_role("button", name="Огонь").click()
                page.locator('[data-event-id="9"][data-bot-reaction="🔥"]').wait_for()
                assert copies.all_inner_texts() == ["🔥", "🔥"]
                open_menu(page, 8, "🔥").get_by_role("button", name="Сердце").click()
                page.locator('[data-event-id="8"][data-bot-reaction="❤"]').wait_for()
                assert copies.all_inner_texts() == ["❤", "❤"]
                open_menu(page, 9, "❤").get_by_role("button", name="Думаю").click()
                page.get_by_text("Telegram не принял реакцию.").wait_for()
                assert copies.all_inner_texts() == ["❤", "❤"]
                open_menu(page, 8, "❤").get_by_role("button", name="Убрать реакцию").click()
                page.locator('[data-event-id="8"][data-bot-reaction=""]').wait_for()
                assert copies.locator("svg").count() == 2
            else:
                open_menu(page, 10).get_by_role("button", name="Спасибо").click()
                page.locator('[data-event-id="10"][data-bot-reaction="🙏"]').wait_for()
                assert copies.locator("svg").count() == 2
                open_menu(page, 10, "🙏")
                page.keyboard.press("Escape")
                assert not page.locator("#fv-react-menu").is_visible()
            page.close()
        browser.close()
    assert not errors, errors
    assert posts == [
        ("POST", PREFIX + f"/api/users/42/events/{event_id}/reaction", "fixture", {"emoji": [emoji]})
        for event_id, emoji in ((9, "🔥"), (8, "❤"), (9, "🤔"), (8, ""), (10, "🙏"))]


if __name__ == "__main__":
    check_browser()
