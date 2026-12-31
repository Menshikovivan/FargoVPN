"""A failed release must not replace the installer's last verified FULL."""
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
from types import SimpleNamespace

import pytest


@pytest.fixture
def manager(monkeypatch, tmp_path):
    module = Path(__file__).resolve().parents[1] / "app" / "update_manager.py"
    spec = importlib.util.spec_from_file_location("cache_557", module)
    m = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "config", SimpleNamespace(
        UPDATE_DIR=tmp_path, GITHUB_REPOSITORY_OWNER="qa", GITHUB_REPOSITORY_NAME="test",
    ))
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "github_request", lambda *_a, **_kw: pytest.fail("unexpected network"))
    monkeypatch.setattr(m, "_release_tag_sha", lambda tag: None)
    monkeypatch.setattr(m, "_github_configure_repository", lambda: {})
    return m


def _archive(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as archive:
        for name, content in [("app/VERSION", b"5.5.7"), ("install.sh", body)]:
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    return path


def _legacy(m):
    archive = _archive(m.update_dir() / "published" / "vpn_service_update_5.5.7.tar.gz", b"first")
    m._latest_path().write_text(json.dumps({**m.inspect_archive(archive), "path": str(archive)}), encoding="utf-8")
    return archive


@pytest.mark.parametrize("reason", ["existing-tag", "failed-sync"])
def test_failed_republication_keeps_original_full(manager, monkeypatch, reason):
    m = manager
    original = _legacy(m)
    saved = original.read_bytes(), m._latest_path().read_bytes()
    candidate = _archive(m.update_dir() / "new.tar.gz", b"second")

    def fail_sync(staged, *args, **kwargs):
        assert reason == "failed-sync"
        assert staged != original and staged.read_bytes() == candidate.read_bytes()
        assert m.obtain_update_archive(m.latest_local_update()) == original
        raise m.UpdateError("failed-sync")

    monkeypatch.setattr(m, "_github_main_sync", fail_sync)
    if reason == "existing-tag":
        monkeypatch.setattr(m, "_release_tag_sha", lambda tag: "a" * 40)
    with pytest.raises(m.UpdateError, match="уже существует" if reason == "existing-tag" else reason):
        m._publish_update_locked(candidate)
    assert (original.read_bytes(), m._latest_path().read_bytes()) == saved
    assert m.obtain_update_archive(m.latest_local_update()) == original
    assert not list((original.parent / "objects").glob("*"))


def _commit(m, body, latest=True):
    stage = m.update_dir() / "published" / "objects" / ".pending-test"
    candidate = _archive(stage / "candidate.tar.gz", body)
    meta = m.inspect_archive(candidate)
    m._store_publication(candidate, meta, latest)
    return Path(meta["path"])


def test_failed_pointer_swap_keeps_old_latest_and_removes_new_object(manager, monkeypatch):
    m = manager
    original = _legacy(m)
    replace = Path.replace

    def fail_pointer(path, target):
        if target == m._latest_path():
            staged = json.loads(path.read_text(encoding="utf-8"))
            assert m.sha256_file(Path(staged["path"])) == staged["sha256"]
            assert m.obtain_update_archive(m.latest_local_update()) == original
            raise OSError("pointer failed")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_pointer)
    with pytest.raises(OSError, match="pointer failed"):
        _commit(m, b"second")
    assert m.obtain_update_archive(m.latest_local_update()) == original
    assert not list((original.parent / "objects").glob("*.tar.gz"))


def test_pruning_preserves_latest_legacy_and_active_installer(manager, monkeypatch):
    m = manager
    original = _legacy(m)
    active = _commit(m, b"active")
    monkeypatch.setattr(m, "read_status", lambda: {"state": "installing", "job_id": "job"})
    monkeypatch.setattr(m, "read_job_manifest", lambda job: {"update": {"path": str(active)}})
    published = [_commit(m, str(i).encode()) for i in range(10)]
    assert published[-2].is_file()
    draft = _commit(m, b"draft", latest=False)
    assert m.obtain_update_archive(m.latest_local_update()) == published[-1]
    assert active.is_file() and original.is_file() and draft.is_file()
    assert len(list(active.parent.glob("*.tar.gz"))) <= 5
    assert not published[0].exists()
