"""HTTP-level checks for the seasonal bot theme in an isolated app process."""
import ast
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def test_theme_render_save_invalid_legacy_and_xui(tmp_path):
    # Reuse the HTTP suite's isolated config, session signer and upstream mocks.
    tree = ast.parse((ROOT / "tests/test_panel_http.py").read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "test_panel_routes_and_publisher_boundary"
    )
    script = next(
        node.value.value for node in function.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "script" for target in node.targets)
    )
    setup = script.split("client = TestClient(web.app)", 1)[0]
    windows_lock_stub = r'''
import os, sys, types
if os.name == "nt":
    # This test mocks config persistence; only the unavailable OS lock is synthetic.
    fcntl = types.ModuleType("fcntl")
    fcntl.LOCK_EX, fcntl.LOCK_UN, fcntl.LOCK_SH, fcntl.LOCK_NB = 2, 8, 1, 4
    fcntl.flock = lambda *args: None
    sys.modules["fcntl"] = fcntl
'''
    checks = r'''
from html.parser import HTMLParser
import whitelist_help

client = TestClient(web.app, base_url="https://testserver", follow_redirects=False)
saved = []
restarts = []
web.save_config_values = lambda values: saved.append(dict(values))
web.audit = lambda *args, **kwargs: None
web.auth_security.prune = lambda *args, **kwargs: None
web.user_events.prune_events = lambda *args, **kwargs: None
web.schedule_restart = lambda units, delay=2: restarts.append((units, delay))
config.WEB_USERNAME = "admin"
web.inbound_selection_status_sync = lambda **kwargs: {"ok": True, "items": []}
config.BOT_NEW_YEAR_THEME = "auto"
cookie = TimestampSigner(config.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps({
    "auth": True,
    "auth_version": web.auth_credentials_version(),
    "user": "admin",
    "csrf_token": "theme-test-csrf",
}).encode())).decode()
client.cookies.set("session", cookie)

class ThemeOptions(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_control = False
        self.options = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "select":
            self.in_control = fields.get("name") == "bot_new_year_theme"
        elif tag == "option" and self.in_control:
            self.options.append((fields["value"], "selected" in fields))

    def handle_endtag(self, tag):
        if tag == "select":
            self.in_control = False


def check_page(mode):
    page = client.get("/settings")
    assert page.status_code == 200
    control = ThemeOptions()
    control.feed(page.text)
    assert sorted(control.options) == sorted((key, key == mode) for key in ("auto", "on", "off")), control.options
    return page.text


check_page("auto")
form = {
    "csrf_token": "theme-test-csrf",
    "service_name": "FargoVPN HTTP QA",
    "web_username": "admin",
    "reminder_days": "7,3,1,0",
    "settings_tab": "bot",
    "bot_welcome_text": "Привет, мир!\nМой текст & <пример>",
    "bot_support_prompt": "QA support",
    "faq_incy_url": "https://apps.apple.com/ru/app/incy/id6756943388",
}
for key, name, _, default in whitelist_help.FIELDS:
    form[name] = getattr(config, key, default)

for mode in ("on", "auto", "off"):
    before = len(saved)
    response = client.post("/settings", data={**form, "bot_new_year_theme": mode})
    assert response.status_code == 303
    assert len(saved) == before + 1 and len(restarts) == len(saved)
    assert saved[-1]["BOT_NEW_YEAR_THEME"] == mode
    assert saved[-1]["BOT_WELCOME_TEXT"] == form["bot_welcome_text"]
    assert "Мой текст &amp; &lt;пример&gt;" in check_page(mode)

# Invalid input must not even schedule a restart or change the greeting.
before = len(saved), len(restarts)
response = client.post("/settings", data={**form, "bot_new_year_theme": "invalid", "bot_welcome_text": "changed"})
assert response.status_code == 303
assert before == (len(saved), len(restarts))
assert "Не удалось сохранить настройки" in check_page("off")
assert config.BOT_WELCOME_TEXT == form["bot_welcome_text"]

# A stale browser form can still save a greeting without resetting the theme.
response = client.post("/settings", data={**form, "bot_welcome_text": "Новое приветствие"})
assert response.status_code == 303 and len(saved) == before[0] + 1
assert "BOT_NEW_YEAR_THEME" not in saved[-1]
assert saved[-1]["BOT_WELCOME_TEXT"] == "Новое приветствие"
assert "Новое приветствие" in check_page("off")

# The separate connection action receives the same form including the selector.
before = len(saved)
response = client.post("/settings/xui", data={
    **form, "xui_panel_url": "https://panel.example.test/panel",
    "api_token": "test-only", "bot_new_year_theme": "on",
})
assert response.status_code == 303 and len(saved) == before + 1
assert "XUI_PANEL_URL" in saved[-1]
assert "BOT_NEW_YEAR_THEME" not in saved[-1]
assert "BOT_WELCOME_TEXT" not in saved[-1]
assert "Новое приветствие" in check_page("off")
# Authenticated administration: old forms preserve the limit and invalid input cannot restart the bot.
for daily in (1, 3, 9, 2):
    response = client.post("/settings", data={**form, "holiday_attempts": str(daily)})
    assert response.status_code == 303
    assert saved[-1]["BOT_HOLIDAY_ATTEMPTS"] == daily
    output = check_page("off").split('name="holiday_attempts"', 1)[1].split('</select>', 1)[0]
    assert f'<option value="{daily}" selected>' in output and output.count("<option") == 9
for invalid in ("0", "10", "", "2.5", "-1", "two"):
    before = len(saved), len(restarts)
    response = client.post("/settings", data={**form, "holiday_attempts": invalid})
    assert response.status_code == 303 and before == (len(saved), len(restarts))
response = client.post("/settings", data=form)
assert response.status_code == 303 and "BOT_HOLIDAY_ATTEMPTS" not in saved[-1]
assert config.BOT_HOLIDAY_ATTEMPTS == 2

# Only the current form may switch off Telegram notices. Web Push stays independent.
page = check_page("off")
assert 'id="push-holiday-win"' in page and 'name="holiday_win_telegram_present"' in page
assert 'id="holiday-win-telegram" checked' in page
for enabled in (False, True):
    values = {**form, "holiday_win_telegram_present": "1"}
    if enabled:
        values["holiday_win_telegram"] = "1"
    response = client.post("/settings", data=values)
    assert response.status_code == 303 and saved[-1]["HOLIDAY_WIN_TELEGRAM_ENABLED"] is enabled
    assert ('id="holiday-win-telegram" checked' in check_page("off")) is enabled
    response = client.post("/settings", data=form)
    assert response.status_code == 303 and "HOLIDAY_WIN_TELEGRAM_ENABLED" not in saved[-1]
    assert config.HOLIDAY_WIN_TELEGRAM_ENABLED is enabled

# The separate connection save, monitoring and user card must keep their authorization boundaries.
from services import monitor_history, car_memes
from services import node_performance, cascade_monitor, speed_report
monitor_history.history = lambda hours: dict(hours=hours, speed=[], disk=[])
node_performance.report = lambda speed=None, hours=24: dict(hours=hours, nodes=[])
cascade_monitor.snapshot = lambda: dict(state="ok")
speed_report.latest = lambda: dict(state="partial", nodes=[])
response = client.get("/api/monitoring/cascades")
assert response.json()["node_performance"]["hours"] == 24 and "no-store" in response.headers["cache-control"]
assert TestClient(web.app).get("/api/monitoring/cascades").status_code in (401, 303)
for h in (24, 168, 720):
    response = client.get("/api/monitoring/history", params={"hours": h})
    assert response.json()["hours"] == h and "no-store" in response.headers["cache-control"]
    if h != 24:
        assert response.json()["node_performance"]["hours"] == h
def failed_history(*args, **kwargs):
    raise OSError("private.example")
node_performance.report = failed_history
response = client.get("/api/monitoring/cascades")
assert response.json()["speed"]["state"] == "partial" and "private.example" not in response.text
assert response.json()["node_performance"]["recommendation"] is None
assert client.get("/api/monitoring/history?hours=1").status_code == 400
assert TestClient(web.app).get("/api/monitoring/history").status_code in (401, 303)
assert "push-cascade-health" in check_page("off")
car_memes._known = lambda uid: "example_driver"
car_memes.recipient = lambda: (11,"example_driver")
car_memes.ROOT = __import__("pathlib").Path.cwd()
path = "/users/id/11/car-memes"
assert client.post(path, data={"mode": "on"}).status_code == 403
assert client.post("/users/id/12/car-memes", data={"mode": "on", "csrf_token": form["csrf_token"]}).status_code == 404
assert client.post(path, data={"mode": "maybe", "csrf_token": form["csrf_token"]}).status_code == 400
with __import__("tempfile").TemporaryDirectory() as work:
    car_memes.ROOT = __import__("pathlib").Path(work)
    for mode in ("on","off"):
        assert client.post(path, data={"mode": mode, "csrf_token": form["csrf_token"]}).status_code == 303
        assert car_memes.status(11)["enabled"] == (mode == "on")
print("Seasonal setting HTTP checks passed")
'''
    result = subprocess.run(
        [sys.executable, "-c", windows_lock_stub + setup + checks, str(ROOT / "app")],
        cwd=tmp_path,
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": str(ROOT / "app"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Seasonal setting HTTP checks passed" in result.stdout
