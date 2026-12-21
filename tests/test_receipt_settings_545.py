"""Persist the optional receipt-status rule through the real settings form and bot."""
import ast
import base64
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
from unittest.mock import patch


APP = Path(__file__).resolve().parents[1] / "app"
KEY = "RECEIPT_ALLOW_MISSING_STATUS"
FLAG = KEY.lower()
MARKER = "receipt_missing_status_present"


def test_receipt_settings_http(tmp_path):
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve())],
        cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def check_settings(work):
    from fastapi.testclient import TestClient
    from itsdangerous import TimestampSigner
    from test_server_alert_panel_543 import Controls

    sys.path.insert(0, str(APP))
    if os.name == "nt":
        lock = types.ModuleType("fcntl")
        lock.LOCK_EX, lock.LOCK_UN, lock.LOCK_SH, lock.LOCK_NB = 2, 8, 1, 4
        lock.flock = lambda *args: None
        sys.modules["fcntl"] = lock
    sys.modules["psycopg"] = types.ModuleType("psycopg")
    path = work / "config.py"
    template = (APP / "config.example.py").read_text(encoding="utf-8")
    path.write_text(template, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("config", path)
    config = sys.modules["config"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    config.WEB_PUBLIC_PREFIX = ""
    config.WEB_SECRET_KEY = "local-http-test-only"
    config.ADMIN_IDS = [11]
    config.DB_PATH = str(work / "unused.db")
    config.UPDATE_DIR = str(work / "updates")
    with patch("logging.FileHandler", lambda *a, **k: logging.NullHandler()), \
            patch("db.connect", side_effect=AssertionError("unexpected DB call")), \
            patch("init_db.migrate", return_value=None):
        import webapp as web
        import main

    assert web.CONFIG_PATH == path.resolve() and main.config is config
    restarts = []
    web.schedule_restart = lambda units, delay: restarts.append(units)
    web.audit = web.auth_security.prune = web.user_events.prune_events = lambda *a, **k: None
    web.inbound_selection_status_sync = lambda **k: {"ok": True, "items": []}
    web.user_events.unread_messages_summary = lambda **k: {"total": 0}
    web.update_manager.cached_update_info = lambda: {}
    web.update_manager.read_status = lambda: {"state": "idle"}
    web.update_manager.invalidate_update_cache = web.invalidate_snapshot_cache = lambda: None
    client = TestClient(web.app, base_url="https://testserver", follow_redirects=False)
    base = dict(csrf_token="local-test", service_name="TestVPN", web_username=config.WEB_USERNAME,
                admin_ids="11", settings_tab="payment", reminder_days="7,3,1,0")
    session = dict(auth=True, auth_version=web.auth_credentials_version(), user=config.WEB_USERNAME,
                   csrf_token=base["csrf_token"])
    cookie = TimestampSigner(config.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode()))
    client.cookies.set("session", cookie.decode())

    def check(expected, *, stored=True):
        response = client.get("/settings?tab=payment")
        assert response.status_code == 200
        block = response.text.split('id="payment"', 1)[1].split('</section>', 1)[0]
        assert "Мягкая проверка чеков без статуса" in block
        fields = Controls(block).inputs
        assert fields[MARKER]["type"] == "hidden" and fields[MARKER]["value"] == "1"
        assert fields[FLAG]["type"] == "checkbox" and fields[FLAG]["value"] == "1"
        assert ("checked" in fields[FLAG]) is expected
        values = [ast.literal_eval(node.value) for node in ast.parse(path.read_text(encoding="utf-8")).body
                  if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == KEY]
        assert len(values) == int(stored)
        if stored:
            assert values[0] is expected
        options = main.receipt_ocr_options()
        assert options["allow_missing_status"] is expected
        assert options["check_status"] and options["check_duplicate"] and config.RECEIPT_AUTO_APPROVE
        return {key: attrs["value"] for key, attrs in fields.items()
                if attrs.get("type") != "checkbox" or "checked" in attrs}

    def save(data):
        before = len(restarts)
        response = client.post("/settings", data={**base, **data})
        assert response.status_code == 303 and response.headers["location"] == "/settings?tab=payment"
        assert len(restarts) == before + 1 and "vpn-service-bot.service" in restarts[-1]

    # Fresh installation, then an upgrade with neither a stored key nor a new form.
    check(True)
    delattr(config, KEY)
    path.write_text("\n".join(line for line in template.splitlines() if not line.startswith(KEY)), encoding="utf-8")
    fields = check(True, stored=False)
    legacy = {key: value for key, value in fields.items() if key not in (FLAG, MARKER)}
    save(legacy)
    check(True, stored=False)
    save({**legacy, MARKER: "1"})
    check(False)
    save(legacy)
    check(False)
    save(fields)
    check(True)
    save(legacy)
    check(True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check_settings(Path(directory))
