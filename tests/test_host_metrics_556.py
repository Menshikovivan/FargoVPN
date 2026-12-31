"""Host-only Fail2ban evidence and delayed dashboard/monitor loads."""
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
if __name__ == "__main__":
    sys.path.insert(0, str(APP))
from services import fail2ban_status as service


@pytest.mark.parametrize(("output", "status"), [
    (b"LoadState=loaded\nActiveState=active", "active"),
    (b"ActiveState=inactive\nLoadState=loaded", "inactive"),
    (b"ActiveState=failed\nLoadState=loaded", "failed"),
    (b"ActiveState=inactive\nLoadState=not-found", "not-found"),
    (b"LoadState=masked\nActiveState=inactive", "masked"),
    (b"LoadState=loaded", "unknown"),
    (b"untrusted response", "unknown"),
])
def test_local_status_and_cache(monkeypatch, output, status):
    monkeypatch.setattr(service, "_snapshot", None)
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)) as call:
        result = service.host_fail2ban()
        assert result["status"] == status and result["source"] == "systemd"
        assert result == service.host_fail2ban()
        assert call.call_count == 1
        assert call.call_args.args[0][:3] == ["systemctl", "show", "fail2ban.service"]


@pytest.mark.parametrize("error", [OSError(), subprocess.TimeoutExpired("systemctl", 2)])
def test_missing_probe_is_not_missing_service(monkeypatch, error):
    monkeypatch.setattr(service, "_snapshot", None)
    with patch.object(subprocess, "run", side_effect=error):
        assert service.host_fail2ban()["label"] == "Нет данных"


def test_api_and_rendered_panel(tmp_path):
    subprocess.run([sys.executable, "-B", __file__, "server"], cwd=tmp_path, check=True, timeout=50)


def check_panel():
    from test_layout_551 import pages, CONTROL
    from test_panel_settings_551 import panel_client

    # A missing 3x-ui integration is independent from the local service.
    CONTROL["fail2ban"] = {"status": "not installed"}
    with patch.object(service, "_read_state", return_value="active"):
        html = {name:body.decode() for name, _, body in pages() if name in {"overview", "monitoring"}}
        assert 'id="mon-xui-fail2ban">Активен<' in html["monitoring"]
        for page, script in [("overview", "atlas-dashboard.js"), ("monitoring", "monitoring.js"),
                             ("monitoring", "atlas-monitor.js")]:
            assert html[page].index("/static/metrics-core.js") < html[page].index("/static/" + script)
        import webapp as web
        web._database_health = lambda: True
        client = panel_client(web)
        for endpoint in ("/api/system-status", "/api/xui-telemetry"):
            data = client.get(endpoint).json()
            assert data["fail2ban"] == {"source":"systemd", "status":"active", "label":"Активен"}
        data = client.get("/api/metrics").json()
        assert datetime.fromisoformat(data["response_at"]) >= datetime.fromisoformat(data["sampled_at"])


def test_delay_and_stale_points():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        page = browser.new_page(offline=True, service_workers="block")
        page.set_default_timeout(2500)
        page.set_content("""<script type="application/json" id="atlas-history-seed" data-interval="60"
             data-now="1800000000">[{"ts":1799999940,"net_down_bps":3,"net_up_bps":4}]</script>
             <div class="server-resources-main"><div class="resource-box network"></div></div>
             <div id="mon-load"></div><div id="mon-cpu"></div><div id="mon-xui-speed"></div>
             <div id="mon-xui-fail2ban"></div>""")
        page.evaluate("""() => {
          window.t=1800000002120;
          window.data = (lag=0) => ({response_at:new Date(t).toISOString(),
            sampled_at:new Date(t-lag).toISOString(),cpu:12,ram:50,net_up_bps:0,net_down_bps:420,
            status:{net_up_speed:0,net_down_speed:420,cpu:20},cache_seconds:30,
            fail2ban:{status:'active',label:'Активен'}});
          window.tick = async (lag=0) => {
            window.t+=10000;
            window.lag=lag;
            document.dispatchEvent(new CustomEvent('fv:dashboard',{detail:data(lag)}));
            await window.poll();
          };
          window.setTimeout=(fn,ms)=>{if(ms===10000) window.poll=fn; return 0;};
          window.fetch=async()=>({ok:true,json:async()=>data(window.lag)});
        }""")
        for js in ("metrics-core.js", "atlas-dashboard.js", "monitoring.js"):
            page.add_script_tag(content=(APP/"static"/js).read_text(encoding="utf-8"))
        assert page.locator("#mon-cpu").inner_text() == "12%"
        assert page.locator("#mon-xui-fail2ban").inner_text() == "Активен"
        for _ in range(3):
            page.evaluate("tick()")
            assert "Load" in page.locator("#mon-load").inner_text()
            assert "420" in page.locator("#mon-xui-speed").inner_text()
        chart = page.locator("#dashboard-traffic")
        assert chart.get_attribute("aria-valuemax") == "3"
        for lag in (3700000, -7200000):
            page.evaluate("lag => tick(lag)", lag)
            assert "недоступны" in page.locator("#mon-load").inner_text()
            assert page.locator("#mon-xui-speed").inner_text() == "—"
            assert chart.get_attribute("aria-valuemax") == "3"
        page.evaluate("tick()")
        assert chart.get_attribute("aria-valuemax") == "4"
        assert "Load" in page.locator("#mon-load").inner_text()
        browser.close()


if __name__ == "__main__":
    check_panel()
