"""Boot wiring and rollback, with simulated units and no live deliveries."""
import configparser
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from test_rollback_worker_safety import archive, fixture


APP = Path(__file__).resolve().parents[1] / "app"
INSTALLER = (APP / "install.sh").read_text(encoding="utf-8")
RESUME = "vpn-service-broadcast-resume.service"
TEMPLATE = "vpn-service-broadcast@.service"


def unit(name):
    marker = f"cat > /etc/systemd/system/{name} <<EOF_UNIT\n"
    text = INSTALLER.split(marker, 1)[1].split("\nEOF_UNIT", 1)[0]
    # systemd permits repeated directives such as Environment.
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(text.replace("$TARGET", "/opt/example"))
    return parser


def test_boot_wiring_is_independent_of_web_and_never_starts_during_install():
    for service in (unit(RESUME), unit(TEMPLATE)):
        assert {"network-online.target", "postgresql.service"} <= set(service["Unit"]["After"].split())
        assert service["Service"]["KillSignal"] == "SIGTERM"
        assert int(service["Service"]["TimeoutStopSec"]) >= 20
    boot = unit(RESUME)
    assert boot["Install"]["WantedBy"] == "multi-user.target"
    assert boot["Unit"]["ConditionPathExists"] == "/opt/example/broadcast_checkpoint.py"
    assert boot["Service"]["ExecStart"] == "/opt/example/.venv/bin/python /opt/example/broadcast_worker.py --resume"
    assert boot["Service"]["Type"] == "exec"
    assert boot["Service"]["Restart"] == "no" and boot["Service"]["RestartForceExitStatus"] == "75"
    assert int(boot["Unit"]["StartLimitBurst"]) <= 3
    verify = INSTALLER.split("VERIFY_UNITS=(", 1)[1].split("systemd-analyze verify", 1)[0]
    assert RESUME in verify
    install = INSTALLER.split("VERIFY_UNITS=(", 1)[1]
    assert f"systemctl enable {RESUME}" in install
    assert not re.search(r"systemctl .*?(?:--now|start|restart)\s+" + re.escape(RESUME), INSTALLER)


def test_installer_quiesces_resume_and_removes_new_unit_on_failure(tmp_path):
    bash = os.environ.get("FARGOVPN_TEST_BASH") or shutil.which("bash")
    if not bash:
        pytest.skip("Bash required for the installer helpers")
    # Evaluate only the installer's definitions. Replace destructive commands
    # by assertions against the temporary directory and a fake service state.
    helpers = INSTALLER[INSTALLER.index("SYSTEMD_DIR=/etc/systemd/system"):INSTALLER.index("on_error() {")]
    (tmp_path / "units").mkdir()
    (tmp_path / "saved").mkdir()
    (tmp_path / "units" / RESUME).write_text("new unit", encoding="utf-8")
    script = "set -Eeuo pipefail\n" + helpers + r"""
SYSTEMD_DIR="$PWD/units"
PREUPDATE_SYSTEMD_DIR="$PWD/saved"
name=vpn-service-broadcast-resume.service
[[ " ${INSTALL_UNITS[*]} " == *" $name "* ]]
INSTALL_UNITS=("$name")
events=
run_with_timeout() { shift; "$@"; }
systemctl() {
  case "$1" in
    cat) [[ $2 == "$name" ]] ;;
    list-units) return 0 ;;
    stop|disable) [[ $2 == "$name" ]] && events+=" $1" ;;
    show) echo inactive ;;
    *) return 1 ;;
  esac
}
rm() { [[ $3 == "$SYSTEMD_DIR/$name" ]] && events+=" remove"; }
quiesce_application
restore_previous_units
[[ $events == " stop disable remove" ]]
"""
    subprocess.run([bash, "-c", script], cwd=tmp_path, check=True, timeout=15)


@pytest.mark.parametrize("sidecar", [True, False])
def test_legacy_rollback_retires_resume_without_replaying_messages(fixture, sidecar):
    f = fixture
    (f.units / RESUME).write_bytes(b"boot worker")
    if not sidecar:
        f.side.unlink()
        (f.units / "vpn-service-web.socket").write_bytes(f.incoming["vpn-service-web.socket"])
    assert f.run() == 0
    assert ("systemctl", "disable", RESUME) in f.calls
    assert not (f.units / RESUME).exists()
    assert all(call[1] not in ("start", "restart") for call in f.calls if call[-1] == RESUME)


def test_restoring_boot_worker_only_enables_at_next_boot(fixture):
    f = fixture
    f.incoming[RESUME] = b"boot worker"
    archive(f.side, f.incoming)
    assert f.run() == 0
    assert ("systemctl", "enable", RESUME) in f.calls
    assert (f.units / RESUME).read_bytes() == b"boot worker"
    assert all(call[1] not in ("start", "restart") for call in f.calls if call[-1] == RESUME)


def test_active_resume_blocks_rollback_before_writers_stop(fixture):
    f = fixture
    original = f.worker.subprocess.run

    def fake_run(args, **kwargs):
        if args[1] == "list-units" and RESUME in args:
            f.failure = "broadcast"
        return original(args, **kwargs)

    f.worker.subprocess.run = fake_run
    assert f.run() == 1
    assert f.calls and all(call[1] == "list-units" for call in f.calls)
