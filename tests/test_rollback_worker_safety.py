"""Independent of systemd, curl, a real environment and PostgreSQL."""
import importlib.util
import io
import os
from pathlib import Path
import sys
import tarfile
from types import SimpleNamespace

import pytest


APP = Path(__file__).resolve().parents[1] / "app"
BOT = "vpn-service-bot.service"
WEB = "vpn-service-web.service"
SOCKET = "vpn-service-web.socket"
TIMER = "vpn-service-backup.timer"
UPDATE = "vpn-service-update@.service"
BROADCAST = "vpn-service-broadcast@.service"


def archive(path, files):
    with tarfile.open(path, "w:gz") as handle:
        for name, body in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(body)
            handle.addfile(member, io.BytesIO(body))


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    target = tmp_path / "app"
    units = tmp_path / "units"
    units.mkdir()
    venv = target / ".venv/bin/python"
    venv.parent.mkdir(parents=True)
    venv.write_bytes(b"working")
    venv.chmod(0o750)
    (target / "VERSION").write_text("5.3.16")
    (target / "config.py").write_text("# original")
    (target / "main.py").write_text("# original")
    backup = tmp_path / "pre_update_1.tar.gz"
    side = tmp_path / "pre_update_1.systemd.tar.gz"
    archive(backup, {"app/main.py": b"# previous", "app/config.py": b"# previous",
                     "app/VERSION": b"5.3.15", "app/.venv/bin/python": b"unusable"})
    original = {name: b"original" for name in (BOT, WEB, TIMER, UPDATE, BROADCAST)}
    original[SOCKET] = b"[Socket]\nListenStream=/run/original.sock\n"
    for name, body in original.items():
        (units / name).write_bytes(body)
    incoming = {name: b"previous" for name in original}
    incoming[SOCKET] = b"[Socket]\nListenStream=/run/previous.sock\n"
    archive(side, incoming)
    reports, calls = [], []
    def version():
        return (target / "VERSION").read_text()
    manager = SimpleNamespace(
        APP_DIR=target, _preupdate_archive_root=lambda _: "app", _preupdate_systemd_path=lambda _: side,
        current_version=version, write_status=lambda state, **kw: reports.append(dict(state=state, **kw)),
        read_status=lambda: reports[-1],
    )
    monkeypatch.setitem(sys.modules, "update_manager", manager)
    monkeypatch.setitem(sys.modules, "maintenance_lock", SimpleNamespace(MaintenanceBusyError=RuntimeError, maintenance_lock=None))
    spec = importlib.util.spec_from_file_location("rollback_worker_test", APP / "rollback_worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    worker.SYSTEMD = units
    worker.HEALTH_ATTEMPTS = 1
    state = SimpleNamespace(calls=calls, reports=reports, target=target, units=units, side=side,
                            original=original, incoming=incoming, worker=worker, failure=None, venv=venv,
                            run=lambda: worker._run_locked("job", backup))

    def fake_run(args, **kwargs):
        calls.append(tuple(args))
        assert args[0] in {"systemctl", "curl"}
        rc, output = 0, b""
        if args[1] == "list-units" and state.failure == "broadcast":
            output = b"vpn-service-broadcast@1.service loaded active running"
        elif args[0] == "curl":
            assert args[-1] == "http://localhost/health"
            assert args[args.index("--unix-socket") + 1] == ("/run/previous.sock" if version() == "5.3.15" else "/run/original.sock")
            output = b"OK Fixture v" + version().encode()
            if version() == "5.3.15":
                if state.failure == "version":
                    output = b"OK Fixture v5.3.16"
                elif state.failure == "unavailable":
                    rc = 7
        elif version() == "5.3.15" and state.failure == (args[1], args[-1]):
            rc = 1
        elif state.failure == "permanent" and args[1:] == ["restart", BOT]:
            rc = 1
        return SimpleNamespace(returncode=rc, stdout=output)
    worker.subprocess = SimpleNamespace(run=fake_run, PIPE=-1, DEVNULL=-3)
    return state


def assert_intact(f):
    assert f.venv.read_bytes() == b"working"
    assert (f.target / "main.py").read_text() == "# original"
    assert (f.target / "config.py").read_text() == "# original"
    assert {p.name: p.read_bytes() for p in f.units.iterdir()} == f.original
    assert f.reports[-1]["state"] == "failed"
    assert not any(row["state"] == "completed" for row in f.reports)


def test_full_snapshot_including_socket_and_templates(fixture):
    f = fixture
    assert f.run() == 0
    assert f.reports[-1]["state"] == "completed"
    assert f.venv.read_bytes() == b"working"
    assert (f.target / "main.py").read_text() == "# previous"
    assert {p.name: p.read_bytes() for p in f.units.iterdir()} == f.incoming
    assert f.calls.index(("systemctl", "stop", SOCKET)) < f.calls.index(("systemctl", "stop", WEB))
    assert f.calls.index(("systemctl", "restart", SOCKET)) < f.calls.index(("systemctl", "restart", WEB))
    for unit in BOT, SOCKET, WEB, TIMER:
        assert ("systemctl", "is-active", "--quiet", unit) in f.calls
    assert any(call[0] == "curl" for call in f.calls)


@pytest.mark.parametrize("defect", ["unknown", "no-socket", "bad-address", "no-bot"])
def test_invalid_snapshot_rejected_before_stopping(fixture, defect):
    f = fixture
    if defect == "unknown":
        f.incoming["unknown.service"] = b"unexpected"
    elif defect == "no-socket":
        del f.incoming[SOCKET]
    elif defect == "bad-address":
        f.incoming[SOCKET] = b"ListenStream=9000"
    else:
        del f.incoming[BOT]
    archive(f.side, f.incoming)
    assert f.run() == 1
    assert not f.calls
    assert_intact(f)


@pytest.mark.parametrize("failure", [
    ("restart", BOT), ("restart", WEB), ("restart", SOCKET), ("restart", TIMER),
    ("is-active", BOT), ("is-active", WEB), ("is-active", SOCKET), ("enable", TIMER),
    "version", "unavailable",
])
def test_failure_restores_original_services_and_runtime(fixture, failure):
    f = fixture
    f.failure = failure
    inode = f.venv.stat().st_ino
    assert f.run() == 1
    assert_intact(f)
    assert f.venv.stat().st_ino == inode
    assert "возвращена и проверена" in f.reports[-1]["error"]
    assert any(call[0] == "curl" and "/run/original.sock" in call for call in f.calls)
    assert ("systemctl", "is-active", "--quiet", BOT) in f.calls


def test_second_failure_requires_manual_check(fixture):
    f = fixture
    f.failure = "permanent"
    assert f.run() == 1
    assert_intact(f)
    assert "требует проверки" in f.reports[-1]["error"]


def test_active_broadcast_blocks_rollback_before_stop(fixture):
    f = fixture
    f.failure = "broadcast"
    assert f.run() == 1
    assert_intact(f)
    assert all(call[1] == "list-units" for call in f.calls)
    assert "рассылок" in f.reports[-1]["error"]


def test_bot_only(fixture):
    f = fixture
    for name in (SOCKET, WEB):
        del f.incoming[name]
        (f.units / name).unlink()
    archive(f.side, f.incoming)
    assert f.run() == 0
    assert not any(call[0] == "curl" or WEB in call or SOCKET in call for call in f.calls)


def test_old_backup_without_sidecar(fixture):
    f = fixture
    f.side.unlink()
    # Existing units and socket remain in place.
    (f.units / SOCKET).write_bytes(f.incoming[SOCKET])
    assert f.run() == 0
    assert (f.units / UPDATE).read_bytes() == f.original[UPDATE]
    assert (f.units / BROADCAST).read_bytes() == f.original[BROADCAST]


def test_full_installation_before_bot_setup(fixture):
    f = fixture
    archive(f.side.with_name("pre_update_1.tar.gz"), {
        "app/main.py": b"# previous", "app/config.py": b"BOT_TOKEN = ''\n", "app/VERSION": b"5.3.15",
    })
    f.failure = ("restart", BOT)
    assert f.run() == 0
    assert ("systemctl", "restart", BOT) not in f.calls
    assert ("systemctl", "is-active", "--quiet", WEB) in f.calls
    assert any(call[0] == "curl" for call in f.calls)


@pytest.mark.parametrize("fail", [False, True])
def test_full_to_bot_only_removes_activation_or_restores_services(fixture, fail):
    f = fixture
    guard = "vpn-service-nginx-guard.service"
    f.original[guard] = b"original guard"
    (f.units / guard).write_bytes(f.original[guard])
    for name in (SOCKET, WEB, UPDATE, BROADCAST):
        del f.incoming[name]
    archive(f.side, f.incoming)
    if fail:
        f.failure = ("restart", BOT)
    assert f.run() == int(fail)
    for name in (SOCKET, WEB, guard):
        assert ("systemctl", "disable", name) in f.calls
        assert (f.units / name).exists() == fail
    if fail:
        assert_intact(f)
        assert ("systemctl", "restart", guard) in f.calls
    for template in (UPDATE, BROADCAST):
        assert (f.units / template).read_bytes() == f.original[template]


def test_legacy_prefix_does_not_leave_duplicate_services(fixture):
    f = fixture
    names = {name.replace("vpn-service-", "fargovpn-"): data for name, data in
             f.incoming.items() if name not in (UPDATE, BROADCAST)}
    archive(f.side, names)
    assert f.run() == 0
    for name in (BOT, WEB, SOCKET, TIMER):
        assert ("systemctl", "disable", name) in f.calls and not (f.units / name).exists()
        assert ("systemctl", "restart", name.replace("vpn-service-", "fargovpn-")) in f.calls


def test_two_rollbacks_keep_newer_backups_outside_new_tree(fixture):
    f = fixture
    marker = b"FAKE_LOCAL_ONLY"
    names = (".env", "data/example.db", "backups/recent.tar.gz", "backup/another.tar.gz", "events.log")
    saved = []
    for number in (1, 2):
        for name in names:
            path = f.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(marker + bytes([number]))
        assert f.run() == 0
        prior = Path(f.reports[-1]["preserved_installation"])
        assert prior.is_dir() and prior.parent.parent == f.target.parent
        assert prior not in saved and not any(prior.glob(".vpn-rollback-*"))
        assert str(prior) in f.reports[-1]["message"]
        if os.name == "posix":
            assert prior.parent.stat().st_mode & 0o777 == 0o700
        saved.append(prior)
    assert ".env" not in repr(f.reports) and marker.decode() not in repr(f.reports)
    for number, prior in enumerate(saved, 1):
        for name in names:
            assert (prior / name).read_bytes() == marker + bytes([number])
