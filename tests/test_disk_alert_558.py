"""Root-disk latency with synthetic diskstats and private-chat delivery doubles."""
import asyncio
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from services import monitor_history as history
from services import server_alerts as alerts
from services import server_metrics as metrics


@pytest.fixture
def disk(tmp_path, monkeypatch):
    source = tmp_path / "diskstats"
    monkeypatch.setattr(history, "DISKSTATS", source)
    monkeypatch.setattr(history, "_root_device", lambda: ("8:0", "boot:8:0:1"))

    def sample(ts, previous=None, *, read=10, ticks=100, write=20, wticks=300, extra=""):
        source.write_text(f"8 1 sda1 0 0 0 0 500 0 0 {ts} 0 0 0\n"
                          f"8 0 sda {read} 0 0 {ticks} {write} 0 0 {wticks} 0 0 0{extra}\n",
                          encoding="ascii")
        return metrics.collect(previous, now=ts, enabled={"DISK"})

    return sample


def test_await_is_weighted_by_operations_not_by_class_and_excludes_flush(disk):
    cold = disk(0, extra=" 1 0 0 40 1 0")
    assert cold["disk_await_ms"] is None
    point = disk(10, cold, read=12, ticks=140, write=25, wticks=1020, extra=" 2 0 0 80 38 15000")
    assert point["disk_await_ms"] == (40 + 720 + 40) / (2 + 5 + 1)
    assert all(v is None or type(v) in (float, int) for v in point.values())
    assert history._counters() == ["boot:8:0:1", 25, 1020, 38, 15000]


def test_idle_missing_invalid_reset_and_change_are_unknown(disk, monkeypatch):
    first = disk(0)
    assert disk(10, first)["disk_await_ms"] is None
    assert disk(10, first, write=21)["disk_await_ms"] == 0
    assert disk(10, first, read=9, write=30, wticks=400)["disk_await_ms"] is None
    assert disk(10, first, read="bad", write=30)["disk_await_ms"] is None
    assert disk(10, first, read=-1)["disk_await_ms"] is None
    assert disk(21, first, write=21, wticks=400)["disk_await_ms"] is None
    monkeypatch.setattr(history, "_root_device", lambda: ("8:0", "boot:8:0:2"))
    assert disk(10, first, write=21, wticks=400)["disk_await_ms"] is None
    history.DISKSTATS.unlink()
    assert metrics.collect(first, now=10, enabled={"DISK"})["disk_await_ms"] is None
    monkeypatch.setattr(history, "root_diskstats", lambda: pytest.fail("disabled disk was read"))
    assert metrics.collect(first, now=10, enabled=set())["disk_await_ms"] is None


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(suppress=nullcontext))
    return SimpleNamespace(send_message=AsyncMock(return_value=True))


def feed(bot, monitor, start, *values):
    async def execute():
        for i, value in enumerate(values):
            await monitor.dispatch(bot, {"ts": start + 10 * i, "disk_await_ms": value})
    asyncio.run(execute())


def test_sustained_latency_one_admin_no_repeat_and_confirmed_recovery(bot, tmp_path):
    cfg = SimpleNamespace(ADMIN_IDS=[11, 12], SERVER_ALERT_ADMIN_ID=12)
    state = tmp_path / "state.json"
    monitor = alerts.Monitor(cfg, state)
    feed(bot, monitor, 0, None, 912, 100, *([120] * 29))
    bot.send_message.assert_not_awaited()
    feed(bot, monitor, 320, 126, 128, 120)
    assert monitor.active == {"DISK"} and bot.send_message.await_count == 1
    recipient, text = bot.send_message.await_args.args
    assert recipient == 12 and "126.0 мс" in text and "Выше 100 мс уже 300 с" in text
    monitor = alerts.Monitor(cfg, state)
    feed(bot, monitor, 350, None, *([120] * 31), 10, 20, None, 10, 10, 10)
    assert monitor.active == {"DISK"} and bot.send_message.await_count == 1
    feed(bot, monitor, 730, 10, 20, 10)
    assert not monitor.active and bot.send_message.await_count == 2
    assert "Восстановление" in bot.send_message.await_args.args[1]


def test_missing_samples_do_not_count_as_sustained_and_retry_survives_restart(bot, tmp_path):
    cfg = SimpleNamespace(ADMIN_IDS=[11], SERVER_ALERT_DISK_MS=50, SERVER_ALERT_DISK_SECONDS=30)
    path = tmp_path / "alerts.json"
    monitor = alerts.Monitor(cfg, path)
    feed(bot, monitor, 0, None, 60, 60, None, 60, 60)
    feed(bot, monitor, 90, 60, 60, 60)
    bot.send_message.assert_not_awaited()
    bot.send_message.side_effect = TimeoutError
    feed(bot, monitor, 120, 60)
    assert "DISK" in monitor.outbox.pending
    bot.send_message.side_effect = None
    monitor = alerts.Monitor(cfg, path)
    feed(bot, monitor, 130, *([60] * 6))
    assert bot.send_message.await_count == 2 and monitor.active == {"DISK"}
    assert "Задержка системного диска" in bot.send_message.await_args.args[1]


@pytest.mark.parametrize("seconds", [5, 7, 9, 30])
def test_watch_disk_clock_does_not_accelerate_or_reset_cpu(bot, tmp_path, monkeypatch, seconds):
    cfg = SimpleNamespace(ADMIN_IDS=[11], SERVER_ALERT_DISK_MS=500, SERVER_ALERT_DISK_SECONDS=seconds,
                          SERVER_ALERT_CPU_SECONDS=20)
    monitor = alerts.Monitor(cfg, tmp_path / "alerts.json")
    ticks, events = [], []
    now = 0

    class Finished(Exception):
        pass

    async def sleep(delay):
        nonlocal now
        assert delay > 0
        now += delay
        if now > 65:
            raise Finished

    async def send(recipient, text, **kwargs):
        events.append((now, text))
        return True

    def collect(previous, *, enabled):
        disk = "DISK" in enabled
        cpu = "CPU" in enabled
        ticks.append((now, disk, cpu))
        if previous is not None:
            assert previous["ts"] == now - (seconds if disk and not cpu else 10)
        value = None
        if disk and previous is not None:
            value = 501 if now <= seconds else 500
        return {"ts": now, "disk_await_ms": value, "cpu_pct": 96 if cpu else None}

    bot.send_message = send
    monkeypatch.setattr(alerts, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    monkeypatch.setattr(alerts, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep,
                                                           wait_for=asyncio.wait_for))
    monkeypatch.setattr(metrics, "collect", collect)
    with pytest.raises(Finished):
        asyncio.run(alerts._watch(bot, monitor, {}))
    step = min(10, seconds)
    assert [t for t, d, _ in ticks if d] == list(range(0, 66, step))
    assert [t for t, _, c in ticks if c] == list(range(0, 66, 10))
    assert [(t, "Восстановление" in msg) for t, msg in events if "диска" in msg] == (
        [(seconds, False)] + ([(next(t for t in range(0, 66, step) if t >= seconds + step + 30), True)]
                              if seconds < 10 else [])
    )
    assert [t for t, msg in events if "CPU" in msg] == [20]


@pytest.mark.parametrize("failing", ["DISK", "CPU"])
def test_failed_collector_does_not_skip_other_rules(failing, bot, tmp_path, monkeypatch):
    cfg = SimpleNamespace(ADMIN_IDS=[11], SERVER_ALERT_DISK_MS=500, SERVER_ALERT_DISK_SECONDS=5,
                          SERVER_ALERT_CPU_SECONDS=10)
    monitor = alerts.Monitor(cfg, tmp_path / "alerts.json")
    now = 0

    class Finished(Exception):
        pass

    async def sleep(delay):
        nonlocal now
        now += delay
        if now > 10:
            raise Finished

    def collect(previous, *, enabled):
        if now == 10 and failing in enabled:
            raise OSError("test failure")
        return {"ts": now, "disk_await_ms": 770 if now == 10 else 1, "cpu_pct": 96}

    monkeypatch.setattr(alerts, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    monkeypatch.setattr(alerts, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep,
                                                           wait_for=asyncio.wait_for))
    monkeypatch.setattr(metrics, "collect", collect)
    with pytest.raises(Finished):
        asyncio.run(alerts._watch(bot, monitor, {}))
    assert monitor.active == {"CPU", "DISK"} - {failing}
    assert bot.send_message.await_count == 1


def test_disabled_disk_keeps_short_thresholds_without_notifying(bot, tmp_path):
    cfg = SimpleNamespace(ADMIN_IDS=[11], SERVER_ALERT_DISK_ENABLED=False,
                          SERVER_ALERT_DISK_MS=400, SERVER_ALERT_DISK_SECONDS=10)
    path = tmp_path / "alerts.json"
    for start in (0, 40):
        monitor = alerts.Monitor(cfg, path)
        assert "DISK" not in monitor.enabled
        assert (monitor.limits["DISK_MS"], monitor.limits["DISK_SECONDS"]) == (400, 10)
        feed(bot, monitor, start, None, 901, 902, 903)
        assert "DISK" not in monitor.active and not monitor.outbox.pending
        bot.send_message.assert_not_awaited()


def test_disk_400_10_one_alarm_and_recovery(bot, tmp_path):
    cfg = SimpleNamespace(ADMIN_IDS=[11], SERVER_ALERT_DISK_MS=400, SERVER_ALERT_DISK_SECONDS=10)
    path = tmp_path / "alerts.json"
    monitor = alerts.Monitor(cfg, path)
    feed(bot, monitor, 0, None, 400)
    bot.send_message.assert_not_awaited()
    feed(bot, monitor, 20, 401, 599, 800)
    assert monitor.active == {"DISK"} and bot.send_message.await_count == 1
    assert "Выше 400 мс уже 10 с" in bot.send_message.await_args.args[1]
    feed(bot, monitor, 50, 400, 200, 300, 100)
    assert monitor.active == set() and bot.send_message.await_count == 2
    assert "Восстановление" in bot.send_message.await_args.args[1]
