"""Exercise the actual panel on a synthetic installation, isolated from other tests."""
import base64
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import types
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
PREFIX = "/qa-panel"


@pytest.mark.parametrize("case", ["github", "cabinet", "cabinet_prefix", "notifications"])
def test_panel_settings(tmp_path, case):
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), case], cwd=tmp_path,
        env={**os.environ, "PYTHONUTF8": "1"}, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def load_panel(prefix):
    sys.path.insert(0, str(APP))
    if os.name == "nt":
        lock = sys.modules["fcntl"] = types.ModuleType("fcntl")
        lock.LOCK_EX, lock.LOCK_UN, lock.LOCK_SH, lock.LOCK_NB = 2, 8, 1, 4
        lock.flock = lambda *args: None
    sys.modules["psycopg"] = types.ModuleType("psycopg")
    spec = importlib.util.spec_from_file_location("config", APP / "config.example.py")
    config = sys.modules["config"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    config.WEB_PUBLIC_PREFIX = prefix
    config.WEB_SECRET_KEY = "local-http-test-only"
    config.BOT_USERNAME = "demo_bot"
    config.BOT_TOKEN = ""
    config.ADMIN_IDS = [11]
    config.DB_PATH = str(Path.cwd() / "unused.db")
    config.UPDATE_DIR = str(Path.cwd() / "updates")
    config.__file__ = str(Path.cwd() / "config.py")
    with patch("logging.FileHandler", lambda *a, **k: logging.NullHandler()):
        import webapp as web
    web.schedule_restart = web.audit = web.auth_security.prune = web.user_events.prune_events = lambda *a, **k: None
    web.inbound_selection_status_sync = lambda **k: {"ok": True, "items": []}
    web.user_events.unread_messages_summary = lambda **k: {"total": 0}
    web.payment_attention_count = lambda: 0
    web.update_manager.cached_update_info = lambda: {}
    web.update_manager.is_publisher_username = lambda name: name == "publisher"
    web.save_config_values = lambda values: None
    return web


def panel_client(web, username="admin"):
    from fastapi.testclient import TestClient
    from itsdangerous import TimestampSigner
    web.config.WEB_USERNAME = username
    session = dict(auth=True, auth_version=web.auth_credentials_version(), user=username, csrf_token="fixture")
    cookie = TimestampSigner(web.config.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode()))
    client = TestClient(web.app, base_url="https://testserver", follow_redirects=False)
    client.cookies.set("session", cookie.decode())
    return client


def github(web):
    writes = []
    web.save_config_values = writes.append
    url = PREFIX + "/settings"
    for publisher in (False, True):
        for token in ("", "existing-token-for-unit-tests"):
            config = web.config
            config.GITHUB_REPOSITORY_OWNER = "old-owner"
            config.GITHUB_API_TOKEN = token
            config.GITHUB_RELEASE_DRAFT = False
            config.UPDATE_CHECK_INTERVAL = 60
            client = panel_client(web, "publisher" if publisher else "admin")
            page = client.get(url)
            assert page.status_code == 200 and "GitHub Setup" not in page.text
            assert ('name="github_api_token"' in page.text) == publisher
            assert ('name="github_repository_owner"' in page.text) == publisher
            assert not token or token not in page.text
            data = dict(csrf_token="fixture", service_name="DemoVPN", web_username=config.WEB_USERNAME,
                        admin_ids="11", settings_tab="updates", reminder_days="7,3,1,0",
                        github_repository_owner="new-owner", github_release_draft="1",
                        github_api_token="replacement-token-for-unit-tests", update_check_interval="180")
            writes.clear()
            if not publisher:
                denied = client.post(PREFIX + "/updates/github/config", data=data, headers={"x-csrf-token": "fixture"})
                assert denied.status_code == 403 and not writes
            reply = client.post(url, data=data)
            assert reply.status_code == 303 and reply.headers["location"] == url + "?tab=updates"
            assert len(writes) == 1
            assert writes[0]["GITHUB_REPOSITORY_OWNER"] == ("new-owner" if publisher else "old-owner")
            assert writes[0]["GITHUB_RELEASE_DRAFT"] == publisher
            assert writes[0]["UPDATE_CHECK_INTERVAL"] == (180 if publisher else 60)
            assert ("GITHUB_API_TOKEN" in writes[0]) == publisher
            assert config.GITHUB_API_TOKEN == (data["github_api_token"] if publisher else token)


def cabinet(web, prefix):
    from fastapi.testclient import TestClient
    user = {"tg_id": 11, "username": "demo", "sub_id": "sample"}
    web._cabinet_token_user = lambda value: user if value == "fixture" else None
    web.cabinet_service.resolve_user_for_cabinet = lambda ident, db: user if ident == 11 else None
    web.referral_codes.ensure_referral_code = lambda *args: "sample"
    web.fetch_snapshot_sync = lambda *args: {}
    web.current_subscription_url_sync = lambda *a, **k: "https://example.test/sub"
    client = TestClient(web.app, base_url="https://testserver", follow_redirects=False)
    root = prefix + "/cabinet"
    manifest = client.get(root + "/manifest.webmanifest").json()
    assert manifest["id"] == root + "/"
    assert manifest["start_url"] == manifest["scope"] == root
    assert client.get(root).status_code == 404
    login = client.get(root + "?access=fixture")
    assert login.status_code == 303 and login.headers["location"] == root
    home = client.get(manifest["start_url"])
    assert home.status_code == 200 and f'href="{root}/connection"' in home.text
    connection = client.get(root + "/connection")
    assert connection.status_code == 200 and f'href="{root}"' in connection.text
    assert client.get(root).status_code == 200
    assert client.post(prefix + "/api/cabinet/logout").status_code == 200
    assert client.get(root).status_code == 404


def notifications(web):
    from playwright.sync_api import sync_playwright
    response = panel_client(web).get(PREFIX + "/settings")
    assert response.status_code == 200

    def local(route):
        path = urlsplit(route.request.url).path
        if path == PREFIX + "/settings":
            return route.fulfill(content_type="text/html; charset=utf-8", body=response.content)
        if path.startswith(PREFIX + "/static/"):
            asset = APP / "static" / Path(path).name
            if asset.is_file():
                return route.fulfill(path=asset)
        route.fulfill(json={"ok": True, "data": {}})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        for width in (390, 1440):
            page = browser.new_page(viewport={"width": width, "height": 844}, service_workers="block",
                                    has_touch=width == 390, is_mobile=width == 390)
            page.set_default_timeout(4000)
            page.route("**/*", local)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto("https://testserver" + PREFIX + "/settings")
            if width == 390:
                page.locator(".settings-mobile-tools select").select_option("notifications")
            else:
                page.locator("#settings-tab-updates").focus()
                page.keyboard.press("ArrowRight")
                assert page.locator("#settings-tab-notifications:focus").count() == 1
            nav = page.locator("#notifications > .notification-links")
            assert nav.is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for link in nav.locator("a").all():
                target = link.get_attribute("href")
                if width == 390:
                    link.tap()
                else:
                    link.press("Enter")
                assert page.locator(target + ":focus").count() == 1
                bounds = page.locator(target).bounding_box()
                assert 60 <= bounds["y"] <= 844 - bounds["height"], (width, target, bounds)
            switch = page.locator("#setting-server_alert_node_http405_enabled")
            nav.get_by_text("HTTP 405").press("Enter")
            original = switch.is_checked()
            page.keyboard.press("Space")
            assert switch.is_checked() != original
            page.keyboard.press("Tab")
            assert page.locator("#node-telegram a:focus").get_attribute("href") == PREFIX + "/monitoring"
            page.keyboard.press("Tab")
            assert page.locator("#node-telegram a:focus").get_attribute("href") == "#settings-save"
            page.keyboard.press("Enter")
            assert page.locator("#settings-save:focus").count() == 1
            page.keyboard.press("Tab")
            assert page.locator("#settings-save button:focus").count() == 1
            assert switch.is_checked() != original and "?tab=notifications" in page.url
            assert not errors, errors
            page.close()
        browser.close()


if __name__ == "__main__":
    case = sys.argv[1]
    prefix = "" if case == "cabinet" else PREFIX
    panel = load_panel(prefix)
    if case.startswith("cabinet"):
        cabinet(panel, prefix)
    elif case == "github":
        github(panel)
    else:
        notifications(panel)
