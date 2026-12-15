"""Current browser regressions use TestClient pages and entirely offline Chromium."""
from pathlib import Path
import os
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

ARCHIVE_SRC = Path("/mnt/data/qa512_src/FargoVPN-5.1.12")
CURRENT = Path(__file__).resolve().parents[1] / "app"
ORIGIN = "https://panel.example.test"


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    directory = tmp_path_factory.mktemp("panel-http")
    script = Path(__file__).with_name("test_pay_ui_web.py")
    subprocess.run([sys.executable, "-I", "-B", script, CURRENT, "--browser"],
                   cwd=directory, check=True, timeout=60)
    return directory


@pytest.fixture(scope="module")
def browser():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        yield browser
        browser.close()


@pytest.fixture
def panel(browser, rendered):
    page = browser.new_page(offline=True, service_workers="block", locale="ru-RU", reduced_motion="reduce")
    page.set_default_timeout(4500)
    state = SimpleNamespace(page=page, posts=[], errors=[], feed="ok", script="normal")
    page.on("pageerror", lambda exc: state.errors.append(str(exc)))

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.netloc != "panel.example.test":
            return route.abort()
        if path.startswith("/static/") and path.count("/") == 2:
            asset = CURRENT / "static" / Path(path).name
            if asset.suffix in {".js", ".css", ".png"} and asset.is_file():
                return route.fulfill(path=asset)
        if req.method == "POST":
            state.posts.append((path, req.headers, req.post_data_buffer))
            if path == "/users/123/message":
                return route.fulfill(path=rendered / "echo.json", content_type="application/json")
            if path == "/updates/github/test":
                return route.fulfill(json={"ok": True, "login":"demo", "repository":"example/repo"})
            if path == "/updates/publish":
                return route.fulfill(json={"ok": True, "job_id":"sample"})
            return route.abort()
        if req.headers.get("x-fargo-fragment") == "payments":
            if state.feed == "offline":
                return route.abort()
            if state.feed == "redirect":
                return route.fulfill(status=302, headers={"Location":"/login"})
            if state.feed == "invalid":
                return route.fulfill(body="<div id='payment-results'></div>", content_type="text/html")
            name = "fragment" if state.feed == "other-admin" else "edited-fragment"
            return route.fulfill(path=rendered / (name + ".html"))
        if path == "/api/logs":
            return route.fulfill(json={"text": "github log" if "github-publish" in url.query else "app log"})
        if path.startswith("/api/"):
            return route.fulfill(json={"ok": True, "events": [], "total":0, "state":"idle"})
        if path == "/login":
            return route.fulfill(body="<h1>Вход</h1>", content_type="text/html")
        if path in {"/updates", "/messages", "/logs", "/users", "/editing", "/queue", "/review"}:
            body = (rendered / (path[1:] + ".html")).read_text("utf-8")
            if state.script == "mismatch":
                version = (CURRENT / "VERSION").read_text().strip()
                body = body.replace(f'name="fargovpn-app-version" content="{version}"',
                                    'name="fargovpn-app-version" content="0.0.0"')
            return route.fulfill(body=body, content_type="text/html; charset=utf-8")
        return route.abort()

    page.route("**/*", serve)
    yield state
    page.close()
    assert not state.errors


@pytest.mark.skipif(not (ARCHIVE_SRC / "app/static/panel.js").is_file(), reason="legacy 5.1.12 comparison only")
def test_512_messages_reproduce_redirect_when_page_controller_is_blocked(browser):
    page = browser.new_page(offline=True, service_workers="block")
    page.set_content("<meta name='fargovpn-csrf-token' content='csrf'><form method='post' action='/users/123/message'><button type='submit'>Отправить</button></form>")
    page.add_script_tag(path=ARCHIVE_SRC / "app/static/panel.js")
    page.evaluate("window.fetch=async()=>({redirected:true,ok:true,status:200,url:'about:blank#user-card',headers:new Headers()})")
    page.locator("button").click()
    page.wait_for_url("**#user-card")
    page.close()


def test_messages_no_navigation_and_live_echo(panel):
    page = panel.page
    page.goto(ORIGIN + "/messages")
    page.evaluate("""() => {
        const original = window.apiFetch;
        window.messageSends = 0;
        window.apiFetch = (url, opts) => {
            if (opts?.method === 'POST' && url.endsWith('/users/123/message')) window.messageSends++;
            return original(url, opts);
        };
    }""")
    text = page.locator("#messages-compose-text")
    text.fill("Привет")
    text.press("Enter")
    page.locator('[data-message-chat] [data-event-id="9001"]').wait_for()
    assert page.url == ORIGIN + "/messages"
    assert page.locator('[data-event-id="9001"]').count() == 1
    assert "Привет" in page.locator('[data-event-id="9001"]').inner_text()
    assert page.locator("#messages-compose-status").text_content() == "Сообщение отправлено"
    assert text.input_value() == "" and text.evaluate("el => el === document.activeElement")
    assert page.evaluate("window.messageSends") == 1
    assert len(panel.posts) == 1 and panel.posts[0][0] == "/users/123/message"
    assert panel.posts[0][1]["x-csrf-token"] == "fixture"
    assert "Привет".encode() in panel.posts[0][2]


def test_logs_switch_using_served_controller(panel):
    page = panel.page
    page.goto(ORIGIN + "/logs")
    page.locator("#logs-service").select_option("github-publish")
    page.wait_for_function("document.getElementById('logs-output').textContent.includes('github log')")
    assert "service=github-publish" in page.url


def test_publisher_auth_stays_in_place(panel):
    page = panel.page
    page.goto(ORIGIN + "/updates")
    page.locator("details").evaluate_all("els => els.forEach(el => el.open = true)")
    page.locator("#github-test-button").click()
    page.wait_for_function("document.getElementById('github-test-status').textContent.includes('example/repo')")
    assert page.url == ORIGIN + "/updates"
    assert [item[0] for item in panel.posts] == ["/updates/github/test"]
    assert panel.posts[0][1]["x-csrf-token"] == "fixture"


def test_release_client_version_and_nginx_contract_are_present():
    panel = (CURRENT / "static/panel.js").read_text("utf-8")
    version = (CURRENT / "VERSION").read_text().strip()
    assert f"PANEL_BUILD_VERSION = '{version}'" in panel
    assert 'nginx_panel_guard.py" --install-check' in (CURRENT / "install.sh").read_text("utf-8")
    assert "proxy_hide_header Content-Security-Policy" in (CURRENT / "nginx_panel_guard.py").read_text("utf-8")
    assert "caches.keys()" in panel and "controllerchange" in panel


def test_version_mismatch_shows_refresh_banner(panel):
    panel.script = "mismatch"
    panel.page.goto(ORIGIN + "/logs")
    notice = panel.page.locator("#fargovpn-version-mismatch").inner_text()
    assert (CURRENT / "VERSION").read_text().strip() in notice and "0.0.0" in notice


def test_publish_button_uses_one_offline_upload(panel):
    page = panel.page
    page.goto(ORIGIN + "/updates")
    page.locator("details").evaluate_all("els => els.forEach(el => el.open = true)")
    page.locator("#publish-archive").set_input_files(
        {"name": "sample.tar.gz", "mimeType": "application/gzip", "buffer": b"synthetic"})
    with page.expect_response(ORIGIN + "/updates/publish"):
        page.locator("#publish-button").click()
    assert page.url == ORIGIN + "/updates"
    assert [item[0] for item in panel.posts] == ["/updates/publish"]
    assert panel.posts[0][1]["x-csrf-token"] == "fixture"
    assert b"sample.tar.gz" in panel.posts[0][2]


@pytest.mark.parametrize("failure", ["offline", "invalid", "redirect"])
def test_queue_preserves_input_and_reports_recovery(panel, failure):
    page = panel.page
    page.goto(ORIGIN + "/editing")
    value = "2027-01-03T11:25"
    field = page.locator('[name="observed_expiry"]')
    field.fill(value)
    retry = page.locator("[data-payment-retry]")
    warning = page.locator("[data-payment-stale]")
    last = page.locator("[data-payment-time]")
    initial = last.get_attribute("datetime")
    panel.feed = failure
    retry.click()
    warning.wait_for()
    assert field.input_value() == value and initial == last.get_attribute("datetime")
    panel.feed = "ok"
    retry.click()
    warning.wait_for(state="hidden")
    assert field.input_value() == value and initial != last.get_attribute("datetime")
    panel.feed = "other-admin"
    retry.click()
    page.locator("[data-row-stale]").wait_for()
    assert page.locator('[data-payment-id="10"] button:enabled').count() == 0


def test_narrow_controls_and_native_action_menu(panel):
    page = panel.page
    for route in ("/queue", "/review", "/users"):
        page.goto(ORIGIN + route)
        for width in (320, 390, 768, 1280, 1440):
            page.set_viewport_size({"width":width, "height":920})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), (route, width)
            assert page.locator(".payment-row td:nth-child(3)").evaluate_all(
                "els => els.every(el => el.scrollWidth <= el.clientWidth + 1)")
    assert page.locator("article.user-row").count() == 50
    assert page.locator('script[src*="users.js"]').count() == 0
    menu = page.locator(".row-more").first
    menu.locator("summary").focus()
    page.keyboard.press("Enter")
    assert menu.locator('input[name="days"]').is_visible()


def test_large_list_get_search_and_reset_without_scripts(browser, rendered):
    page = browser.new_page(offline=True, java_script_enabled=False, service_workers="block")
    page.set_default_timeout(4000)

    def offline(route):
        url = urlsplit(route.request.url)
        if url.netloc != "panel.example.test" or url.path != "/users":
            return route.abort()
        name = "last-user" if "q=CLIENT05511" in url.query else "users"
        route.fulfill(path=rendered / (name + ".html"))

    page.route("**/*", offline)
    page.goto(ORIGIN + "/users")
    search = page.locator("#user-filter-search")
    search.fill("CLIENT05511")
    search.press("Enter")
    page.wait_for_url("**/users?q=CLIENT05511*")
    assert page.locator("article.user-row").count() == 1
    page.locator(".row-more summary").focus()
    page.keyboard.press("Enter")
    assert page.locator('form[action="/users/5511/days"] button').is_visible()
    page.get_by_role("link", name="Сбросить").click()
    page.wait_for_url(ORIGIN + "/users")
    assert page.locator("article.user-row").count() == 50 and search.input_value() == ""
    page.close()
