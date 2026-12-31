"""Dense end of the dashboard time axis. Offline Chromium, no timers or services."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
NOW = 1_800_000_000


def test_dense_overview_uses_pixels_without_losing_measurements(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)


def chart_rows():
    # 48 minutes of saved history followed by 12 minutes of live updates.
    seed = [dict(ts=NOW-t, net_down_bps=80, net_up_bps=40) for t in range(2880, -1, -60)]
    live = []
    for i in range(1, 241):
        if 110 <= i < 124:
            live.append(None)  # 42 seconds of failed requests
            continue
        down = {71: 900, 179: 0, 240: 139}.get(i, 100 + (i*37) % 70)
        up = {151: 750, 240: 63}.get(i, 40 + (i*23) % 65)
        live.append(dict(ts=NOW+i*3, net_down_bps=down, net_up_bps=up))
    return seed, live


def verify_trace(path, peak, end):
    # Only curve endpoints are samples. Cubic control points are not measurements.
    nodes = []
    for cmd, args in re.findall(r"([MLC])([^MLC]+)", path):
        x, y = map(float, args.replace(",", " ").split()[-2:])
        nodes.append((cmd, x, y))
    xs = [x for _, x, _ in nodes]
    assert xs[-1] == pytest.approx(435, abs=.1)
    assert all(a < b for a, b in zip(xs, xs[1:]))
    start, span = xs[0], xs[-1] - xs[0]
    tail = [x for x in xs if x > start + .8*span]
    assert 4 < len(tail) <= .2*span + 5, "Three-second samples crowded the last fifth of the graph"
    jumps = [i for i, (cmd, _, _) in enumerate(nodes) if cmd == "M"]
    assert len(jumps) == 2 and jumps[0] == 0
    j = jumps[1]
    assert xs[j-1] <= start + span * (2880 + 109*3)/3600 + .02
    assert xs[j] >= start + span * (2880 + 124*3)/3600 - .02
    assert xs[j] - xs[j-1] > 3, "The failed interval must remain visible"
    # Plot height 124, 10 px at top and 8 at bottom. The overall scale is 900 B/s.
    def y(value):
        return 116 - 106*value/900

    assert min(row[2] for row in nodes) == pytest.approx(y(peak), abs=.02)
    assert nodes[-1][2] == pytest.approx(y(end), abs=.02)
    if peak == 900:
        assert max(row[2] for row in nodes) == pytest.approx(y(0), abs=.02)


def exercise():
    from playwright.sync_api import sync_playwright

    seed, live = chart_rows()
    all_rows = seed + [row for row in live if row]
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = browser.new_page(offline=True, service_workers="block", timezone_id="UTC")
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(3000)
        page.set_content(f"""
            <style>
              #dashboard-traffic {{ width:440px; }}
              #dashboard-traffic > svg {{ width:100%; height:124px; }}
            </style>
            <script type="application/json" id="atlas-history-seed" data-interval="60"
                    data-now="{NOW}">{json.dumps(seed)}</script>
            <div class="server-resources-main"><div class="resource-box network"></div></div>
        """)
        page.evaluate("""now => {
          window.elapsedMs = 0;
          performance.now = () => window.elapsedMs;
          Date.now = () => now*1000 + window.elapsedMs;
        }""", NOW)
        for script in ("metrics-core.js", "atlas-dashboard.js"):
            page.add_script_tag(content=(STATIC / script).read_text(encoding="utf-8"))
        page.evaluate("""rows => {
          for (const row of rows) {
            window.elapsedMs += 3000;
            const stamp = new Date(Date.now()).toISOString();
            const detail = row && {...row, sampled_at:stamp, network_sampled_at:stamp,
                                   response_at:stamp};
            document.dispatchEvent(new CustomEvent("fv:dashboard", {detail}));
          }
        }""", live)
        graph = page.locator("#dashboard-traffic")
        assert graph.evaluate("el => el.clientWidth") == 440
        assert int(graph.get_attribute("aria-valuemax")) == len(all_rows) - 1
        for direction, peak, end in [("down", 900, 139), ("up", 750, 63)]:
            path = graph.locator(f'path[data-metric="net_{direction}_bps"]').get_attribute("d")
            verify_trace(path, peak, end)
        # Walk the original timeline, including the samples omitted from the drawing.
        labels = graph.evaluate("""el => {
          const key = name => el.dispatchEvent(new KeyboardEvent("keydown", {key:name, bubbles:true}));
          const labels = [];
          key('Home');
          const max = Number(el.getAttribute("aria-valuemax"));
          for (let i=0; i<=max; i++) {
            labels.push(el.getAttribute("aria-valuetext"));
            key('ArrowRight');
          }
          return labels;
        }""")
        expected = []
        for row in all_rows:
            stamp = time.strftime("%H:%M:%S", time.gmtime(row["ts"]))
            expected.append(f"{stamp} · Приём {row['net_down_bps']} Б/с · Отдача {row['net_up_bps']} Б/с")
        assert labels == expected
        assert not errors
        browser.close()


if __name__ == "__main__":
    exercise()
