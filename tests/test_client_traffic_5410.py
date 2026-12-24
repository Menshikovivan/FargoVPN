"""Synthetic traffic counters, disposable checkpoints and stub Telegram only."""
import asyncio
from contextlib import nullcontext
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import client_traffic, node_alerts as fleet, server_alerts


START = 1_800_000_000
GIB = fleet.GIB
A = 9090909091
B = 8989898982


def config(**extra):
    return SimpleNamespace(**{
        "BOT_TOKEN": "fixture-only", "ADMIN_IDS": [10, 11], "SERVER_ALERT_ADMIN_ID": 10,
        "SERVER_ALERT_CLIENT_MINUTES": 2, "SERVER_ALERT_CLIENT_GIB": 1, **extra,
    })


def test_two_overlapping_incidents_close_separately_and_retry_after_restart(tmp_path, monkeypatch):
    cfg = config()
    events, history = tmp_path / "events", tmp_path / "window"
    monitor = server_alerts.Monitor(cfg, events)
    window = fleet.ClientWindow(cfg, path=history)
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(suppress=nullcontext))
    send = AsyncMock(return_value=True)
    bot = SimpleNamespace(send_message=send)

    def observe(offset, a, b):
        ts = START + offset
        reading = window.sample(ts, [(A, a, 0), (B, 0, b)])
        asyncio.run(monitor.dispatch(bot, {"ts": ts, "client_window": reading}))

    observe(0, 0, 0)
    observe(60, 2 * GIB, GIB)
    assert send.await_count == 1
    (first,) = monitor.active
    assert fleet.client_key(first) and first[7:15] in send.await_args.args[1]
    send.side_effect = TimeoutError()
    observe(120, 2 * GIB, 2 * GIB)
    (second,) = monitor.outbox.pending
    assert second != first and monitor.active == {first}
    monitor = server_alerts.Monitor(cfg, events)
    window = fleet.ClientWindow(cfg, path=history)
    assert monitor.active == {first} and set(monitor.outbox.pending) == {second}
    send.side_effect = None
    observe(150, 2 * GIB, 3 * GIB)
    assert send.await_count == 2  # retry backoff
    observe(180, 2 * GIB, 4 * GIB)
    assert send.await_count == 3 and second[7:15] in send.await_args.args[1]
    assert monitor.active == {first, second}
    observe(210, 2 * GIB, 5 * GIB)
    assert monitor.active == {second} and first[7:15] in send.await_args.args[1]
    observe(270, 2 * GIB, 5 * GIB)
    observe(330, 2 * GIB, 5 * GIB)
    observe(360, 2 * GIB, 5 * GIB)
    assert send.await_count == 5 and not monitor.active
    assert second[7:15] in send.await_args.args[1]
    assert all(call.args[0] == 10 for call in send.await_args_list)
    saved = events.read_text() + history.read_text() + str(send.await_args_list)
    assert all(value not in saved for value in (str(A), str(B), cfg.BOT_TOKEN))
    if os.name == "posix":
        assert history.stat().st_mode & 0o077 == 0


def test_restart_preserves_partial_window_and_never_uses_an_old_gap_as_traffic(tmp_path):
    cfg = config(SERVER_ALERT_CLIENT_MINUTES=15)
    path = tmp_path / "window"
    window = fleet.ClientWindow(cfg, path)
    assert window.sample(0, [(A, 10 * GIB, 0)]) is None
    assert window.sample(60, [(A, 11 * GIB, 0)]) is None
    window = fleet.ClientWindow(cfg, path)
    # The existing 1 GiB, plus one byte after a service restart, is over.
    sample = window.sample(120, [(A, 11 * GIB, 1)])
    assert list(sample.high.values()) == [GIB + 1]
    # Preserve the proved usage, exclude an unknown jump during the outage.
    window = fleet.ClientWindow(cfg, path)
    sample = window.sample(300, [(A, 50 * GIB, 1)])
    assert list(sample.high.values()) == [GIB + 1] and not sample.clear
    # A reset, deletion, or data gap cannot clear this incident.
    assert window.sample(360, [(A, 0, 0)]) is None
    assert window.sample(420, [(B, 0, 0)]) is None
    assert not fleet.Tracker(cfg).changes({"ts": 420, "client_window": None}, set(sample.high), 30)


@pytest.mark.parametrize("reason", ["owner", "tamper", "expiry", "bot", "period"])
def test_wrong_or_stale_snapshot_cannot_trigger_an_alarm(tmp_path, reason):
    path = tmp_path / "window"
    cfg = config()
    window = fleet.ClientWindow(cfg, path)
    window.sample(0, [(A, 0, 0)])
    window.sample(60, [(A, GIB, 0)])
    if reason == "owner":
        cfg.SERVER_ALERT_ADMIN_ID = 11
    elif reason == "tamper":
        tag, payload = json.loads(path.read_bytes())
        path.write_text(json.dumps([tag, payload + " "]))
    elif reason == "bot":
        cfg.BOT_TOKEN = "another-fixture"
    elif reason == "period":
        cfg.SERVER_ALERT_CLIENT_MINUTES = 5
    window = fleet.ClientWindow(cfg, path)
    assert window.sample(190 if reason == "expiry" else 120, [(A, GIB + 1, 0)]) is None


def test_refine_polls_at_100_mbit_with_drift_without_interpolating(monkeypatch, tmp_path):
    cfg = config(SERVER_ALERT_CLIENT_GIB=10, SERVER_ALERT_CLIENT_MINUTES=15)
    monkeypatch.setattr(client_traffic, "STATE", tmp_path / "usage")
    clock = SimpleNamespace(tick=0)
    monkeypatch.setattr(fleet, "time", SimpleNamespace(
        time=lambda: START + int(clock.tick * 30.5), monotonic=lambda: clock.tick * 30.5))
    monkeypatch.setattr(fleet, "_read_nodes", lambda: [])
    readings = []

    def sample(_, window, ts):
        value = window.sample(ts, [(A, (ts - START) * 12_500_000, 0)])
        readings.append((ts - START, value))
        return value

    async def stop(_):
        clock.tick += 1
        if clock.tick == 31:
            raise asyncio.CancelledError

    monkeypatch.setattr(fleet, "_client_sample", sample)
    monkeypatch.setattr(fleet.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fleet.poll(cfg, True, {}))
    assert [ts for ts, _ in readings[:3]] == [0, 61, 122]
    assert any(ts <= 900 and result and result.high for ts, result in readings)


def test_partial_boundary_does_not_invent_a_spike():
    window = fleet.ClientWindow(config(SERVER_ALERT_CLIENT_GIB=10, SERVER_ALERT_CLIENT_MINUTES=15))
    for ts in range(0, 916, 61):
        sample = window.sample(ts, [(A, ts * 12_500_000, 0)])
    assert sample is None and window.refine
    # Only the additional, in-window measurement can prove this crossing.
    assert window.sample(945, [(A, 945 * 12_500_000, 0)]).alarm


def test_reset_of_one_record_cannot_mask_another_or_recover_it_prematurely():
    cfg = config()
    window = fleet.ClientWindow(cfg)
    tracker = fleet.Tracker(cfg)
    active = set()

    def step(ts, a, b):
        sample = window.sample(ts, [(A, a, 0), (B, b, 0)])
        return tracker.changes({"ts": ts, "client_window": sample}, active, 30)

    assert not step(0, 0, 0)
    updates = step(60, 2 * GIB, 0)
    active.update(updates)
    updates = step(120, 0, 2 * GIB)
    assert len(updates) == 1 and not active.intersection(updates)
    active.update(updates)
    assert not step(180, 0, 2 * GIB)
    assert not step(240, 0, 2 * GIB)
    updates = step(270, 0, 2 * GIB)
    assert updates.keys() == active and not any(alarm for alarm, _ in updates.values())
    assert not fleet.client_key("CLIENT:private-name")
    assert not fleet.client_key("CLIENT:" + "0" * 25)
    assert not fleet.client_key("CLIENT:" + "a" * 24 + "\n")


def test_disabled_reader_forgets_its_checkpoint_and_never_queries_counters(tmp_path, monkeypatch):
    cfg = config(SERVER_ALERT_CLIENT_ENABLED=False)
    path = tmp_path / "usage"
    monkeypatch.setattr(client_traffic, "STATE", path)
    fleet.ClientWindow(cfg, path).sample(0, [(A, 100, 100)])
    assert path.is_file()
    monkeypatch.setattr(fleet, "_read_nodes", lambda: [])
    monkeypatch.setattr(fleet, "_client_sample", lambda *_: pytest.fail("disabled client read"))

    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(fleet.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fleet.poll(cfg, False, {}))
    assert not path.exists()


def test_legacy_incident_needs_a_full_healthy_window_and_two_new_observations():
    cfg = config()
    tracker = fleet.Tracker(cfg)
    window = fleet.ClientWindow(cfg)

    def observe(ts):
        reading = window.sample(ts, [(A, 0, 0)])
        return tracker.changes({"ts": ts, "client_window": reading}, {"CLIENT"}, 30)

    for ts in (0, 60, 120):
        assert not observe(ts)
    assert not tracker.changes({"ts": 130, "client_window": None}, {"CLIENT"}, 30)
    assert not observe(150)
    assert observe(180)["CLIENT"][0] is False


def test_new_bot_does_not_restore_old_client_labels(tmp_path):
    path = tmp_path / "events"
    old = server_alerts.Monitor(config(), path)
    old.active = {"CPU", "CLIENT:" + "a" * 24}
    old.outbox.enqueue({"CLIENT:" + "b" * 24: (True, "test")}, START)
    old.dirty = True
    old.persist()
    assert server_alerts.Monitor(config(), path).active == old.active
    new = server_alerts.Monitor(config(BOT_TOKEN="different-test-only"), path)
    assert new.active == {"CPU"} and not new.outbox.pending
