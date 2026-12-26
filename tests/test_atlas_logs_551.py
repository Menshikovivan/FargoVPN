"""Exercise the actual log template and its controllers with an isolated browser."""
import html
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
STATIC = APP / "static"


def render_logs():
    # Keep the route's HTML and all option IDs without booting external services.
    src = (APP / "webapp.py").read_text(encoding="utf-8")
    route = src[src.index("def logs(request:"):src.index("def replace_assignment(")]
    context = {
        "Request": object,
        "html": html,
        "Path": Path,
        "require_auth": lambda _: None,
        "public_path": lambda path: "/own" + path,
        "_panel_asset_version": lambda: "test",
        "_show_holiday_plays": lambda: True,
        "page": lambda request, title, body, active, scripts: body,
    }
    exec(route, context)
    body = context["logs"](None, lines=175, level="info", q="job")
    body = body.replace("<header>", '<header class="page-header">', 1)
    return ('<!doctype html><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="fargovpn-sw-scope" content="/own/">'
            '<body class="panel-page"><main>' + body + '</main></body>')


CONTROL = r"""
window.requests = [];
window.apiFetch = async path => {
  const url = new URL(path, location.href);
  requests.push(path);
  if (window.failRead) {
    window.failRead = false;
    throw new Error('test failure');
  }
  if (url.pathname === '/own/api/backup/live') {
    return {data:{progress:45, status:'running', updated_at:'same',
                  events:[{phase:'Архив',message:'Запись файла'}]}};
  }
  const opts = Object.fromEntries(url.searchParams);
  let rows = [
    '2026-03-10 10:04:01,055 - INFO - job <img src=x>',
    '2026-03-10 10:05:01,010 - INFO - job finished',
    '2026-03-10 10:06:01 ERROR exit'
  ];
  rows = rows.filter(line => line.includes(opts.level) && line.includes(opts.q));
  if (opts.service === 'web') rows = ['one','two'];
  return {data:{...opts,status:rows.length?'ok':'empty',text:rows.join('\n')}};
};
"""


def prepare(browser):
    page = browser.new_page(viewport={"width": 390, "height": 844}, offline=True,
                            service_workers="block")
    page.set_default_timeout(4000)
    page.route("https://panel.invalid/own/logs", lambda r: r.fulfill(
        status=200, content_type="text/html; charset=utf-8", body=render_logs()))
    page.goto("https://panel.invalid/own/logs")
    for name in ("panel", "console-grid", "console-mobile", "atlas", "atlas-logs"):
        page.add_style_tag(content=(STATIC / f"{name}.css").read_text(encoding="utf-8"))
    page.add_script_tag(content=CONTROL)
    for name in ("atlas-logs", "logs"):
        page.add_script_tag(content=(STATIC / f"{name}.js").read_text(encoding="utf-8"))
    return page


def test_atlas_log_controls_and_live_recovery():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM"))
        page = prepare(browser)
        loc = page.locator
        assert loc("#logs-service option").count() == 10
        assert loc("a[href='/logs/holiday']").is_visible()
        assert loc(".lg-plot span").count() == 60
        assert loc(".lg-events details").count() == 2
        assert not loc("#fvlogs img").count()
        assert not loc("#logs-retry").is_visible()
        assert not loc("#logs-output").is_visible()
        assert not loc(".lg-next").is_visible()
        assert page.evaluate("requests.length") == 1
        assert parse_qs(urlsplit(page.url).query) == {
            "lines": ["175"], "q": ["job"], "service": ["app"], "level": ["INFO"]}
        loc(".lg-events summary").last.click()
        assert "<img src=x>" in loc(".lg-events details[open] pre").inner_text()
        loc(".lg-raw").click()
        assert "job finished" in loc("#logs-output").inner_text()
        loc(".lg-raw").click()
        loc(".lg-filter").click()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        loc("#logs-lines").select_option("500")
        loc("#logs-level").select_option("DEBUG")
        assert loc("#logs-output").is_visible()
        assert not loc(".lg-plot").is_visible()
        loc(".lg-reset").click()
        assert loc(".lg-events details").count() == 3
        loc(".lg-tabs [data-level='ERROR']").click()
        assert loc(".lg-events details").count() == 1
        loc("#logs-query").fill("exit")
        loc("#logs-query").press("Enter")
        href = urlsplit(loc("#logs-download").get_attribute("href"))
        assert href.path == "/own/api/logs/download"
        assert parse_qs(href.query) == {
            "service": ["app"], "lines": ["300"], "level": ["ERROR"], "q": ["exit"]}
        page.evaluate("window.failRead = true")
        loc("#logs-refresh").click()
        assert loc("#logs-retry").is_visible()
        assert "test failure" in loc("#logs-output").inner_text()
        loc("#logs-retry").click()
        assert loc(".lg-events details").count() == 1
        loc(".lg-reset").click()
        loc("#logs-service").select_option("web")
        assert loc("#logs-output").is_visible()
        assert not loc(".lg-figure").is_visible()
        loc("#logs-auto").check()
        calls = page.evaluate("requests.length")
        page.wait_for_function("n => requests.length > n", arg=calls, timeout=3500)
        loc("#logs-auto").uncheck()
        page.set_viewport_size({"width": 1440, "height": 768})
        loc("#logs-service").select_option("backup-live")
        assert not loc(".lg-surface").is_visible()
        assert loc("#backup-live-progress-text").inner_text() == "45%"
        assert "Запись файла" in loc("#backup-live-events").inner_text()
        assert loc("#logs-download").inner_text() == "Скачать журнал бэкапов"
        assert parse_qs(urlsplit(loc("#logs-download").get_attribute("href")).query)["service"] == ["backup"]
        page.evaluate("window.failRead = true")
        loc("#logs-refresh").click()
        assert loc("#logs-retry").is_visible()
        loc("#logs-retry").click()
        assert "Запись файла" in loc("#backup-live-events").inner_text()
        loc("#logs-service").select_option("app")
        assert loc(".lg-events").is_visible()
        assert not loc("#backup-live-panel").is_visible()
        assert page.evaluate("requests.every(u => u.startsWith('/own/api/'))")
        browser.close()
