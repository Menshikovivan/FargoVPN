"""Offline panel-release contract. Run explicitly with pytest tests/panel_release_guard.py."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from html.parser import HTMLParser
import importlib.util
import io
import json
import logging
from pathlib import Path
import subprocess
import sys
import tarfile
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
import pytest


ROOT = Path(__file__).resolve().parents[1]
MAIN = "refs/heads/main"
GENERATOR = "routing/sync.mjs"
ROUTING_ACTION = ".github/workflows/sync-fargovpn-routing.yml"
GUARD_ACTION = ".github/workflows/panel-routing-guard.yml"
GUARD_TEST = "tests/panel_release_guard.py"
PROFILE = "routing/public/profile.json"
RETIRED = "routing/public/deleted.json"
APP_FILE = "app/app.py"
PROTECTED = (GENERATOR, ROUTING_ACTION, GUARD_ACTION, GUARD_TEST, PROFILE, "routing/remote-only.txt")


class GitHub:
    """Only transport is simulated. Git checksums, modes, parents and refs are real."""

    def __init__(self, path, scenario):
        self.path = path
        self.scenario = scenario
        self.events = []
        self.release = None
        self.assets = {}
        self.candidate = None
        self.concurrent = None
        path.mkdir()
        self.git("init", "--bare", "--quiet")
        self.git("config", "user.name", "CI fixture")
        self.git("config", "user.email", "ci@example.invalid")
        entries = {
            name: self.entry(name, ("upstream " + name).encode(), "100755" if name == GENERATOR else "100644")
            for name in (*PROTECTED, APP_FILE)
        }
        self.base = self.git("commit-tree", self.tree(entries.values()), "-m", "fixture")
        self.git("update-ref", MAIN, self.base)

    def git(self, *args, data=None, check=True):
        cmd = ["git", "-C", str(self.path), *args]
        result = subprocess.run(cmd, input=data, capture_output=True, check=check)
        return result.stdout.decode().strip()

    def entry(self, name, data, mode="100644"):
        sha = self.git("hash-object", "-w", "--stdin", data=data)
        return {"path": name, "mode": mode, "type": "blob", "sha": sha}

    def tree(self, entries):
        self.git("read-tree", "--empty")
        lines = [f"{e['mode']} {e['type']} {e['sha']}\t{e['path']}\n" for e in entries]
        self.git("update-index", "--index-info", data="".join(lines).encode())
        return self.git("write-tree")

    def entries(self, ref):
        result = {}
        for line in self.git("ls-tree", "-r", ref).splitlines():
            obj, path = line.split("\t")
            mode, kind, sha = obj.split()
            result[path] = {"path": path, "mode": mode, "type": kind, "sha": sha}
        return result

    def resolve(self, ref):
        return self.git("rev-parse", "--verify", "--quiet", ref, check=False)

    def advance(self, filename):
        parent = self.resolve(MAIN)
        entries = self.entries(parent)
        entries[filename] = self.entry(filename, b"concurrent edit")
        self.concurrent = self.git("commit-tree", self.tree(entries.values()), "-p", parent, "-m", "concurrent edit")
        self.git("update-ref", MAIN, self.concurrent, parent)

    def handle(self, request):
        assert request.url.host == "github.invalid", request.url
        method = request.method
        path = request.url.path.removeprefix("/repos/qa/fargovpn")
        ok = lambda payload, status=200: httpx.Response(status, json=payload)
        if path == "/upload" and method == "POST":
            name = request.url.params["name"]
            self.assets[name] = request.content
            asset = {"name": name, "size": len(request.content), "state": "uploaded",
                     "digest": "sha256:" + hashlib.sha256(request.content).hexdigest()}
            self.release["assets"].append(asset)
            return ok(asset, 201)
        data = json.loads(request.content) if request.content else {}
        if method == "GET" and path == "/user":
            return ok({"login": "qa"})
        if path in ("", "/topics"):
            return ok({"default_branch": "main", "permissions": {"push": True}})
        if path.startswith("/git/ref/") and method == "GET":
            ref = "refs/" + path.removeprefix("/git/ref/")
            if self.scenario == "foreign-tag" and ref.startswith("refs/tags/") and self.candidate == self.resolve(MAIN):
                if not self.resolve(ref):
                    self.git("update-ref", ref, self.base, "0" * 40)
            sha = self.resolve(ref)
            return ok({"object": {"sha": sha, "type": "commit"}}, 200 if sha else 404)
        if path == "/git/refs" and method == "POST":
            ref, sha = data["ref"], data["sha"]
            self.events.append(("create", ref, sha))
            self.git("update-ref", ref, sha, "0" * 40)
            return ok({"ref": ref, "object": {"sha": sha}}, 201)
        if path.startswith("/git/refs/"):
            ref = path.removeprefix("/git/")
            if method == "DELETE":
                self.git("update-ref", "-d", ref)
                return httpx.Response(204)
            assert method == "PATCH" and data["force"] is False
            sha, old = data["sha"], self.resolve(ref)
            self.events.append(("push", ref, sha))
            assert self.git("merge-base", old, sha) == old
            self.git("update-ref", ref, sha, old)
            return ok({"object": {"sha": sha}})
        if path == "/git/blobs":
            return ok({"sha": self.git("hash-object", "-w", "--stdin", data=base64.b64decode(data["content"]))}, 201)
        if path == "/git/trees":
            return ok({"sha": self.tree(data["tree"])}, 201)
        if path.startswith("/git/trees/"):
            return ok({"tree": list(self.entries(path.rsplit("/", 1)[1]).values()), "truncated": False})
        if path == "/git/commits":
            parents = [arg for parent in data["parents"] for arg in ("-p", parent)]
            sha = self.git("commit-tree", data["tree"], *parents, "-m", data["message"])
            return ok({"sha": sha}, 201)
        if path.startswith("/git/commits/"):
            sha = path.rsplit("/", 1)[1]
            return ok({"sha": sha, "tree": {"sha": self.resolve(sha + "^{tree}")}})
        if path == "/actions/workflows/panel-routing-guard.yml/runs":
            params = request.url.params
            branch = params["branch"]
            sha = params["head_sha"]
            assert branch.startswith("release-check/") and params["event"] == "push"
            assert self.resolve("refs/heads/" + branch) == sha
            assert self.resolve(sha + "^1") == self.base
            assert self.resolve(sha + "^{tree}") == self.resolve(self.base + "^{tree}")
            self.candidate = self.resolve(sha + "^2")
            assert self.candidate and self.resolve(self.candidate + "^") == self.base
            self.check_sha = sha
            conclusion = "failure" if self.scenario == "ci-failure" else "success"
            self.events.append(("run", conclusion, sha))
            return ok({"workflow_runs": [{"id": 17, "run_attempt": 2, "event": "push", "head_sha": sha,
                                          "head_branch": branch, "status": "completed", "conclusion": conclusion}]})
        if path == "/actions/runs/17/attempts/2/jobs":
            conclusion = "skipped" if self.scenario == "job-skipped" else "success"
            self.events.append(("job", conclusion, self.check_sha))
            return ok({"jobs": [{"name": "Verify panel routing preservation", "conclusion": conclusion}]})
        if path.startswith("/compare/"):
            base, head = path.split("/compare/")[1].split("...")
            ancestor = self.git("merge-base", base, head)
            return ok({"status": "ahead" if ancestor == base else "diverged", "merge_base_commit": {"sha": ancestor}})
        if path.startswith("/releases/tags/"):
            return ok(self.release or {}, 200 if self.release else 404)
        if method == "POST" and path == "/releases":
            self.events.append(("release", data["tag_name"], data["target_commitish"]))
            self.release = {**data, "id": 23, "upload_url": "https://github.invalid/upload", "assets": []}
            return ok(self.release, 201)
        if path == "/releases/23" and method == "DELETE":
            self.release = None
            self.assets.clear()
            return httpx.Response(204)
        if path == "/releases/23" and method == "GET":
            if self.scenario in ("routing-race", "app-race") and self.concurrent is None:
                self.advance(PROFILE if self.scenario == "routing-race" else APP_FILE)
            return ok(self.release)
        raise AssertionError(f"Unexpected offline API request: {method} {path}")


class PublishForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.action = self.field = None

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "form" and attrs.get("id") == "publish-update-form":
            assert attrs["method"].lower() == "post" and attrs["enctype"] == "multipart/form-data"
            self.active = True
            self.action = attrs["action"]
        if self.active and tag == "input" and attrs.get("type") == "file":
            self.field = attrs["name"]

    def handle_endtag(self, tag):
        if tag == "form":
            self.active = False


@pytest.fixture(scope="module")
def web():
    spec = importlib.util.spec_from_file_location("config", ROOT / "app" / "config.example.py")
    cfg = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "config", cfg)
        spec.loader.exec_module(cfg)
        cfg.WEB_PUBLIC_PREFIX = cfg.BOT_TOKEN = cfg.MASTER_API_TOKEN = ""
        cfg.DATABASE_URL = ""
        mp.delenv("DATABASE_URL", raising=False)
        mp.delenv("FARGOVPN_DATABASE_URL", raising=False)
        cfg.WEB_SECRET_KEY = "local-session-fixture"
        cfg.WEB_USERNAME = "test-publisher"
        cfg.UPDATE_IS_PUBLISHER = cfg.GITHUB_MAIN_SYNC_ENABLED = True
        cfg.GITHUB_API_TOKEN = "local-github-fixture"
        cfg.GITHUB_REPOSITORY_OWNER, cfg.GITHUB_REPOSITORY_NAME = "qa", "fargovpn"
        cfg.GITHUB_TARGET_BRANCH = "main"
        cfg.GITHUB_API_BASE_URL = "https://github.invalid"
        with patch("logging.FileHandler", lambda *a, **kw: logging.NullHandler()), \
             patch("psutil.net_io_counters", return_value=SimpleNamespace(bytes_recv=0, bytes_sent=0)):
            import webapp
        mp.setattr(webapp.update_manager, "PUBLISHER_USERNAME_DIGEST", hashlib.sha256(cfg.WEB_USERNAME.encode()).hexdigest())
        mp.setattr(webapp, "payment_attention_count", lambda *a, **kw: 0)
        mp.setattr(webapp, "audit", lambda *a, **kw: None)
        mp.setattr(webapp, "_notify_github_publication", lambda *a, **kw: None)
        mp.setattr(webapp.user_events, "unread_messages_summary", lambda **kw: {"total": 0})
        yield webapp


def make_archive(scenario, version):
    files = {"app/VERSION": version, APP_FILE: "release content\n", "install.sh": "#!/bin/sh\n", "app/install.sh": "#!/bin/sh\n"}
    if scenario != "clean":
        for path in (GENERATOR, ROUTING_ACTION, PROFILE, RETIRED, GUARD_ACTION, GUARD_TEST):
            files[path] = "outdated archived copy\n"
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path, content in files.items():
            raw = content.encode()
            item = tarfile.TarInfo(path)
            item.size = len(raw)
            archive.addfile(item, io.BytesIO(raw))
    return out.getvalue()


@pytest.mark.parametrize("scenario", ["clean", "stale", "routing-race", "app-race", "ci-failure", "job-skipped", "foreign-tag"])
def test_authenticated_panel_release(tmp_path, monkeypatch, web, scenario):
    import detached_jobs
    import publish_worker

    manager, cfg = web.update_manager, web.config
    for setting, name in (("DB_PATH", "panel.db"), ("BACKUP_DIR", "backups"), ("UPDATE_DIR", "updates")):
        monkeypatch.setattr(cfg, setting, str(tmp_path / name), raising=False)
    github = GitHub(tmp_path / "repo.git", scenario)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _transport, request: github.handle(request))
    version = (ROOT / "app" / "VERSION").read_text().strip()
    archive = make_archive(scenario, version)
    tag = manager.github_release_tag(version)
    session = {"auth": True, "auth_version": web.auth_credentials_version(), "user": cfg.WEB_USERNAME, "csrf_token": "fixture-csrf"}
    cookie = TimestampSigner(cfg.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode())).decode()
    client = TestClient(web.app)
    client.cookies.set("session", cookie)
    page = client.get("/updates")
    assert page.status_code == 200
    form = PublishForm()
    form.feed(page.text)
    assert (form.action, form.field) == ("/updates/publish", "archive")

    # Replace the service supervisor only. Handshakes keep HTTP acceptance and
    # final worker results deterministic even when a CI check rejects the candidate.
    queued, accepted = Event(), Event()
    write_status = manager.write_publish_status

    def write(state, **details):
        write_status(state, **details)
        if state == "queued" and details.get("progress") == 2:
            queued.set()
        if details.get("phase") == "startup":
            assert accepted.wait(15)

    monkeypatch.setattr(manager, "write_publish_status", write)
    with ThreadPoolExecutor(max_workers=1) as executor:
        def launch(unit, command, **options):
            assert command[-2] == "--job-id" and Path(command[1]).name == "publish_worker.py"
            def run():
                assert queued.wait(15)
                return publish_worker.run(command[-1])
            nonlocal worker
            worker = executor.submit(run)
            return "isolated-test-supervisor"
        worker = None
        monkeypatch.setattr(detached_jobs, "launch_detached", launch)
        try:
            response = client.post(form.action, files={form.field: ("release.tar.gz", archive, "application/gzip")},
                                   headers={"Accept": "application/json", "X-CSRF-Token": session["csrf_token"]})
            assert response.status_code == 202, response.text
        finally:
            accepted.set()
        exit_code = worker.result(timeout=90)
    job = response.json()["job"]["job_id"]
    result = client.get("/api/updates/publish-status", params={"job_id": job})
    assert result.status_code == 200
    status = result.json()
    assert status["job_id"] == job
    assert github.candidate, status
    release_ref = "refs/tags/" + tag
    candidate = github.candidate
    head = github.resolve(MAIN)
    main_push = ("push", MAIN, candidate)
    create_tag = ("create", release_ref, candidate)
    create_release = ("release", tag, candidate)
    assert not github.git("for-each-ref", "--format=%(refname)", "refs/heads/release-check/")
    original, tagged = github.entries(github.base), github.entries(candidate)
    assert {p: tagged[p] for p in PROTECTED} == {p: original[p] for p in PROTECTED}
    assert RETIRED not in tagged and tagged[APP_FILE] != original[APP_FILE]
    assert github.git("show", candidate + ":" + APP_FILE) == "release content"
    if scenario in ("ci-failure", "job-skipped"):
        assert status["state"] == "failed" and exit_code == 1, status
        assert github.release is None and not github.resolve(release_ref) and head == github.base
        assert not any(e[0] == "release" or e[1] in (MAIN, release_ref) for e in github.events)
        assert any(e[1] == ("failure" if scenario == "ci-failure" else "skipped") for e in github.events)
        return
    ordered = [("run", "success", github.check_sha), ("job", "success", github.check_sha), main_push]
    if scenario == "foreign-tag":
        assert status["state"] == "failed" and exit_code == 1, status
        assert github.release is None and not any(e[0] == "release" for e in github.events)
        assert github.resolve(release_ref) == github.base
        assert github.entries(head) == original
        assert main_push in github.events and create_tag not in github.events
        return
    ordered.extend([create_tag, create_release])
    positions = [github.events.index(event) for event in ordered]
    assert positions == sorted(positions)
    if scenario == "app-race":
        assert status["state"] == "failed" and exit_code == 1 and APP_FILE in status["error"], status
        assert github.release is None and not github.resolve(release_ref) and head == github.concurrent
        return
    assert status["state"] == "completed" and exit_code == 0, status
    assert github.resolve(release_ref) == github.release["target_commitish"] == candidate
    assert head == (github.concurrent if scenario == "routing-race" else candidate)
    if github.concurrent:
        assert github.git("diff", "--name-only", candidate, head) == PROFILE
    versioned = manager.github_asset_name(version, "release.tar.gz")
    asset_names = {"FargoVPN_FULL.tar.gz", versioned}
    assert set(github.assets) == asset_names | {n + ".sha256" for n in asset_names}
    for name in asset_names:
        assert github.assets[name] == archive
        assert github.assets[name + ".sha256"].decode().split() == [hashlib.sha256(archive).hexdigest(), name]