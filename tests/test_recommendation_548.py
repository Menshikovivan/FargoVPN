"""Only saved, sanitized exit hints may supplement a subscriber's speed report."""
from types import SimpleNamespace
import sys
from unittest.mock import Mock

import pytest

from test_bot_speed_540 import NOW, measured, report  # noqa: F401
from test_pay01_handler import app  # noqa: F401


def _provider(monkeypatch, key="lv", ts=NOW):
    hint = {"key": key, "label": "untrusted.example", "reason": "<bad>"}
    source = Mock(return_value=dict(recommendation=hint, measured_at=ts))
    monkeypatch.setitem(sys.modules, "services.node_performance", SimpleNamespace(report=source))
    return source


def test_private_recommendation_with_family_account(report, monkeypatch):
    source = _provider(monkeypatch)
    response = report.tap(2)
    text = response.args[0]
    assert "рекомендуем «Латвия»" in text and "Профиль не изменён" in text
    assert "untrusted" not in text and "<bad>" not in text
    assert response.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "menu:home"
    source.assert_called_once_with(measured(), now=NOW, history=False)
    report.reader.assert_called_once()
    report.tap(1, chat="group")
    report.tap(5)
    assert source.call_count == 1


@pytest.mark.parametrize("key,stamp", [("other", NOW), ("de", NOW - 1), (None, NOW)])
def test_invalid_or_mismatched_hint_never_replaces_rates(report, monkeypatch, key, stamp):
    source = _provider(monkeypatch, key, stamp)
    for problem in (None, IOError("untrusted.example")):
        source.side_effect = problem
        text = report.tap(1).args[0]
        assert "рекомендуем" not in text and "91,2" in text and "untrusted" not in text
    report.reader.return_value = dict(measured(), state="stale")
    assert "старше часа" in report.tap(1).args[0]
    assert source.call_count == 2
