"""Synthetic fleet samples, local temporary SQLite, and stubbed Telegram only."""
import asyncio
from contextlib import contextmanager, closing
import json
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock

import pytest

from services import node_alerts as fleet, server_alerts as alerts


START = 1_800_000_000
LIMIT = 200 * 125000  # 80% of 250 Mbit/s, in bytes per second


def config(**extra):
    return SimpleNamespace(**{
        "ADMIN_IDS": [101, 202], "SERVER_ALERT_ADMIN_ID": 202,
        **dict.fromkeys(alerts.SWITCHES, False), **extra,
    })


def row(ts, key="by", **extra):
    return {"ts": ts, "status": "online", "key": key, "label": "PRIVATE",
            "net_up": LIMIT, "net_down": LIMIT, "config_dirty": False,
            "config_dirty_at": START - 3600, "xray_state": "running", "xray_error": False,
            **extra}


def tick(ts, **kwargs):
    return {"ts": ts, "nodes": [row(ts, **kwargs)]}


@pytest.fixture
def bot(monkeypatch):
    instance = SimpleNamespace(messages=[], suppressed=False, failing=False)

    @contextmanager
    def suppress():
        instance.suppressed = True
        try:
            yield
        finally:
            instance.suppressed = False

    async def send(user, text, **kwargs):
        assert instance.suppressed and kwargs == {"parse_mode": None}
        if instance.failing:
            raise TimeoutError("PRIVATE")
        instance.messages.append((user, text))
        return True

    instance.send_message = send
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(suppress=suppress))
    return instance


def dispatch(bot, monitor, *samples):
    async def run():
        for sample in samples:
            await monitor.dispatch(bot, sample)
    asyncio.run(run())
    assert not bot.suppressed


def test_default_thresholds_direction_duration_restart_recovery(tmp_path, bot):
    path = tmp_path / "events"
    monitor = alerts.Monitor(config(), path)
    assert not monitor.enabled  # All six local rules are off.
    # Even 200 + 200 is not an overload on a 250 Mbit/s full-duplex link.
    dispatch(bot, monitor, *(tick(t) for t in range(START - 360, START, 30)))
    assert not bot.messages
    high = dict(config_dirty=True, net_down=LIMIT + 1)
    dispatch(bot, monitor, *(tick(t, **high) for t in range(START, START + 300, 30)))
    assert not bot.messages
    dispatch(bot, monitor, tick(START + 300, **high))
    assert len(bot.messages) == 1
    admin, text = bot.messages[0]
    assert admin == 202 and text.count("•") == 2 and "Беларусь" in text
    assert "300 с" in text and "80% от 250" in text and "PRIVATE" not in text
    assert json.loads(path.read_bytes())["active"] == ["NODE_CONFIG:by", "TRAFFIC:by"]
    monitor = alerts.Monitor(config(), path)
    dispatch(bot, monitor, *(tick(t, **high) for t in range(START + 330, START + 690, 30)))
    assert len(bot.messages) == 1
    dispatch(bot, monitor, tick(START + 690), tick(START + 720, status="offline"),
             tick(START + 750), {"ts": START + 780, "nodes": []}, tick(START + 810))
    assert len(bot.messages) == 1
    dispatch(bot, monitor, tick(START + 840), tick(START + 870))
    assert len(bot.messages) == 2 and "Восстановление" in bot.messages[-1][1]
    assert not monitor.active


def test_bad_samples_do_not_advance_the_timer_and_capacity_zero_disables(tmp_path):
    monitor = alerts.Monitor(config(SERVER_ALERT_TRAFFIC_BY_MBIT=0, SERVER_ALERT_TRAFFIC_LV_MBIT=1,
                                    SERVER_ALERT_TRAFFIC_SECONDS=60, SERVER_ALERT_NODE_CONFIG_SECONDS=60),
                             tmp_path / "events")
    assert "TRAFFIC:by" not in monitor.nodes.enabled
    hot = dict(key="lv", net_up=100001, net_down=0, xray_error=True)
    for t in (0, 30):
        assert not monitor.changes(tick(START + t, **hot))
    assert not monitor.changes({"ts": START + 60, "nodes": [row(START + 30, **hot)]})
    assert not monitor.changes({"ts": START + 90, "nodes": []})
    assert not monitor.changes(tick(START + 120, **hot))
    assert not monitor.changes(tick(START + 240, **hot))  # gap, even if a poll never returned
    assert not monitor.changes(tick(START + 270, **hot))
    assert set(monitor.changes(tick(START + 300, **hot))) == {"NODE_CONFIG:lv", "TRAFFIC:lv"}
    monitor.active.update(("TRAFFIC:lv", "NODE_CONFIG:lv"))
    for t in (330, 360, 390):
        assert not monitor.changes(tick(START + t, key="lv", net_down=None, xray_state="stop"))


def test_client_window_is_per_record_strict_and_does_not_store_identity(tmp_path, bot):
    cfg = config(SERVER_ALERT_NODE_CONFIG_ENABLED=False, SERVER_ALERT_TRAFFIC_ENABLED=False)
    path = tmp_path / "events"
    monitor = alerts.Monitor(cfg, path)
    window = fleet.ClientWindow(cfg)
    assert monitor.nodes.enabled == {"CLIENT"}
    gib = fleet.GIB

    def observe(offset, extra):
        now = START + offset
        sample = window.sample(now, [(8347982, 60 * gib + extra, 5 * gib),
                                     (9301132, 25 * gib, 0)])
        dispatch(bot, monitor, {"ts": now, "client_window": sample})

    observe(0, 0)
    observe(60, 10 * gib)
    assert not bot.messages
    observe(120, 10 * gib + 1)
    assert len(bot.messages) == 1 and "15 мин" in bot.messages[0][1]
    assert "8347982" not in bot.messages[0][1] + path.read_text()
    assert json.loads(path.read_bytes())["active"] == ["CLIENT"]
    for t in range(180, 1020, 60):
        observe(t, 10 * gib + 1)
    assert len(bot.messages) == 1
    observe(1020, 10 * gib + 1)
    assert len(bot.messages) == 2 and "Восстановление" in bot.messages[-1][1]


def test_client_resets_duplicates_and_gaps_are_unknown():
    window = fleet.ClientWindow(config(SERVER_ALERT_CLIENT_GIB=1, SERVER_ALERT_CLIENT_MINUTES=2))
    gib = fleet.GIB
    assert window.sample(0, [(1, 200, 400), (2, 100, 100)]) is None
    assert window.sample(60, [(1, gib, 400), (2, 100, gib)]) is None  # not added between clients
    assert window.sample(120, [(1, 1, 1), (2, 100, 1)]) is None
    assert window.sample(180, [(1, 1, 1), (1, 1, 2 * gib)]) is None
    assert window.sample(240, [(1, 2 * gib, 1)]) is None
    assert window.sample(420, [(1, 5 * gib, 1)]) is None
    assert window.sample(480, [(1, 5 * gib + gib // 2, gib)])[1] is True
    assert window.sample(540, []) is None
    assert window.sample(600, [(1, 12 * gib, 0)]) is None


def test_stopped_core_or_reported_error_cannot_close_a_channel_incident(tmp_path):
    monitor = alerts.Monitor(config(), tmp_path / "events")
    monitor.active.add("TRAFFIC:by")
    for offset, state, error in ((0, "stop", False), (30, "stop", False),
                                 (60, "running", True), (90, "running", True),
                                 (120, "running", False)):
        assert not monitor.changes(tick(START + offset, xray_state=state, xray_error=error,
                                        net_down=0, net_up=0))
    recovery = monitor.changes(tick(START + 150, net_down=0, net_up=0))
    assert recovery["TRAFFIC:by"][0] is False


def test_window_crossing_interval_is_unknown_not_a_false_recovery():
    window = fleet.ClientWindow(config(SERVER_ALERT_CLIENT_MINUTES=1))
    assert window.sample(100, [(1, 0, 0)]) is None
    assert window.sample(161, [(1, 12 * fleet.GIB, 0)]) is None
    assert window.sample(222, [(1, 24 * fleet.GIB, 0)]) is None
    assert window.sample(282, [(1, 35 * fleet.GIB, 0)])[1] is True
    assert window.sample(343, [(1, 35 * fleet.GIB, 0)])[1] is False


def test_overlapping_interval_cannot_hide_a_proven_spike():
    window = fleet.ClientWindow(config(SERVER_ALERT_CLIENT_MINUTES=2))
    assert window.sample(0, [(1, 0, 0)]) is None
    assert window.sample(60, [(1, 3 * fleet.GIB, 0)]) is None
    assert window.sample(121, [(1, 12 * fleet.GIB, 0)]) is None
    assert window.sample(179, [(1, 14 * fleet.GIB, 0)])[1] is True


def test_client_sources_are_read_only_and_use_only_counters(monkeypatch, tmp_path):
    api = SimpleNamespace(_xui_postgres_dsn=lambda: "")
    monkeypatch.setattr("services.xui_api", api, raising=False)
    file = tmp_path / "fixture.db"
    cfg = config(XUI_DB_PATH=file)
    with closing(sqlite3.connect(file)) as db:
        db.execute("CREATE TABLE client_traffics (id INTEGER PRIMARY KEY, up INTEGER, down INTEGER)")
        db.execute("INSERT INTO client_traffics VALUES (1,5,8)")
        db.commit()
    before = file.read_bytes()
    window = fleet.ClientWindow(cfg)
    assert fleet._client_sample(cfg, window, START) is None
    assert window.previous == {1: (5, 8)} and file.read_bytes() == before
    api._xui_postgres_dsn = lambda: "postgresql+psycopg://localhost/fixture"
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = [(1, 2, 3)]
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))
    fleet._client_sample(cfg, fleet.ClientWindow(cfg), START)
    connection.execute.assert_called_once_with("SELECT id, up, down FROM client_traffics")
    assert connect.call_args.args == ("postgresql://localhost/fixture",)
    assert "read_only=on" in connect.call_args.kwargs["options"]
    assert "statement_timeout" in connect.call_args.kwargs["options"]


def test_legacy_off_recipient_and_backoff(tmp_path, bot):
    point = {"ts": START, "client_window": (START, True, "Трафик")}
    dispatch(bot, alerts.Monitor(config(SERVER_ALERT_ADMIN_ID=0), tmp_path / "none"), point)
    dispatch(bot, alerts.Monitor(config(SERVER_ALERT_CLIENT_ENABLED=False), tmp_path / "disabled"), point)
    assert not bot.messages
    monitor = alerts.Monitor(config(), tmp_path / "active")
    bot.failing = True
    dispatch(bot, monitor, point)
    assert not monitor.active
    bot.failing = False
    dispatch(bot, monitor, {"ts": START + 60, "client_window": (START + 60, True, "Трафик")})
    assert monitor.active == {"CLIENT"} and len(bot.messages) == 1


@pytest.mark.parametrize("clients", [True, False])
def test_single_poll_per_cycle_and_gap_on_exception(monkeypatch, clients):
    request = Mock(side_effect=[{"obj": [{"status": "online"}]}, RuntimeError("PRIVATE"), {"obj": []}])
    record = Mock(return_value=True)
    monkeypatch.setattr("services.xui_api", SimpleNamespace(request_json_sync=request), raising=False)
    monkeypatch.setattr("services.node_performance", SimpleNamespace(record_nodes=record, current=lambda: []),
                        raising=False)
    sample = Mock(return_value=None)
    monkeypatch.setattr(fleet, "_client_sample", sample)

    async def stop(_):
        if record.call_count >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(fleet.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fleet.poll(config(), clients, {}))
    assert request.call_count == 3 and record.call_count == 3
    assert record.call_args_list[1].args == ([],)
    assert all(c.args == ("GET", "panel/api/nodes/list") for c in request.call_args_list)
    assert sample.call_count == (2 if clients else 0)
