"""Synthetic 3x-ui journal, local files and Telegram double. No live requests."""
import asyncio
from contextlib import nullcontext
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services import node_alerts, node_delete_alert, node_performance, server_alerts, server_metrics


T = 1_798_128_234
GEN = T * 1000 - 809
LINE = (f"WARNING - node configuration reconcile: node_id=2 generation={GEN} elapsed_ms=196: "
        "deliver node client deletes: client delete request received HTTP 405")
KEY = "NODE_HTTP405:lv"


def config(**extra):
    return SimpleNamespace(ADMIN_IDS=[101], BOT_TOKEN="testing", SERVER_ALERT_NODE_CONFIG_SECONDS=30, **extra)


def raw_node(**extra):
    return dict({"id": 2, "enable": True, "name": "Латвия PRIVATE", "status": "online",
                 "lastHeartbeat": T, "xrayState": "running", "xrayError": "",
                 "configDirty": True, "configDirtyAt": GEN}, **extra)


def journal(*lines):
    data = b"".join(json.dumps({"MESSAGE": line}).encode() + b"\n" for line in lines)
    return subprocess.CompletedProcess([], 0, data, b"")


def point(ts, **values):
    row = dict({"key": "lv", "ts": ts, "status": "online", "config_dirty": True,
                "xray_state": "running", "xray_error": False, "delete_405": True}, **values)
    return {"ts": ts, "nodes": [row]}


def test_read_nodes_scopes_event_to_exact_generation_and_keeps_history_clean(monkeypatch, tmp_path):
    import services
    query = Mock(return_value={"obj": [raw_node(), raw_node(id=3, name="Германия")]})
    run = Mock(return_value=journal(LINE))
    monkeypatch.setattr(services, "xui_api", SimpleNamespace(request_json_sync=query), raising=False)
    monkeypatch.setattr(server_metrics, "_run", run)
    monkeypatch.setattr(node_alerts.time, "time", lambda: T)
    monkeypatch.setattr(node_performance, "STORE", tmp_path)
    rows = node_alerts._read_nodes(True)
    assert [r["key"] for r in rows if r.get("delete_405")] == ["lv"]
    assert run.call_count == query.call_count == 1
    assert "--unit=x-ui.service" in run.call_args.args and "--output-fields=MESSAGE" in run.call_args.args
    disk = (tmp_path / node_performance.LATEST).read_bytes()
    assert all(t not in disk for t in (b"PRIVATE", b"delete_405", str(GEN).encode(), b"HTTP 405"))
    assert not any(row.get("delete_405") for row in node_alerts._read_nodes(False))
    query.return_value = {"obj": [raw_node(configDirty=False)]}
    assert not any(row.get("delete_405") for row in node_alerts._read_nodes(True))
    assert run.call_count == 1  # No journal read for clean nodes or a disabled switch.


@pytest.mark.parametrize("event", [
    LINE.replace("node_id=2", "node_id=3"),
    LINE.replace(str(GEN), str(GEN - 1)),  # Same second, different generation.
    LINE.replace("405", "4050"), LINE.replace("405", "403"),
    LINE.replace("client delete", "token read"),
    "WARNING - access " + LINE, LINE + "\nPRIVATE", "GET /status HTTP 405", None,
])
def test_unrelated_journal_events_ignored(monkeypatch, event):
    monkeypatch.setattr(server_metrics, "_run", lambda *args: journal(event))
    sample = point(T, delete_405=False, config_dirty_at=GEN // 1000)
    node_delete_alert.annotate([raw_node()], sample["nodes"], T)
    assert not sample["nodes"][0]["delete_405"]


@pytest.mark.parametrize("bad", [
    None, OSError(), subprocess.TimeoutExpired("journalctl", 2),
    subprocess.CompletedProcess([], 0, b"wrong\n", b""),
    subprocess.CompletedProcess([], 1, journal(LINE).stdout, b""),
    subprocess.CompletedProcess([], 0, journal(LINE).stdout, b"warning"),
    subprocess.CompletedProcess([], 0, journal(LINE).stdout.rstrip(), b""),
])
def test_journal_failure_keeps_generic_warning(monkeypatch, tmp_path, bad):
    monkeypatch.setattr(server_metrics, "_run", Mock(side_effect=[bad, bad]))
    monitor = server_alerts.Monitor(config(), tmp_path / "events")
    for ts in (T, T + 30):
        sample = point(ts, delete_405=False, config_dirty_at=GEN // 1000)
        node_delete_alert.annotate([raw_node(lastHeartbeat=ts)], sample["nodes"], ts)
        updates = monitor.changes(sample)
    assert set(updates) == {"NODE_CONFIG:lv"}


def test_ambiguous_stale_or_disabled_nodes_do_not_raise(monkeypatch):
    run = Mock(return_value=journal(LINE))
    monkeypatch.setattr(server_metrics, "_run", run)
    for raw in ([raw_node(), raw_node(id=8)], [raw_node(), raw_node(name="Германия")],
                [raw_node(transitive=True)], [raw_node(enable=False)],
                [raw_node(configDirty=False)], [raw_node(lastHeartbeat=T - 80)]):
        sample = point(T, delete_405=False, config_dirty_at=GEN // 1000)
        node_delete_alert.annotate(raw, sample["nodes"], T)
        assert not sample["nodes"][0]["delete_405"]
    run.assert_not_called()


def test_single_warning_restart_gaps_and_confirmed_recovery(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(suppress=nullcontext))
    bot = SimpleNamespace(send_message=AsyncMock(return_value=True))
    path = tmp_path / "events"
    monitor = server_alerts.Monitor(config(), path)

    def send(sample):
        asyncio.run(monitor.dispatch(bot, sample))

    send(point(T))
    assert monitor.active == {KEY}
    dest, body = bot.send_message.call_args.args
    assert dest == 101 and "HTTP 405" in body and "Латвия" in body and "DELETE" in body
    monitor = server_alerts.Monitor(config(), path)
    for offset in range(35, 350, 35):
        send(point(T + offset))
    send(point(T + 350, delete_405=False, config_dirty=False))
    send({"ts": T + 380, "nodes": []})
    send(point(T + 410, delete_405=False, config_dirty=False, xray_state="unknown"))
    send(point(T + 440, delete_405=False, config_dirty=False, xray_error=None))
    send(point(T + 470, delete_405=False, config_dirty=False))
    assert bot.send_message.await_count == 1 and monitor.active == {KEY}
    send(point(T + 500, delete_405=False, config_dirty=False))
    assert bot.send_message.await_count == 2 and not monitor.active
    assert "Восстановление" in bot.send_message.call_args.args[1]


def test_retry_no_secrets_and_independent_switch(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(suppress=nullcontext))
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[TimeoutError("PRIVATE"), True]))
    path = tmp_path / "events"
    monitor = server_alerts.Monitor(config(), path)
    asyncio.run(monitor.dispatch(bot, point(T)))
    assert not monitor.active and KEY in monitor.outbox.pending
    assert b"PRIVATE" not in path.read_bytes()
    disabled = server_alerts.Monitor(config(SERVER_ALERT_NODE_HTTP405_ENABLED=False), path)
    assert not disabled.outbox.pending and not disabled.changes(point(T))
    assert set(disabled.changes(point(T + 30))) == {"NODE_CONFIG:lv"}
    monitor = server_alerts.Monitor(config(), path)
    asyncio.run(monitor.dispatch(bot, point(T + 60)))
    assert "HTTP 405" in bot.send_message.call_args.args[1] and monitor.active == {KEY}
    assert set(monitor.changes(point(T + 90, xray_error=True))) == set()
    updates = monitor.changes(point(T + 120, xray_error=True))
    assert "NODE_CONFIG:lv" in updates
