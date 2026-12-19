"""Check the panel's pure projections independently of FastAPI and Telegram."""
import ast
import asyncio
from contextlib import nullcontext
import importlib.util
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

APP = Path(__file__).resolve().parents[1] / "app"


def load(name):
    spec = importlib.util.spec_from_file_location(name, APP / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.setitem(sys.modules, "config", SimpleNamespace(WEB_TIMEZONE="UTC"))
    monkeypatch.setitem(sys.modules, "time_utils", load("time_utils"))
    return load("services/audit_log")


def test_audit_query_filters_with_bound_parameters(audit):
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE audit_log(id INTEGER,created_at TEXT,actor TEXT,action TEXT,details TEXT)")
        db.executemany("INSERT INTO audit_log VALUES(?, '', ?, ?, ?)", [
            (1, "staff", "create", "check"), (2, "staff", "create", "other"),
            (3, "staff", "check", "other"), (4, "staff", "create", "check"),
        ])
        filters = audit.AuditFilter.from_request(" staff ", "create", "check", 1)
        assert filters.limit == 25
        assert [x[0] for x in audit.read_audit_entries(db, filters)] == [4, 1]
        assert not audit.read_audit_entries(db, filters._replace(actor="' OR 1=1 --"))
        assert audit.AuditFilter.from_request("", "", "", 2000).limit == 1000


def test_audit_fields(audit):
    assert audit.fmt_audit_timestamp("2026-01-02T03:04:05+03:00") == "2026-01-02 00:04:05"
    assert audit.fmt_audit_timestamp("n/a") == "n/a"
    for value, expected in [(0, "Бессрочно"), (-100, "После первого подключения")]:
        assert audit.audit_details_label(f"expiry_time={value}").endswith(expected)
    assert audit.audit_details_label('{"expiry_time":1800000000000}') == audit.audit_details_label("expiry_time=1800000000")
    for value in ("21 день", "22 дня", "11 дней", "14 дней", "101 день"):
        assert audit.audit_details_label("days=" + value.split()[0]).endswith(value)


def test_user_list_cache_and_filters(monkeypatch):
    mod = load("services/user_list")
    monkeypatch.setitem(sys.modules, "config", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "db", SimpleNamespace())
    billing = load("services/billing")
    assert mod.traffic_fields({})["quota_remaining"] is None
    data = mod.traffic_fields(dict(up=1, down=2, total=10))
    assert (data["traffic_used"], data["quota_remaining"]) == (3, 7)
    assert mod.traffic_fields(dict(up=14, total=10))["quota_remaining"] == 0
    row = dict(email="demo", enable=True, expiry_time=2000)
    for registration, key, label in [
        ("banned", "blocked", "Заблокирован"),
        ("active", "active", "Подписка активна"),
        ("unregistered", "unregistered", "Не зарегистрирован"),
    ]:
        row["registration_status"] = registration
        assert mod.filter_status(row, True, 1000) == key
        assert billing.subscription_label(row, 1000) == label
    family = dict(family_subscription=True, enable=True, expiry_time=900)
    assert mod.filter_status(family, True, 1000) == "family expired"
    assert mod.filter_status(family, False, 1000) == "family none"


@pytest.mark.parametrize("approved", [True, False])
def test_bot_and_panel_use_same_payer_notice(approved):
    notice = load("services/payment_notifications").payer_notice
    api, send = AsyncMock(), Mock()
    help_markup = Mock(return_value=object())
    events = []
    scope = dict(payer_notice=notice, bot=api, telegram_send=send, payment_help_markup=help_markup,
                 push_service=SimpleNamespace(schedule_event=events.append),
                 message_journal=SimpleNamespace(service_message=nullcontext))
    for file, name in (("main.py", "notify_payment_payer"), ("webapp.py", "_notify_payment_payer")):
        tree = ast.parse((APP / file).read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if getattr(node, "name", "") == name]
        exec(compile(tree, file, "exec"), scope)
    payers = (None, 0, -1, 12345, 99)
    for payer in payers:
        asyncio.run(scope["notify_payment_payer"](payer, 12345, 17, approved))
        scope["_notify_payment_payer"](payer, 12345, 17, approved)
    assert events == ["payment-approved" if approved else "payment-declined"] * (2 * len(payers))
    send.assert_called_once()
    api.send_message.assert_awaited_once_with(
        chat_id=99, text=send.call_args.args[1],
        reply_markup=None if approved else help_markup.return_value,
    )
    assert help_markup.call_count == int(not approved)
    assert send.call_args.args[0] == 99 and "12345" not in send.call_args.args[1]
    assert ("подтверждён" if approved else "отклонён") in send.call_args.args[1]
