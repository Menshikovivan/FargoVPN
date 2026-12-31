"""Live chart scales use their full height in both monitoring layouts."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright


STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


@pytest.fixture(scope="module")
def axis_browser():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        yield browser
        browser.close()


def plot_html(atlas):
    # The system tab moves the two live graphs out of the original card grid.
    prefix = '<main id="fv-net"><div class="monitoring-grid"><div class="net-pane" id="net-section-3"><section class="sys-chart">' if atlas else '<main><div class="monitoring-grid">'
    cards = []
    for ident, title in (("monitor-chart", "CPU сервера"), ("monitor-speed-chart", "Скорость 3x-ui")):
        classes = "chart-card mon-live" if atlas else "card half chart-card mon-live"
        cards.append(f'<section class="{classes}"><h2>{title}</h2><p class="sys-wait" hidden>Ожидание</p>'
                     f'<div class="chart" id="{ident}"></div><p class="muted"></p></section>')
    return ('<!doctype html><html lang="ru"><head><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="fargovpn-canonical-path" content="/"></head><body class="panel-page">'
            + prefix + "".join(cards) + ('</section></div>' if atlas else '') + '</div></main></body></html>')


@pytest.mark.parametrize("atlas", [False, True], ids=["grid", "atlas"])
@pytest.mark.parametrize("width", [390, 1440])
def test_tick_labels_follow_their_plot(axis_browser, atlas, width):
    page = axis_browser.new_page(viewport={"width": width, "height": 900}, offline=True, service_workers="block")
    try:
        page.set_content(plot_html(atlas))
        styles = ["panel.css", "console-grid.css", "console-mobile.css"]
        if atlas:
            styles.extend(["atlas.css", "atlas-monitor.css", "atlas-map.css"])
        for name in [*styles, "cascade.css"]:
            page.add_style_tag(content=(STATIC / name).read_text(encoding="utf-8"))
        page.evaluate("""() => {
          window.fetch = async () => ({ok:true, json:async () => ({
            cpu:25, count:1, nodes:[], status:{cpu:20,xray_state:'running',net_down_speed:2097152,net_up_speed:512}
          })});
        }""")
        for name in ("metrics-core.js", "monitoring.js"):
            page.add_script_tag(content=(STATIC / name).read_text(encoding="utf-8"))
        page.wait_for_function("document.querySelectorAll('.mon-live .live-axis > span').length === 6")
        assert page.locator(".sys-wait:visible").count() == 0
        for ident in ("monitor-chart", "monitor-speed-chart"):
            bounds = page.locator("#" + ident).evaluate("""box => {
              const rect = el => el.getBoundingClientRect().toJSON();
              const svg = box.querySelector('svg');
              const labels = [...box.querySelectorAll('.live-axis > span')];
              return {frame:rect(box), plot:rect(svg), labels:labels.map(rect),
                      text:labels.map(el => el.textContent), lines:svg.querySelectorAll('.live-line').length};
            }""")
            frame, plot, labels = bounds["frame"], bounds["plot"], bounds["labels"]
            assert bounds["lines"] == 2 and len(set(bounds["text"])) == 3
            assert plot["height"] > 50 and plot["width"] > 100
            assert plot["right"] <= frame["right"] + 1
            top, middle, bottom = labels
            assert abs(top["top"] - plot["top"]) <= 1, (ident, bounds)
            assert abs(bottom["bottom"] - plot["bottom"]) <= 1, (ident, bounds)
            assert abs(middle["y"] + middle["height"]/2 - (plot["y"] + plot["height"]/2)) <= 1
            assert top["bottom"] < middle["top"] and middle["bottom"] < bottom["top"]
            for tick in labels:
                assert tick["height"] > 0 and tick["width"] > 0
                assert frame["left"] <= tick["left"] < tick["right"] < plot["left"]
                assert frame["top"] <= tick["top"] < tick["bottom"] <= frame["bottom"]
    finally:
        page.close()
