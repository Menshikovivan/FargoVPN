"""Synthetic fleet samples, local temporary SQLite, and stubbed Telegram only."""
import asyncio
from contextlib import contextmanager, closing
import json
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock, patch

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
    monitor = alerts.Monitor(config(SERVER_ALERT_XRAY_DOWN_ENABLED=False,
                                    SERVER_ALERT_TRAFFIC_BY_MBIT=0, SERVER_ALERT_TRAFFIC_LV_MBIT=1,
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
    cfg = config(SERVER_ALERT_NODE_CONFIG_ENABLED=False, SERVER_ALERT_TRAFFIC_ENABLED=False,
                 SERVER_ALERT_NODE_HTTP405_ENABLED=False,
                 SERVER_ALERT_NODE_OFFLINE_ENABLED=False, SERVER_ALERT_XRAY_DOWN_ENABLED=False)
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
    incidents = json.loads(path.read_bytes())["active"]
    assert len(incidents) == 1 and fleet.client_key(incidents[0])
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
    monitor = alerts.Monitor(config(SERVER_ALERT_XRAY_DOWN_ENABLED=False), tmp_path / "events")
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


@pytest.mark.parametrize("status", ["offline", "stale"])
def test_offline_needs_polls_not_moving_heartbeats(status, tmp_path, bot):
    monitor = alerts.Monitor(config(), tmp_path / "events")
    lost = row(START - 100, status=status)
    dispatch(bot, monitor, *({"ts": START + n, "nodes": [lost]} for n in (0, 30, 60)))
    assert not bot.messages
    dispatch(bot, monitor, {"ts": START + 90, "nodes": [lost]},
             {"ts": START + 120, "nodes": [lost]})
    assert monitor.active == {"NODE_OFFLINE:by"} and len(bot.messages) == 1
    assert "90 с" in bot.messages[0][1] and "PRIVATE" not in bot.messages[0][1]
    dispatch(bot, monitor, tick(START + 150),
             {"ts": START + 180, "nodes": [row(START + 150)]},
             {"ts": START + 210, "nodes": []}, tick(START + 240))
    assert len(bot.messages) == 1
    dispatch(bot, monitor, tick(START + 270))
    assert len(bot.messages) == 2 and not monitor.active


def test_panel_loss_is_one_incident_not_exit_failure(tmp_path, bot):
    monitor = alerts.Monitor(config(), tmp_path / "events")
    dispatch(bot, monitor, *({"ts": START + t, "nodes": []} for t in (0, 30, 60, 90)))
    assert monitor.active == {"NODE_POLL"}
    assert "неизвестна" in bot.messages[0][1]
    dispatch(bot, monitor, tick(START + 120), tick(START + 150))
    assert not monitor.active and len(bot.messages) == 2


@pytest.mark.parametrize("placeholder", [False, True])
def test_missing_known_exit_among_good_replies(tmp_path, bot, placeholder):
    monitor = alerts.Monitor(config(), tmp_path / "events")

    def fleet_tick(offset, missing=False):
        ts = START + offset
        rows = [row(ts, code) for code in ("by", "de")]
        if not missing:
            rows.append(row(ts, "lv"))
        elif placeholder:
            rows.append(row(None, "lv", status="unknown"))
        return {"ts": ts, "nodes": rows}

    dispatch(bot, monitor, fleet_tick(0), *(fleet_tick(n, True) for n in (30, 60, 90)))
    assert not bot.messages
    dispatch(bot, monitor, fleet_tick(120, True), fleet_tick(150, True), fleet_tick(180))
    assert monitor.active == {"NODE_OFFLINE:lv"} and len(bot.messages) == 1
    text = bot.messages[0][1]
    assert "Латвия" in text and "Нет данных" in text and "90 с" in text
    dispatch(bot, monitor, fleet_tick(210))
    assert not monitor.active and len(bot.messages) == 2


def test_single_exit_installation_never_assumes_other_exits(tmp_path, bot):
    monitor = alerts.Monitor(config(), tmp_path / "events")
    dispatch(bot, monitor, *({"ts": t, "nodes": [row(t), row(None, "lv", status="unknown")]}
                             for t in range(START, START + 300, 30)))
    assert not bot.messages


@pytest.mark.parametrize("first_reply", [True, False])
def test_hung_worker_without_responses_gets_one_fleet_alert(tmp_path, bot, first_reply):
    monitor = alerts.Monitor(config(), tmp_path / "events")
    if first_reply:
        dispatch(bot, monitor, tick(START))
    dispatch(bot, monitor, *({"ts": START + n, "node_watch_since": START} for n in (0, 30, 60, 89)))
    assert not bot.messages
    dispatch(bot, monitor, *({"ts": START + n, "node_watch_since": START} for n in (90, 120, 150)))
    assert monitor.active == {"NODE_POLL"} and len(bot.messages) == 1
    dispatch(bot, monitor, tick(START + 180), tick(START + 210))
    assert not monitor.active and len(bot.messages) == 2


@pytest.mark.parametrize("state,error", [("stop", False), ("stopped", None), ("failed", None),
                                        ("error", False), ("running", True)])
def test_xray_independent_short_gap_and_no_false_recovery(tmp_path, bot, state, error):
    monitor = alerts.Monitor(config(SERVER_ALERT_NODE_CONFIG_ENABLED=False), tmp_path / "events")
    bad = dict(xray_state=state, xray_error=error)
    dispatch(bot, monitor, tick(START, **bad), {"ts": START + 30, "nodes": []},
             tick(START + 60, **bad))
    assert monitor.active == {"XRAY_DOWN:by"} and "Xray" in bot.messages[0][1]
    dispatch(bot, monitor, tick(START + 90, xray_error=None), tick(START + 120, status="offline"),
             tick(START + 150), tick(START + 180, xray_state="unknown"), tick(START + 210))
    assert len(bot.messages) == 1
    dispatch(bot, monitor, tick(START + 240))
    assert len(bot.messages) == 2 and not monitor.active


def test_old_polls_replayed_heartbeats_and_simultaneous_incidents(tmp_path, bot):
    monitor = alerts.Monitor(config(), tmp_path / "events")
    frozen = row(START, xray_state="stopped")
    # The delayed poll is stale (>75 s), but silence is still below the 90 s NODE_POLL threshold.
    dispatch(bot, monitor, tick(START - 89, xray_state="stopped", status="offline"),
             {"ts": START - 80, "nodes": [frozen], "observed_at": START})
    assert monitor.nodes.last_poll == START - 89
    dispatch(bot, monitor, {"ts": START, "nodes": [frozen]}, {"ts": START + 30, "nodes": [frozen]})
    assert not bot.messages
    dispatch(bot, monitor, tick(START + 60, xray_state="stopped"))
    assert monitor.active == {"XRAY_DOWN:by"}
    dispatch(bot, monitor, *(tick(START + t, status="offline") for t in (90, 120, 150, 180)))
    assert monitor.active == {"XRAY_DOWN:by", "NODE_OFFLINE:by"}
    dispatch(bot, monitor, tick(START + 210, xray_state="stopped"), tick(START + 240, xray_state="stopped"))
    assert monitor.active == {"XRAY_DOWN:by"}


def test_backoff_survives_restart_and_reports_transient_outage(tmp_path, bot):
    path = tmp_path / "events"
    monitor = alerts.Monitor(config(), path)
    bot.failing = True
    dispatch(bot, monitor, tick(START, xray_state="stopped"), tick(START + 30, xray_state="stopped"))
    assert "PRIVATE" not in path.read_text() and "Беларусь" not in path.read_text()
    monitor = alerts.Monitor(config(), path)
    bot.failing = False
    dispatch(bot, monitor, tick(START + 40), tick(START + 70))
    assert not bot.messages and not monitor.active
    monitor = alerts.Monitor(config(), path)
    dispatch(bot, monitor, {"ts": START + 90}, {"ts": START + 100})
    assert len(bot.messages) == 1 and not monitor.active
    text = bot.messages[0][1]
    assert "Предупреждение" in text and "Восстановление" in text and "Беларусь" in text
    assert "Xray" in text and "UTC" in text and not json.loads(path.read_bytes())["pending"]


def test_undelivered_alert_never_changes_owner_or_bypasses_disabled_rule(tmp_path, bot):
    for index, cfg in enumerate((config(SERVER_ALERT_ADMIN_ID=101), config(SERVER_ALERT_XRAY_DOWN_ENABLED=False))):
        path = tmp_path / str(index)
        bot.failing = True
        monitor = alerts.Monitor(config(), path)
        dispatch(bot, monitor, tick(START, xray_state="error"), tick(START + 30, xray_state="error"))
        bot.failing = False
        monitor = alerts.Monitor(cfg, path)
        dispatch(bot, monitor, {"ts": START + 100}, {"ts": START + 130})
        assert not bot.messages and not monitor.active and not json.loads(path.read_bytes())["pending"]


def test_flapping_and_malformed_queue_are_bounded_and_no_free_text(tmp_path, bot):
    path = tmp_path / "events"
    monitor = alerts.Monitor(config(), path)
    for i in range(500):
        monitor.outbox.enqueue({"CLIENT": (i % 2 == 0, "SECRET")}, START + i)
    monitor.dirty = True
    monitor.persist()
    assert path.stat().st_size < 500 and "SECRET" not in path.read_text()
    saved = json.loads(path.read_bytes())
    saved["pending"]["UNKNOWN:PRIVATE"] = [START, START, 1, True]
    saved["pending"]["NODE_OFFLINE:by"] = [START, "SECRET", 1, True]
    path.write_text(json.dumps(saved))
    monitor = alerts.Monitor(config(), path)
    dispatch(bot, monitor, {"ts": START + 520})
    text = bot.messages[0][1]
    assert len(bot.messages) == 1 and "500" in text and "PRIVATE" not in text and "SECRET" not in text


def test_local_status_never_uses_external_fallback_or_error_text(monkeypatch):
    base = "http://127.0.0.1:2053"
    response = {"success": True, "obj": {"xray": {"state": "running"}}}
    request = Mock(return_value=response)
    api = SimpleNamespace(_base_url=lambda: "https://panel.example", request_json_sync=request)
    monkeypatch.setattr("services.xui_api", api, raising=False)
    assert fleet._read_local_xray() is None
    request.assert_not_called()
    api._base_url = lambda: base
    assert fleet._read_local_xray() is False
    request.assert_called_once_with("GET", "panel/api/server/status", timeout=3.0, local_base_url=base)
    for state in ("stop", "stopped", "failed", "error"):
        response["obj"] = {"xray": {"state": state, "errorMsg": "PRIVATE"}}
        assert fleet._read_local_xray() is True
    for value in (None, {}, {"xray": {}}, {"xray": {"state": "running", "error": "PRIVATE"}},
                  {"xray": {"state": "unknown"}}, {"unavailableMetrics": ["xray"], "xray": {"state": "stop"}}):
        response["obj"] = value
        assert fleet._read_local_xray() is None


def test_local_xray_ignores_missing_pid_and_unknown_status_and_restores_queue(tmp_path, bot):
    def local(seconds, down):
        return dict(ts=START + seconds, xray_id=None,
                    local_xray_ts=START + seconds, local_xray_down=down)

    path = tmp_path / "events"
    monitor = alerts.Monitor(config(), path)
    dispatch(bot, monitor, local(0, None), local(30, None), local(60, True))
    assert not bot.messages
    bot.failing = True
    dispatch(bot, monitor, local(90, True))
    bot.failing = False
    monitor = alerts.Monitor(config(), path)
    dispatch(bot, monitor, local(150, None), local(180, False), local(210, None), local(240, False))
    assert len(bot.messages) == 1 and "Москва" in bot.messages[0][1]
    assert monitor.active == {"XRAY_DOWN:msk"}
    dispatch(bot, monitor, local(270, False))
    assert len(bot.messages) == 2 and not monitor.active
    monitor = alerts.Monitor(config(SERVER_ALERT_XRAY_DOWN_ENABLED=False), path)
    dispatch(bot, monitor, local(300, True), local(330, True))
    assert len(bot.messages) == 2 and not monitor.active


def test_immediate_and_replayed_times_follow_panel_zone():
    from services.alert_outbox import Outbox
    with patch.dict(sys.modules, {"config": SimpleNamespace(WEB_TIMEZONE="Asia/Yekaterinburg")}):
        sys.modules.pop("time_utils", None)
        first = 1_767_225_600  # 2026-01-01 00:00:00 UTC
        box = Outbox()
        box.enqueue({"CPU": (True, "CPU")}, first)
        assert "01.01 05:00:00 UTC+05:00" in box.batch(first, False)["CPU"][1]
        box.enqueue({"CPU": (False, "CPU")}, first + 30)
        restored = Outbox()
        restored.restore(box.dump(), {"CPU"}, set())
        text = restored.batch(first + 60, False)["CPU"][1]
        assert "01.01 05:00:00 UTC+05:00" in text
        assert "01.01 05:00:30 UTC+05:00" in text
