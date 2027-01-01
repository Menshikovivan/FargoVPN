"""Offline checks for server alerts. No live bot or Telegram credentials."""
import asyncio
from contextlib import contextmanager
import json
from types import SimpleNamespace
import sys

import pytest

from services import server_alerts as alerts


def config(**extra):
    return SimpleNamespace(**{"ADMIN_IDS": [101], **extra})


def tick(ts, **values):
    return dict({"ts": ts, "cpu_pct": 40, "xray_id": 1, "gc_delta": 0,
                 "xray_bytes": 100, "limit_bytes": 500, "dns_delta": 0, "dns_invalid_delta": 0,
                 "high_delta": 0, "max_delta": 0, "oom_delta": 0, "oom_kill_delta": 0},
                **values)


@pytest.fixture
def bot(monkeypatch):
    proxy = SimpleNamespace(messages=[], quiet=[], suppress=False, failed=False, calls=0)

    @contextmanager
    def suppress():
        proxy.suppress = True
        try:
            yield
        finally:
            proxy.suppress = False

    async def send(user, text, **kwargs):
        proxy.calls += 1
        assert proxy.suppress and kwargs["parse_mode"] is None
        quiet = kwargs.get("disable_notification", False)
        if proxy.failed or (quiet and getattr(proxy, "fail_quiet", False)):
            raise TimeoutError
        proxy.quiet.append(quiet)
        proxy.messages.append((user, text))
        return True

    proxy.send_message = send
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(suppress=suppress))
    return proxy


def feed(bot, monitor, *samples):
    async def execute():
        for sample in samples:
            await monitor.dispatch(bot, sample)
    asyncio.run(execute())
    assert not bot.suppress


def test_private_recipient():
    assert alerts.recipient(config()) == 101
    for admins in ([], [0, -5], [101, 202], None):
        assert alerts.recipient(config(ADMIN_IDS=admins)) is None
    assert alerts.recipient(config(ADMIN_IDS=[101, 202], SERVER_ALERT_ADMIN_ID=202)) == 202
    for value in (202, -1, True, "", "x", None):
        assert alerts.recipient(config(SERVER_ALERT_ADMIN_ID=value)) is None


def test_continuous_cpu_and_restart(tmp_path, bot):
    path = tmp_path / "alerts.json"
    cfg = config(ADMIN_IDS=[101, 202], SERVER_ALERT_ADMIN_ID=202)
    monitor = alerts.Monitor(cfg, path)
    feed(bot, monitor, tick(0), tick(10, cpu_pct=96), tick(20, cpu_pct=80),
         *(tick(t, cpu_pct=81) for t in range(30, 80, 10)))
    assert not bot.messages and not path.exists()
    feed(bot, monitor, tick(80, cpu_pct=82))
    assert len(bot.messages) == 1 and bot.messages[0][0] == 202
    assert "CPU" in bot.messages[0][1] and "60 с" in bot.messages[0][1]
    assert json.loads(path.read_bytes())["active"] == ["CPU"]
    monitor = alerts.Monitor(cfg, path)
    feed(bot, monitor, *(tick(t, cpu_pct=90) for t in range(90, 180, 10)),
         tick(180), tick(190), tick(200, cpu_pct=None), tick(210), tick(220), tick(230))
    assert len(bot.messages) == 1
    feed(bot, monitor, tick(240), tick(250))
    assert len(bot.messages) == 2 and "Восстановление" in bot.messages[1][1]
    assert not json.loads(path.read_bytes())["active"]


def test_window_boundaries_and_new_xray(tmp_path, bot):
    monitor = alerts.Monitor(config(), tmp_path / "alerts")
    feed(bot, monitor, tick(0), tick(10, gc_delta=50), tick(20, gc_delta=30),
         tick(30, gc_delta=20), tick(40, gc_delta=40), tick(50, xray_id=2, gc_delta=99),
         tick(60, xray_id=2, gc_delta=55))
    assert not bot.messages
    feed(bot, monitor, tick(70, xray_id=2, gc_delta=46))
    assert len(bot.messages) == 1 and "101" in bot.messages[0][1]
    feed(bot, monitor, tick(110), tick(120), tick(130), tick(140, gc_delta=None))
    assert len(bot.messages) == 1


@pytest.mark.parametrize("disabled", alerts.RULES)
def test_independent_switches_and_thresholds(tmp_path, bot, disabled):
    cfg = config(SERVER_ALERT_CPU_PERCENT=40, SERVER_ALERT_CPU_SECONDS=10,
                 SERVER_ALERT_DISK_MS=70, SERVER_ALERT_DISK_SECONDS=30,
                 SERVER_ALERT_GC_COUNT=2, SERVER_ALERT_GO_PERCENT=50,
                 SERVER_ALERT_MEMORY_EVENTS=3, SERVER_ALERT_DNS_COUNT=7,
                 SERVER_ALERT_DNS_INVALID_COUNT=5,
                 **{"SERVER_ALERT_DNS_INVALID_ENABLED": True, f"SERVER_ALERT_{disabled}_ENABLED": False})
    monitor = alerts.Monitor(cfg, tmp_path / "events")
    feed(bot, monitor, tick(0), tick(10, cpu_pct=40, high_delta=2, oom_delta=1, dns_delta=6,
                                     disk_await_ms=71, dns_invalid_delta=4, gc_delta=2, xray_bytes=249),
         tick(20, disk_await_ms=71))
    assert not bot.messages
    feed(bot, monitor, tick(30, cpu_pct=41, high_delta=1, dns_delta=1, dns_invalid_delta=1,
                            disk_await_ms=71, gc_delta=1, xray_bytes=250))
    assert monitor.active == set(alerts.RULES) - {disabled}
    assert bot.quiet == ([False] if disabled == "DNS_INVALID" else [False, True])
    assert sum(text.count("•") for _, text in bot.messages) == 6
    assert "Некорректные" not in bot.messages[0][1]


def test_invalid_names_silent_threshold_and_recovery(tmp_path, bot):
    monitor = alerts.Monitor(config(SERVER_ALERT_DNS_COUNT=7), tmp_path / "events")
    feed(bot, monitor, tick(0), tick(10, dns_invalid_delta=25), tick(20, dns_invalid_delta=27),
         tick(30, dns_invalid_delta=6), tick(40, dns_invalid_delta=41))
    assert not bot.messages
    feed(bot, monitor, tick(50, dns_invalid_delta=1))
    assert monitor.active == {"DNS_INVALID"} and bot.quiet == [True]
    assert "100" in bot.messages[0][1] and "Некорректные" in bot.messages[0][1]
    feed(bot, monitor, *(tick(t) for t in range(60, 110, 10)))
    assert not monitor.active and bot.quiet == [True, True]
    assert "ниже порога" in bot.messages[1][1]


def test_silent_failure_cannot_suppress_real_dns(tmp_path, bot):
    monitor = alerts.Monitor(config(), tmp_path / "events")
    bot.fail_quiet = True
    feed(bot, monitor, tick(0), tick(10, dns_invalid_delta=110), tick(20, dns_delta=20))
    assert bot.calls == 2 and bot.quiet == [False]
    assert monitor.active == {"DNS"}
    assert "Ошибки разрешения" in bot.messages[0][1]
    assert "Некорректные" not in bot.messages[0][1]


def test_pre_split_state_is_not_a_recovery(tmp_path, bot):
    path = tmp_path / "events"
    old = alerts.Monitor(config(), path)
    path.write_text(json.dumps({"owner": old.owner, "active": ["DNS", "CPU"]}))
    monitor = alerts.Monitor(config(), path)
    assert monitor.active == {"CPU"}
    feed(bot, monitor, *(tick(t) for t in range(0, 100, 10)))
    assert bot.quiet == [False] and "CPU" in bot.messages[0][1]
    assert "DNS" not in bot.messages[0][1]


def test_delivery_failure_backoff_and_ambiguity(tmp_path, bot):
    path = tmp_path / "alerts"
    monitor = alerts.Monitor(config(), path)
    hot = [tick(t, xray_bytes=450) for t in range(0, 100, 10)]
    bot.failed = True
    feed(bot, monitor, *hot[:6])
    saved = json.loads(path.read_bytes())
    assert bot.calls == 1 and not saved["active"] and set(saved["pending"]) == {"GO"}
    bot.failed = False
    feed(bot, monitor, *hot[6:])
    assert bot.calls == 2 and monitor.active == {"GO"}
    feed(bot, alerts.Monitor(config(ADMIN_IDS=[101, 202]), path), *hot)
    assert bot.calls == 2
