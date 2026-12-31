"""Read the actual series geometry and legend colours in an offline browser."""
import os
import time

import pytest

from test_atlas_dashboard_551 import render
from test_node_panel_548 import STATIC, _MOCKS, _page


def _script(page, name):
    page.add_script_tag(content=(STATIC / name).read_text(encoding="utf-8"))


def test_chart_lines_scales_and_gaps():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = _page(browser, "")
        page.add_style_tag(content=(STATIC / "atlas.css").read_text(encoding="utf-8"))
        page.evaluate(_MOCKS)
        page.evaluate("""() => {
            const mock = fetch;
            window.fetch = async path => {
                const data = await (await mock(path)).json();
                if (data.node_performance) {
                    const nodes = data.node_performance.nodes;
                    for (const [j, node] of nodes.entries()) {
                        node.history = [0, 3, 5, null, 2, j===2 ? 21 : 8, 7.7].map((cpu_pct,i) =>
                            ({ts:1798000000-(6-i)*data.node_performance.interval_seconds,cpu_pct}));
                    }
                }
                return {ok:true, json:async () => data};
            };
        }""")
        _script(page, "metrics-core.js")
        _script(page, "monitoring.js")
        q = page.locator
        graph = q("#mon-history .history-graph")
        graph.wait_for()
        q("#mon-history").get_by_role("button", name="CPU", exact=True).click()
        assert q(".history-y span").all_text_contents() == ["25%", "12,5%", "0%"]
        assert graph.locator("circle, .history-cursor > *").count() == 0
        lines = graph.locator("path")
        styles = lines.evaluate_all("els=>els.map(e=>[getComputedStyle(e).stroke,getComputedStyle(e).strokeDasharray])")
        assert len({color for color, dash in styles if dash == "none"}) == 3
        legend = q("#mon-history .history-legend button")
        for i, (color, _) in enumerate(styles):
            button = legend.nth(i)
            mark = button.locator("span").evaluate("e => getComputedStyle(e,'::before').borderTopStyle")
            assert mark == "solid"
            assert button.locator("strong").evaluate("e=>getComputedStyle(e).color") == color
        d = lines.last.get_attribute("d")
        assert "C" in d and d.count("M") == 2
        # The 21% peak is exactly 16 units below the top of a 100-unit SVG.
        bounds = lines.last.evaluate("e=>[e.getBBox().y,e.getBBox().y+e.getBBox().height]")
        assert bounds == pytest.approx([16,100], abs=.01)
        graph.press("ArrowLeft")
        assert "Германия 21 %" in graph.get_attribute("aria-valuetext")
        legend.last.click()
        assert q(".history-y span").first.inner_text() == "9%"
        legend.last.click()
        assert q(".history-y span").first.inner_text() == "25%"
        page.close()

        page = browser.new_page(offline=True, service_workers="block")
        now = int(time.time()) - 10
        seed = [dict(ts=now-15*i, disk=d, net_down_bps=i, net_up_bps=i+1)
                for i, d in zip([4,3,2,1,0], [43,43.02,None,43.09,43.1])]
        page.set_content(render(seed))
        _script(page, "metrics-core.js")
        _script(page, "atlas-dashboard.js")
        disk = page.locator("path[data-metric=disk]")
        assert disk.get_attribute("d").count("M") == 2
        assert disk.evaluate("e=>e.getBBox().height") == pytest.approx(.32, abs=.02)
        assert page.evaluate("fvPercentRange(99,100)") == [95,100]
        assert page.evaluate("fvPercentRange(0,0)") == [0,5]
        assert page.locator("#dashboard-traffic circle").count() == 0
        browser.close()
