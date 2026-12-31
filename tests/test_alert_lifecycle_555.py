"""Synthetic migration fixtures, replacement generations and proven contact times."""
import asyncio
from contextlib import nullcontext
import json
import re
import sqlite3
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from services import alert_identity, client_traffic, node_alerts, server_alerts
from services.alert_outbox import Outbox


T = 1800000000
G = 2**30
A = ("00000000-0000-0000-0000-000000000101", "stub", "slot", "0")
B = ("00000000-0000-0000-0000-000000000202", "other", "slot", "0")


def config(**extra):
    return NS(BOT_TOKEN="offline-archive", ADMIN_IDS=[103], XUI_DB_PATH="fixture", **extra)


@pytest.mark.parametrize(("sub_id", "tg_id"), [
    ("slot-new", 7111122), ("slot-old", 7111133), ("slot-new", 7111133),
])
def test_anonymous_alias_reused_with_different_partial_binding(tmp_path, monkeypatch, sub_id, tg_id):
    cfg, path = config(), tmp_path / "history"
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript("""
            CREATE TABLE client_traffics(id INTEGER, up INTEGER, down INTEGER, email TEXT);
            CREATE TABLE clients(uuid TEXT, email TEXT, sub_id TEXT, tg_id INTEGER);
            INSERT INTO client_traffics VALUES(7, 0, 0, 'same-alias');
            INSERT INTO clients VALUES(NULL, 'same-alias', 'slot-old', 7111122);
        """)
        monkeypatch.setattr(node_alerts, "traffic_db", lambda _: nullcontext(conn))
        window = node_alerts.ClientWindow(cfg, path)
        assert node_alerts._client_sample(cfg, window, T) is None
        old, = window.history
        conn.execute("UPDATE clients SET sub_id=?, tg_id=?", (sub_id, tg_id))
        conn.execute("UPDATE client_traffics SET up=?", (30*G,))
        window = node_alerts.ClientWindow(cfg, path)
        assert node_alerts._client_sample(cfg, window, T+60) is None
        new, = window.history
        assert new != old and ":u" in new and ":u" in old
        assert alert_identity.resolve(cfg, {old, new}) == ({}, {})
        conn.execute("UPDATE client_traffics SET up=?", (41*G,))
        assert node_alerts._client_sample(cfg, window, T+120).high == {new: 11*G}
        assert not any(value in path.read_text() for value in ("same-alias", "slot-", "7111122", "7111133"))
        assert window._tag(7) == window._tag(7, None, None, "", "0")
        assert window._tag(7, None, "same-alias") == window._tag(7, None, "same-alias", None, 0)
        assert window._tag(7, None, None, "slot", 0) != window._tag(7)
    finally:
        conn.close()


@pytest.mark.parametrize(("signature", "suffix"), [
    # Emitted by the exact app/services/client_traffic.py from each FULL.
    # 5.5.3 (source SHA-256 2868cb981d5fb0c57f5651544462967b264ea2e9f27a899686829fbc8aeec5d8)
    ("820ffdf03b25c3f7799e7ab4bc4c9d3dcc5cf5a9d146fff8994fc71a41bd1145", ""),
    # 5.5.4 (source SHA-256 7e29c1bab564c7902cce575f79d10127328895bc61455152734939e0f79597e3)
    ("37549e930ae9cf7b81b549d2162cd1218b3906f3da678cd04ef5d66b76c58934", ":6b765c2ac2934aa626abd9f0"),
])
def test_original_signed_windows(tmp_path, signature, suffix, caplog):
    path = tmp_path / "history"
    payload = ('[15,1800000060,{"CLIENT:0b828bd5bd60eb6e2cfb4a57' + suffix
               + '":[[1800000000,0,0],[1800000060,9663676416,0]]}]')
    path.write_text(json.dumps([signature, payload]))
    path.chmod(0o600)
    window = node_alerts.ClientWindow(config(), path)
    with caplog.at_level("INFO", logger=client_traffic.__name__):
        signal = window.sample(T+120, [(7, 11*G, 0, *A)])
    assert not window._readonly
    if not suffix:
        assert signal is None and "новое окно" in caplog.text
        signal = window.sample(T+180, [(7, 22*G, 0, *A)])
    assert signal.high == {window._tag(7, *A): 11*G}
    assert "stub" not in caplog.text


@pytest.mark.parametrize("restart", [False, True])
def test_returning_owner_during_backoff(tmp_path, restart, monkeypatch):
    cfg = config()
    path = tmp_path / "alerts"
    monkeypatch.setitem(sys.modules, "message_journal", NS(suppress=nullcontext))
    monkeypatch.setattr(alert_identity, "resolve", lambda *_: ({}, {}))
    bot = NS(send_message=AsyncMock(return_value=True))
    m = server_alerts.Monitor(cfg, path)
    w = node_alerts.ClientWindow(cfg)
    a, b = w._tag(7, *A), w._tag(7, *B)

    def point(t, who, gb):
        w.sample(T+t, [(7, gb*G, 0, *who)])
        return {"ts": T+t, "client_window": w.observation}

    # Retry A is retired even before B's first threshold or clean window.
    m.outbox.enqueue({a: (True, "old")}, T)
    m.outbox.defer(False, T, 480)
    for t, who, gb in [(60, B, 0), (120, B, 11), (180, A, 23), (240, A, 34)]:
        asyncio.run(m.dispatch(bot, point(t, who, gb)))
        if restart:
            m = server_alerts.Monitor(cfg, path)
    assert m.outbox.observed(m.active) == {a}
    assert len(m.outbox.retired) == 2 and b in m.outbox.retired
    assert len(m.outbox.pending) == 3
    bot.send_message.assert_not_awaited()
    asyncio.run(m.dispatch(bot, {"ts": T+480}))
    bot.send_message.assert_awaited_once()
    text = bot.send_message.await_args.args[1]
    assert len(set(re.findall(r"Инцидент #([a-f0-9]{10})", text))) == 3
    assert text.count("Архив") == 2 and "Восстановление" not in text
    assert not m.outbox.pending and m.active == {a}
    assert server_alerts.Monitor(cfg, path).active == {a}


def test_missing_counter_clock_requires_complete_success_and_survives_restart(tmp_path):
    cfg, path = config(), tmp_path / "alerts"
    w = node_alerts.ClientWindow(cfg)
    m = server_alerts.Monitor(cfg, path)
    a = w._tag(7, *A)
    m.active.add(a)

    def empty(t):
        w.sample(t, [])
        assert w.observation.bindings == frozenset() and not w.observation.all_clear
        assert not m.changes({"ts": t, "client_window": w.observation})

    empty(T)
    m.persist()
    m = server_alerts.Monitor(cfg, path)
    assert m.nodes.absent == {a: (T, T)}
    empty(T+60)
    assert m.nodes.absent[a][0] == T
    m.changes({"ts": T+90, "client_window": None})
    assert not m.nodes.absent
    empty(T+120)
    empty(T+86400)
    assert m.nodes.absent[a] == (T+86400, T+86400)
    w.sample(T+86460, [(7, 0, 0, None, "uncertain")])
    m.changes({"ts": T+86460, "client_window": w.observation})
    assert m.active == {a} and not m.nodes.absent


def test_bad_archive_parity_refused_and_scopes_independent(tmp_path):
    cfg = config()
    path = tmp_path / "active"
    m = server_alerts.Monitor(cfg, path)
    tag = node_alerts.ClientWindow(cfg)._tag(7, *A)
    m.outbox.enqueue({tag: (True, ""), "CPU": (True, "")}, T)
    m.outbox.retire(tag, False)
    m.outbox.defer(False, T, 600)
    m.dirty = True
    m.persist()
    cfg.BOT_TOKEN = "different"
    other = server_alerts.Monitor(cfg, path)
    assert set(other.outbox.pending) == {"CPU"} and other.outbox.retry_after[False] == T+600
    raw = json.loads(path.read_text())
    raw["archive_v1"][tag][4] = True
    path.write_text(json.dumps(raw))
    restored = server_alerts.Monitor(config(), path)
    assert not restored.outbox.retired and set(restored.outbox.pending) == {"CPU"}


@pytest.mark.parametrize(("linked", "valid"), [
    ("2021-01-01 02:00:00+02:00", True),
    ("2021-01-02 02:00:00+02:00", False),  # same instant
    ("2021-01-03 02:00:00+02:00", False),
    ("2021-01-01 02:00:00+00:60", False),
    ("2021-01-01 02:00:00+25:00", False),
    ("2021-01-01 02:00:00", False),
])
def test_link_must_predate_event(monkeypatch, linked, valid):
    cfg = config()
    when = 1609545600  # 2021-01-02 00:00:00Z
    a = node_alerts.ClientWindow(cfg)._tag(7, *A)
    conn = NS(execute=lambda *args: [(41, 52, linked, "2021-02-01 00:00:00+00:00")])
    links = alert_identity._confirmed_links(conn, {41})
    monkeypatch.setattr(alert_identity, "_clients", lambda *_: {a: [(*A, "")]})
    monkeypatch.setattr(alert_identity, "_routes", dict)
    monkeypatch.setattr(alert_identity, "_profiles",
                        lambda *_: ({A[0]: [(41, "stub", "slot", "Анна", "example")]}, links))
    labels, contacts = alert_identity.resolve(cfg, {a})
    q = Outbox()
    q.enqueue({a: (True, "signal")}, when)
    alert_identity.check_delivery(cfg, q, {a}, labels, contacts, when)
    assert bool(labels) == bool(contacts) == valid


def test_future_state_and_window_not_replaced(tmp_path):
    cfg = config()
    state, history = tmp_path / "alerts", tmp_path / "history"
    state.write_bytes(b'{"active":[],"alert_schema":99}')
    history.write_bytes(b'["future", "other format"]')
    history.chmod(0o600)
    m = server_alerts.Monitor(cfg, state)
    m.dirty = True
    with pytest.raises(OSError):
        m.persist()
    node_alerts.ClientWindow(cfg, history).sample(T, [(7, 0, 0, *A)])
    assert state.read_bytes() == b'{"active":[],"alert_schema":99}'
    assert history.read_bytes() == b'["future", "other format"]'
