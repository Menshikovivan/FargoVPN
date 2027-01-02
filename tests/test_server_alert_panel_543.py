"""Exercise the real settings routes and config writer with no live services."""
import ast
import base64
from html.parser import HTMLParser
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


def test_server_alert_settings_http(tmp_path):
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve())],
        cwd=tmp_path, env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


class Controls(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = {}
        self.options = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "input":
            self.inputs[fields["name"]] = fields
        if tag == "option":
            self.options.append(fields)
        if fields.get("id") == "server-recipient-warning":
            self.warning = "hidden" not in fields


def check_panel(work):
    from fastapi.testclient import TestClient
    from itsdangerous import TimestampSigner

    sys.path.insert(0, str(APP))
    if os.name == "nt":
        lock = types.ModuleType("fcntl")
        lock.LOCK_EX, lock.LOCK_UN, lock.LOCK_SH, lock.LOCK_NB = 2, 8, 1, 4
        lock.flock = lambda *args: None
        sys.modules["fcntl"] = lock
    sys.modules["psycopg"] = types.ModuleType("psycopg")
    # Simulate an existing installation without any of the new keys.
    path = work / "config.py"
    template = (APP / "config.example.py").read_text(encoding="utf-8")
    path.write_text("\n".join(line for line in template.splitlines() if not line.startswith("SERVER_ALERT_")), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("config", path)
    config = sys.modules["config"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    config.WEB_PUBLIC_PREFIX = ""
    config.WEB_SECRET_KEY = "local-http-test-only"
    config.ADMIN_IDS = [11, 22]
    config.DB_PATH = str(work / "unused.db")
    config.UPDATE_DIR = str(work / "updates")
    with patch("logging.FileHandler", lambda *a, **k: logging.NullHandler()):
        import webapp as web
    from services.server_alerts import SWITCHES, THRESHOLDS

    assert web.CONFIG_PATH == path.resolve()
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
                admin_ids="11,22", settings_tab="notifications", reminder_days="7,3,1,0")
    limits = {key.lower(): str(hi) for key, (_, _, hi) in THRESHOLDS.items()}
    fields = dict(base, **limits, server_alerts_present="1", server_alerts_schema="3", server_alert_admin_id="22")
    switches = {key.lower() for key in SWITCHES}
    assert len(switches) == 7 and len(limits) == 9

    def page():
        response = client.get("/settings?tab=notifications")
        assert response.status_code == 200 and 'id="push-preferences"' in response.text
        block = response.text.split('id="notifications"', 1)[1].split('id="server-telegram"', 1)[1].split('</section>', 1)[0]
        assert "Сервер · Telegram" in block and "push-detached" not in block
        assert "Ошибки разрешения имён в DNS" in block and "Некорректные имена в DNS-запросах" in block
        return Controls(block)

    def disk():
        return {node.targets[0].id: ast.literal_eval(node.value)
                for node in ast.parse(path.read_text(encoding="utf-8")).body
                if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id.startswith("SERVER_ALERT_")}

    def post(data, *, valid=True):
        before = len(restarts)
        previous = path.read_bytes()
        response = client.post("/settings", data=data)
        assert response.status_code == 303 and response.headers["location"] == "/settings?tab=notifications"
        assert len(restarts) == before + int(valid), client.get("/settings").text[:1000]
        if not valid:
            assert path.read_bytes() == previous

    for reply in (client.get("/settings"), client.post("/settings", data=fields)):
        assert reply.status_code == 303 and reply.headers["location"] == "/login"
    session = dict(auth=True, auth_version=web.auth_credentials_version(), user=config.WEB_USERNAME, csrf_token=base["csrf_token"])
    cookie = TimestampSigner(config.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode()))
    client.cookies.set("session", cookie.decode())
    assert client.post("/settings", data={**fields, "csrf_token": "bad"}).status_code == 403
    assert not restarts and not disk()
    initial = page()
    assert initial.warning and [v["value"] for v in initial.options] == ["", "0", "11", "22"]
    assert initial.inputs["server_alerts_present"]["value"] == "1"
    assert initial.inputs["server_alerts_schema"]["value"] == "3"
    assert initial.inputs["server_alert_disk_ms"]["value"] == "100"
    assert initial.inputs["server_alert_disk_seconds"]["value"] == "300"
    assert initial.inputs["server_alert_disk_seconds"]["min"] == "5"
    assert {k for k, v in initial.inputs.items() if "checked" in v and v.get("role") == "switch"} == switches
    for key, bounds in THRESHOLDS.items():
        attrs = initial.inputs[key.lower()]
        assert tuple(int(attrs[k]) for k in ("value", "min", "max")) == bounds

    # An administrator who disabled DNS in 5.4.3 must see both switches off on upgrade.
    old_server = {k: v for k, v in fields.items() if not k.startswith("server_alert_disk_")}
    old_server["server_alerts_schema"] = "2"
    legacy = {k: v for k, v in old_server.items() if k not in ("server_alerts_schema", "server_alert_dns_invalid_count")}
    legacy["server_alert_dns_count"] = "37"
    post(legacy)
    assert not any(key.startswith("SERVER_ALERT_DNS_INVALID_") for key in disk())
    assert not any(key.startswith("SERVER_ALERT_DISK_") for key in disk())
    inherited = page()
    for kind in ("dns", "dns_invalid"):
        assert "checked" not in inherited.inputs[f"server_alert_{kind}_enabled"]
        assert inherited.inputs[f"server_alert_{kind}_count"]["value"] == ("37" if kind == "dns" else "100")

    # Save the two rules independently, then submit an older tab with a different threshold.
    post({**fields, "server_alert_dns_count": "41", "server_alert_dns_invalid_enabled": "1",
          "server_alert_dns_invalid_count": "7"})
    assert disk()["SERVER_ALERT_DNS_COUNT"] == 41 and disk()["SERVER_ALERT_DNS_INVALID_COUNT"] == 7
    post(legacy)
    migrated = disk()
    assert migrated["SERVER_ALERT_DNS_ENABLED"] is False and migrated["SERVER_ALERT_DNS_COUNT"] == 37
    assert migrated["SERVER_ALERT_DNS_INVALID_ENABLED"] is True and migrated["SERVER_ALERT_DNS_INVALID_COUNT"] == 7
    distinct = page()
    assert "checked" not in distinct.inputs["server_alert_dns_enabled"]
    assert "checked" in distinct.inputs["server_alert_dns_invalid_enabled"]
    assert distinct.inputs["server_alert_dns_invalid_count"]["value"] == "7"

    # A tab left open in 5.5.7 must preserve both explicit choices and custom thresholds.
    for on in (True, False):
        post({**fields, "server_alert_disk_seconds": "360", "server_alert_disk_ms": "125",
              **({"server_alert_disk_enabled": "1"} if on else {})})
        post(old_server)
        assert disk()["SERVER_ALERT_DISK_ENABLED"] is on
        assert disk()["SERVER_ALERT_DISK_MS"] == 125 and disk()["SERVER_ALERT_DISK_SECONDS"] == 360
        assert ("checked" in page().inputs["server_alert_disk_enabled"]) is on
    post({**old_server, "server_alert_disk_ms": "150"}, valid=False)
    post({**old_server, "server_alerts_schema": "3"}, valid=False)
    # A previously disabled disk alert with a custom short interval must stay off.
    post({**fields, "server_alert_disk_seconds": "10", "server_alert_disk_ms": "400"})
    post(old_server)
    saved = disk()
    assert saved["SERVER_ALERT_DISK_ENABLED"] is False
    assert saved["SERVER_ALERT_DISK_MS"] == 400 and saved["SERVER_ALERT_DISK_SECONDS"] == 10
    controls = page().inputs
    assert "checked" not in controls["server_alert_disk_enabled"]
    assert controls["server_alert_disk_ms"]["value"] == "400"
    assert controls["server_alert_disk_seconds"]["value"] == "10"
    for seconds in ("5", "29"):
        post({**fields, "server_alert_disk_enabled": "1", "server_alert_disk_ms": "500",
              "server_alert_disk_seconds": seconds})
        saved = disk()
        assert saved["SERVER_ALERT_DISK_ENABLED"] is True
        assert saved["SERVER_ALERT_DISK_MS"] == 500 and saved["SERVER_ALERT_DISK_SECONDS"] == int(seconds)
        controls = page().inputs
        assert "checked" in controls["server_alert_disk_enabled"]
        assert controls["server_alert_disk_ms"]["value"] == "500"
        assert controls["server_alert_disk_seconds"]["value"] == seconds
    enabled = {"server_alert_cpu_enabled", "server_alert_dns_enabled"}
    post({**fields, **dict.fromkeys(enabled, "1")})
    expected = {key: key.lower() in enabled for key in SWITCHES}
    expected.update({key: int(limits[key.lower()]) for key in THRESHOLDS}, SERVER_ALERT_ADMIN_ID=22)
    assert disk() == expected
    reopened = page()
    assert not reopened.warning and [v["value"] for v in reopened.options if "selected" in v] == ["22"]
    assert {k for k, v in reopened.inputs.items() if "checked" in v} == enabled
    assert all(reopened.inputs[k]["value"] == v for k, v in limits.items())
    for bad in ({"server_alert_disk_ms": "0"}, {"server_alert_disk_ms": "60001"},
                {"server_alert_disk_seconds": "4"}, {"server_alert_disk_seconds": "3601"},
                {"server_alert_disk_enabled": "unsafe"}, {"server_alert_cpu_percent": "100"}, {"server_alert_cpu_seconds": "9"},
                {"server_alert_gc_count": "1.5"}, {"server_alert_go_percent": ""},
                {"server_alert_memory_events": "0"}, {"server_alert_dns_count": "1000001"},
                {"server_alert_dns_invalid_count": "0"}, {"server_alert_dns_invalid_count": "1000001"},
                {"server_alert_dns_invalid_enabled": "unsafe"}, {"server_alerts_schema": "unknown"},
                {"server_alert_gc_enabled": "unsafe"}, {"server_alert_admin_id": "33"}, {"admin_ids": "11"}):
        post({**fields, **bad}, valid=False)
    post({**legacy, "server_alerts_schema": "2"}, valid=False)  # Missing a required threshold.
    post({**legacy, "server_alert_dns_invalid_count": "7"}, valid=False)  # Inconsistent schema.
    post(base)  # A page left open before the upgrade must not clear current rules.
    assert disk() == expected
    post(fields)  # All switches unchecked still persists every threshold.
    expected.update(dict.fromkeys(SWITCHES, False))
    assert disk() == expected
    post({**base, "admin_ids": "11"})
    assert disk() == expected and page().warning
    post({**fields, "admin_ids": "11", "server_alert_admin_id": "0"})
    assert disk()["SERVER_ALERT_ADMIN_ID"] == 0 and not page().warning

    # 5.4.8 uses the same recipient and form. Old tabs cannot uncheck new rules.
    from services import cascade_alerts, node_alerts

    def node_page():
        html = client.get("/settings?tab=notifications").text
        return Controls(html.split('id="node-telegram"', 1)[1].split('</section>', 1)[0]).inputs

    controls = node_page()
    assert controls["node_alerts_schema"]["value"] == "3"
    assert controls["cascade_alerts_schema"]["value"] == "1"
    for key in (*node_alerts.SWITCHES, *cascade_alerts.SWITCHES):
        switch = controls[key.lower()]
        assert switch["role"] == "switch" and "checked" in switch
    for key, bounds in (node_alerts.THRESHOLDS | cascade_alerts.THRESHOLDS).items():
        assert tuple(int(controls[key.lower()][k]) for k in ("value", "min", "max")) == bounds
    submitted = {**fields, **{key: control["value"] for key, control in controls.items()}}
    post(submitted)
    persisted = disk()
    assert all(persisted[f"SERVER_ALERT_TRAFFIC_{code}_MBIT"] == 250 for code in ("BY", "LV", "DE"))
    assert persisted["SERVER_ALERT_NODE_CONFIG_SECONDS"] == persisted["SERVER_ALERT_TRAFFIC_SECONDS"] == 300
    assert persisted["SERVER_ALERT_TRAFFIC_PERCENT"] == 80
    assert persisted["SERVER_ALERT_CLIENT_GIB"] == 10 and persisted["SERVER_ALERT_CLIENT_MINUTES"] == 15
    assert persisted["SERVER_ALERT_NODE_OFFLINE_SECONDS"] == 90
    assert persisted["SERVER_ALERT_XRAY_DOWN_SECONDS"] == 30
    assert persisted["SERVER_ALERT_CASCADE_RTT_MS"] == 150
    assert persisted["SERVER_ALERT_CASCADE_RETRANS_PERCENT"] == 3
    assert persisted["SERVER_ALERT_CASCADE_RTT_SECONDS"] == persisted["SERVER_ALERT_CASCADE_RETRANS_SECONDS"] == 120
    assert persisted["SERVER_ALERT_NODE_HTTP405_ENABLED"]
    before_405 = {k: v for k, v in submitted.items() if k != "server_alert_node_http405_enabled"}
    post({**before_405, "node_alerts_schema": "2"})
    assert disk()["SERVER_ALERT_NODE_HTTP405_ENABLED"]
    post({**submitted, "node_alerts_schema": "2"}, valid=False)
    post({**submitted, "server_alert_node_http405_enabled": "unsafe"}, valid=False)
    post(before_405)
    assert not disk()["SERVER_ALERT_NODE_HTTP405_ENABLED"]
    assert "checked" not in node_page()["server_alert_node_http405_enabled"]
    old = {k: v for k, v in before_405.items() if not k.startswith((
        "server_alert_node_offline", "server_alert_xray_down", "server_alert_cascade_", "cascade_alerts_schema"))}
    post({**old, "node_alerts_schema": "1"})
    assert disk()["SERVER_ALERT_NODE_OFFLINE_ENABLED"] and disk()["SERVER_ALERT_XRAY_DOWN_ENABLED"]
    post({**submitted, "server_alert_node_offline_seconds": "29"}, valid=False)
    post({**submitted, "server_alert_xray_down_seconds": "9999"}, valid=False)
    submitted.pop("server_alert_node_config_enabled")
    submitted.update(server_alert_traffic_lv_mbit="0", server_alert_traffic_de_mbit="1000",
                     server_alert_client_gib="14", server_alert_client_minutes="60")
    post(submitted)
    post(fields)
    updated = node_page()
    assert "checked" not in updated["server_alert_node_config_enabled"]
    assert all("checked" in updated[f"server_alert_{k}_enabled"] for k in ("traffic", "client"))
    assert [updated[f"server_alert_traffic_{key}_mbit"]["value"] for key in ("by", "lv", "de")] == ["250", "0", "1000"]
    assert disk()["SERVER_ALERT_CLIENT_GIB"] == 14 and disk()["SERVER_ALERT_CLIENT_MINUTES"] == 60
    for bad in ({"node_alerts_schema": "0"}, {"server_alert_traffic_lv_mbit": "-1"},
                {"server_alert_traffic_enabled": "false"}, {"server_alert_traffic_percent": "101"},
                {"server_alert_node_config_seconds": "29"}, {"server_alert_client_minutes": "61"},
                {"server_alert_client_gib": "0.5"}, {"server_alert_traffic_de_mbit": ""}):
        post({**submitted, **bad}, valid=False)
    post({k: v for k, v in submitted.items() if k != "node_alerts_schema"}, valid=False)

    # A tab opened in 5.4.9 cannot express the new choices, including disabled switches.
    older_tab = {k: v for k, v in submitted.items() if not k.startswith(("server_alert_cascade_", "cascade_alerts_schema"))}
    custom = dict(server_alert_cascade_rtt_ms="95", server_alert_cascade_rtt_seconds="90",
                  server_alert_cascade_retrans_percent="4", server_alert_cascade_retrans_seconds="180")
    for enabled in ("rtt", "retrans", None):
        choices = {**older_tab, **custom, "cascade_alerts_schema": "1"}
        if enabled:
            choices[f"server_alert_cascade_{enabled}_enabled"] = "1"
        post(choices)
        persisted = disk()
        post(older_tab)
        assert disk() == persisted
        reopened = node_page()
        for kind in ("rtt", "retrans"):
            field = f"server_alert_cascade_{kind}_enabled"
            assert persisted[field.upper()] is (enabled == kind)
            assert ("checked" in reopened[field]) == (enabled == kind)
        for key, value in custom.items():
            assert persisted[key.upper()] == int(value)
            assert reopened[key]["value"] == value
    for bad in ({"cascade_alerts_schema": "2"}, {"server_alert_cascade_rtt_ms": "0"},
                {"server_alert_cascade_rtt_seconds": "29"}, {"server_alert_cascade_retrans_seconds": "3601"},
                {"server_alert_cascade_retrans_percent": "101"}, {"server_alert_cascade_retrans_percent": "1.5"},
                {"server_alert_cascade_rtt_enabled": "unsafe"}, {"server_alert_cascade_retrans_enabled": "0"}):
        post({**submitted, **bad}, valid=False)
    for missing in ("cascade_alerts_schema", *custom):
        post({k: v for k, v in submitted.items() if k != missing}, valid=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check_panel(Path(directory))
