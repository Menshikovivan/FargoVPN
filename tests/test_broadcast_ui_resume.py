"""Synthetic broadcast status, stale polling and double-submit checks. No external requests."""
import ast
import html
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


APP = Path(__file__).resolve().parents[1] / "app"


def render(monkeypatch, status, busy=None):
    names = {"_broadcast_panel_status", "broadcast_page", "broadcast_status_api"}
    tree = ast.parse((APP / "webapp.py").read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if getattr(node, "name", "") in names]
    for node in nodes:
        node.decorator_list = []
    monkeypatch.setitem(sys.modules, "log_security", SimpleNamespace(redact=lambda s: s.replace("secret", "***")))
    manager = SimpleNamespace(read_status=lambda: status,
                              broadcast_busy=busy or (lambda data: data.get("state") in {"queued", "running"}))
    env = dict(globals(), config=SimpleNamespace(), broadcast_manager=manager, Request=object,
               require_auth=lambda request: None, page=lambda req, title, body, tab, script: (body, script))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "webapp.py", "exec"), env)
    return (*env["broadcast_page"](None), env["broadcast_status_api"](None))


def test_resumed_status_displays_unconfirmed_separately_and_omits_private_fields(monkeypatch):
    body, script, api = render(monkeypatch, dict(
        state="completed", job_id="sample", revision=8, total=42, processed=42,
        delivered=40, failed=1, uncertain=1, resume_count=1, actor="admin:901234",
        failure_examples=["901234: chat not found", "Некорректный TG ID: 901234"],
        last_error="901234: secret", error="secret", internal_ids=[901234],
    ))
    assert api["uncertain"] == api["failed"] == 1
    assert "901234" not in body + script + str(api) and "secret" not in body + script + str(api)
    assert "chat not found" in body
    assert 'id="broadcast-state" class="badge warn"' in body
    assert 'id="broadcast-uncertain">1<' in body
    assert 'id="broadcast-resume" class="muted" hidden' not in body


def test_server_checks_resume_marker_before_filtering_the_status(monkeypatch):
    status = dict(state="running", resume_version=1, updated_at="2000-01-01T00:00:00+00:00")
    body, _, api = render(monkeypatch, status, busy=lambda data: data.get("resume_version") == 1)
    assert 'id="broadcast-start" disabled' in body
    assert "resume_version" not in api


def test_broadcast_ui_ignores_stale_get_and_recovers_after_timeout(monkeypatch):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    body, script, _ = render(monkeypatch, {})
    # The inline page script binds first. Load the real shared panel script too:
    # its old fallback submit handler must not send a second POST.
    fake = """<script>
    window.posts=[]; window.checks=0; window.confirm=()=>{ checks++; return true; };
    window.XMLHttpRequest=class {
      constructor(){this.upload={};}
      open(method){this.method=method;} setRequestHeader(){}
      send(){posts.push(this);}
    };
    window.fetch=(url,options)=>new Promise((resolve,reject)=>{
      window.finishGet=payload=>resolve({ok:true,json:async()=>payload});
      options.signal.addEventListener('abort',()=>reject(options.signal.reason));
    });
    </script>"""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("FARGOVPN_CHROMIUM") or pw.chromium.executable_path)
        page = browser.new_page(offline=True, service_workers="block")
        page.route("**/*", lambda route: route.abort())
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.clock.install()
        panel = (APP / "static/panel.js").read_text(encoding="utf-8")
        page.set_content(body + fake + script + "<script>" + panel + "</script>")
        page.clock.fast_forward(700)
        page.evaluate("""() => {
            const form=document.getElementById('broadcast-form');
            form.elements.message.value='test';
            form.elements.confirm.checked=true;
            form.requestSubmit(); form.requestSubmit();
        }""")
        start = page.locator("#broadcast-start")
        assert start.is_disabled()
        assert page.evaluate("[checks,posts.length,posts[0].method]") == [1, 1, "POST"]
        page.evaluate("""() => {
            posts[0].status=202;
            posts[0].responseText=JSON.stringify({ok:true,status:{job_id:'new',revision:2,state:'queued'}});
            posts[0].onload();
            finishGet({job_id:'old',revision:99,state:'completed'});
        }""")
        assert start.is_disabled() and page.locator("#broadcast-state").inner_text() == "В очереди"
        page.clock.fast_forward(800)
        page.evaluate("finishGet({job_id:'new',revision:3,state:'running',resume_count:1,processed:25})")
        assert page.locator("#broadcast-resume").is_visible()
        page.clock.fast_forward(800)
        page.evaluate("finishGet({job_id:'new',revision:2,state:'completed',processed:0})")
        assert start.is_disabled() and page.locator("#broadcast-processed").inner_text() == "25"
        page.clock.fast_forward(800)
        page.clock.fast_forward(10100)
        assert page.locator("#broadcast-stale").is_visible() and start.is_disabled()
        page.clock.fast_forward(800)
        page.evaluate("finishGet({job_id:'new',revision:4,state:'completed',uncertain:1,failed:0,resume_count:1})")
        assert start.is_enabled() and page.locator("#broadcast-stale").is_hidden()
        assert page.locator("#broadcast-uncertain-tag").is_visible()
        assert page.locator("#broadcast-failed").inner_text() == "0"
        assert not errors
        browser.close()
