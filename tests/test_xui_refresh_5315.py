"""Exercise a signed panel session with synthetic 3x-ui and local storage."""
import base64
import importlib.util
import json
import logging
import os
import re
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1] / "app"


def test_panel_post_write_checks(tmp_path):
    # Do not let a synthetic config or the cached app leak into other tests.
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())], cwd=tmp_path,
        capture_output=True, text=True, timeout=60, encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1", "DATABASE_URL": "", "FARGOVPN_DATABASE_URL": ""},
    )
    assert result.returncode == 0, result.stderr


def exercise_panel():
    from fastapi.testclient import TestClient
    from itsdangerous import TimestampSigner

    sys.path.insert(0, str(ROOT))
    if os.name == "nt":
        sys.modules["fcntl"] = MagicMock()
    spec = importlib.util.spec_from_file_location("config", ROOT / "config.example.py")
    cfg = importlib.util.module_from_spec(spec)
    sys.modules["config"] = cfg
    spec.loader.exec_module(cfg)
    cfg.BOT_TOKEN = cfg.MASTER_API_TOKEN = cfg.WEB_PUBLIC_PREFIX = cfg.DATABASE_URL = ""
    cfg.WEB_SECRET_KEY = "local-test-session"
    cfg.WEB_USERNAME = "test-admin"
    cfg.DB_PATH = str(Path.cwd() / "test.db")
    with patch("logging.FileHandler", return_value=logging.NullHandler()), \
            patch("psutil.net_io_counters", return_value=SimpleNamespace(bytes_recv=0, bytes_sent=0)):
        import webapp as web

    web.navigation = web.update_banner = lambda *a, **k: ""
    web.live_users = lambda: ([], {"stale": False})
    original_get_user = web.get_user
    web.get_user = lambda _: {"email": "Sample", "enable": True}
    web.audit = web.user_events.safe_record_event = Mock()
    web.database = MagicMock()
    web.registration_access.authorize_admin_user_sync = Mock()
    expires = 2000000000000
    web.ensure_subscription_sync = Mock(return_value=SimpleNamespace(
        email="Sample", expiry_time=expires, created=True,
    ))
    web.change_client_days_sync = Mock(return_value={"expiry_time": expires, "enable": True})
    web.set_client_status_sync = Mock()
    session = {"auth": True, "auth_version": web.auth_credentials_version(),
               "user": cfg.WEB_USERNAME, "csrf_token": "fixture-csrf"}
    cookie = TimestampSigner(cfg.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode())).decode()
    client = TestClient(web.app, base_url="https://testserver")
    client.cookies.set("session", cookie, domain="testserver.local", path="/")
    csrf = {"X-CSRF-Token": session["csrf_token"]}
    secret = "sensitive-private-3x-url"
    for path, data, write, enabled in (
        ("/users/new", {"tg_id": "42", "username": "Sample"}, web.ensure_subscription_sync, True),
        ("/users/42/days", {"days": "3"}, web.change_client_days_sync, True),
        ("/users/42/toggle", {}, web.set_client_status_sync, False),
    ):
        assert client.post(path, data=data).status_code == 403
        write.assert_not_called()
        observed = {"enable": enabled, "expiry_time": expires}
        fresh = {"by_email": {"sample": observed}, "stale": False}
        cases = [
            (fresh, False),
            ({**fresh, "stale": True}, True),
            ({**fresh, "error": secret}, True),
            (RuntimeError(secret), True),
            ({"by_email": {}}, True),
            ({"by_email": {"sample": {**observed, "enable": not enabled}}}, True),
        ]
        if enabled:
            cases.append(({"by_email": {"sample": {**observed, "expiry_time": 0}}}, True))
        for snapshot, warning in cases:
            write.reset_mock()
            web.fetch_and_sync = Mock(side_effect=[snapshot])
            response = client.post(path, data=data, headers=csrf, follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == "/users"
            write.assert_called_once()
            web.fetch_and_sync.assert_called_once_with(force=True, db_path=cfg.DB_PATH)
            page = client.get(response.headers["location"])
            assert page.status_code == 200 and secret not in page.text
            assert ('class="toast warn-toast"' in page.text) is warning
            assert ('class="toast"' in page.text) is not warning
            assert ("Не повторяйте действие" in page.text) is warning
            assert "Не повторяйте действие" not in client.get("/users").text

        write.side_effect = RuntimeError(secret)
        web.fetch_and_sync.reset_mock()
        rejection = client.post(path, data=data, headers=csrf)
        assert rejection.status_code == 502 and secret not in rejection.text
        web.fetch_and_sync.assert_not_called()

    with patch.object(web, "get_user", original_get_user):
        cursor = web.database.return_value.__enter__.return_value.execute
        cursor.return_value.fetchone.return_value = None
        cursor.reset_mock()
        assert client.get("/users/54321").status_code == 404
        assert not any(
            re.search(r"\b(?:INSERT|UPDATE|DELETE)\b", c.args[0], re.I)
            for c in cursor.call_args_list
        )
    web.ensure_subscription_sync.reset_mock()
    data = {"username": "Sample"}
    assert client.post("/users/new", data=data, headers=csrf).status_code == 400
    web.ensure_subscription_sync.assert_not_called()
    pattern = r'name="manual_request_id" value="([a-zA-Z0-9_-]{32})"'
    tokens = [re.search(pattern, client.get("/users/new").text)[1] for _ in range(2)]
    assert tokens[0] != tokens[1]
    data["manual_request_id"] = tokens[0]
    web.ensure_subscription_sync.side_effect = [
        SimpleNamespace(email="Sample", expiry_time=expires, created=True, tg_id=-123),
        web.ManualRequestAlreadyProcessed("duplicate"),
    ]
    web.fetch_and_sync = Mock(return_value=fresh)
    assert client.post("/users/new", data=data, headers=csrf, follow_redirects=False).status_code == 303
    assert client.post("/users/new", data=data, headers=csrf).status_code == 409
    assert [c.kwargs["manual_request_id"] for c in web.ensure_subscription_sync.call_args_list] == ["web:" + tokens[0]] * 2
    web.fetch_and_sync.assert_called_once()
    exercise_binding(web, client, csrf, TimestampSigner(cfg.WEB_SECRET_KEY), secret)


def exercise_binding(web, client, csrf, signer, secret):
    endpoint = "/api/users/42/xui-clients"
    records = [{"email": "Sample", "enable": True}]
    for snapshot, code in (
        (RuntimeError(secret), 502),
        (None, 502),
        ({"clients": records, "stale": True}, 503),
        ({"clients": records, "error": secret}, 503),
        ({"clients": records, "stale": False}, 200),
    ):
        web.fetch_snapshot_sync = Mock(side_effect=[snapshot])
        response = client.get(endpoint)
        web.fetch_snapshot_sync.assert_called_once_with(force=True)
        assert response.status_code == code and secret not in response.text
        data = response.json()
        if code == 200:
            assert data["ok"] and data["items"][0]["email"] == "Sample"
        else:
            assert not data["ok"] and data["items"] == []
            if code == 503:
                assert data["stale"] and "Повторите поиск" in data["detail"]

    bind = web.identity_migration.assign_existing_panel_client = Mock(return_value={})
    authorize = web.registration_access.authorize_admin_user_sync = Mock()
    path = "/users/42/bind-3xui"
    data = {"new_tg_id": "43", "email": "Sample", "confirm": "1"}
    assert client.post(path, data=data).status_code == 403
    assert client.post(path, data={**data, "confirm": "0"}, headers=csrf).status_code == 400
    bind.assert_not_called()
    for kind in ("good", "warn", "bad"):
        bind.reset_mock()
        authorize.reset_mock()
        bind.side_effect = RuntimeError(secret) if kind == "bad" else None
        authorize.side_effect = RuntimeError(secret) if kind == "warn" else None
        response = client.post(path, data=data, headers=csrf, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == ("/users/id/42" if kind == "bad" else "/users/id/43")
        flash = json.loads(base64.b64decode(signer.unsign(response.cookies["session"])))["flash"]
        assert flash["kind"] == kind and secret not in flash["message"]
        if kind == "warn":
            assert "статус Telegram" in flash["message"]
        bind.assert_called_once()
        assert authorize.call_count == (0 if kind == "bad" else 1)


if __name__ == "__main__":
    exercise_panel()
