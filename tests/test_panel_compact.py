"""Check real navigation and effective dates without a service, database or API."""
import ast
import html
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000_000
DAY = 86_400_000


def load_functions(path, names, **scope):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    exec(compile("from __future__ import annotations\n" + ast.unparse(tree), path, "exec"), scope)
    return SimpleNamespace(**scope)


@pytest.fixture(scope="module")
def view():
    billing = load_functions("app/services/billing.py", {"has_subscription", "subscription_label", "subscription_status_tone"})
    def stamp(seconds):
        return datetime.fromtimestamp(seconds, tz=timezone.utc)

    return load_functions(
        "app/webapp.py",
        {"_user_subscription_summary", "user_subscription_label", "user_subscription_badge",
         "fmt_date", "remaining_label", "navigation"}, html=html, billing=billing,
        panel_from_timestamp=stamp, local_date_from_timestamp=lambda ts: stamp(ts).date(),
        remaining_days=lambda expiry, now: (expiry-now)//DAY, public_path=lambda path: "/ops"+path,
        config=SimpleNamespace(SERVICE_NAME="QA", DB_PATH="", XUI_PANEL_URL="https://example.org"),
        _brand_mark=lambda: "", payment_attention_count=lambda: 1,
        user_events=SimpleNamespace(unread_messages_summary=lambda **kw: {"total": 2}),
    )


@pytest.mark.parametrize("data,expected,excluded", [
    ({"email": ""}, "Без подписки", "Бессроч"),
    ({"expiry_time": 0}, "Бессрочная подписка", "1970"),
    ({"expiry_time": 0, "expiry_known": False}, "Срок не указан", "Бессроч"),
    ({"expiry_time": -30*DAY}, "30 дн.", "1970"),
    ({"expiry_time": NOW+DAY}, "До 16.01.2027 08:00", "истекла"),
    ({"expiry_time": NOW-DAY}, "14.01.2027 08:00", "До "),
    ({"expiry_time": NOW+DAY, "family_subscription": True, "family_owner_has_subscription": True,
      "family_owner_expiry_time": NOW-DAY}, "14.01.2027 08:00", "16.01.2027"),
])
def test_visible_term(view, data, expected, excluded):
    markup = view._user_subscription_summary({"email": "demo", **data}, NOW)
    assert expected in markup
    assert excluded not in markup


def test_nav_current(view):
    nav = view.navigation("payments")
    assert nav.count('aria-current="page"') == 1
    assert 'href="/ops/payments" aria-current="page"' in nav
    assert 'data-payment-attention' in nav and 'data-unread-total' in nav

