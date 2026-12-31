"""Offline publisher regression checks for GitHub timeouts and uncertain writes."""
import hashlib
from unittest.mock import Mock

import httpx
import pytest

import test_draft_gate_5316

draft_manager = test_draft_gate_5316.manager


@pytest.fixture
def publisher(draft_manager, monkeypatch):
    draft_manager.config.GITHUB_API_TOKEN = "qa"
    monkeypatch.setattr(draft_manager, "time", Mock())
    return draft_manager


def response(payload, status=200):
    return httpx.Response(status, json=payload)


@pytest.mark.parametrize("code,msg,retried", [
    (502, "gateway", True), (503, "unavailable", True), (500, "upstream", True),
    (422, "Sorry, your request timed out. It's likely that your input was too large.", True),
    (422, "Validation failed", False), (401, "credentials", False), (403, "permission", False),
    (429, "rate limit", False),
])
def test_retry_only_transient_tree_failure(publisher, monkeypatch, code, msg, retried):
    m = publisher
    request = Mock(side_effect=[response({"message": msg}, code), response({"sha": "a"*40}, 201)])
    monkeypatch.setattr(m, "github_request", request)
    result = m._github_repeatable("POST", "/git/trees", json={"tree": []})
    assert result.status_code == (201 if retried else code)
    assert request.call_count == 1 + retried
    assert request.call_args_list[0] == request.call_args_list[-1]
    assert m.time.sleep.call_count == int(retried)


def test_timeout_bounded_and_no_replay_of_writes(publisher, monkeypatch):
    m = publisher
    request = Mock(side_effect=httpx.ReadTimeout("timeout"))
    monkeypatch.setattr(m.httpx, "request", request)
    with pytest.raises(m.UpdateError):
        m._github_repeatable("POST", "/git/trees", json={"tree": []})
    for method, path in [("POST", "/releases"), ("PATCH", "/git/refs/heads/main"), ("DELETE", "/git/refs/tags/v1")]:
        with pytest.raises(ValueError):
            m._github_repeatable(method, path)
    assert request.call_count == 3 and m.time.sleep.call_count == 2


@pytest.mark.parametrize("fault", ["success", "kept-stale", "missing-route", "wrong-sha", "moved"])
def test_incremental_tree(publisher, monkeypatch, fault):
    m = publisher
    def obj(value, mode="100644"):
        return ("blob", mode, hashlib.sha1(f"blob {len(value)}\0".encode()+value).hexdigest())
    files = {f"app/{i}.txt": b"unchanged" for i in range(60)}
    before = {name: obj(value) for name, value in files.items()}
    protected = ("routing/custom.dat", ".github/workflows/sync-fargovpn-routing.yml", *m._ROUTING_GUARD_FILES)
    before.update({name: obj(b"protected") for name in protected})
    before.update({"stale": obj(b"old"), "relocated.bin": obj(b"reuse"), "run.sh": obj(b"unchanged")})
    files.update({"renamed.bin": b"reuse", "run.sh": b"unchanged", "app/7.txt": b"new", "copy": b"new"})
    files.update({name: b"ignored" for name in protected})
    delta = {"renamed.bin", "run.sh", "app/7.txt", "copy", "stale", "relocated.bin"}
    candidate = before.copy()
    base, tree, commit = "a"*40, "b"*40, "c"*40
    calls = []

    def request(method, path, **kw):
        calls.append((method, path))
        data = kw.get("json", {})
        if method == "GET" and path.endswith("/git/ref/heads/main"):
            moved = fault == "moved" and len(calls) > 1
            return response({"object": {"sha": "f"*40 if moved else base}})
        if method == "POST" and path.endswith("/git/blobs"):
            return response({"sha": obj(b"new")[-1]}, 201)
        if method == "POST" and path.endswith("/git/trees"):
            assert data["base_tree"] == tree
            assert len(data["tree"]) == len(delta)
            assert {e["path"] for e in data["tree"]} == delta
            for entry in data["tree"]:
                key = entry["path"]
                if entry["sha"] is None:
                    assert key in ("stale", "relocated.bin")
                    if fault != "kept-stale":
                        del candidate[key]
                else:
                    candidate[key] = entry["type"], entry["mode"], entry["sha"]
            if fault == "missing-route":
                del candidate[protected[0]]
            if fault == "wrong-sha":
                candidate["app/7.txt"] = obj(b"other")
            return response({"sha": "d"*40}, 201)
        if method == "POST" and path.endswith("/git/commits"):
            assert data["tree"] == "d"*40 and data["parents"] == [base]
            return response({"sha": commit}, 201)
        if method == "PATCH" and path.endswith("/git/refs/heads/main"):
            assert data == {"sha": commit, "force": False}
            return response({"object": {"sha": commit}})
        pytest.fail(f"unexpected {method} {path}")

    monkeypatch.setattr(m, "github_request", request)
    monkeypatch.setattr(m, "github_main_sync_enabled", lambda: True)
    monkeypatch.setattr(m, "_github_commit_tree_sha", lambda *a: tree)
    monkeypatch.setattr(m, "_github_tree_files", lambda *a: before)
    monkeypatch.setattr(m, "_github_create_backup_ref", lambda *a: "backup")
    monkeypatch.setattr(m, "_github_main_tree_state", lambda *a: candidate)
    guard = Mock()
    monkeypatch.setattr(m, "_wait_for_routing_check", guard)
    if fault == "success":
        result = m._github_main_sync_public_files(files, "1.0")
        assert result["stale_count"] == 2
        assert candidate["run.sh"][1] == "100755"
        assert all(candidate[p] == before[p] for p in protected)
        assert candidate["renamed.bin"] == before["relocated.bin"]
    else:
        with pytest.raises(m.UpdateError):
            m._github_main_sync_public_files(files, "1.0")
    assert sum(path.endswith("/git/blobs") for _, path in calls) == 1
    assert sum(method == "PATCH" for method, _ in calls) == (fault == "success")
    assert guard.call_count == (fault in ("success", "moved"))



@pytest.mark.parametrize("fault", ["recovered", "later-page", "foreign", "other-target", "public", "multiple",
                                    "absent", "unreadable", "timeout", "lost-upload", "changed-before-cleanup",
                                    "bad-201"])
def test_disambiguate_draft(publisher, monkeypatch, tmp_path, fault):
    m = publisher
    source = tmp_path / "asset.tar.gz"
    source.write_bytes(b"fixture")
    item = {}
    sent = {}
    calls = []

    def upload(url, params, content, **kw):
        name = params["name"]
        assert name not in sent
        sent[name] = content
        entry = dict(state="uploaded", size=len(content), id=len(sent), name=name)
        item["assets"].append(entry)
        if fault == "lost-upload" and len(sent) == 1:
            raise httpx.ReadTimeout("gateway")
        if fault == "changed-before-cleanup":
            item["draft"] = False
            return response({}, 400)
        return response(entry, 201)

    def request(method, path, **kw):
        calls.append((method, path))
        if "/releases/tags/" in path:
            return response({}, 404)
        if method == "POST":
            assert path.endswith("/releases")
            item.update(kw["json"], id=76, assets=[], upload_url="https://github.invalid/upload")
            assert "fargovpn-publish-" in item["body"] and "fargovpn-publish-" not in m._release_body(item)
            if fault == "timeout":
                raise m.UpdateError("timeout") from httpx.ReadTimeout("gateway")
            if fault == "bad-201":
                return httpx.Response(201, content=b"{")
            return response({}, 500)
        if method == "GET" and path.endswith("/releases"):
            if fault == "unreadable":
                return response({}, 503)
            if fault in {"absent", "bad-201"}:
                return response([])
            if fault == "later-page" and kw["params"]["page"] == 1:
                return response([{"tag_name": f"v{i}"} for i in range(100)])
            if fault == "multiple":
                return response([item, dict(item, id=77)])
            if fault == "public":
                return response([dict(item, draft=False)])
            if fault == "other-target":
                return response([dict(item, target_commitish="e"*40)])
            if fault == "foreign":
                return response([dict(item, body="another draft")])
            return response([item])
        if path.endswith("/releases/76") and method == "PATCH":
            assert item["draft"] is True and len(sent) == 4
            item.update(kw["json"])
            return response(item)
        if path.endswith(("/releases/76", "/releases/latest")) and method == "GET":
            return response(item)
        if "/releases/assets/" in path and method == "GET":
            return httpx.Response(200, content=list(sent.values())[int(path.rsplit("/", 1)[1])-1])
        pytest.fail(f"unexpected {method} {path}")

    monkeypatch.setattr(m, "github_request", request)
    monkeypatch.setattr(m.httpx, "post", upload)
    if fault in {"recovered", "later-page", "timeout", "lost-upload"}:
        meta = m._publish_update_locked(source)
        assert meta["github_release_id"] == 76 and item["draft"] is False
        assert len(sent) == 4 and len([1 for _, p in calls if "/releases/assets/" in p]) == 4
        m._github_delete_ref.assert_called_once()
    else:
        with pytest.raises(m.UpdateError) as err:
            m._publish_update_locked(source)
        if fault == "absent":
            m._github_restore_main.assert_called_once_with("b"*40, "a"*40)
            assert len([1 for op, p in calls if op == "GET" and p.endswith("/releases")]) == 2
        else:
            assert "backup/sample" in str(err.value)
            m._github_restore_main.assert_not_called()
            m._github_delete_ref.assert_not_called()
    assert sum(op == "POST" for op, _ in calls) == 1
    assert not any(op == "DELETE" for op, _ in calls)


@pytest.mark.parametrize("status", [409, 422])
def test_concurrent_release_after_tag_creation_keeps_refs(publisher, monkeypatch, tmp_path, status):
    m = publisher
    src = tmp_path / "asset.tar.gz"
    src.write_bytes(b"fixture")
    tag_sha = None
    created = []

    def create_tag(tag, commit):
        nonlocal tag_sha
        assert tag_sha is None and commit == "a"*40
        tag_sha = commit
        return True

    def request(method, path, **kw):
        if method == "GET" and "/releases/tags/" in path:
            assert tag_sha == "a"*40
            return response({}, 404)
        if method == "POST" and path.endswith("/releases"):
            created.append(kw["json"]["tag_name"])
            assert tag_sha == kw["json"]["target_commitish"]
            return response({"errors": [{"field": "tag_name", "code": "already_exists"}]} if status == 422 else {}, status)
        pytest.fail(f"unexpected {method} {path}")

    monkeypatch.setattr(m, "_prepare_release_tag", create_tag)
    monkeypatch.setattr(m, "_release_tag_sha", lambda tag: tag_sha)
    monkeypatch.setattr(m, "github_request", request)
    with pytest.raises(m.UpdateError, match="backup/sample") as err:
        m._publish_update_locked(src)
    assert isinstance(err.value.__cause__, m._ReleaseUncertain)
    assert created == ["v10.0.0"]
    m._github_restore_main.assert_not_called()
    m._github_delete_ref.assert_not_called()


@pytest.mark.parametrize("outcome", ["lost", "missing", "foreign", "failed-read"])
def test_ambiguous_tag_stops_rollback(publisher, monkeypatch, tmp_path, outcome):
    m = publisher
    source = tmp_path / "asset.tar.gz"
    source.write_bytes(b"fixture")
    request = Mock(side_effect=m.UpdateError("timeout") if outcome == "lost" else [response({}, 502)])
    after = {"lost": "a"*40, "missing": None, "foreign": "c"*40, "failed-read": m.UpdateError("unknown")}
    read = Mock(side_effect=[None, after[outcome]])
    monkeypatch.setattr(m, "_prepare_release_tag", m._post_release_tag)
    monkeypatch.setattr(m, "_release_tag_sha", read)
    monkeypatch.setattr(m, "github_request", request)
    with pytest.raises(m.UpdateError, match="backup/sample") as err:
        m._publish_update_locked(source)
    assert isinstance(err.value.__cause__, m._ReleaseUncertain)
    assert read.call_count == 2
    request.assert_called_once_with("POST", "/repos/qa/test/git/refs", json={"ref": "refs/tags/v10.0.0", "sha": "a"*40})
    m._github_restore_main.assert_not_called()
    m._github_delete_ref.assert_not_called()
