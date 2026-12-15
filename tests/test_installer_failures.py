"""Fault-inject only installer helpers. Never run the installer or host services."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import textwrap

import pytest


SCRIPT = (Path(__file__).resolve().parents[1] / "app/install.sh").read_text(encoding="utf-8")
BASH = os.environ.get("FARGOVPN_TEST_BASH") or shutil.which("bash")
START = SCRIPT.index("SYSTEMD_DIR=/etc/systemd/system")
HELPERS = SCRIPT[START:SCRIPT.index("\nask() {", START)]


def test_recovery_boundaries_and_masking():
    armed = SCRIPT.index("\nRECOVERY_ARMED=1")
    touched = SCRIPT.index("\nFILES_TOUCHED=1")
    assert SCRIPT.index("\nsnapshot_previous_units\n") < armed < SCRIPT.index("\nquiesce_application\n")
    assert SCRIPT.index('PREUPDATE_BACKUP="$completed_backup"') < touched < SCRIPT.index("\n  rsync -a", touched)
    assert SCRIPT.index('write_update_status "completed"') < SCRIPT.rindex("RECOVERY_ARMED=0")
    assert "BASH_COMMAND" not in HELPERS
    assert "1,24p" not in SCRIPT and "first_lines" not in SCRIPT
    assert "vpn-service-update@.service" in HELPERS and "vpn-service-broadcast@.service" in HELPERS
    assert SCRIPT.index("&& ! fresh_install_available") < armed
    assert SCRIPT.index("NEW_WRITERS_ENABLED=1") < SCRIPT.index("systemctl restart vpn-service-bot.service")


@pytest.mark.skipif(not BASH, reason="requires Bash and find")
@pytest.mark.parametrize("layout", ["absent", "empty", "existing", "occupied", "other-service"])
def test_fresh_installation_never_overwrites_existing_profile(tmp_path, layout):
    dest = tmp_path / "target"
    units = tmp_path / "units"
    units.mkdir()
    if layout != "absent":
        dest.mkdir()
    if layout == "existing":
        (dest / ".env").write_text("test-only")
    if layout == "occupied":
        (units / "vpn-service-web.socket").write_text("test-only")
    block = SCRIPT[SCRIPT.index("fresh_install_available() {"):SCRIPT.index("find_old() {")]
    harness = """
TARGET="$PWD/target"
SYSTEMD_DIR="$PWD/units"
systemctl() { [[ $LAYOUT == other-service && $3 == fargovpn-bot.service ]]; }
"""
    proc = subprocess.run([BASH, "-c", harness + block + "\nfresh_install_available"], cwd=tmp_path,
                          env={**os.environ, "LAYOUT": layout}, timeout=10)
    assert proc.returncode == int(layout not in {"absent", "empty"})


@pytest.mark.skipif(not BASH or os.name != "posix", reason="requires Bash and systemd-style symlinks")
def test_mask_is_not_removed_or_dereferenced(tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    (units / "vpn-service-web.service").symlink_to("/dev/null")
    (tmp_path / "saved").mkdir()
    block = HELPERS[:HELPERS.index("restore_previous_units() {")]
    block = block.replace("SYSTEMD_DIR=/etc/systemd/system", 'SYSTEMD_DIR="$PWD/units"')
    run = subprocess.run([BASH, "-c", block + '\nPREUPDATE_SYSTEMD_DIR="$PWD/saved"\nsnapshot_previous_units'],
                         cwd=tmp_path, timeout=10)
    assert run.returncode != 0 and (units / "vpn-service-web.service").is_symlink()


@pytest.mark.parametrize("stage", ["prior", "generated"])
def test_config_diagnostic_omits_source(tmp_path, stage):
    secret = "PRIVATE_MARKER_MUST_NOT_BE_PRINTED"
    path = tmp_path / "config.py"
    path.write_text(f"TOKEN='{secret}'\nBAD='{secret}\n", encoding="utf-8")
    if stage == "prior":
        code = SCRIPT.split("<<'PYCV'\n", 1)[1].split("\nPYCV", 1)[0]
    else:
        code = "import sys, pathlib\npath = pathlib.Path(sys.argv[1])\ntext = path.read_text(encoding='utf-8')\n"
        code += SCRIPT.split("# Validate before replacing the config.", 1)[1].split("\n", 1)[1].split("\nPY\n", 1)[0]
    run = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(path)],
                         cwd=tmp_path, capture_output=True, encoding="utf-8")
    output = run.stdout + run.stderr
    assert run.returncode != 0 and "SyntaxError" in output and "строка 2" in output
    assert secret not in output and "Traceback" not in output


@pytest.mark.skipif(not BASH, reason="requires Bash and tar")
@pytest.mark.parametrize("fault", [
    "before", "after", "err", "copy", "health", "signal", "blank-bot", "late", "late-failed", "late-empty",
])
def test_isolated_failed_update_restores_services_once(tmp_path, fault):
    # All installer directory variables point into this disposable test tree.
    # Prohibit absolute /etc and /run paths in the executing helpers.
    helpers = HELPERS.replace("SYSTEMD_DIR=/etc/systemd/system", 'SYSTEMD_DIR="$PWD/units"')
    assert "/etc/" not in helpers and "/run/" not in helpers
    setup = r'''
set -Eeuo pipefail
TARGET="$PWD/test-app"
OLD="$TARGET"
PREUPDATE_BACKUP=""
PREUPDATE_DATABASE=""
PREUPDATE_SYSTEMD_DIR="$PWD/saved"
BACKUP="$PWD"
PREUPDATE_ROLLBACK_HELPER=fixture
mkdir -p "$TARGET/.venv/bin" "$PWD/units" "$PREUPDATE_SYSTEMD_DIR"
echo 5.3.15 > "$TARGET/VERSION"
echo original > "$TARGET/.venv/bin/python"
cleanup() { echo cleanup >> "$PWD/events"; }
summary_fail() { :; }
print_update_summary() { :; }
write_update_status() { echo "$@" >> "$PWD/events"; }
run_with_timeout() { shift; "$@"; }
target_python() { if [[ $FAULT == blank-bot ]]; then echo 0; else echo 1; fi; }
python3() {
  echo "database $2" >> "$PWD/events"
  if [[ $2 == snapshot ]]; then
    [[ $FAULT != late-failed ]] || return 1
    echo synthetic > "$3.json"
    [[ $FAULT == late-empty ]] || echo fresh > "$3.sql"
  fi
}
systemctl() {
  case "$1" in
    list-units) return 0 ;;
    cat) [[ -f "$SYSTEMD_DIR/$2" ]] ;;
    show) echo inactive ;;
    restart) echo "restart $2" >> "$PWD/events" ;;
    daemon-reload|enable|stop|is-active) return 0 ;;
    *) return 1 ;;
  esac
}
cp() {
  if [[ $FAULT == copy && $* == *--remove-destination* ]]; then return 1; fi
  command cp "$@"
}
sleep() { :; }
curl() {
  [[ $* == *fixture.sock* ]] || return 1
  if [[ $FAULT == health ]]; then echo "OK Panel v5.3.16"; else echo "OK Panel v5.3.15"; fi
}
'''
    exercise = r'''
for unit in "${INSTALL_UNITS[@]}"; do
  echo "original $unit" > "$SYSTEMD_DIR/$unit"
done
echo ListenStream=/fixture.sock > "$SYSTEMD_DIR/vpn-service-web.socket"
snapshot_previous_units
RECOVERY_ARMED=1
quiesce_application
[[ $FAULT != before ]] || exit 47
PREUPDATE_BACKUP="$PWD/snapshot.tar.gz"
tar -czf "$PREUPDATE_BACKUP" -C "$PWD" test-app
FILES_TOUCHED=1
echo 5.3.16 > "$TARGET/VERSION"
echo changed > "$TARGET/.venv/bin/python"
if [[ $FAULT == late* ]]; then
  NEW_WRITERS_ENABLED=1
  PREUPDATE_DATABASE=prior
fi
for unit in "${INSTALL_UNITS[@]}"; do echo changed > "$SYSTEMD_DIR/$unit"; done
if [[ $FAULT == err ]]; then false; fi
if [[ $FAULT == signal ]]; then kill -TERM "$$"; fi
# Equivalent to the direct exit on a failed unit-file write.
exit 47
'''
    script = textwrap.dedent(setup) + "\n" + helpers + "\n" + textwrap.dedent(exercise)
    result = subprocess.run([BASH, "-c", script], cwd=tmp_path, capture_output=True, encoding="utf-8",
                            env={**os.environ, "FAULT": fault}, timeout=30)
    assert result.returncode == {"err": 1, "signal": 143}.get(fault, 47), result.stderr
    log = (tmp_path / "events").read_text(encoding="utf-8")
    assert log.count("cleanup\n") == 1
    assert sum(line.startswith("failed ") for line in log.splitlines()) == 1
    assert log.count("rolling-back ") == int(fault != "before")
    if fault in {"late-failed", "late-empty"}:
        assert "database snapshot" in log and "database restore" not in log
        assert "не перезаписывались" in log and "restart " not in log
        assert (tmp_path / "test-app/VERSION").read_text().strip() == "5.3.16"
        return
    if fault == "late":
        assert log.index("database snapshot") < log.index("database restore") < log.index("restart ")
        assert "Сверьте свежие заявки" in log and "current.sql" in log
        dump = next(tmp_path.glob("failed_update_*/current.sql"))
        assert dump.read_text().strip() == "fresh"
        if os.name == "posix":
            assert dump.parent.stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "test-app/VERSION").read_text().strip() == "5.3.15"
    assert (tmp_path / "test-app/.venv/bin/python").read_text().strip() == "original"
    if fault == "copy":
        assert "Не удалось вернуть файлы systemd" in log and "восстановлены из" not in log
        assert "restart " not in log
        return
    assert ("restart vpn-service-bot.service" in log) == (fault != "blank-bot")
    assert "restart vpn-service-web.service" in log
    if fault == "health":
        assert "не прошли проверку" in log and "восстановлены из" not in log
    elif fault == "before":
        assert "запущены повторно" in log
    else:
        assert "восстановлены из" in log
    for template in ("vpn-service-update@.service", "vpn-service-broadcast@.service"):
        assert (tmp_path / "units" / template).read_text().strip() == "original " + template
    assert {p.name: p.read_bytes() for p in (tmp_path / "units").iterdir()} == {
        p.name: p.read_bytes() for p in (tmp_path / "saved").iterdir()
    }
