"""Passive cascade alarms exercised with synthetic socket counters only."""
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from services import cascade_alerts as ca, cascade_monitor as cm


START = 1_800_000_000
RTT = "CASCADE_RTT:by"
TCP = "CASCADE_RETRANS:by"


def tracker(**settings):
    return ca.Tracker(SimpleNamespace(**{
        "SERVER_ALERT_CASCADE_RTT_SECONDS": 30, "SERVER_ALERT_CASCADE_RETRANS_SECONDS": 30,
        **settings,
    }))


def sample(ts, code="by", rtt=240, repeats=10, segments=200, **extra):
    first = {"anonymous": (10, 500, 7)}
    second = {"anonymous": (rtt, 500 + segments, 7 + repeats)}
    return {**cm.summarize(first, second, 10, ts, active_rtt=True), "label": cm.LABELS[code], **extra}


def report(ts, *rows, **extra):
    return dict(ok=True, measured_at=ts, interval_s=10, state="ok", nodes=list(rows)) | extra


def feed(subject, ts, *rows, active=(), **extra):
    point = {"ts": ts, "cascade_samples": [report(ts, *rows, **extra)]}
    return subject.changes(point, set(active), 30)


def test_independent_thresholds_and_exits():
    subject = tracker(SERVER_ALERT_CASCADE_RETRANS_SECONDS=60, SERVER_ALERT_CASCADE_RTT_MS=180)
    seen = set()
    for ts in range(START, START + 91, 10):
        updates = feed(subject, ts, sample(ts, repeats=6), sample(ts, "lv", rtt=180),
                       sample(ts, "de", rtt=180, repeats=6, reverse=sample(ts)), active=seen)
        if ts == START + 30:
            assert list(updates) == [RTT] and updates[RTT][0]
            assert "Москва → Беларусь" in updates[RTT][1] and "240.0" in updates[RTT][1]
        elif ts == START + 60:
            key = "CASCADE_RETRANS:lv"
            assert list(updates) == [key] and updates[key][0]
            assert "Москва → Латвия" in updates[key][1] and "5.00%" in updates[key][1]
        else:
            assert not updates
        seen.update(updates)
    assert seen == {RTT, "CASCADE_RETRANS:lv"}


@pytest.mark.parametrize(("busy", "idle", "expected"), [(190, 15, True), (15, 190, False), (None, 190, False)])
def test_idle_new_and_reset_sockets_do_not_vote_on_rtt(busy, idle, expected):
    subject = tracker()
    first = {"busy": (15, 50, 0), "idle": (idle, 10, 0), "reset": (idle, 20, 2)}
    second = {"busy": (busy, 100, 0), "idle": first["idle"], "new": (idle, 25, 0), "reset": (idle, 1, 0)}
    for ts in range(START, START + 31, 10):
        row = cm.summarize(first, second, 10, ts, active_rtt=True)
        assert set(row) == cm.FIELDS and row["rtt_ms"] == busy
        result = feed(subject, ts, dict(row, label=cm.LABELS["by"]))
    assert (RTT in result) is expected


def test_alarm_requires_independent_fresh_observations():
    subject = tracker()
    for diff in (0, 10, 20):
        ts = START + diff
        assert not feed(subject, ts, sample(ts))
    for diff in (30, 40):
        ts = START + diff
        assert not subject.changes({"ts": ts, "cascade_samples": [
            report(START + 20, sample(START + 20)), report(ts + 1, sample(ts + 1)),
        ]}, set(), 30)
    for diff in (50, 60, 70):
        ts = START + diff
        assert not feed(subject, ts, sample(ts))
    ts = START + 80
    assert set(feed(subject, ts, sample(ts))) == {RTT, TCP}


def test_short_gap_preserves_alarm_but_not_healthy_streak():
    subject = tracker()
    for diff in (0, 10, 20, 30, 40):
        ts = START + diff
        assert not feed(subject, ts, sample(ts), state="unavailable" if diff == 30 else "ok")
    ts += 10
    active = feed(subject, ts, sample(ts))
    assert set(active) == {RTT, TCP}
    for diff in (60, 70, 80, 90, 100, 110):
        ts = START + diff
        healthy = sample(ts, rtt=15, repeats=0)
        assert not feed(subject, ts, healthy, active=active, state="warming" if diff == 80 else "ok")
    ts += 10
    updates = feed(subject, ts, sample(ts, rtt=15, repeats=0), active=active)
    assert set(updates) == set(active) and all(not event[0] for event in updates.values())
    ts += 10
    assert not feed(subject, ts, sample(ts, rtt=15, repeats=0))


@pytest.mark.parametrize("change", [
    {"segments": 0}, {"segments": 9}, {"sampled": 0}, {"connections": None},
    {"measured_at": START - 1}, {"rtt_ms": float("nan"), "retransmits": True},
    {"rtt_ms": False, "retransmits": None}, {"rtt_ms": None, "retransmits": 250},
    {"label": "PRIVATE"},
])
def test_insufficient_evidence_is_neither_alarm_nor_recovery(change):
    subject = tracker()
    for ts in range(START, START + 61, 10):
        assert not feed(subject, ts, sample(ts), sample(ts))
        assert not feed(subject, ts + 1, sample(ts + 1) | change)
        assert not feed(subject, ts + 2, sample(ts + 2, repeats=0, rtt=25) | change, active={RTT, TCP})
    assert not subject.samples


def test_sparse_segments_do_not_clear_retransmits():
    subject = tracker()
    for ts in range(START, START + 31, 10):
        result = feed(subject, ts, sample(ts, repeats=0, segments=99), active={TCP})
    assert list(result) == [RTT]
    assert all(key != TCP for key in subject.samples)


def test_switches_invalid_defaults_and_irregular_delivery():
    cfg = SimpleNamespace(SERVER_ALERT_CASCADE_RTT_MS=True, SERVER_ALERT_CASCADE_RETRANS_PERCENT=200)
    assert ca.setting(cfg, "SERVER_ALERT_CASCADE_RTT_MS") == 150
    assert ca.setting(cfg, "SERVER_ALERT_CASCADE_RETRANS_PERCENT") == 3
    assert not tracker(**dict.fromkeys(ca.SWITCHES, False)).enabled
    subject = tracker(SERVER_ALERT_CASCADE_RTT_ENABLED=False)
    for ts in (START, START + 20):
        rows = [report(t, sample(t)) for t in (ts, ts + 10)]
        result = subject.changes({"ts": START, "cascade_samples": rows}, set(), 30, now=ts + 10)
    assert list(result) == [TCP]


def test_passive_poll_survives_error_and_cancels(monkeypatch):
    pending = {}
    steps = []

    def collect():
        if not steps:
            raise OSError("private endpoint")
        return report(START, sample(START))

    async def tick(seconds):
        steps.append(seconds)
        if len(steps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(cm, "sample_for_alerts", collect)
    monkeypatch.setattr(asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ca.poll(pending))
    assert [s["state"] for s in pending["cascade_samples"]] == ["unavailable", "ok"]
    assert "private" not in repr(pending)


def test_shared_snapshot_skips_second_scan_and_expires(monkeypatch, tmp_path):
    dest = tmp_path / "cascades.json"
    monkeypatch.setattr(cm, "SHARED", dest)
    original = Path.lstat

    def info(path):
        if path in (tmp_path, dest):
            st = original(path)
            return SimpleNamespace(st_mode=0o40755 if path == tmp_path else 0o100600, st_uid=0, st_size=st.st_size)
        return original(path)

    monkeypatch.setattr(Path, "lstat", info)
    monkeypatch.setattr(cm, "time", SimpleNamespace(time=lambda: START + 20))
    data = report(START, sample(START))
    monkeypatch.setattr(cm, "_local_snapshot", lambda: data)
    assert cm.sample_for_alerts() == data
    assert json.loads(dest.read_bytes()) == data
    if os.name == "posix":
        assert os.stat(dest).st_mode & 0o777 == 0o600
    monkeypatch.setattr(cm, "_local_snapshot", lambda: "fallback")
    assert cm.snapshot() == data
    monkeypatch.setattr(cm, "time", SimpleNamespace(time=lambda: START + 21))
    assert cm.snapshot() == "fallback"
    dest.write_bytes(b"partial")
    assert cm.snapshot() == "fallback"
    monkeypatch.setattr(cm, "_shared_directory", lambda: False)
    monkeypatch.setattr(cm, "_local_snapshot", lambda: data)
    assert cm.sample_for_alerts() == data and dest.read_bytes() == b"partial"


def test_telegram_outbox_restarts_without_replaying_or_disclosing(monkeypatch, tmp_path):
    from services import server_alerts

    fake = SimpleNamespace(suppress=nullcontext)
    monkeypatch.setitem(sys.modules, "message_journal", fake)
    cfg = SimpleNamespace(ADMIN_IDS=[101, 202], SERVER_ALERT_ADMIN_ID=202,
                          SERVER_ALERT_CASCADE_RTT_SECONDS=30, SERVER_ALERT_CASCADE_RETRANS_SECONDS=30,
                          SERVER_ALERT_CLIENT_ENABLED=False)
    path = tmp_path / "alerts.json"
    messages = []

    async def send(user, text, **kwargs):
        messages.append((user, text))
        if len(messages) == 1:
            raise TimeoutError
        return True

    async def exercise():
        bot = SimpleNamespace(send_message=send)
        monitor = server_alerts.Monitor(cfg, path)
        for diff in range(0, 181, 10):
            ts = START + diff
            row = sample(ts, peer="PRIVATE") if diff < 140 else sample(ts, rtt=40, repeats=0)
            await monitor.dispatch(bot, {"ts": ts, "cascade_samples": [report(ts, row)]})
            if diff == 30:
                assert set(monitor.outbox.pending) == {RTT, TCP} and not monitor.active
                assert "PRIVATE" not in path.read_text()
                monitor = server_alerts.Monitor(cfg, path)
            if diff == 90:
                assert monitor.active == {RTT, TCP}
                monitor = server_alerts.Monitor(cfg, path)
        assert not monitor.active and not monitor.outbox.pending

    asyncio.run(exercise())
    assert [uid for uid, _ in messages] == [202, 202, 202]
    assert "PRIVATE" not in repr(messages)
    assert "RTT" in messages[0][1] and "TCP" in messages[0][1]
    assert "Беларусь" in messages[1][1] and "TCP" in messages[1][1]
    assert "Восстановление" in messages[2][1]
