"""Root disk and hourly speed history, with synthetic filesystem sources only."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import monitor_history as monitor


START = 22000 * monitor.DAY + 18 * monitor.HOUR + 23 * 60


@pytest.fixture
def source(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=START, generation="boot:8:0")
    clock.time = lambda: clock.now
    reader = monitor.speed_report
    monkeypatch.setattr(monitor, "time", clock)
    monkeypatch.setattr(reader, "time", clock)
    monkeypatch.setattr(reader, "CONFIG", tmp_path / "not-configured")
    monkeypatch.setattr(reader, "REPORT", tmp_path / "speed.json")
    monkeypatch.setattr(monitor, "STORE", tmp_path / "history")
    monkeypatch.setattr(monitor, "DISKSTATS", tmp_path / "diskstats")
    monkeypatch.setattr(monitor, "_root_device", lambda: ("8:0", clock.generation))
    # Simulate the root-owned file for the real speed_report.latest() validator.
    original = Path.lstat

    def info(path):
        actual = original(path)
        if path == reader.REPORT:
            return SimpleNamespace(st_mode=0o100600, st_uid=0, st_size=actual.st_size)
        return actual

    def report(outbound=100, inbound=100, *, stamp=None):
        nodes = {key: dict(to_exit_mbps=100, to_moscow_mbps=100) for key in monitor.KEYS}
        nodes["by"].update(to_exit_mbps=outbound, to_moscow_mbps=inbound, other="never-export")
        reader.REPORT.write_text(json.dumps(dict(measured_at=stamp or clock.now, nodes=nodes)))

    def disk(count, ticks, flushes=None, flush_ms=None):
        rows = ["8 1 sda1 0 0 0 0 500 0 0 500 0 0 0",
                f"8 0 sda 0 0 0 0 {count} 0 0 {ticks} 0 0 0"]
        if flushes is not None:
            rows[1] += f" 0 0 0 0 {flushes} {flush_ms}"
        monitor.DISKSTATS.write_text("\n".join(rows))

    monkeypatch.setattr(Path, "lstat", info)
    clock.report = report
    clock.disk = disk
    return clock


def test_root_partition_selects_the_whole_disk(tmp_path, monkeypatch):
    disk = tmp_path / "nvme0n1"
    partition = disk / "nvme0n1p2"
    partition.mkdir(parents=True)
    (partition / "partition").write_text("2")
    (disk / "dev").write_text("259:0\n")
    (disk / "diskseq").write_text("11\n")
    boot = tmp_path / "boot-id"
    boot.write_text("demo\n")

    class Sys:
        def __truediv__(self, number):
            assert number == "259:2"
            return partition

    monkeypatch.setattr(monitor, "SYS_BLOCK", Sys())
    monkeypatch.setattr(monitor, "BOOT_ID", boot)
    monkeypatch.setattr(monitor, "os", SimpleNamespace(
        stat=lambda root: SimpleNamespace(st_dev=1), major=lambda dev: 259, minor=lambda dev: 2))
    assert monitor._root_device() == ("259:0", "demo:259:0:11")


def test_write_and_flush_deltas_idle_zero_reset_and_gaps(source):
    def tick(counters, state, write=None, flush=None, seconds=300):
        source.now += seconds
        source.disk(*counters)
        assert not monitor.collect()
        data = monitor.history()
        assert data["disk_state"] == state
        assert data["disk"][-1] == dict(measured_at=source.now, write_ms=write, flush_ms=flush)

    tick((10, 70, 5, 65), "warming", seconds=0)
    tick((14, 79, 7, 90), "ok", 2.25, 12.5)
    tick((14, 79, 7, 90), "idle")
    tick((15, 79, 7, 90), "partial", 0.0)  # real completion with zero recorded ticks
    tick((15, 79, 9, 94), "partial", None, 2.0)
    tick((2, 1, 0, 0), "warming")
    source.generation = "reboot"
    tick((30, 66, 10, 80), "warming")
    tick((35, 91), "partial", 5.0)
    tick((40, 100), "warming", seconds=1200)
    source.now += 601
    assert monitor.history()["disk_state"] == "stale"
    monitor.DISKSTATS.write_text("8 1 sda1 0 0 0 0 1000 0 0 5000 0 0 0")
    monitor.collect()
    assert monitor.history()["disk_state"] == "unavailable"
    tick((45, 114, 19, 110), "warming")


def test_partial_off_stale_and_read_only(source, monkeypatch):
    assert monitor.history()["speed_state"] == "off"
    assert not monitor.STORE.exists()
    source.report(81.25, None)
    data = monitor.history()
    assert data["speed_state"] == "partial"
    assert data["speed"][0]["nodes"][0] == dict(
        key="by", label="Беларусь", to_exit_mbps=81.25, to_moscow_mbps=None)
    assert not monitor.STORE.exists()
    assert not monitor.collect()
    assert not monitor.collect()
    source.now += 300
    monkeypatch.setattr(monitor, "_save", lambda *_: pytest.fail("duplicate write"))
    assert not monitor.collect()  # same report, no disk device
    source.now += 3601
    data = monitor.history()
    assert data["speed_state"] == "stale" and len(data["speed"]) == 1
    monitor.speed_report.REPORT.write_text("invalid")
    assert monitor.history()["speed_state"] == "unavailable"
    assert "never-export" not in repr(data) + next(monitor.STORE.iterdir()).read_text()


def test_transition_survives_midnight_and_restart_with_frozen_baseline(source):
    def hour(outbound=100, inbound=100):
        source.report(outbound, inbound)
        events = monitor.collect()
        source.now += monitor.HOUR
        return events

    for speed in [100, 100, 100, 900, 45]:
        assert not hour(speed)
    warning, = hour(50)
    assert warning["kind"] == "degraded" and warning["key"] == "by"
    assert "Москва → Беларусь" in warning["text"]
    # Collector state lives in daily shards. Rereading the same file cannot re-alert.
    assert not monitor.collect()
    source.now += 300
    for speed in [30] * 8 + [60, 60, 75]:
        assert not hour(speed)
    assert not hour(100, None)
    assert not hour(75)
    recovered, = hour(80)
    assert recovered["kind"] == "recovered" and recovered["key"] == "by"
    assert warning["event_id"] != recovered["event_id"]
    assert not hour()
    assert len(monitor.history()["speed"]) == 21


def test_missing_reports_and_different_directions_do_not_confirm_a_drop(source):
    for outbound, inbound in [(100, 100)] * 4 + [(40, 100), (100, 40), (None, None), (100, 40)]:
        source.report(outbound, inbound)
        assert not monitor.collect()
        source.now += monitor.HOUR
    source.now += monitor.HOUR
    source.report(100, 35)
    assert not monitor.collect()
    source.now += monitor.HOUR
    source.report(100, 30)
    event, = monitor.collect()
    assert "Беларусь → Москва" in event["text"]


def test_rolling_window_and_atomic_failure(source, monkeypatch):
    for offset in (-31 * monitor.DAY, -30 * monitor.DAY, -30 * monitor.DAY + 3600,
                   -2 * monitor.DAY, -3600, 0):
        source.now = START + offset
        source.disk(10, 20, 2, 10)
        source.report()
        assert not monitor.collect()
    assert len(list(monitor.STORE.glob("*.json"))) == 3
    for hours, size in [(1, 1), (24, 2), (168, 3), (720, 4), (721, 4)]:
        data = monitor.history(hours)
        assert data["hours"] == min(hours, 720)
        assert len(data["disk"]) == len(data["speed"]) == size
        assert data["interval_seconds"] == 300

    def fail(*args):
        raise OSError("simulated failure")

    source.now += 300
    source.disk(20, 40, 6, 50)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail)
        with pytest.raises(OSError):
            monitor.collect()
    assert len(list(monitor.STORE.iterdir())) == 3
    assert monitor.history(720)["disk"] == data["disk"]
    assert not monitor.collect()
    assert monitor.history()["disk"][-1]["write_ms"] == 2.0
