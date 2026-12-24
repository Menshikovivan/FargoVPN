"""Routing monitor against private fixtures only. No live systemd, files or network."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services import routing_status as routing


LOCAL = 1798102842
LATEST = 1798122243
NIGHT = 1798154100  # 25 December 2026, 04:15 in Yekaterinburg
COMPILED = (b"compiled sites", b"compiled networks")
UNITS = f"""Id=fargo-routing.service
LoadState=loaded
ActiveState=inactive
Result=success
ExecMainExitTimestamp=@1798103010

Id=fargo-routing.timer
LoadState=loaded
ActiveState=active
LastTriggerUSec=@{NIGHT - 86400}
NextElapseUSecRealtime=Fri 2026-12-25 04:15:00 +05
"""


def manifest(stamp=LATEST):
    doc = {"version": 1, "timestamp": str(stamp)}
    for name in ("geosite", "geoip", "profile"):
        digest = hashlib.sha256(name.encode()).hexdigest()
        filename = "profile.json" if name == "profile" else f"{name}-{digest[:32]}.dat"
        doc[name] = {"file": filename, "sha256": digest}
    return doc


@pytest.fixture
def rig(tmp_path, monkeypatch):
    state = tmp_path / "observer"
    state.mkdir()
    copies = (tmp_path / "active", tmp_path / "backup")
    for folder in copies:
        folder.mkdir()
        for name, blob in zip(routing.NAMES, COMPILED):
            (folder / name).write_bytes(blob)
    current = state / "current.json"
    current.write_text(json.dumps({
        "timestamp": LOCAL, "digests": [hashlib.sha256(b).hexdigest() for b in COMPILED],
        "commit": "a" * 40,
    }), encoding="utf-8")
    monkeypatch.setattr(routing, "STATE", state)
    monkeypatch.setattr(routing, "COPIES", copies)
    monkeypatch.setattr(routing, "_cached", {})
    monkeypatch.setattr(routing, "_expires", 0)

    # Model receiver-owned, private regular files even on Windows or non-root CI.
    lstat = Path.lstat
    unsafe = set()

    def info(path):
        raw = lstat(path)
        if path.parent in (*copies, state) and path.is_file():
            return SimpleNamespace(st_uid=0, st_mode=0o100666 if path in unsafe else 0o100600,
                                   st_size=raw.st_size, st_nlink=1)
        return raw

    monkeypatch.setattr(Path, "lstat", info)
    clock = SimpleNamespace(now=LATEST + 90, mono=100)
    monkeypatch.setattr(routing, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: clock.mono,
    ))
    systemctl = Mock(return_value=SimpleNamespace(stdout=UNITS))
    monkeypatch.setattr(routing.subprocess, "run", systemctl)
    connection = Mock()
    response = connection.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(manifest()).encode()
    monkeypatch.setattr(routing.http.client, "HTTPSConnection", connection)
    return SimpleNamespace(clock=clock, current=current, copies=copies, unsafe=unsafe,
                           connection=connection, response=response, systemctl=systemctl)


def test_absent_receiver_never_contacts_external_services(rig):
    rig.current.unlink()
    data = routing.snapshot()
    assert data["state"] == "off" and data["current"] is data["published"] is None
    rig.connection.assert_not_called()
    rig.systemctl.assert_not_called()


def test_ubuntu_timer_comparison_and_cache_isolation(rig):
    data = routing.snapshot()
    assert data["state"] == "waiting"
    assert (data["current"], data["published"]) == (LOCAL, LATEST)
    assert (data["next"], data["last"]) == (NIGHT, 1798103010)
    assert rig.systemctl.call_args.args[0][:2] == ["/usr/bin/systemctl", "show"]
    assert rig.systemctl.call_args.kwargs["env"]["LC_ALL"] == "C"
    assert rig.connection.call_args.args[0] == "raw.githubusercontent.com"
    assert rig.connection.return_value.request.call_args.args[:2] == ("GET", routing.FEED)
    rig.connection.return_value.close.assert_called_once()
    data["state"] = "ok"
    rig.clock.mono += 299
    assert routing.snapshot()["state"] == "waiting"
    assert rig.systemctl.call_count == rig.connection.call_count == 1
    rig.response.read.return_value = json.dumps(manifest(LOCAL)).encode()
    rig.clock.mono += 1
    assert routing.snapshot()["state"] == "ok"
    assert rig.systemctl.call_count == rig.connection.call_count == 2


def test_window_follows_actual_timer_and_accounts_for_a_newer_publication(rig):
    timer = dict(routing.schedule(), trigger=NIGHT, next=NIGHT + 86400)
    assert routing.classify(LOCAL, LATEST, "ok", timer, NIGHT + 1799) == "waiting"
    assert routing.classify(LOCAL, LATEST, "ok", timer, NIGHT + 1800) == "late"
    assert routing.classify(LOCAL, NIGHT + 1, "ok", timer, NIGHT + 7200) == "waiting"
    assert routing.classify(LATEST, LOCAL, "ok", timer, NIGHT + 7200) == "ahead"
    for field in ("trigger", "next"):
        partial = {**timer, field: None}
        assert routing.classify(LOCAL, LATEST, "ok", partial, NIGHT + 7200) == "unknown"


@pytest.mark.parametrize("before,after,state", [
    ("Result=success", "Result=exit-code", "failed"),
    ("ActiveState=inactive", "ActiveState=activating", "running"),
    ("ActiveState=active", "ActiveState=inactive", "disabled"),
    ("Fri 2026-12-25 04:15:00 +05", "n/a", "unknown"),
])
def test_service_status_has_priority_over_version(rig, before, after, state):
    rig.systemctl.return_value.stdout = UNITS.replace(before, after)
    assert routing.snapshot()["state"] == state


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("name", ["geosite_fargo.dat", "geoip_fargo.dat"])
def test_digest_mismatch_on_any_compiled_copy(rig, index, name):
    (rig.copies[index] / name).write_bytes(b"tampered")
    rig.response.read.return_value = json.dumps(manifest(LOCAL)).encode()
    assert routing.snapshot()["state"] == "drift"


@pytest.mark.parametrize("problem", ["malformed", "permission", "missing", "pending"])
def test_untrusted_or_unfinished_local_installation(rig, problem):
    if problem == "malformed":
        rig.current.write_bytes(b"null")
    elif problem == "permission":
        rig.unsafe.add(rig.current)
    elif problem == "missing":
        (rig.copies[1] / "geoip_fargo.dat").unlink()
    else:
        (routing.STATE / "pending.json").write_bytes(b"{}")
    data = routing.snapshot()
    assert data["state"] == ("pending" if problem == "pending" else "corrupt")
    assert data["current"] is None


def test_missing_systemctl_must_not_look_like_a_success(rig):
    rig.systemctl.side_effect = subprocess.TimeoutExpired("observer", 3)
    data = routing.snapshot()
    assert data["state"] == "unknown" and data["published"] == LATEST
    assert data["next"] is data["last"] is None


@pytest.mark.parametrize("failure", ["timeout", "html", "redirect", "too_big", "no_assets",
                                     "boolean", "bad_stamp", "duplicate", "asset_duplicate",
                                     "foreign_path", "mismatched_digest", "invalid_hash", "extra"])
def test_github_errors_and_invalid_manifests_are_never_green(rig, failure):
    doc = manifest(LOCAL)
    if failure == "timeout":
        rig.response.read.side_effect = TimeoutError("PRIVATE")
    elif failure == "redirect":
        rig.response.status = 302
    elif failure == "boolean":
        doc["version"] = True
    elif failure == "bad_stamp":
        doc["timestamp"] = "0000000000"
    elif failure == "no_assets":
        doc = {"version": 1, "timestamp": str(LOCAL)}
    elif failure == "foreign_path":
        doc["profile"]["file"] = "../profile.json"
    elif failure == "mismatched_digest":
        doc["geoip"]["sha256"] = "f" * 64
    elif failure == "invalid_hash":
        doc["geosite"]["sha256"] = "z" * 64
    elif failure == "extra":
        doc["profile"]["extra"] = "PRIVATE"
    raw = json.dumps(doc).encode()
    if failure == "html":
        raw = b"<html>PRIVATE</html>"
    elif failure == "too_big":
        raw += b" " * 8193
    elif failure == "duplicate":
        raw = b'{"version": 2, ' + raw[1:]
    elif failure == "asset_duplicate":
        raw = raw.replace(b'"file":', b'"file": "PRIVATE", "file":', 1)
    rig.response.read.return_value = raw
    data = routing.snapshot()
    assert data["state"] == "unavailable" and data["published"] is None
    assert data["current"] == LOCAL and "PRIVATE" not in repr(data)
    rig.connection.return_value.close.assert_called_once()


def test_short_error_cache_retries_after_one_minute(rig):
    rig.response.status = 503
    assert routing.snapshot()["state"] == "unavailable"
    rig.response.status = 200
    rig.clock.mono += 59
    assert routing.snapshot()["state"] == "unavailable"
    rig.clock.mono += 1
    assert routing.snapshot()["state"] == "waiting"
    assert rig.connection.call_count == 2
