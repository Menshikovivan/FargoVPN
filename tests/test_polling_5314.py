"""Offline panel regressions for client pagination and live counters."""
import os
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


@pytest.fixture
def page():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("FARGOVPN_CHROMIUM") or pw.chromium.executable_path)
        tab = browser.new_page(service_workers="block")
        tab.route("**/*", lambda route: route.abort())
        tab.set_default_timeout(3000)
        tab.clock.install()
        yield tab
        browser.close()


def test_paging_preserves_forms_filters_and_search(page):
    rows = "".join(
        f'''<article class="user-row" data-user-tg-id="{i}" data-user-name="имя {i}"
          data-user-search="ИМЯ {i}" data-user-status="{'family active' if i % 2 else 'expired'}"
          data-user-remaining="{i}" data-user-registered="2026-01-01">
          <details><summary>Ещё</summary>
          <form method="post" action="/users/{i}/days" data-no-navigation="1">
          <input name="days" value="30"><button>Срок</button></form></details></article>'''
        for i in range(1, 124)
    )
    page.set_content("""<base href="https://panel.example.test/">
        <meta name="fargovpn-csrf-token" content="synthetic"><body class="panel-page">
        <div data-user-filter-form><input id="user-filter-search">
        <select data-filter-status><option>all</option><option>family</option></select>
        <select data-filter-sort><option>remaining</option><option>name</option></select>
        <select data-filter-order><option>asc</option><option>desc</option></select></div>
        <span id="users-visible-count"></span><span id="users-total-count"></span>
        <div data-user-pagination><button data-page-prev>Назад</button><span data-page-label></span>
        <button data-page-next>Далее</button></div><div class="user-list">""" + rows + """</div>
        <script>window.sent=[];window.fetch=async(url, init)=>{
          if(init.method==='POST') sent.push([new URL(url).pathname,init.body.get('days')]);
          return Response.json({ok:true,total:0});
        };</script>""")
    page.add_script_tag(path=STATIC / "panel.js")
    page.add_script_tag(path=STATIC / "users.js")
    assert page.locator(".user-row").count() == 50
    assert page.locator("#users-total-count").inner_text() == "123"
    page.locator("[data-page-next]").click()
    row = page.locator('[data-user-tg-id="51"]')
    row.locator("summary").click()
    row.locator("input").fill("18")
    row.evaluate("el => window.edited = el")
    page.locator("[data-page-next]").click()
    assert page.locator(".user-row").count() == 23
    page.locator("[data-page-prev]").click()
    assert row.evaluate("el => el === window.edited")
    row.locator("button").click()
    assert page.evaluate("sent") == [["/users/51/days", "18"]]
    page.select_option("[data-filter-status]", "family")
    assert page.inner_text("#users-visible-count") == "62"
    page.select_option("[data-filter-sort]", "name")
    page.select_option("[data-filter-order]", "desc")
    assert page.locator(".user-row").first.get_attribute("data-user-tg-id") == "123"
    page.fill("#user-filter-search", "имя 121")
    page.clock.fast_forward(150)
    assert page.locator(".user-row").count() == 1
    assert page.locator(".user-row").first.get_attribute("data-user-tg-id") == "121"
    page.fill("#user-filter-search", "никого")
    page.clock.fast_forward(150)
    assert page.locator(".user-row").count() == 0
    page.fill("#user-filter-search", "")
    page.clock.fast_forward(150)
    assert page.locator(".user-row").count() == 50


def test_repeated_counters_skip_dom_writes_and_resume_after_hide(page):
    page.set_content("""<body class="panel-page"><span data-unread-total hidden></span>
        <span data-payment-attention hidden></span><script>
        window.total=2;window.calls=0;window.writes=0;
        window.fetch=async()=>{calls++;return Response.json({total})};
        window.show=value=>{
          Object.defineProperty(document,'hidden',{value:!value,configurable:true});
          document.dispatchEvent(new Event('visibilitychange'));
        };
        </script>""")
    page.add_script_tag(path=STATIC / "panel.js")
    assert page.locator("span").all_text_contents() == ["2", "2"]
    page.evaluate("""() => {
        const observer = new MutationObserver(records => { writes += records.length; });
        document.querySelectorAll('span').forEach(el => observer.observe(el,{childList:true,attributes:true}));
    }""")
    page.clock.fast_forward(16000)
    assert page.evaluate("[calls,writes]") == [4, 0]
    page.evaluate("show(false);total=0")
    page.clock.fast_forward(60000)
    assert page.evaluate("calls") == 4
    page.evaluate("show(true);show(true)")
    assert page.evaluate("calls") == 6
    assert page.locator("span[hidden]").count() == 2
