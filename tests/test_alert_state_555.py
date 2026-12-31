"""Storage boundaries and failures must never silently discard pending alerts."""

import errno
import json
import os

import pytest

from services import alert_state as state


def snapshot(size):
    value = {"active": ["CPU"], "payload": ""}
    value["payload"] = "x" * (size - len(json.dumps(value, separators=(",", ":"))))
    return value


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_read_old_and_new_at_legacy_limit(tmp_path, delta):
    dest = tmp_path / "alerts.json"
    n = 2**20 + delta
    data = snapshot(n)
    dest.write_bytes(json.dumps(data, separators=(",", ":")).encode())
    dest.chmod(0o600)
    assert state.load(dest) == data
    state.save(dest, data)
    assert dest.stat().st_size == n
    assert state.load(dest) == data


def test_new_limit_counts_utf8_bytes_and_preserves_previous(tmp_path, monkeypatch):
    dest = tmp_path / "private" / "active.json"
    monkeypatch.setattr(state, "MAX_BYTES", 128)
    old = snapshot(128)
    state.save(dest, old)
    assert state.load(dest) == old
    if os.name == "posix":
        assert not dest.stat().st_mode & 0o077
    enlarged = dict(old, payload=old["payload"][:-1] + "я")
    with pytest.raises(OSError) as exc:
        state.save(dest, enlarged)
    assert exc.value.errno == errno.EFBIG
    assert state.load(dest) == old
    dest.write_bytes(json.dumps(enlarged, ensure_ascii=False, separators=(",", ":")).encode())
    with pytest.raises(OSError) as exc:
        state.load(dest)
    assert exc.value.errno == errno.EFBIG


@pytest.mark.parametrize("call", ["fsync", "replace"])
def test_failed_staging_is_atomic(tmp_path, monkeypatch, call):
    dest = tmp_path / "active.json"
    old = {"active": ["CPU"], "pending": {"CPU": [1, 1, 1, True]}}
    state.save(dest, old)

    def fail(*args):
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(state.os, call, fail)
        with pytest.raises(OSError):
            state.save(dest, {"active": []})
    assert list(tmp_path.iterdir()) == [dest]
    assert state.load(dest) == old


def test_refuse_unsafe_state(tmp_path):
    path = tmp_path / "active.json"
    with pytest.raises(FileNotFoundError):
        state.load(path)
    state.save(path, {"active": ["CPU"]})
    shadow = tmp_path / "other.json"
    os.link(path, shadow)
    with pytest.raises(PermissionError):
        state.load(path)
    with pytest.raises(PermissionError):
        state.save(path, {"active": []})
    shadow.unlink()
    if os.name == "posix":
        shadow.symlink_to(path)
        with pytest.raises(PermissionError):
            state.load(shadow)
        path.chmod(0o666)
        with pytest.raises(PermissionError):
            state.load(path)
