"""Reproduce a suspended monotonic clock without sleeping or calling a server."""

import os
from pathlib import Path

import pytest


STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


def test_suspended_clock_recovers_only_on_consistent_fresh_replies():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = browser.new_page(offline=True, service_workers="block")
        page.set_default_timeout(3000)
        page.set_content("""<script type="application/json" id="atlas-history-seed" data-interval="60"
            data-now="1800000000">[{"ts":1799999940,"net_down_bps":3,"net_up_bps":4}]</script>
            <div class="server-resources-main"><div class="resource-box network"></div></div>
            <div id="mon-load"></div><div id="mon-cpu"></div>""")
        page.evaluate("""() => {
          window.base = 1800000000000;
          window.elapsed = 0;
          performance.now = () => window.elapsed;
          Date.now = () => base + 86400000 + elapsed; // deliberately wrong device time
          window.data = (stamp, age=0) => ({
            response_at:new Date(base+stamp).toISOString(),
            sampled_at:new Date(base+stamp-age).toISOString(), cpu:13, net_down_bps:20,net_up_bps:30
          });
          window.reply = data(0);
          window.fetch = async () => ({ok:true, json:async () => reply});
          window.setTimeout = (fn,ms) => {if (ms===10000) window.poll = fn; return 0;};
          window.tick = async (ms,stamp,age=0) => {
            elapsed = ms;
            window.reply = data(stamp,age);
            document.dispatchEvent(new CustomEvent("fv:dashboard",{detail:reply}));
            await window.poll();
          };
        }""")
        for script in ("metrics-core.js", "atlas-dashboard.js", "monitoring.js"):
            page.add_script_tag(content=(STATIC / script).read_text(encoding="utf-8"))
        chart = page.locator("#dashboard-traffic")
        info = page.locator("#mon-load")
        page.evaluate("tick(3000,3500)")
        assert chart.get_attribute("aria-valuemax") == "1"
        # A single bad timestamp must not throw away the existing graph.
        page.evaluate("tick(6000,7206000)")
        assert chart.get_attribute("aria-valuemax") == "1"
        page.evaluate("tick(9000,9500)")
        assert chart.get_attribute("aria-valuemax") == "2"
        assert "Load" in info.inner_text()
        # The device slept for three minutes. A duplicate or out-of-order
        # response from the other endpoint cannot confirm a jump.
        page.evaluate("tick(12000,192500)")
        page.evaluate("tick(15000,192500)")
        page.evaluate("tick(18000,189500)")
        page.evaluate("tick(21000,192500)")
        assert chart.get_attribute("aria-valuemax") == "2"
        assert "недоступны" in info.inner_text()
        page.evaluate("tick(24000,204700)")
        page.evaluate("tick(27000,207700)")
        assert "Load" in info.inner_text()
        assert chart.get_attribute("aria-valuemax") == "3"
        count = int(chart.get_attribute("aria-valuemax"))
        # Even with a corrected clock the sample itself must still be fresh.
        page.evaluate("tick(30000,210700,3700000)")
        assert int(chart.get_attribute("aria-valuemax")) == count
        assert "недоступны" in info.inner_text()
        page.evaluate("tick(33000,213700)")
        assert int(chart.get_attribute("aria-valuemax")) == count + 1
        assert "Load" in info.inner_text()
        browser.close()
