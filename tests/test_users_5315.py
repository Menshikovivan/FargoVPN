"""Offline checks for user list rendering, filters and delayed action menus."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

APP = Path(__file__).resolve().parents[1] / "app"


def test_placeholder_handles_do_not_depend_on_the_profile_id():
    from user_identity import normalize_username
    for tg_id in (0, 77, 123, -1, "invalid", None, float("inf")):
        for value in ("ID77", "id_123", "@iD77", "123", "İD_٣٤", "id_１２", "@@id_1"):
            assert normalize_username(value, tg_id) == ""
        assert normalize_username("@id_123a", tg_id) == "id_123a"


def test_family_unknown_term_is_not_an_active_perpetual_subscription():
    from services.user_list import filter_status
    row = dict(family_subscription=True, family_owner_has_subscription=True, expiry_time=0)
    assert filter_status(row, True, 100) == "family unknown"
    for value in (None, "", "invalid"):
        assert filter_status({**row, "family_owner_expiry_time": value}, True, 100) == "family unknown"
    assert filter_status({**row, "family_owner_expiry_time": 0}, True, 100) == "family active"


def test_family_filters_use_owner_status_and_keep_legacy_fallback():
    from services.user_list import filter_status
    row = dict(family_subscription=True, expiry_time=20, enable=True)
    assert filter_status(row, True, 100) == "family expired"
    row.update(family_owner_enable=True, family_owner_expiry_time=200, enable=False)
    assert filter_status(row, True, 100) == "family active"
    row.update(family_owner_enable=False, enable=True)
    assert filter_status(row, True, 100) == "family blocked"
    row.update(family_owner_enable=True, family_owner_expiry_time=100, expiry_time=200)
    assert filter_status(row, True, 100) == "family expired"


def test_list_projections_do_not_reorder_snapshot():
    from services.user_list import sorted_rows
    users = [dict(registered_at="2026-01-02T00:01:00+05:00", remaining_days=float("inf")),
             dict(registered_at="2026-01-01", quota_remaining=5, remaining_days=-2)]
    for key in ("registration", "quota", "remaining"):
        result = sorted_rows(users, key, "asc")
        assert result[0].item is users[1]
        assert result[1].item is users[0]
        assert result[1].day == "2026-01-02"
        assert result[1].quota == float("inf")


@pytest.fixture(scope="module")
def user_pages(tmp_path_factory):
    pytest.importorskip("psycopg")
    folder = tmp_path_factory.mktemp("panel-users")
    # Keep imports, configuration and module-level state out of the parent process.
    script = r'''
import base64, importlib.util, json, logging, sys
from pathlib import Path
from unittest.mock import patch
from itsdangerous import TimestampSigner
from fastapi.testclient import TestClient
import psutil

if sys.platform == "win32":
    import types
    sys.modules["fcntl"] = types.ModuleType("fcntl")  # no file locks in this HTML-only test
spec = importlib.util.spec_from_file_location('config', Path(sys.argv[1]) / 'config.example.py')
config = importlib.util.module_from_spec(spec)
sys.modules['config'] = config
spec.loader.exec_module(config)
config.BOT_TOKEN = ''
config.WEB_PUBLIC_PREFIX = '/qa'
config.DB_PATH = 'unused'
psutil.net_io_counters = lambda: type('Counters', (), dict(bytes_recv=0, bytes_sent=0))()
with patch('logging.FileHandler', lambda *a, **k: logging.NullHandler()):
    import webapp as web

users = [
    dict(tg_id=i, username='user'+str(i), enable=i%2==0, remaining_days=i, up=0, down=0,
         quota_remaining=None, traffic_used=i, expiry_time=0, email=f'{i}@example.test')
    for i in range(1, 124)
]
users[51]['tg_id'] = 0
users[52]['identity_conflict'] = True
web.live_users = lambda: (users, {'stale': True, 'error': 'private-upstream-detail'})
web.user_events.unread_messages_summary = lambda **kw: {'total': 0}
web.navigation = lambda *a, **kw: ''
web.update_banner = lambda: ''
client = TestClient(web.app)
session = dict(auth=True, auth_version=web.auth_credentials_version(), user='admin', csrf_token='fixture')
cookie = TimestampSigner(config.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode()))
client.cookies.set('session',cookie.decode())
for name, suffix in [('compact', ''), ('full', '?all_actions=1')]:
    reply = client.get('/qa/users'+suffix)
    assert reply.status_code == 200
    Path(name+'.html').write_bytes(reply.content)
'''
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(APP), os.getenv("PYTHONPATH", ""))))
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(APP)], env=env, cwd=folder, check=True)
    return [(folder / (name + ".html")).read_text(encoding="utf-8") for name in ("compact", "full")]


def test_no_script_full_view_keeps_all_links_and_forms(user_pages):
    compact, full = user_pages
    assert "private-upstream-detail" not in compact
    assert "all_actions=1" in compact
    assert compact.count('class="user-row"') == full.count('class="user-row"') == 123
    assert '/qa/users/id/123' in compact
    assert '/qa/users/123/delete' not in compact
    assert '__user__' not in full
    assert len(compact) < len(full)
    for idx in range(1, 124):
        for action in ("days", "toggle", "delete"):
            assert (f'action="/qa/users/{idx}/{action}"' in full) == (idx not in (52, 53))


def test_menu_rebind_preserves_target_prefix_and_inputs(user_pages):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("FARGOVPN_CHROMIUM") or pw.chromium.executable_path)
        page = browser.new_page(service_workers="block")
        page.route("**/*", lambda route: route.abort())
        page.set_default_timeout(3000)
        page.set_content('<base href="https://panel.example.test/">' + user_pages[0])
        page.add_script_tag(path=APP / "static" / "users.js")
        page.locator("[data-page-next]").click()
        assert page.locator("[data-user-menu]").count() == 0
        assert page.locator(".user-actions form").count() == 48 * 3
        assert page.locator('.user-actions a[href="/qa/users/import-identities"]').count() == 2
        row = page.locator('[data-user-tg-id="51"]')
        assert row.locator("form").evaluate_all("forms => forms.map(f=>f.getAttribute('action'))") == [
            "/qa/users/51/days", "/qa/users/51/toggle", "/qa/users/51/delete"]
        row.locator("summary").click()
        row.locator("input").fill("17")
        page.locator("[data-page-next]").click()
        page.locator("[data-page-prev]").click()
        assert row.locator("input").input_value() == "17"
        page.locator("#user-filter-search").fill("user123")
        last = page.locator('[data-user-tg-id="123"]')
        assert last.locator('form[action="/qa/users/123/toggle"] button').text_content() == "Включить"
        browser.close()

