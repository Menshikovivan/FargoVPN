from pathlib import Path
import base64
import hashlib
import re
import importlib.util
import sys
import tempfile
import types
import pytest

ROOT = Path(__file__).resolve().parents[1] / "app"

def load_update_module():
    cfg = types.ModuleType("config")
    cfg.GITHUB_REPOSITORY_OWNER = "Menshikovivan"
    cfg.GITHUB_REPOSITORY_NAME = "FargoVPN"
    cfg.GITHUB_RELEASE_ASSET_NAME = "VPN_Service_Platform_{version}_FULL.tar.gz"
    cfg.GITHUB_RELEASE_TAG_PREFIX = "v"
    cfg.GITHUB_MAIN_SYNC_ENABLED = True
    dj = types.ModuleType("detached_jobs")
    dj.DetachedJobError = RuntimeError
    dj.launch_detached = lambda *a, **k: None
    sys.modules["config"] = cfg
    sys.modules["detached_jobs"] = dj
    spec = importlib.util.spec_from_file_location("um512", ROOT / "update_manager.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod

def test_versions():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert (ROOT / "static/VERSION").read_text(encoding="utf-8").strip() == version
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert changelog.splitlines()[0] == f"## {version}"

def test_readme_ci_badge_targets_included_workflow():
    repo = ROOT.parent
    workflow = repo / ".github" / "workflows" / "ci.yml"
    readme = (repo / "README.md").read_text(encoding="utf-8")
    assert workflow.is_file()
    assert "actions/workflows/ci.yml/badge.svg" in readme
    assert "actions/workflows/ci.yml)" in readme
    assert "name: CI" in workflow.read_text(encoding="utf-8")

def test_release_tree_contains_all_ci_inputs():
    repo = ROOT.parent
    assert (repo / "tests" / "requirements-dev.txt").is_file()
    assert any((repo / "tests").glob("test_*.py"))
    assert any((repo / "scripts").rglob("*.sh"))

def test_readme_does_not_advertise_unavailable_tax_integration():
    readme = (ROOT.parent / "README.md").read_text(encoding="utf-8").casefold()
    assert "мой налог" not in readme
    assert "фнс" not in readme
    assert "чек самозанятого" not in readme

def test_public_surface_filters_runtime_material():
    m=load_update_module()
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        (root/"app").mkdir()
        (root/"app/VERSION").write_text("5.1.11\n")
        (root/"install.sh").write_text("#!/bin/bash\n")
        (root/"README.md").write_text("# FargoVPN\n")
        (root/"LICENSE").write_text("license\n")
        attributes = (ROOT.parent / ".gitattributes").read_bytes()
        (root/".gitattributes").write_bytes(attributes)
        (root/"old.zip").write_bytes(b"zip")
        (root/"secret.pem").write_text("PRIVATE")
        (root/".env").write_text("TOKEN=x\n")
        files=m._github_main_public_files(root, root/"x.tar.gz", "5.1.11", hashlib.sha256(b"x").hexdigest())
        assert set(files)=={".gitattributes","install.sh","README.md","LICENSE","app/VERSION"}
        assert files[".gitattributes"] == attributes

def test_pruning_contract():
    source=(ROOT/"update_manager.py").read_text(encoding="utf-8")
    assert "_verify_github_main_tree" in source
    assert "github_main_stale_paths_removed" in source
    assert '"tree": entries' in source

def test_progress_contract():
    source=(ROOT/"webapp.py").read_text(encoding="utf-8")
    css=(ROOT/"static/panel.css").read_text(encoding="utf-8")
    assert "update-phase" in source and "update-elapsed" in source
    assert "softCaps" not in source
    assert "serverProgress" in source and ".progress span.active" in css and "update-progress-flow" in css


@pytest.mark.parametrize("failure", [None, "blob-sha", "main-moved", "truncated", "tree-mode",
                                     "post-push-mode", "502-applied", "502-base", "502-other", "502-unknown"])
def test_bulk_main_sync_builds_exact_tree_without_base_tree(monkeypatch, failure):
    m = load_update_module()
    class Resp:
        def __init__(self, status, payload): self.status_code=status; self._payload=payload
        def json(self): return self._payload
    calls = []
    base_sha = 'a' * 40
    base_tree = 'b' * 40
    new_tree = 'c' * 40
    commit_sha = 'd' * 40
    def git_sha(data):
        return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()

    keep = b'unchanged'
    renamed = b'known bytes'
    new = b'new file\x00'
    old_sha, renamed_sha, blob_sha = map(git_sha, (keep, renamed, new))
    expected_entries = [
        {'path': 'copy.bin', 'type': 'blob', 'mode': '100644', 'sha': blob_sha},
        {'path': 'keep.txt', 'type': 'blob', 'mode': '100644', 'sha': old_sha},
        {'path': 'renamed.sh', 'type': 'blob', 'mode': '100755', 'sha': renamed_sha},
        {'path': 'updated.bin', 'type': 'blob', 'mode': '100644', 'sha': blob_sha},
    ]
    upstream = [
        {'path': '.github/workflows/sync-fargovpn-routing.yml', 'type': 'blob', 'mode': '100644', 'sha': old_sha},
        {'path': 'routing/public/new.dat', 'type': 'blob', 'mode': '100644', 'sha': old_sha},
        {'path': 'routing/sync.mjs', 'type': 'blob', 'mode': '100755', 'sha': old_sha},
    ]
    expected_entries.extend(upstream)
    backup_ref = 'backup/before-v5.1.11-test'
    restored = []
    deleted = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == 'GET' and path.endswith('/git/ref/heads/main'):
            if any(op == 'PATCH' for op, _, _ in calls):
                if failure == "502-unknown":
                    return Resp(500, {})
                sha = {"502-other": "f" * 40, "502-base": base_sha}.get(failure, commit_sha)
                return Resp(200, {"object": {"sha": sha}})
            moved = failure == "main-moved" and any(method == 'POST' for method, _, _ in calls)
            return Resp(200, {'object': {'sha': ('e' * 40 if moved else base_sha)}})
        if method == 'GET' and f'/git/commits/{base_sha}' in path:
            return Resp(200, {'tree': {'sha': base_tree}})
        if method == 'GET' and f'/git/commits/{commit_sha}' in path:
            return Resp(200, {'tree': {'sha': new_tree}})
        if method == 'GET' and f'/git/trees/{new_tree}' in path:
            entries = [dict(e) for e in expected_entries]
            if failure == "tree-mode" or (failure == "post-push-mode" and any(op == "PATCH" for op, _, _ in calls)):
                entries[2]['mode'] = '100644'
            return Resp(200, {'truncated': False, 'tree': entries})
        if method == 'GET' and f'/git/trees/{base_tree}' in path:
            return Resp(200, {'truncated': failure == "truncated", 'tree': [
                {'path': 'keep.txt', 'type': 'blob', 'mode': '100644', 'sha': old_sha},
                {'path': 'updated.bin', 'type': 'blob', 'mode': '100644', 'sha': old_sha},
                {'path': 'obsolete.md', 'type': 'blob', 'mode': '100644', 'sha': renamed_sha},
                *upstream,
            ]})
        if method == 'POST' and path.endswith('/git/refs'):
            return Resp(201, {'ref': f'refs/heads/{backup_ref}'})
        if method == 'POST' and path.endswith('/git/blobs'):
            assert base64.b64decode(kwargs['json']['content']) == new
            return Resp(201, {'sha': 'e' * 40 if failure == "blob-sha" else blob_sha})
        if method == 'POST' and path.endswith('/git/trees'):
            body = kwargs.get('json', {})
            assert 'base_tree' not in body
            tree_entries = body.get('tree', [])
            calls.append(('TREE_ENTRIES', '', {'json': {'tree': tree_entries}}))
            assert tree_entries == expected_entries
            return Resp(201, {'sha': new_tree})
        if method == 'POST' and path.endswith('/git/commits'):
            return Resp(201, {'sha': commit_sha, 'html_url': 'https://github.com/Menshikovivan/FargoVPN/commit/' + commit_sha})
        if method == 'PATCH' and path.endswith('/git/refs/heads/main'):
            if (failure or "").startswith("502-"):
                return Resp(502, {"message": "gateway failure"})
            return Resp(200, {'object': {'sha': commit_sha}})
        if method == 'DELETE' and path.endswith('/git/refs/heads/' + backup_ref):
            return Resp(204, {})
        raise AssertionError((method, path, kwargs))

    monkeypatch.setattr(m, 'github_request', fake_request)
    monkeypatch.setattr(m, '_wait_for_routing_check', lambda *_args: None)
    monkeypatch.setattr(m, '_github_delete_ref', deleted.append)
    monkeypatch.setattr(m, '_github_restore_main', lambda base, failed: restored.append((base, failed)))
    monkeypatch.setattr(m, 'github_main_sync_enabled', lambda: True)
    monkeypatch.setattr(m, 'github_owner', lambda: 'Menshikovivan')
    monkeypatch.setattr(m, 'github_repo', lambda: 'FargoVPN')
    monkeypatch.setattr(m, 'safe_extract', lambda archive, target: target)

    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp) / 'release.tar.gz'
        archive.write_bytes(b'archive')
        monkeypatch.setattr(m, '_github_main_public_files', lambda *_args: {
            'copy.bin': new, 'keep.txt': keep, 'renamed.sh': renamed, 'updated.bin': new,
            'routing/sync.mjs': b'stale generator', 'routing/public/deleted.json': b'obsolete profile',
            '.github/workflows/sync-fargovpn-routing.yml': b'old workflow',
        })
        args = (archive, '5.1.11', hashlib.sha256(b'archive').hexdigest())
        if failure:
            with pytest.raises(m.UpdateError):
                m._github_main_sync(*args)
        else:
            result = m._github_main_sync(*args)
            assert result['stale_count'] == 1
            assert result['stale_paths_removed'] == ['obsolete.md']
    assert sum(method == 'POST' and path.endswith('/git/blobs') for method, path, _ in calls) == (0 if failure == "truncated" else 1)
    assert any(method == 'PATCH' for method, _, _ in calls) == (failure in (None, "post-push-mode") or failure.startswith("502-"))
    assert restored == ([(base_sha, commit_sha)] if failure in ("post-push-mode", "502-applied") else [])
    assert bool(deleted) == bool(failure and failure not in ("truncated", "502-other", "502-unknown"))


def test_repository_root_is_minimal():
    repo = ROOT.parent
    files = sorted(p.name for p in repo.iterdir() if p.is_file())
    assert files == [".gitattributes", "LICENSE", "README.md", "diagnose.sh", "install.sh"]
    attributes = (repo / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert {"*.py text eol=lf", "*.sh text eol=lf"} <= set(attributes)


def test_publish_progress_contract():
    manager=(ROOT/"update_manager.py").read_text(encoding="utf-8")
    web=(ROOT/"webapp.py").read_text(encoding="utf-8")
    worker=(ROOT/"publish_worker.py").read_text(encoding="utf-8")
    assert "def start_publish_job" in manager and "def read_publish_status" in manager
    assert "/api/updates/publish-status" in web
    assert "startPublishPolling" in web
    assert "publish_update(archive, original_name, progress=progress)" in worker
    assert '<button id="publish-button" type="submit">' in web
    assert 'data-no-navigation="1"' in web
    assert "xhr.upload.onprogress" in web
    assert "X-Requested-With','XMLHttpRequest'" in web
    assert "/api/updates/publish-log" in web
    start=manager.index('def start_publish_job'); end=manager.index('def publish_update')
    assert "github_validate_configuration()" not in manager[start:end]
    assert "publish_log_tail" in manager
    assert 'publish-cancel-button' in web
    installer=(ROOT/'install.sh').read_text(encoding='utf-8')
    assert 'nginx_panel_guard.py" --install-check' in installer
    assert 'proxy_hide_header Content-Security-Policy' in (ROOT/'nginx_panel_guard.py').read_text(encoding='utf-8')

def test_update_completion_refresh_contract():
    web=(ROOT/"webapp.py").read_text(encoding="utf-8")
    assert "watchedJob=currentJob" in web
    assert "window.location.replace(purl('/updates')" in web




def test_update_worker_launch_contract_and_changelog_history():
    manager=(ROOT/"update_manager.py").read_text(encoding="utf-8")
    worker=(ROOT/"update_worker.py").read_text(encoding="utf-8")
    publish_worker=(ROOT/"publish_worker.py").read_text(encoding="utf-8")
    web=(ROOT/"webapp.py").read_text(encoding="utf-8")
    assert '"--startup-delay"' not in manager[manager.index("def start_update_job"):manager.index("def _package_installer")]
    assert "time.monotonic() + 6.0" in manager
    assert "update-launcher.log" in manager
    assert 'def run(job_id: str, startup_delay: float = 0.0)' in worker
    assert 'progress=3' in publish_worker and 'phase="startup"' in publish_worker
    assert 'time.monotonic() + 6.0' in manager[manager.index('def start_publish_job'):manager.index('def publish_update')]
    assert "def changelog_history(" in manager
    assert "История изменений предыдущих версий" in web



def test_logs_page_uses_external_prefix_aware_controller():
    web=(ROOT/"webapp.py").read_text(encoding="utf-8")
    logs=(ROOT/"static/logs.js").read_text(encoding="utf-8")
    block=web.split('@app.get("/logs", response_class=HTMLResponse)',1)[1]
    block=block.split('def logs_api',1)[0]
    assert '/static/logs.js' in block
    assert 'public_path("/static/logs.js")' in block
    assert 'logs-service' in block and 'logs-output' in block
    assert 'Файл не найден' in logs and 'Нет прав' in logs and 'Журнал пуст' in logs


def test_updates_inline_javascript_is_syntactically_valid():
    import shutil
    import subprocess
    if not shutil.which("node"):
        return
    source = (ROOT / "webapp.py").read_text(encoding="utf-8")
    start = source.index("    script = r'''<script>", source.index('@app.get("/updates"'))
    end = source.index("</script>'''.replace", start)
    script = source[start:end].split("<script>\n", 1)[1]
    replacements = {
        "__INITIAL__": "{}",
        "__PAGE_VERSION__": '"5.1.11"',
        "__PUBLISHER__": "true",
        "__BASE_PATH__": '""',
    }
    for needle, replacement in replacements.items():
        script = script.replace(needle, replacement)
    path = Path(tempfile.mkdtemp()) / "updates.js"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "'health-check':'Проверка запуска'" in script
    assert "health-check: 'Проверка запуска'" not in script


def test_github_publish_bootstrap_is_panel_driven():
    manager = (ROOT / "update_manager.py").read_text(encoding="utf-8")
    web = (ROOT / "webapp.py").read_text(encoding="utf-8")
    assert "def github_configuration_ready" in manager
    assert "не настроен: откройте «Настройки GitHub»" in manager
    assert "def can_configure_github" in web
    assert "/settings" in web and "Настройки GitHub" in web
    assert "Настройки GitHub" in web


def test_public_bootstrap_downloads_verified_release_package():
    bootstrap = (ROOT.parent / "install.sh").read_text(encoding="utf-8")
    # The running publisher can still ship its own bootstrap when it uploads a newer archive.
    assert "releases/latest/download" in bootstrap
    assert "FargoVPN_FULL.tar.gz" in bootstrap
    assert 'INSTALLER="$PACKAGE_ROOT/app/install.sh"' in bootstrap
    download = bootstrap.index('download "$ARCHIVE_URL"')
    verify = bootstrap.index('sha256sum -c')
    install = bootstrap.index('/bin/bash "$INSTALLER" "$@"')
    assert download < verify < install


def test_generated_bootstrap_prefers_embedded_release():
    import ast
    source = (ROOT / "update_manager.py").read_text(encoding="utf-8")
    generator = next(node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)
                     and node.name == "_github_main_bootstrap")
    namespace = {"github_owner": lambda: "Menshikovivan", "github_repo": lambda: "FargoVPN"}
    exec(compile(ast.Module(body=[generator], type_ignores=[]), "update_manager.py", "exec"), namespace)
    bootstrap = namespace["_github_main_bootstrap"]()
    assert 'LOCAL_INSTALLER="$SCRIPT_DIR/app/install.sh"' in bootstrap
    assert 'LOCAL_VERSION_FILE="$SCRIPT_DIR/app/VERSION"' in bootstrap
    assert 'FARGOVPN_USE_REMOTE_LATEST' in bootstrap
    local = bootstrap.index('exec /bin/bash "$LOCAL_INSTALLER" "$@"')
    download = bootstrap.index('download "$ARCHIVE_URL"')
    assert local < download


def test_publish_worker_ack_is_persistent():
    worker=(ROOT/"publish_worker.py").read_text(encoding="utf-8")
    assert 'phase="startup"' in worker
    assert 'progress=3' in worker
    manager=(ROOT/"update_manager.py").read_text(encoding="utf-8")
    assert 'launcher_log=str(launcher_log)' in manager
    assert 'GitHub publisher worker не подтвердил запуск' in manager


def test_console_installer_timeout_is_self_contained_and_github_write_free():
    installer=(ROOT / "install.sh").read_text(encoding="utf-8")
    assert "def run_with_timeout()" in installer or "run_with_timeout() {" in installer
    assert "apt_install coreutils" in installer
    assert "timeout --kill-after" not in installer
    assert "--sync-main-directory" not in installer
    assert "git push" not in installer
    assert "gh release create" not in installer
    assert "gh release upload" not in installer
    # The critical XUI smoke must use the internal timeout helper rather than
    # assuming a standalone GNU timeout binary exists.
    assert 'run_timed 45 "проверка clients/list, inbounds/list и server/status через 3x-ui API"' in installer


def test_installer_release_version_matches_package():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert (ROOT / "static" / "VERSION").read_text(encoding="utf-8").strip() == version
    installer=(ROOT / "install.sh").read_text(encoding="utf-8")
    assert "5.1.20 всегда используется полный профиль" in installer


def test_messages_generated_js_has_safe_path_placeholders_and_no_nested_public_path_511():
    web=(ROOT/"webapp.py").read_text(encoding="utf-8")
    block=web[web.index('def messages_page('):web.index('@app.get("/users/new"', web.index('def messages_page('))]
    assert 'messages_path_js = json.dumps(public_path("/messages"))' in block
    assert 'messages_feed_path_js = json.dumps(public_path("/api/panel/messages/feed"))' in block
    assert "__MESSAGES_PATH__" in block
    assert "__MESSAGES_FEED_PATH__" in block
    assert "new URL('{public_path('/api/panel/messages/feed')}'" not in block


def test_logs_page_loads_data_asynchronously_and_updates_url_without_reload_511():
    web=(ROOT/"webapp.py").read_text(encoding="utf-8")
    logs=(ROOT/"static/logs.js").read_text(encoding="utf-8")
    marker='@app.get("/logs", response_class=HTMLResponse)'
    block=web[web.index(marker):web.index('def replace_assignment', web.index(marker))]
    assert '<pre id="logs-output"' in block
    assert '_read_service_logs(' not in block
    assert 'public_path("/static/logs.js")' in block
    assert "history.replaceState" in logs
    assert "select.addEventListener('change',load)" in logs
    assert 'apiFetch' in logs and 'AbortSignal.timeout' in logs


def test_github_auth_check_has_ajax_json_contract_511():
    web=(ROOT/"webapp.py").read_text(encoding="utf-8")
    marker='@app.post("/updates/github/test")'
    block=web[web.index(marker):web.index('@app.post("/updates/github/config")', web.index(marker))]
    assert 'wants_json =' in block
    assert 'return JSONResponse(payload, status_code=200)' in block
    assert 'return JSONResponse({"ok": False' in block
    assert 'github_validate_configuration()' in block


def test_release_unix_line_endings():
    for relative in ('VERSION', 'static/VERSION', 'install.sh', 'scripts/setup_postgresql.sh'):
        assert b'\r' not in (ROOT / relative).read_bytes(), relative


def test_client_build_version_matches_runtime():
    import re
    script = (ROOT / 'static/panel.js').read_text(encoding='utf-8')
    match = re.search(r"const PANEL_BUILD_VERSION = '([^']+)';", script)
    assert match and match.group(1) == (ROOT / 'VERSION').read_text().strip()


@pytest.mark.parametrize("status,path,accepted", [
    ("ahead", "routing/public/new.dat", True),
    ("ahead", ".github/workflows/sync-fargovpn-routing.yml", True),
    ("ahead", "routing/sync.mjs", True),
    ("ahead", ".github/workflows/ci.yml", False),
    ("ahead", "routing-other/app.py", False),
    ("ahead", "app/install.sh", False),
    ("diverged", "routing/public/new.dat", False),
])
def test_release_verification_with_concurrent_routing(monkeypatch, status, path, accepted):
    manager = load_update_module()
    release, head = "a" * 40, "b" * 40
    class Comparison:
        status_code = 200
        def json(self):
            return {"status": status, "merge_base_commit": {"sha": release}}
    monkeypatch.setattr(manager, "github_request", lambda *args, **kwargs: Comparison())
    monkeypatch.setattr(manager, "_github_main_tree_state", lambda owner, repo, sha:
                        {} if sha == release else {path: ("blob", "100644", "c" * 40)})
    if accepted:
        manager._verify_routing_advance("test", "repo", release, head)
    else:
        with pytest.raises(manager.UpdateError):
            manager._verify_routing_advance("test", "repo", release, head)


@pytest.mark.parametrize("outcome", [
    "success", "failed", "skipped-job", "wrong-sha", "wrong-branch", "wrong-event",
    "wrong-job", "missing-run", "api-denied", "ref-not-confirmed",
])
def test_routing_check_requires_success_for_this_candidate(monkeypatch, outcome):
    manager = load_update_module()
    base_sha, candidate_sha, proof_sha = "a" * 40, "c" * 40, "e" * 40
    branches, removed = [], []
    ticks = iter([0, 0, 901])
    monkeypatch.setattr(manager, "time", types.SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    monkeypatch.setattr(manager, "_github_delete_ref", removed.append)

    def api(method, path, **kwargs):
        if method == "GET" and path.endswith("/git/commits/" + base_sha):
            return manager.httpx.Response(200, json={"tree": {"sha": "b" * 40}})
        if method == "POST" and path.endswith("/git/commits"):
            assert kwargs["json"]["tree"] == "b" * 40
            assert kwargs["json"]["parents"] == [base_sha, candidate_sha]
            return manager.httpx.Response(201, json={"sha": proof_sha})
        if method == "POST" and path.endswith("/git/refs"):
            ref = kwargs["json"]["ref"]
            assert ref.startswith("refs/heads/release-check/")
            assert kwargs["json"]["sha"] == base_sha
            branches.append(ref.removeprefix("refs/heads/"))
            return manager.httpx.Response(201, json={"ref": ref})
        if method == "PATCH":
            assert path.endswith("/git/refs/heads/" + branches[0])
            assert kwargs["json"] == {"sha": proof_sha, "force": False}
            confirmed_sha = base_sha if outcome == "ref-not-confirmed" else proof_sha
            return manager.httpx.Response(200, json={"object": {"sha": confirmed_sha}})
        if path.endswith("/workflows/panel-routing-guard.yml/runs"):
            assert kwargs["params"]["head_sha"] == proof_sha
            assert kwargs["params"]["branch"] == branches[0]
            if outcome == "api-denied":
                return manager.httpx.Response(403)
            run = {"id": 42, "run_attempt": 2, "status": "completed", "event": "push",
                   "conclusion": "success", "head_sha": proof_sha, "head_branch": branches[0]}
            if outcome == "failed":
                run["conclusion"] = "failure"
            if outcome == "wrong-sha":
                run["head_sha"] = base_sha
            if outcome == "wrong-branch":
                run["head_branch"] = "main"
            if outcome == "wrong-event":
                run["event"] = "pull_request"
            return manager.httpx.Response(200, json={"workflow_runs": [] if outcome == "missing-run" else [run]})
        assert path.endswith("/actions/runs/42/attempts/2/jobs")
        job = {"name": manager._ROUTING_GUARD_JOB, "conclusion": "success"}
        if outcome == "wrong-job":
            job["name"] = "Something else"
        if outcome == "skipped-job":
            job["conclusion"] = "skipped"
        return manager.httpx.Response(200, json={"jobs": [job]})

    monkeypatch.setattr(manager, "github_request", api)
    if outcome == "success":
        manager._wait_for_routing_check("owner", "repo", base_sha, candidate_sha, None)
    else:
        with pytest.raises(manager.UpdateError):
            manager._wait_for_routing_check("owner", "repo", base_sha, candidate_sha, None)
    assert len(removed) == 1 and removed == branches
