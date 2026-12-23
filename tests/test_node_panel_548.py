"""Exercise the actual monitoring and settings UI with offline browser fixtures."""
import os
from pathlib import Path
from types import SimpleNamespace


APP = Path(__file__).resolve().parents[1] / "app"
STATIC = APP / "static"


def _page(browser, alerts):
    source = (APP / "webapp.py").read_text(encoding="utf-8")
    start = source.index('<section class="card full" id="mon-cascades"')
    cascade = source[start:source.index("</details>", start)] + "</details></section>"
    page = browser.new_page(viewport={"width": 375, "height": 900}, timezone_id="UTC")
    page.set_default_timeout(5000)
    page.route("**/*", lambda route: route.abort())
    page.set_content("""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
      <meta name="fargovpn-canonical-path" content="/panel/"></head><body class="panel-page"><main>
      <div class="grid monitoring-grid">""" + cascade + """</div>
      <form id="settings-form"><section id="notifications" class="setting-section active">
      <div class="grid">""" + alerts + """</div></section></form></main></body></html>""")
    for filename in ("panel.css", "console-grid.css", "console-mobile.css", "cascade.css"):
        page.add_style_tag(content=(STATIC / filename).read_text(encoding="utf-8"))
    return page


_MOCKS = r"""() => {
  const end = 1798000000;
  window.calls = [];
  window.noData = false;
  function performanceReport(hours) {
    const interval = {24: 300, 168: 1800, 720: 7200}[hours];
    const nodes = ['by', 'lv', 'de'].map((key, index) => ({
      key, ts: end, status: ['online', 'stale', 'offline'][index], eligible: index === 0,
      cpu_pct: 0, mem_pct: 99.3, stability_pct: 100, samples: 6, net_down: 25000000, net_up: 156250,
      reason: '<em>Тест</em>',
      history: index === 2 ? [] : [
        {ts: end - 3*interval, cpu_pct: 80, mem_pct: 74, net_down: 0, net_up: 625000},
        {ts: end - 2*interval, cpu_pct: null, mem_pct: null, net_down: null, net_up: null},
        {ts: end - interval, cpu_pct: 0, mem_pct: 39, net_down: 125000, net_up: 250000},
        {ts: end, cpu_pct: hours === 24 ? 0 : hours === 168 ? 7 : 30,
          mem_pct: 65.2, net_down: hours*125000, net_up: 312500},
      ],
    }));
    return {hours, nodes, generated_at: end, interval_seconds: interval,
        recommendation: {key: 'by', reason: 'Учтены скорость и нагрузка.'}, note: 'Тестовый замер.'};
  }
  window.fetch = async path => {
    window.calls.push(path);
    let response = {};
    if (path === '/panel/api/monitoring/cascades') {
      response = {state: 'ok', ok: true, nodes: [], speed: {state: 'ok', measured_at: end,
        nodes: [{label: 'Беларусь', to_exit_mbps: 9999.9, to_moscow_mbps: 500.1}]},
        node_performance: window.noData ? null : performanceReport(24)};
    } else if (path.startsWith('/panel/api/monitoring/history?hours=')) {
      const hours = Number(path.split('=')[1]);
      response = {ok: true, generated_at: end, interval_seconds: 300, hours,
        disk: [{measured_at: end, write_ms: 2, flush_ms: 1}], speed: [],
        node_performance: hours === 24 ? undefined : performanceReport(hours)};
    }
    return {ok: true, json: async () => response};
  };
}"""


def _geometry(page):
    # No number may straddle two lines or cause horizontal scrolling.
    for width in (375, 320, 768, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        clipped = page.evaluate("""() => {
          const selectors = ['#node-telegram', '.server-limits', '.load-node', '#mon-history', '#mon-cascades',
            '.history-panel', '#cascade-load dd', '.history-legend strong', '#cascade-speed-table td',
            '#node-traffic-preview span', '.load-health span', '.history-periods button'];
          return Array.from(document.querySelectorAll(selectors.join(','))).filter(el => {
            if (!el.getClientRects().length) return false;
            if (el.scrollWidth > el.clientWidth + 1) return true;
            if (!el.matches('dd, strong, td, span')) return false;
            const r = document.createRange();
            r.selectNodeContents(el);
            return r.getClientRects().length > 1;
          }).map(el => [el.tagName, el.className || el.id, el.scrollWidth, el.clientWidth]);
        }""")
        assert not clipped, (width, clipped)


def test_exit_panel_interaction(monkeypatch):
    from playwright.sync_api import sync_playwright
    monkeypatch.syspath_prepend(str(APP))
    from services import panel_server_alerts

    alerts = panel_server_alerts.form(SimpleNamespace(ADMIN_IDS=[11]))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("FARGOVPN_CHROMIUM")
                                     or pw.chromium.executable_path, args=["--no-sandbox"])
        page = _page(browser, alerts)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.evaluate(_MOCKS)
        for script in ("settings.js", "monitoring.js"):
            page.add_script_tag(content=(STATIC / script).read_text(encoding="utf-8"))
        page.locator('#cascade-load .load-node').first.wait_for()
        assert page.locator("#cascade-load .load-node").count() == 3
        assert "Рекомендуем · Беларусь" in page.locator("#cascade-load").inner_text()
        assert page.locator("#cascade-load em").count() == 0
        assert page.locator("#cascade-load .load-node").first.locator("dd").all_text_contents() == [
            "0%", "99,3%", "200", "1,3"]
        assert page.locator("#cascade-load .load-node").nth(1).locator("dd").all_text_contents() == ["—"] * 4
        assert page.locator(".history-load-grid .history-panel").count() == 3
        assert page.locator(".history-load-grid .history-empty").count() == 1
        assert page.locator('[data-series="disk"] .history-graph').count() == 1
        plot = page.locator('[data-series="load-by"]')
        slider = plot.get_by_role("slider")
        assert plot.locator("path").first.get_attribute("d").count("M") == 2
        assert plot.locator(".history-y").inner_text().split() == ["100", "50", "0"]
        slider.press("Home")
        assert "CPU 80" in slider.get_attribute("aria-valuetext")
        slider.press("ArrowRight")
        assert slider.get_attribute("aria-valuetext").count("нет данных") == 2
        slider.press("End")
        assert plot.locator(".history-legend strong").all_text_contents() == ["0%", "65,2%"]
        choices = page.locator("#mon-history")
        choices.get_by_role("button", name="Канал").click()
        assert plot.locator(".history-legend strong").all_text_contents() == ["24", "2,5"]
        choices.get_by_role("button", name="7 дней").click()
        assert plot.locator(".history-legend strong").all_text_contents() == ["168", "2,5"]
        # Refresh the short report while a long window is selected.
        page.evaluate("() => {dispatchEvent(new Event('pagehide')); dispatchEvent(new Event('pageshow'))}")
        page.wait_for_function("calls.filter(p => p.endsWith('/cascades')).length === 2")
        assert plot.locator(".history-legend strong").first.inner_text() == "168"
        choices.get_by_role("button", name="30 дней").click()
        assert plot.locator(".history-legend strong").first.inner_text() == "720"
        choices.get_by_role("button", name="CPU и RAM").click()
        assert plot.locator(".history-legend strong").first.inner_text() == "30%"
        choices.get_by_role("button", name="24 ч").click()
        assert plot.locator(".history-legend strong").first.inner_text() == "0%"
        assert page.locator("#node-telegram [role=switch]:checked").count() == 3
        assert page.locator("#node-telegram [data-duration]").all_text_contents() == ["5 мин", "5 мин"]
        preview = page.locator("#node-traffic-preview")
        assert preview.inner_text().count("> 200 Мбит/с") == 3
        page.locator('[name=server_alert_traffic_lv_mbit]').fill("0")
        page.locator('[name=server_alert_traffic_de_mbit]').fill("1000")
        assert "Латвия выкл." in preview.inner_text() and "Германия > 800 Мбит/с" in preview.inner_text()
        page.locator('[name=server_alert_client_enabled]').uncheck()
        fields = page.evaluate("() => Object.fromEntries(new FormData(document.getElementById('settings-form')))")
        values = panel_server_alerts.form_values(fields, [11])
        assert values["SERVER_ALERT_TRAFFIC_LV_MBIT"] == 0 and not values["SERVER_ALERT_CLIENT_ENABLED"]
        _geometry(page)
        page.evaluate("""() => {window.noData=true; dispatchEvent(new Event('pagehide'));
                       dispatchEvent(new Event('pageshow'))}""")
        page.wait_for_function("!document.querySelector('#cascade-load .load-node')")
        assert "Рекомендуем" not in page.locator("#cascade-load").inner_text()
        assert not errors, errors
        browser.close()
