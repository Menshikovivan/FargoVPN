"""Console integration: prefix-safe stylesheet URLs and PWA asset delivery."""
import ast
from pathlib import Path
import hashlib
import html
import re
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]

def _namespace(prefix):
    source = ast.parse((ROOT / "app/webapp.py").read_text(encoding="utf-8"))
    functions = [node for node in source.body if isinstance(node, ast.FunctionDef) and node.name in {"page", "_panel_asset_version", "_brand_mark"}]
    atlas_constants = [node for node in source.body if isinstance(node, ast.Assign)
                       and any(isinstance(t, ast.Name) and t.id in {"_ATLAS_ASSETS", "_ATLAS_FILES"}
                               for t in node.targets)]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *atlas_constants, *functions], type_ignores=[])
    env = dict(html=html, re=re, hashlib=hashlib, APP_DIR=ROOT / "app",
               update_manager=SimpleNamespace(current_version=lambda: (ROOT / "app/VERSION").read_text().strip()),
               config=SimpleNamespace(SERVICE_NAME="FargoVPN"),
               public_path=lambda path: prefix + path, update_banner=lambda: "", pop_flash=lambda request: "",
               navigation=lambda active, *, unread_total=None: "", session_csrf_token=lambda request: "qa-csrf")
    exec(compile(ast.fix_missing_locations(module), "actual-panel-shell", "exec"), env)
    return env


def test_console_mobile_asset_is_linked_for_prefixed_and_root_panels():
    for prefix in ("", "/panel"):
        env = _namespace(prefix)
        for active in ("", "messages"):
            document = env["page"](None, "Тест", '<form><input id="q" name="q"></form>', active)
            links = re.findall(r'<link rel="stylesheet" href="([^"?]+)', document)
            expected = ["panel.css", "console-grid.css", "console-mobile.css"]
            if active:
                expected.extend(["atlas.css", "atlas-chat.css", "atlas-reactions.css"])
            assert links == [prefix + "/static/" + filename for filename in expected]
            assert all((ROOT / "app" / "static" / filename).is_file() for filename in expected)
            assert document.index("panel.css") < document.index("console-mobile.css")
            assert '<input id="q" name="q">' in document
            assert 'viewport-fit=cover' in document


def test_console_mobile_asset_participates_in_cache_fingerprint(tmp_path):
    env = _namespace("")
    static = tmp_path / "static"
    static.mkdir()
    css = static / "console-mobile.css"
    css.write_text("a{}")
    env["APP_DIR"] = tmp_path
    before = env["_panel_asset_version"]()
    css.write_text("a{min-height:44px}")
    assert env["_panel_asset_version"]() != before
    for name in env["_ATLAS_FILES"]:
        old = env["_panel_asset_version"]()
        (static / name).write_bytes(b"fixture")
        assert env["_panel_asset_version"]() != old, name


def test_service_worker_precaches_the_console_layout_asset():
    worker = (ROOT / "app/service-worker.js").read_text(encoding="utf-8")
    assert '`${BASE}static/console-mobile.css?v=${VERSION}`' in worker
    assert (ROOT / "app/static/console-mobile.css").is_file()
    assert '`${BASE}static/atlas.css?v=${VERSION}`' in worker
    assert '`${BASE}static/fargo-atlas.png`' in worker
