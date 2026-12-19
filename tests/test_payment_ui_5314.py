"""Payment queue and user-list projections without a live Telegram account or DB."""
from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_panel_compact import load_functions
import html


@pytest.mark.parametrize("status,minutes,actions", [
    ("checking", 3, []), ("checking", 16, ["release-ocr"]),
    ("duplicate", 20, []), ("unexpected", 20, []),
    ("manual", 0, ["approve"]), ("error", 20, ["approve"]),
])
def test_payment_queue_controls(status, minutes, actions):
    timestamp = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    row = defaultdict(lambda: None, id=1, tg_id=2, status="pending", ocr_status=status,
                      created_at=timestamp.isoformat(), amount=100)
    scope = load_functions(
        "app/webapp.py", {"payments"}, app=SimpleNamespace(get=lambda *a, **k: lambda fn: fn), HTMLResponse=str, database=nullcontext, require_auth=lambda req: None,
        session_csrf_token=lambda req: "sample", html=html, datetime=datetime, timezone=timezone,
        timedelta=timedelta, public_path=str, page=lambda req, title, body, tab: body,
        billing=SimpleNamespace(list_payment_page=lambda *a, **k: [row], telegram_identity_label=lambda *a: "Demo"),
        _panel_user_link=lambda *a, **k: "Demo",
    )
    body = scope.payments(SimpleNamespace(headers={}))
    for action in ("approve", "approve-original", "release-ocr", "decline"):
        assert (f'/payments/1/{action}"' in body) == (action in actions + ["decline"])
    if "release-ocr" in actions:
        assert 'name="csrf_token" value="sample"' in body


def test_payer_not_notified_twice_or_given_owner_details():
    send = Mock()
    events = []
    notice = load_functions("app/services/payment_notifications.py", {"payer_notice"})
    scope = load_functions("app/webapp.py", {"_notify_payment_payer"}, telegram_send=send,
                           payer_notice=notice.payer_notice, push_service=SimpleNamespace(schedule_event=events.append))
    for payer in (None, 0, -5, 123456):
        scope._notify_payment_payer(payer, 123456, 7, True)
    send.assert_not_called()
    scope._notify_payment_payer(9, 123456, 7, True)
    assert events == ["payment-approved"] * 5
    send.assert_called_once()
    assert send.call_args.args[0] == 9
    assert "123456" not in send.call_args.args[1]


def test_local_fields_attached_without_refetching_or_leaking_to_conflicting_profile():
    scope = load_functions("app/webapp.py", {"_attach_user_metadata"})
    local = [dict(tg_id=1, referred_by_tg_id=2, telegram_available=0), dict(tg_id=2, notes="demo")]
    data = [dict(tg_id=1), dict(tg_id=0)]
    scope._attach_user_metadata(data, local)
    assert data[0]["referred_by_notes"] == "demo" and not data[0]["telegram_available"]
    assert data[1]["referred_by_notes"] == "" and data[1]["telegram_available"]

