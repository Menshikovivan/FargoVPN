"""Recreate the panel worker from disk with no live database, systemd or Telegram."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import time
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

APP = Path(__file__).resolve().parents[1] / "app"


class PowerLoss(BaseException):
    """Interrupt the process without running its ordinary exception handler."""


class Outbox:
    def __init__(self, path, patch):
        self.path, self.patch = path, patch
        self.calls, self.events = [], []
        self.reject = False
        self.interrupt = None
        self.db = path / "test.sqlite"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE users(tg_id INTEGER PRIMARY KEY, username TEXT,
                    registration_status TEXT, telegram_available INTEGER DEFAULT 1,
                    telegram_unavailable_at TEXT, telegram_unavailable_reason TEXT);
                CREATE TABLE telegram_profile_links(telegram_id INTEGER, profile_tg_id INTEGER);
                CREATE TABLE audit_log(actor TEXT, action TEXT, details TEXT);
            """)
        cfg = SimpleNamespace(BROADCAST_DIR=path / "broadcasts", DB_PATH=self.db,
                              BOT_TOKEN="synthetic", BROADCAST_SEND_DELAY_SECONDS=0)
        patch.setitem(sys.modules, "config", cfg)
        patch.setitem(sys.modules, "db", SimpleNamespace(connect=sqlite3.connect))
        patch.setitem(sys.modules, "message_journal", SimpleNamespace(
            record_outgoing_sync=lambda target, **kw: self.events.append((target, kw))))
        if os.name == "nt":
            # Only simulate process replacement here. Linux executes real flock.
            patch.setitem(sys.modules, "fcntl", SimpleNamespace(
                LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=lambda *a: None))
        patch.setattr(httpx, "Client", lambda *a, **kw: nullcontext(self))
        patch.setattr(time, "sleep", lambda delay: None)
        self.reload()

    def reload(self):
        for name in ("broadcast_manager", "broadcast_worker"):
            spec = importlib.util.spec_from_file_location(name, APP / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            self.patch.setitem(sys.modules, name, module)
            spec.loader.exec_module(module)
        self.manager = sys.modules["broadcast_manager"]
        self.worker = sys.modules["broadcast_worker"]
        self.patch.setattr(self.manager.shutil, "which", lambda name: None)
        self.manager.launch_detached = lambda *a, **kw: "synthetic"

    def set_users(self, targets):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DELETE FROM users")
            db.executemany("INSERT INTO users(tg_id) VALUES(?)", ((tg,) for tg in targets))
            db.commit()

    def enqueue(self, targets, *, photo=False):
        self.set_users(targets)
        attachment = {}
        if photo:
            source = self.path / "image.png"
            source.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
            attachment = dict(source=source, original_name=source.name, content_type="image/png")
        result = self.manager.start_broadcast(
            actor="qa", message="synthetic", kind="auto", **attachment)
        if photo:
            source.unlink()  # The worker must use its persisted copy.
        return result["job_id"]

    def post(self, url, *, data, files=None):
        tg = int(data["chat_id"])
        self.calls.append(tg)
        result = {"message_id": tg + 100}
        if url.endswith("/sendPhoto"):
            assert data["caption"] == "synthetic"
            if files:
                assert files["photo"][1].read() == b"\x89PNG\r\n\x1a\nsynthetic"
            else:
                assert data["photo"] == "synthetic-photo"
            result["photo"] = [{"file_id": "synthetic-photo"}]
        else:
            assert url.endswith("/sendMessage") and data["text"] == "synthetic"
        if self.interrupt is not None:
            error, self.interrupt = self.interrupt, None
            raise error
        if self.reject:
            return httpx.Response(403, json={"ok": False, "description": "bot was blocked"})
        return httpx.Response(200, json={"ok": True, "result": result})

    def resume(self):
        self.reload()
        self.patch.setattr(sys, "argv", ["broadcast_worker.py", "--resume"])
        return self.worker.main()


@pytest.fixture
def outbox(tmp_path, monkeypatch):
    return Outbox(tmp_path, monkeypatch)


def test_resume_after_24_of_42_keeps_recipients_and_photo(outbox):
    targets = list(range(101, 143))
    job = outbox.enqueue(targets, photo=True)
    persist = outbox.manager.write_status

    def stop_after_24(*args, **kwargs):
        status = persist(*args, **kwargs)
        if status["processed"] == 24:
            raise PowerLoss()
        return status

    outbox.manager.write_status = stop_after_24
    with pytest.raises(PowerLoss):
        outbox.worker.run(job)
    assert outbox.calls == targets[:24]
    assert outbox.manager.read_status()["progress"] == 57
    outbox.set_users([999])  # Enrollment changed while the server was down.
    assert outbox.resume() == 0
    status = outbox.manager.read_status()
    assert status == outbox.manager.read_status(job)
    assert status["state"] == "completed" and status["resume_count"] == 1
    assert status["processed"] == status["delivered"] == status["total"] == 42
    assert status["failed"] == status["uncertain"] == 0
    assert outbox.calls == targets
    assert [target for target, _ in outbox.events] == targets
    assert all(event["metadata"]["kind"] == "photo" for _, event in outbox.events)
    assert outbox.resume() == 0
    assert outbox.calls == targets
    assert outbox.manager.read_status() == status


@pytest.mark.parametrize("crash", [True, False], ids=["power-loss", "read-timeout"])
def test_no_retry_if_telegram_may_have_accepted(outbox, crash):
    job = outbox.enqueue([201, 202, 203])
    if crash:
        outbox.interrupt = PowerLoss()
        with pytest.raises(PowerLoss):
            outbox.worker.run(job)
        assert outbox.calls == [201]
        assert outbox.resume() == 0
    else:
        outbox.interrupt = httpx.ReadTimeout("response lost")
        assert outbox.worker.run(job) == 0
    assert outbox.calls == [201, 202, 203]
    status = outbox.manager.read_status()
    assert status["state"] == "completed" and status["processed"] == 3
    assert status["delivered"] == 2 and status["uncertain"] == 1 and status["failed"] == 0


@pytest.mark.parametrize("state", ["legacy", "failed"])
def test_boot_does_not_send_legacy_or_failed_job(outbox, state):
    job = outbox.enqueue([301])
    if state == "legacy":
        # 5.3.18 persisted both status files and a manifest, without a cursor.
        manager = outbox.manager
        (manager.job_dir(job) / "delivery.json").unlink()
        for path in (manager.manifest_path(job), manager.job_status_path(job), manager.latest_status_path()):
            legacy = json.loads(path.read_text(encoding="utf-8"))
            legacy.pop("resume_version")
            for key in ("uncertain", "resume_count", "admin_chat_id", "admin_message_id",
                        "payload_sha256", "telegram_file_id"):
                legacy.pop(key, None)
            path.write_text(json.dumps(legacy), encoding="utf-8")
    else:
        outbox.manager.write_status(job, "failed")
    outbox.resume()
    assert not outbox.calls and not outbox.events


@pytest.mark.parametrize("fault", ["missing", "truncated", "changed-target"])
def test_damaged_checkpoint_or_manifest_stops_delivery(outbox, fault):
    job = outbox.enqueue([501, 502])
    outbox.interrupt = PowerLoss()
    with pytest.raises(PowerLoss):
        outbox.worker.run(job)
    checkpoint = outbox.manager.job_dir(job) / "delivery.json"
    if fault == "missing":
        checkpoint.unlink()
    elif fault == "truncated":
        checkpoint.write_text("{", encoding="utf-8")
    else:
        manifest = outbox.manager.read_manifest(job)
        manifest["recipients"][1]["tg_id"] = 503
        outbox.manager.manifest_path(job).write_text(json.dumps(manifest), encoding="utf-8")
    outbox.resume()
    assert outbox.calls == [501]
    assert outbox.manager.read_status()["state"] == "failed"


@pytest.mark.skipif(sys.platform != "linux", reason="production flock semantics require Linux")
def test_exclusive_worker_lock_covers_the_http_call(outbox):
    import fcntl

    job = outbox.enqueue([401])
    send = outbox.post
    lock = outbox.manager.broadcast_dir() / "worker.lock"

    def competing_worker(*args, **kwargs):
        with lock.open("a+") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return send(*args, **kwargs)

    outbox.post = competing_worker
    assert outbox.worker.run(job) == 0
    assert outbox.calls == [401]
    with lock.open("a+") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_stop_during_confirmed_rate_limit_resumes_same_recipient_after_cooldown(outbox):
    job = outbox.enqueue([601, 602])
    real = outbox.post
    def limit(*a, **kw):
        outbox.worker._stop(None, None)
        return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 25}})
    outbox.post = limit
    assert outbox.worker.run(job) == 0
    saved = json.loads((outbox.manager.job_dir(job) / "delivery.json").read_text())
    assert not saved["in_flight"] and saved["retry_at"] > time.time()
    assert outbox.manager.read_status()["state"] == "running"
    waited = []
    outbox.patch.setattr(time, "sleep", waited.append)
    outbox.post = real
    assert outbox.resume() == 0
    assert sum(waited) >= 24 and outbox.calls == [601, 602]
    assert outbox.manager.read_status()["uncertain"] == 0


def test_outage_stops_at_restart_budget_and_keeps_original_counts(outbox):
    outbox.enqueue([603, 604])
    def disconnected(*args, **kwargs):
        raise httpx.ConnectError("unreachable")
    outbox.post = disconnected
    assert [outbox.resume() for _ in range(3)] == [75, 75, 1]
    result = outbox.manager.read_status()
    assert not outbox.manager.broadcast_busy()
    assert result["state"] == "failed"
    assert result["processed"] == result["failed"] == result["uncertain"] == 0


@pytest.mark.parametrize("kind", ["text", "photo", "video", "document"])
def test_bot_saved_file_or_text_resumes_and_edits_only_confirmation(outbox, kind):
    outbox.set_users([701, 702])
    commands, audit = [], []
    outbox.patch.setitem(sys.modules, "user_events", SimpleNamespace(
        safe_record_event=lambda *a, **kw: audit.append(kw["event_type"])))
    job = outbox.manager.start_broadcast(
        actor="admin:77", kind=kind, message="test",
        telegram_file_id="fake-file" if kind != "text" else "",
        admin_chat_id=77, admin_message_id=130,
    )["job_id"]

    def fake(url, *, data, files=None):
        action = url.rsplit("/", 1)[-1]
        commands.append((action, data["chat_id"]))
        if action == "editMessageText":
            assert data["message_id"] == 130 and "/admin" in data["text"]
        elif kind != "text":
            assert not files and data[kind] == "fake-file" and data["caption"] == "test"
        else:
            assert data["text"] == "test"
        if len(commands) == 1:
            outbox.worker._stop(None, None)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    outbox.post = fake
    assert outbox.worker.run(job) == 0
    assert outbox.manager.read_status()["processed"] == 1
    assert outbox.resume() == outbox.resume() == 0
    method = "sendMessage" if kind == "text" else "send" + kind.title()
    assert commands == [(method, 701), (method, 702), ("editMessageText", 77)]
    assert audit == ["broadcast_completed"]


@pytest.mark.parametrize("delay, attempts", [(3601, 1), (70, 4)])
def test_rate_limit_does_not_skip_to_next_chat(outbox, delay, attempts):
    job = outbox.enqueue([701, 702, 703], photo=True)
    sent, original = [], outbox.post

    def limit(url, *, data, files=None):
        target = int(data["chat_id"])
        sent.append(target)
        if target != 702:
            return original(url, data=data, files=files)
        return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": delay}})

    outbox.post = limit
    before = time.time()
    assert outbox.worker.run(job) == 1
    assert sent == [701] + [702] * attempts
    status = outbox.manager.read_status()
    assert status["state"] == "failed" and str(delay) in status["message"]
    assert status["delivered"] == status["processed"] == 1
    assert status["failed"] == status["uncertain"] == 0
    saved = json.loads((outbox.manager.job_dir(job) / "delivery.json").read_text())
    assert not saved["in_flight"] and saved["retry_at"] >= before + delay
    assert not outbox.manager.broadcast_busy()
    assert outbox.resume() == 0
    assert sent == [701] + [702] * attempts
