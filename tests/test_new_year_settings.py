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
