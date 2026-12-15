"""Simulated failures at each step between main sync and publication."""
from types import SimpleNamespace
import hashlib
import importlib.util
import sys
import httpx
import pytest


@pytest.fixture
def manager(tmp_path, monkeypatch):
    from pathlib import Path
    from unittest.mock import Mock
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setitem(sys.modules, "config", SimpleNamespace(GITHUB_REPOSITORY_OWNER="qa",
                        GITHUB_REPOSITORY_NAME="test", GITHUB_TARGET_BRANCH="main"))
    spec = importlib.util.spec_from_file_location("draft_test", root/"app"/"update_manager.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for name,value in dict(inspect_archive={"version":"10.0.0"},update_dir=tmp_path,
        _read_changelog_from_archive="test", _release_tag_sha=None, _github_configure_repository={},
        _github_main_sync=dict(synced=True,commit_sha="a"*40,base_sha="b"*40,backup_ref="backup/sample"),
        _prepare_release_tag=True, _verify_release_tag=None, _latest_path=tmp_path/"current.json",
        _github_restore_main="c"*40, _github_delete_ref=None, invalidate_update_cache=None,
        github_headers={}, _verify_published_release={"assets":[]}).items():
        monkeypatch.setattr(m,name,Mock(return_value=value))
    return m


@pytest.mark.parametrize("fault", ["ci", "matrix", "archive", "checksum", "upload", "rollback", "timeout",
                                    "draft-only", "prerelease", "success"])
def test_verify_before_promotion(manager, monkeypatch, tmp_path, fault):
    m = manager
    source = tmp_path / "source.tar.gz"
    source.write_bytes(b"fixture")
    assets, promotions, reads = [], [], []
    m.config.GITHUB_RELEASE_DRAFT = fault == "draft-only"
    m.config.GITHUB_RELEASE_PRERELEASE = fault == "prerelease"
    if fault == "rollback":
        m._github_restore_main.side_effect = m.UpdateError("main changed")
    payload = {}
    def upload(url, params, content, **kwargs):
        assert payload["draft"] and payload["make_latest"] == "false"
        if fault == "upload" and len(assets)==1:
            return httpx.Response(500,json={"message":"broken"})
        a = dict(name=params["name"], id=len(assets)+1, size=len(content), state="uploaded")
        assets.append((a,content))
        return httpx.Response(201,json=a)
    def request(method,path,**kwargs):
        if method=="DELETE":
            return httpx.Response(204)
        if method=="POST":
            payload.update(kwargs["json"],id=42,upload_url="https://github.invalid/upload")
            return httpx.Response(201,json=payload)
        if method=="PATCH":
            assert len(reads)==4 and payload["draft"]
            promotions.append(kwargs["json"])
            if fault=="timeout":
                raise m.UpdateError("connection lost")
            payload.update(kwargs["json"])
            return httpx.Response(200,json=payload)
        if "/releases/tags/" in path:
            return httpx.Response(404)
        if "/workflows/" in path:
            run = dict(id=102, event="push", head_sha="a"*40, head_branch="main", run_attempt=1,
                       status="completed", conclusion="failure" if fault in {"ci","rollback"} else "success")
            return httpx.Response(200,json={"workflow_runs":[dict(run,head_sha="b"*40, conclusion="success"),run]})
        if path.endswith("/jobs"):
            return httpx.Response(200,json={"jobs":[dict(name=f"quality (3.{n})",
                conclusion="skipped" if n==12 and fault=="matrix" else "success") for n in range(10,14)]})
        if "/releases/assets/" in path:
            index = int(path.rsplit("/",1)[1])
            reads.append(index)
            bad = index == {"archive":2,"checksum":4}.get(fault)
            return httpx.Response(200, content=b"changed" if bad else assets[index-1][1])
        return httpx.Response(200,json=dict(payload,assets=[a for a,_ in assets]))
    monkeypatch.setattr(m,"github_request",request)
    monkeypatch.setattr(m.httpx,"post",upload)
    if fault in {"success","prerelease","draft-only"}:
        m._publish_update_locked(source)
        assert len(reads) == 4
        assert promotions == ([] if fault=="draft-only" else
                              [{"draft":False,"make_latest":"true" if fault=="success" else "false"}])
        assert (tmp_path/"current.json").exists() == (fault=="success")
        m._github_delete_ref.assert_called_once_with("backup/sample")
    else:
        with pytest.raises(m.UpdateError) as failure:
            m._publish_update_locked(source)
        assert bool(promotions) == (fault=="timeout")
        assert not (tmp_path/"current.json").exists()
        if fault in {"rollback","timeout"}:
            m._github_delete_ref.assert_not_called()
            assert "backup/sample" in str(failure.value) and "b"*40 in str(failure.value)
        else:
            m._github_restore_main.assert_called_once()
            m._github_delete_ref.assert_called_once_with("backup/sample")
