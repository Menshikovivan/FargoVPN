"""One immutable unread summary may be partially delivered across restarts."""
import json

import pytest

from test_bot_modules_550 import app, reminder  # noqa: F401


def recipients(r):
    return [entry.args[0] for entry in r.send.await_args_list]


@pytest.mark.parametrize("fail_at", [0, 1, 2])
def test_unread_partial_retry_per_chat(reminder, monkeypatch, fail_at):
    r = reminder
    admins = [11111, 22222, 33333]
    monkeypatch.setattr(r.module.config, "ADMIN_IDS", [*admins, "11111"])
    results = [True, True, True]
    results[fail_at] = RuntimeError("offline")
    r.send.side_effect = results
    r.poll()
    assert recipients(r) == admins
    partial = json.loads(r.state.read_text(encoding="utf-8"))
    assert not partial.get("fingerprint") and len(partial["delivered"]) == 2
    assert all(len(key) == 64 for key in partial["delivered"])
    r.send.side_effect = None
    r.poll()
    assert recipients(r) == admins + [admins[fail_at]]
    state = json.loads(r.state.read_text(encoding="utf-8"))
    assert state["fingerprint"] and "delivered" not in state
    r.module.time.time.return_value += 61
    r.poll()
    assert r.send.await_count == 4


def test_changed_summary_or_recipients(reminder, monkeypatch):
    r = reminder
    monkeypatch.setattr(r.module.config, "ADMIN_IDS", [101, 102])
    r.send.side_effect = [True, False]
    r.poll()
    r.send.side_effect = None
    monkeypatch.setattr(r.module.config, "ADMIN_IDS", [101, 103])
    r.poll()
    assert recipients(r) == [101, 102, 103]
    r.module.time.time.return_value += 61
    r.summary.return_value["items"][0]["last_event_id"] += 1
    r.send.side_effect = [True, RuntimeError("offline")]
    r.poll()
    r.summary.return_value["items"][0]["last_event_id"] += 1
    r.send.side_effect = None
    r.poll()
    assert recipients(r)[-4:] == [101, 103, 101, 103]


def test_empty_summary_discards_partial_state(reminder, monkeypatch):
    r = reminder
    monkeypatch.setattr(r.module.config, "ADMIN_IDS", [101, 102])
    r.send.side_effect = [True, False]
    r.poll()
    r.summary.return_value = {"total": 0}
    r.poll()
    data = json.loads(r.state.read_text(encoding="utf-8"))
    assert not data.get("delivered") and not data.get("fingerprint")
