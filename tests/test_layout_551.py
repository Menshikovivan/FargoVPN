"""Use the panel's real HTML, CSS and scripts with synthetic, offline inputs."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest

from test_panel_settings_551 import APP, load_panel, panel_client

WIDTHS = (320, 390, 768, 1440)
PAGES = {
    "overview": "/", "monitoring": "/monitoring", "users": "/users", "user": "/users/id/10",
    "payments": "/payments", "messages": "/messages?tg_id=10", "settings": "/settings",
    "new-user": "/users/new", "links": "/subscription-tools", "broadcast": "/broadcast",
    "updates": "/updates", "backups": "/backups", "logs": "/logs", "audit": "/audit",
    "reminders": "/reminders", "profile": "/profile", "diagnostics": "/diagnostics",
}
NODE = "ekaterinburg-international-production-gateway-0123"
CONTROL = {
    "status": dict(xray_state="running", xray_version="26.12.15", cpu=12, tcp_count=17480,
                   net_down_speed=128849018, net_up_speed=53687091),
    "fail2ban": {"status": "active"},
    "nodes": [dict(name=name, address=address, version="2.8.12", status="online",
                   latency_ms=180, net_down=128849018, net_up=53687091) for name, address in [
        ("Основной сервер", "192.0.2.7"), (NODE, NODE + ".example.test"),
    ]],
}
METRICS = dict(cpu=18, ram=57, disk=28, swap=2, ram_used=4321000000, ram_total=8192000000,
               swap_used=21300000, swap_total=1024000000, disk_free=78423316000,
               net_down="122,9 МБ/с", net_up="51,2 МБ/с", load1=1.42, load5=1.2, load15=1.11)


def pages():
    web = load_panel("")
    web.config.SERVICE_NAME = "FargoVPN"
    web.config.BOT_NEW_YEAR_THEME = "off"
    web.config.BACKUP_DIR = str(Path.cwd() / "backups")
    web.config.BACKUP_STATE_PATH = str(Path.cwd() / "backup-state.json")
    web.config.XUI_PANEL_URL = "https://panel.example.test"
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE users(tg_id, username, display_name, notes, email);
        CREATE TABLE telegram_profile_links(telegram_id,profile_tg_id);
        CREATE TABLE audit_log(id,actor,action,details,created_at DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE backup_runs(id,created_at,filename,telegram_ok,telegram_detail,error);
        CREATE TABLE webauthn_credentials(credential_id,label,created_at,last_used_at,device_type,backed_up,user_name);
        CREATE TABLE payments(
            id INTEGER PRIMARY KEY, tg_id DEFAULT 10, payer_tg_id DEFAULT 10,
            telegram_file_id DEFAULT 'sample', status DEFAULT 'pending', created_at DEFAULT CURRENT_TIMESTAMP,
            amount DEFAULT 300, expected_amount DEFAULT 300, receipt_amount, ocr_status, ocr_details,
            ocr_text, receipt_receiver, receipt_phone, receipt_date, last_error,
            quote_needs_review DEFAULT 0, auto_approved DEFAULT 0, purchased_days DEFAULT 30,
            activation_plan, activation_claim_v2
        );
        INSERT INTO payments(id, ocr_status, receipt_amount) VALUES
            (1, 'manual', 250), (2, 'passed', 300), (3, 'passed', 350), (4, 'manual', NULL);
        UPDATE payments SET status='processing', activation_plan='saved' WHERE id=2;
        UPDATE payments SET status='approved',receipt_amount=12500100 WHERE id=3;
        INSERT INTO audit_log(id,actor,action,details) VALUES(1,'admin','profile_update','Тестовое событие');
        INSERT INTO telegram_profile_links VALUES(11,10);
    """)
    users = [dict(tg_id=i, username=name, display_name=title, email=NODE + "@example.test",
                  traffic_used=987654321010, up=35700000000, down=951954321010, quota_remaining=None,
                  remaining_days=100, enable=True, online=i == 10, active=True, registered_at="2026-12-15",
                  last_event_id=41, incoming_events=3, outgoing_events=2, uuid="fixture", sub_id="sample",
                  expiry_time=2000000000000, registration_status="active")
             for i, name, title in [(10, "example_long_username_for_layout", "Тест длинного имени"),
                                    (11, "example", "Второй пример")]]
    for row in users:
        db.execute("INSERT INTO users VALUES (:tg_id,:username,:display_name,'',:email)", row)
    events = [dict(id=41, tg_id=10, text="Проверка длинной строки " + NODE*2, direction="in",
                   message_kind="message", created_at="2026-12-15 17:10:00", event_type="telegram_message")]
    web.database = lambda: db
    web.service_state = lambda name: "active"
    web.dashboard_users_snapshot = web.live_users = lambda: (users, {})
    web.dashboard_backup_status = lambda: dict(state="ok", label="Выполнено")
    web._dashboard_message_feed = lambda db: dict(today=3, items=[
        dict(id=41, tg_id=10, initials="ТЕ", name=users[0]["username"], preview=events[0]["text"], time="17:10")])
    web.get_user = lambda uid: users[0]
    web.fetch_client_extra_sync = lambda *a: dict(traffic={}, ips=[], error="")
    web.get_client_record_sync = lambda *a: {}
    web.fetch_control_snapshot_sync = lambda: CONTROL
    web.billing.expected_payment_amount = lambda *a: 300
    web.billing.linked_count = lambda *a: 2
    web.referral_rewards.referral_stats = lambda *a, **k: {}
    web.user_events.mark_conversation_opened = web.user_events.mark_messages_read = lambda *a, **k: None
    web.user_events.recent_events = web.user_events.all_events = lambda *a, **k: events
    web.user_events.conversation_users = lambda **k: [users[0], dict(users[0], tg_id=1234567890)]
    web.user_events.count_events = lambda **k: len(events)
    web.broadcast_manager.read_status = web.restore_manager.read_restore_state = lambda: {}
    web.update_banner = lambda: ""
    web.update_manager.read_status = lambda: {"state": "idle"}
    web.update_manager.list_preupdate_backups = lambda: []
    web.update_manager.latest_local_update = lambda: None
    web.update_manager.check_available_update = lambda **k: {}
    web.update_manager.publisher_enabled = lambda: False
    web.fetch_and_sync = lambda **k: {"clients": []}
    web.httpx.get = lambda *a, **k: NS(json=lambda: {"ok": True})
    web.service_audit.audit = lambda: {"healthy": True}
    web.platform_diagnostics.build_report = lambda **k: {
        key: {"healthy": True} for key in ("database", "storage", "config_permissions", "updates", "traffic")}
    web.shutil = NS(which=lambda _: None)
    memory = NS(percent=57, used=4321000000, total=8192000000)
    web.psutil = NS(cpu_percent=lambda: 18, virtual_memory=lambda: memory, swap_memory=lambda: memory,
                    disk_usage=lambda _: NS(percent=28, free=78423316000), getloadavg=lambda: (1.42, 1.2, 1.11),
                    boot_time=lambda: 1796800000, net_io_counters=lambda: NS(bytes_recv=12345, bytes_sent=12345),
                    process_iter=lambda _: [NS(info=dict(pid=120034+i, name=name, cpu_percent=100.1, memory_percent=30.5))
                                            for i, name in enumerate(("postgres", "xray", NODE))])
    client = panel_client(web)
    for name, url in PAGES.items():
        response = client.get(url)
        assert response.status_code == 200, (name, response.status_code)
        yield name, url, response.content
    db.close()


def test_console_on_narrow_and_wide_screens(tmp_path):
    pytest.importorskip("playwright.sync_api")
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], check=True,
                   cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"}, timeout=110)


MEASURE = r"""() => {
    const main = document.querySelector("main");
    const width = document.documentElement.clientWidth;
    const items = [...main.querySelectorAll("*")].filter(e => e.clientWidth > 5 && e.clientHeight > 5);
    const name = e => (e.id ? "#"+e.id : e.localName+"."+[...e.classList].slice(0,2).join("."));
    const descriptor = e => name(e.parentElement)+" "+name(e);
    const over = {}, cut = {}, overlap = [], outside = [];
    for (const e of items) {
        const rect = e.getBoundingClientRect();
        const s = getComputedStyle(e);
        if (e.closest("details:not([open])") && !e.closest("summary")) continue;
        if (!e.matches("textarea,input,select") && e.scrollWidth > e.clientWidth + 2 && s.textOverflow!=="ellipsis") {
            over[descriptor(e)] = [e.clientWidth,e.scrollWidth,s.overflowX];
        }
        if (e.matches("button,.button,summary,h1,h2,.value,.badge,a,.metric,.dash-kpi,.section-title")
            && e.scrollHeight > e.clientHeight+3 && !e.matches("a:has(svg)")) {
            cut[descriptor(e)] = [e.clientHeight,e.scrollHeight,s.overflowY];
        }
        if ((rect.right>width+2 || rect.left<-2) && !e.closest(".table-wrap,pre,.tabs")) outside.push(descriptor(e));
    }
    const controls = items.filter(e => e.matches("button,a,input,select,textarea,summary") && !e.closest("details:not([open]) > :not(summary)"));
    for (let i=0;i<controls.length;i++) {
        const a = controls[i], r = a.getBoundingClientRect();
        if (getComputedStyle(a).visibility!=="visible") continue;
        for (const b of controls.slice(i+1)) {
            if (a.contains(b)||b.contains(a)||getComputedStyle(b).visibility!=="visible") continue;
            const t=b.getBoundingClientRect();
            if (Math.min(t.right,r.right)-Math.max(t.left,r.left)>3 && Math.min(t.bottom,r.bottom)-Math.max(t.top,r.top)>3)
                overlap.push([descriptor(a),descriptor(b)]);
        }
    }
    const broken = {}, placeholders = [];
    const ctx = document.createElement('canvas').getContext('2d');
    for (const e of main.querySelectorAll('.messages-toolbar input[type=search],#messages-dialog-filter')) {
        // The narrow conversation view has a separate, independently tested list screen.
        if (!e.clientWidth || !e.clientHeight) continue;
        const s = getComputedStyle(e);
        ctx.font = s.font;
        if (ctx.measureText(e.placeholder).width > e.clientWidth-parseFloat(s.paddingLeft)-parseFloat(s.paddingRight))
            placeholders.push(e.placeholder);
    }
    for (const e of main.querySelectorAll('h1,h2,.message-user-main>span,.mon-processes td:not(:nth-child(2)),#mon-xui-nodes-card th,#mon-xui-nodes td:nth-child(n+5),.badge,.button,button')) {
        if (!e.clientWidth || !e.clientHeight || e.childElementCount || !e.textContent || e.childNodes.length!==1) continue;
        const range = document.createRange();
        for (const word of e.textContent.matchAll(/[\p{Letter}\p{Number}#.,%]+/gu)) {
            if (word[0].length<2) continue;
            range.setStart(e.firstChild,word.index); range.setEnd(e.firstChild,word.index+word[0].length);
            if (new Set([...range.getClientRects()].map(r=>Math.round(r.top))).size>1) broken[descriptor(e)]=word[0];
        }
    }
    return {extra: Math.max(document.documentElement.scrollWidth-width,main.scrollWidth-main.clientWidth),
            over, cut, overlap, outside: [...new Set(outside)], broken, placeholders};
}"""


def assert_user_actions(page):
    # The sidebar and the title take different amounts of room across viewports
    # and fonts. Derive the available edges independently of the menu's width.
    issues = page.locator(".page-header > .user-tools").evaluate(r"""tools => {
        const header = tools.parentElement, title = header.firstElementChild.getBoundingClientRect();
        const actions = tools.querySelector(':scope > .actions');
        const problems = [], tolerance = 1; // fractional CSS pixel rounding
        const rect = e => e.getBoundingClientRect();
        function content(e) {
            const r = rect(e), s = getComputedStyle(e);
            return {left:r.left + parseFloat(s.borderLeftWidth) + parseFloat(s.paddingLeft),
                    right:r.right - parseFloat(s.borderRightWidth) - parseFloat(s.paddingRight)};
        }
        function edges(name, actual, expected) {
            for (const edge of ['left', 'right']) {
                if (Math.abs(actual[edge] - expected[edge]) > tolerance)
                    problems.push([name, edge, actual[edge], expected[edge]]);
            }
        }
        edges('header', rect(header), content(header.closest('main')));
        const area = content(header), box = rect(tools);
        if (box.top < title.bottom && box.bottom > title.top)
            area.left = title.right + (parseFloat(getComputedStyle(header).columnGap) || 0);
        edges('tools', box, area);
        edges('actions', rect(actions), content(tools));

        const expected = new Set(['/users/expiry-snapshots', '/subscription-tools', '/broadcast',
                                  '/users/import-identities', '/users/import-to-3xui', '/users/new']);
        const bounds = rect(actions), seen = [];
        for (const el of actions.querySelectorAll('a,button')) {
            const target = el.getAttribute('href') || el.form?.getAttribute('action');
            if (!expected.delete(target)) problems.push(['unexpected action', target]);
            const r = rect(el);
            const hit = document.elementFromPoint(r.left + r.width/2, r.top + r.height/2);
            if (!el.checkVisibility({opacityProperty:true, visibilityProperty:true}) ||
                !r.width || !r.height || !el.textContent.trim() || el.disabled || !el.contains(hit))
                problems.push(['hidden or covered', target]);
            if (r.left < bounds.left - tolerance || r.right > bounds.right + tolerance ||
                r.top < bounds.top - tolerance || r.bottom > bounds.bottom + tolerance ||
                el.scrollWidth > el.clientWidth + tolerance || el.scrollHeight > el.clientHeight + tolerance)
                problems.push(['clipped', target]);
            for (const [other, b] of seen) {
                if (Math.min(r.right,b.right) - Math.max(r.left,b.left) > tolerance &&
                    Math.min(r.bottom,b.bottom) - Math.max(r.top,b.top) > tolerance)
                    problems.push(['overlap', target, other]);
            }
            seen.push([target, r]);
        }
        if (expected.size) problems.push(['missing actions', ...expected]);
        return problems;
    }""")
    assert not issues, (page.viewport_size, issues)


def audit(output=None):
    from playwright.sync_api import sync_playwright
    html = list(pages())
    documents = {urlsplit(path).path: body for _, path, body in html}

    def local(route):
        path = urlsplit(route.request.url).path
        if path in documents:
            return route.fulfill(content_type="text/html; charset=utf-8", body=documents[path])
        if path.startswith("/static/"):
            asset = (APP / path.lstrip("/")).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
        route.fulfill(json={"/api/xui-telemetry": CONTROL, "/api/metrics": METRICS,
                            "/api/online-metrics": {"online": 2}}.get(path, {"ok": True, "data": {}}))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("FARGOVPN_CHROMIUM") or None)
        rows = {}
        for width in WIDTHS:
            page = browser.new_page(viewport={"width": width, "height": 900}, service_workers="block",
                                    is_mobile=width < 900, has_touch=width < 900)
            page.set_default_timeout(3500)
            page.route("**/*", local)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            for name, url, _ in html:
                if name == "monitoring":
                    page.clock.install()
                page.goto("https://testserver" + url)
                if name == "monitoring":
                    page.locator("#net-btn-3").click()
                    page.wait_for_selector("#monitor-chart svg", state="attached")
                    # Live charts become visible once two genuine poll responses arrive.
                    page.clock.fast_forward(11000)
                    page.wait_for_selector("#monitor-chart svg")
                    page.evaluate("document.querySelectorAll('.mon-processes,#mon-xui-nodes-card').forEach(e=>e.open=true)")
                    assert page.locator("#mon-xui-nodes tr").count() == 2
                    assert page.locator(".mon-processes tbody tr").count() == 3
                if name == "users":
                    page.evaluate("document.querySelector('.user-tools').open=true")
                    assert_user_actions(page)
                if name == "messages":
                    assert page.locator(".message-user-main > span").last.text_content() == "#1234567890"
                tabs = page.locator("[data-tab]").evaluate_all("aa=>aa.map(a=>a.dataset.tab)") if name == "settings" else [""]
                for tab in tabs:
                    if tab:
                        page.evaluate("t=>document.querySelector('#settings-tab-'+t).click()", tab)
                        page.wait_for_selector("#" + tab, state="visible")
                    key = f"{width}-{name}" + ("-" + tab if tab else "")
                    rows[key] = page.evaluate(MEASURE)
                    if output and tab in ("", "bot", "notifications"):
                        page.screenshot(path=output / f"{key}.png", animations="disabled")
                        if name == "monitoring":
                            for area, selector in (("processes", ".mon-processes"), ("nodes", "#mon-xui-nodes-card")):
                                page.locator(selector).screenshot(path=output / f"{key}-{area}.png")
                    if name == "users":
                        page.locator(".row-more > summary").first.click()
                        menu = page.locator(".row-more-menu").first
                        menu.scroll_into_view_if_needed()
                        bounds = menu.bounding_box()
                        assert 0 <= bounds["x"] <= width-bounds["width"]+1, bounds
                        if output:
                            page.screenshot(path=output / f"{key}-actions.png")
            assert not errors, (width, errors)
            page.close()
        browser.close()
    if output:
        (output / "results.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
    for key, metrics in rows.items():
        assert metrics["extra"] <= 1, (key, metrics)
        assert not metrics["overlap"] and not metrics["outside"], (key, metrics)
        assert not metrics["placeholders"], (key, metrics)
        if key.endswith(("-users", "-monitoring", "-messages")):
            assert not metrics["broken"] and not metrics["cut"] and not metrics["over"], (key, metrics)
    assert len(rows) == len(WIDTHS) * (len(PAGES) + 6)


if __name__ == "__main__":
    destination = sys.argv[1] if len(sys.argv) > 1 else None
    out = Path(destination).resolve() if destination else None
    if out:
        out.mkdir(exist_ok=True, parents=True)
    audit(out)
