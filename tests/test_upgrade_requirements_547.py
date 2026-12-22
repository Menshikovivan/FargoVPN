"""Isolated upgrade checks. Never start the installer, systemd or a real pip install."""
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest
from packaging.version import Version
from PIL import __version__ as pillow_version


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
INSTALLER = (APP / "install.sh").read_text(encoding="utf-8")


def _module(path):
    spec = importlib.util.spec_from_file_location(path.stem + "_upgrade_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("minor,expected", [(10, 1), (11, 0), (14, 0)])
def test_system_and_existing_venv_require_python_311(minor, expected):
    preflight = INSTALLER.split("preflight() {", 1)[1].split("apt_install() {", 1)[0]
    system = preflight.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    venv = re.search(r'''\.venv/bin/python" -c '(import sys; .*?sys\.version_info.*?)' ''', INSTALLER)[1]
    for probe in (system, venv):
        run = subprocess.run(
            [sys.executable, "-I", "-B", "-c", f"import sys\nsys.version_info = (3, {minor})\n" + probe],
            capture_output=True, encoding="utf-8", timeout=10,
        )
        assert run.returncode == expected, run.stderr
        if expected and probe == system:
            assert "Python 3.11" in run.stderr
    assert INSTALLER.index("\npreflight\n") < INSTALLER.index("\nquiesce_application\n")
    assert INSTALLER.index('PREUPDATE_BACKUP="$completed_backup"') < INSTALLER.index("\nFILES_TOUCHED=1")
    assert INSTALLER.index("\nFILES_TOUCHED=1") < INSTALLER.index('rm -rf "$TARGET/.venv"')


@pytest.mark.skipif(sys.platform != "linux", reason="Linux executable and Bash installer helpers")
@pytest.mark.parametrize("cached", ["previous", "current"])
def test_stale_pillow_is_upgraded_once_even_with_a_current_stamp(tmp_path, cached):
    pin = next(line for line in (APP / "requirements.txt").read_text().splitlines() if line.startswith("Pillow=="))
    assert Version(pillow_version) == Version(pin.split("==")[1]) >= Version("13.0.0")
    target = tmp_path / "target"
    python = target / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    requirements = target / "requirements.txt"
    requirements.write_text(pin + "\n")
    stamp = target / ".venv/.vpn-requirements.sha256"
    current = hashlib.sha256(requirements.read_bytes()).hexdigest()
    stamp.write_text(current if cached == "current" else hashlib.sha256(b"Pillow==12.3.0\n").hexdigest())
    (tmp_path / "installed").write_text("12.3.0")
    # Intercept every pip command. Run the real version/specifier check with
    # synthetic metadata, even on a runner which already has the fixed wheel.
    python.write_text(r"""#!/bin/bash
set -eu
case "$1" in
  -m)
    [[ $2 == pip ]]
    echo "$*" >> pip.log
    if [[ $3 == install && "$*" == *" -r "* ]]; then
      cut -d= -f3 target/requirements.txt > installed
    fi ;;
  -c) [[ $2 == 'import pip' ]] ;;
  -) exec "$TEST_PYTHON" -I -B -c '
from importlib import metadata
from pathlib import Path
import sys
metadata.version = lambda name: Path("installed").read_text().strip()
exec(sys.stdin.read())
' "$2" ;;
  *) exit 99 ;;
esac
""")
    python.chmod(0o700)
    functions = INSTALLER[INSTALLER.index("pip_requirements_ok() {"):INSTALLER.index("target_python() {")]
    harness = """set -Eeuo pipefail
TARGET=target
log_step() { :; }
run_timed() { shift 2; "$@"; }
""" + functions + '\npip_install target/requirements.txt\npip_install target/requirements.txt\n'
    subprocess.run(["bash", "-c", harness], cwd=tmp_path, env={**os.environ, "TEST_PYTHON": sys.executable},
                   check=True, timeout=20)
    log = (tmp_path / "pip.log").read_text()
    assert log.count("--upgrade -r target/requirements.txt") == 1
    assert log.count("-m pip check") == 2
    assert stamp.read_text().strip() == current
    assert (tmp_path / "installed").read_text().strip() == pillow_version


def test_panel_stages_new_installer_and_keeps_git_attributes(monkeypatch, tmp_path):
    # Release QA can load the previous panel's real reader against the final
    # archive. Normal CI exercises the same contract with only repository files.
    previous = Path(os.environ.get("FARGOVPN_TEST_PREVIOUS_APP", APP))
    if os.name == "nt":
        # Archive inspection never takes a POSIX lock.
        monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace())
    config = SimpleNamespace(UPDATE_DIR=tmp_path / "updates", GITHUB_REPOSITORY_OWNER="fixture")
    monkeypatch.setitem(sys.modules, "config", config)
    manager = _module(previous / "update_manager.py")
    release = os.environ.get("FARGOVPN_TEST_UPGRADE_ARCHIVE")
    path = Path(release) if release else tmp_path / "release.tar.gz"
    if not release:
        with tarfile.open(path, "w:gz") as archive:
            for name in (".gitattributes", "install.sh", "app/install.sh", "app/VERSION", "app/requirements.txt"):
                archive.add(ROOT / name, arcname="FargoVPN/" + name)
    root, info = manager.stage_update(path)
    command, env = manager.installer_command(root)
    assert command == ["/bin/bash", str(root / "app/install.sh"), "--update-existing", str(manager.APP_DIR)]
    assert info["version"] == env["VPN_UPDATE_TARGET_VERSION"] == (APP / "VERSION").read_text().strip()
    assert (root / "app/install.sh").read_bytes() == (APP / "install.sh").read_bytes()
    assert (root / "app/requirements.txt").read_bytes() == (APP / "requirements.txt").read_bytes()
    files = manager._github_main_public_files(root, path, info["version"], info["sha256"])
    assert files[".gitattributes"] == (ROOT / ".gitattributes").read_bytes()


def test_manual_rollback_keeps_the_patched_pillow(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "update_manager", SimpleNamespace(_preupdate_archive_root=lambda _: "app"))
    worker = _module(APP / "rollback_worker.py")
    target, old, staged = (tmp_path / name for name in ("target", "old", "staged"))
    package = Path(".venv/lib/PIL/__init__.py")
    for root, version in ((old, "12.3.0"), (target, pillow_version)):
        (root / package).parent.mkdir(parents=True)
        (root / package).write_text(f"__version__ = {version!r}\n")
    for name in ("config.py", "main.py", "VERSION"):
        (old / name).write_text("5.4.6" if name == "VERSION" else "# archived\n")
    python = target / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o700)
    path = tmp_path / "pre_update.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        archive.add(old, arcname="app")
    worker.prepare_files(path, target, staged)
    assert (staged / "VERSION").read_text() == "5.4.6"
    assert (staged / package).read_bytes() == (target / package).read_bytes() != (old / package).read_bytes()
