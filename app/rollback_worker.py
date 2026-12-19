#!/usr/bin/env python3
"""Roll back application files and units. PostgreSQL is not changed here."""
from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import update_manager
from maintenance_lock import MaintenanceBusyError, maintenance_lock

SYSTEMD = Path("/etc/systemd/system")
PREFIXES = ("vpn-service", "fargovpn")
RESUME_UNIT = "vpn-service-broadcast-resume.service"
UNIT_NAMES = {
    f"{prefix}-{suffix}" for prefix in PREFIXES
    for suffix in ("bot.service", "web.service", "web.socket", "backup.service", "backup.timer",
                   "reminders.service", "reminders.timer")
} | {
    "vpn-service-update@.service", "vpn-service-broadcast@.service", "vpn-service-nginx-guard.service", RESUME_UNIT,
    "vpn-bot-backup.timer", "vpn-bot-backup.service", "vpn_bot_backup.timer", "vpn_bot_backup.service",
}
HEALTH_ATTEMPTS = 15
TEMPLATES = {"vpn-service-update@.service", "vpn-service-broadcast@.service"}
ENABLED_SUFFIXES = ("web.socket", "web.service", "bot.service", ".timer", "nginx-guard.service", RESUME_UNIT)


def failure_message(error: Exception) -> str:
    # OS, archive and decoding errors can include arbitrary filenames or bytes.
    return str(error) if isinstance(error, RuntimeError) else type(error).__name__


def write(job_id, state, progress, phase, message, **extra):
    update_manager.write_status(state, job_id=job_id, progress=progress, phase=phase, message=message, **extra)


def prepare_files(backup: Path, target: Path, staged: Path) -> None:
    root = update_manager._preupdate_archive_root(backup)
    prefix = root + "/" if root else ""
    staged.mkdir(mode=0o700)
    with tarfile.open(backup, "r:gz") as archive:
        for member in archive:
            name = member.name.replace("\\", "/").rstrip("/")
            if name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeError("Архив содержит небезопасный путь")
            if root and (name == root or not name.startswith(prefix)):
                continue
            relative = Path(name[len(prefix):])
            if not relative.parts or relative.parts[0] == ".venv":
                continue
            if not (member.isfile() or member.isdir()):
                raise RuntimeError("Архив содержит ссылки или специальные файлы")
            member.name = relative.as_posix()
            archive.extract(member, staged, filter="data")
    if not all((staged / name).is_file() for name in ("config.py", "main.py")):
        raise RuntimeError("В снимке отсутствует main.py или config.py")
    # Keep the original interpreter and all dependencies untouched until both
    # bot and panel have passed their readiness checks. Preserve internal links.
    shutil.copytree(target / ".venv", staged / ".venv", symlinks=True)
    if not os.access(staged / ".venv/bin/python", os.X_OK):
        raise RuntimeError("Скопированное окружение не содержит исполняемого Python")


def require_compatible_holiday_game(target: Path, staged: Path) -> None:
    """A file rollback cannot restore the old one-play-per-day unique key."""
    game = staged / "holiday_game.py"
    if not game.is_file():
        return
    # Inspect literal SQL without importing archived modules or trusting VERSION.
    # Older games also update awards by player/day, so checking row counts or
    # the configured daily limit would not establish compatibility.
    insert = re.compile(r"\binsert\s+into\s+(?:public\.)?holiday_plays\s*\(([^)]*)\)", re.I)
    tree = ast.parse(game.read_bytes())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            match = insert.search(node.value.replace('"', ''))
            if match and not re.search(r"\battempt_no\b", match[1], re.I):
                break
    else:
        return

    # Only the installed configuration is trusted. Avoid db.engine(), whose
    # connect hook also attempts CREATE SCHEMA. Never include a DSN in status.
    try:
        import psycopg
        from pg_cli import connection_options
        from postgresql_rollback import configured_dsn
        options = connection_options(configured_dsn(target))
        options.update(connect_timeout=5, options="-c default_transaction_read_only=on -c statement_timeout=5000")
        with psycopg.connect(**options) as conn:
            multiple = conn.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_constraint c
                    JOIN pg_catalog.pg_attribute a
                      ON a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey)
                    WHERE c.conrelid=pg_catalog.to_regclass('public.holiday_plays')
                      AND c.contype='p' AND a.attname='attempt_no'
                )
            """).fetchone()[0]
    except Exception:
        raise RuntimeError("Не удалось проверить совместимость старой игры с PostgreSQL. "
                           "Службы не остановлены. Проверьте подключение к БД и повторите откат.") from None
    if multiple:
        raise RuntimeError(
            "Старая игра несовместима с несколькими попытками в текущей БД. Службы не остановлены. "
            "Выберите снимок с поддержкой нескольких попыток (с 5.4.1). Для возврата старой версии "
            "восстановите её с парной копией БД на отдельном стенде и сверьте новые оплаты и призы."
        )


def read_units(sidecar: Path) -> dict[str, tuple[bytes, int]]:
    units = {}
    if sidecar.is_symlink():
        raise RuntimeError("Недопустимая ссылка на архив systemd")
    if not sidecar.exists():
        return units
    with tarfile.open(sidecar, "r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.name not in UNIT_NAMES or member.name in units:
                raise RuntimeError("Архив systemd содержит недопустимый файл")
            units[member.name] = (archive.extractfile(member).read(), member.mode & 0o777)
    if not units:
        raise RuntimeError("Пустой архив systemd")
    return units


def current_units():
    result = {}
    for name in UNIT_NAMES:
        path = SYSTEMD / name
        if path.is_symlink():
            raise RuntimeError(f"Ссылка systemd требует ручной проверки: {name}")
        if path.is_file():
            result[name] = (path.read_bytes(), path.stat().st_mode & 0o777)
    return result


def install_units(units, replaced):
    for name in replaced:
        target = SYSTEMD / name
        if name not in units:
            target.unlink(missing_ok=True)
            continue
        data, mode = units[name]
        with tempfile.NamedTemporaryFile(dir=SYSTEMD, delete=False) as handle:
            tmp = Path(handle.name)
            try:
                handle.write(data)
                handle.close()
                tmp.chmod(mode)
                tmp.replace(target)
            finally:
                tmp.unlink(missing_ok=True)
        if target.read_bytes() != data:
            raise RuntimeError(f"Не удалось проверить файл systemd: {name}")


def profile(units):
    prefix = next((p for p in PREFIXES if p + "-bot.service" in units), None)
    if not prefix:
        raise RuntimeError("Отсутствует служба бота")
    web, socket = prefix + "-web.service", prefix + "-web.socket"
    path = None
    if web in units or socket in units:
        if web not in units or socket not in units:
            raise RuntimeError("Для панели нужны служба и socket")
        address = re.findall(rb"(?m)^[ \t]*ListenStream[ \t]*=[ \t]*(/[^ \r\n]+)[ \t]*$", units[socket][0])
        if len(address) != 1:
            raise RuntimeError("Невозможно определить Unix socket панели")
        path = os.fsdecode(address[0])
    return prefix, path


def systemctl(*args):
    result = subprocess.run(["systemctl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=75, check=False)
    if result.returncode:
        raise RuntimeError("Ошибка systemctl " + " ".join(args))


def require_idle_broadcasts():
    active = subprocess.run(
        ["systemctl", "list-units", "--plain", "--no-legend",
         "--state=activating,active,reloading,deactivating",
         "vpn-service-broadcast@*.service", "fargovpn-broadcast@*.service", RESUME_UNIT],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=15,
    )
    if active.returncode or active.stdout.strip():
        raise RuntimeError("Перед откатом дождитесь окончания рассылок и проверьте состояние systemd")


def stop_services(units):
    # Stop activation sources before their processes. Leave updater units alone.
    for suffix in ("web.socket", "backup.timer", "reminders.timer", "nginx-guard.service", "web.service",
                   "bot.service", "backup.service", "reminders.service"):
        for name in sorted(units):
            if name.endswith(suffix):
                systemctl("stop", name)


def check_panel(path: str, expected: str) -> None:
    for attempt in range(HEALTH_ATTEMPTS):
        result = subprocess.run(
            ["curl", "--unix-socket", path, "--connect-timeout", "2", "--max-time", "3",
             "--silent", "--fail", "--noproxy", "*", "http://localhost/health"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6, check=False,
        )
        body = result.stdout.strip()
        if result.returncode == 0 and body.startswith(b"OK ") and body.endswith(b" v" + expected.encode()):
            return
        if attempt + 1 < HEALTH_ATTEMPTS:
            time.sleep(1)
    raise RuntimeError(f"Панель не подтвердила /health и версию {expected} через Unix socket")


def bot_configured(target: Path) -> bool:
    """Only an explicitly blank token allows a panel-only first start."""
    try:
        tree = ast.parse((target / "config.py").read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeError, OSError):
        return True
    for node in reversed(tree.body):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "BOT_TOKEN" for t in node.targets):
            return not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                        and not node.value.value.strip())
    return True


def restart_services(units, expected):
    prefix, path = profile(units)
    systemctl("daemon-reload")
    if RESUME_UNIT in units:
        # Boot only. A rollback must not initiate any deliveries.
        systemctl("enable", RESUME_UNIT)
    mandatory = [prefix + "-bot.service"] if not path or bot_configured(update_manager.APP_DIR) else []
    if path:
        mandatory += [prefix + "-web.socket", prefix + "-web.service"]
        if "vpn-service-nginx-guard.service" in units:
            mandatory.append("vpn-service-nginx-guard.service")
    for suffix in ("backup.timer", "reminders.timer"):
        timers = [name for name in sorted(units) if name.endswith(suffix)]
        if timers:
            preferred = prefix + "-" + suffix
            mandatory.append(preferred if preferred in timers else timers[0])
    for unit in mandatory:
        systemctl("enable", unit)
        systemctl("restart", unit)
    if path:
        check_panel(path, expected)
    for unit in mandatory:
        systemctl("is-active", "--quiet", unit)
    if expected and update_manager.current_version() != expected:
        raise RuntimeError("Версия приложения не соответствует снимку")


def run(job_id, backup):
    try:
        with maintenance_lock():
            return _run_locked(job_id, backup)
    except (MaintenanceBusyError, OSError) as error:
        active_job = update_manager.read_status().get("job_id")
        if not active_job or active_job == job_id:
            write(job_id, "failed", 1, "maintenance-lock", "Откат не начался", error=failure_message(error), exit_code=1)
        return 1


def _run_locked(job_id, backup):
    target = update_manager.APP_DIR.resolve()
    work = None
    keep = False
    try:
        write(job_id, "rolling-back", 5, "prepare", "Проверяются снимок приложения и службы")
        original = current_units()
        profile(original)
        incoming = read_units(update_manager._preupdate_systemd_path(backup))
        selected = incoming or original
        _, socket_path = profile(selected)
        # Older archives omitted the job templates. Preserve them, but retire
        # superseded service prefixes and obsolete web activation sources.
        retired = set(original) - set(selected) - TEMPLATES
        touched = set(incoming) | retired
        # Stage beside APP_DIR. The original tree can be put back by rename,
        # independent of free space on /tmp and even after a failed restart.
        work = Path(tempfile.mkdtemp(prefix=".vpn-rollback-", dir=target.parent))
        work.chmod(0o700)
        staged, old = work / "staged", work / "current"
        prepare_files(backup, target, staged)
        require_compatible_holiday_game(target, staged)
        if not incoming and RESUME_UNIT in original and not (staged / "broadcast_checkpoint.py").is_file():
            # A legacy snapshot without a sidecar would otherwise inherit
            # a boot command its worker cannot handle.
            selected = {name: data for name, data in original.items() if name != RESUME_UNIT}
            retired.add(RESUME_UNIT)
            touched.add(RESUME_UNIT)
        version_file = staged / "VERSION"
        expected = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else ""
        if (socket_path or expected) and not re.fullmatch(r"[0-9A-Za-z._+-]{1,64}", expected):
            raise RuntimeError("Нельзя проверить версию снимка")
        before = update_manager.current_version()
        require_idle_broadcasts()
        write(job_id, "rolling-back", 20, "stop-services", "Останавливаются службы")
        starting = False
        try:
            stop_services(original)
            require_idle_broadcasts()
            for name in sorted(retired):
                if name.endswith(ENABLED_SUFFIXES):
                    systemctl("disable", name)
            write(job_id, "rolling-back", 45, "restore-files", "Восстанавливаются файлы и службы")
            keep = True  # Never clean up the only original after an interrupt.
            target.rename(old)
            staged.rename(target)
            install_units(incoming, touched)
            write(job_id, "rolling-back", 82, "restart", "Проверяются службы и версия")
            starting = True
            restart_services(selected, expected)
            # The source can contain newer backups, local data and configuration.
            # Keep it private beside APP_DIR, never under a future app snapshot.
            write(job_id, "completed", 100, "complete",
                  f"Файлы и службы восстановлены. PostgreSQL не менялся. Исходная установка сохранена в {old}",
                  preserved_installation=str(old),
                  version=update_manager.current_version(), finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            return 0
        except Exception as cause:
            try:
                if old.exists():
                    if target.exists():
                        if starting:
                            stop_services(selected)
                            for name in sorted(set(incoming) - set(original)):
                                if name.endswith(ENABLED_SUFFIXES):
                                    systemctl("disable", name)
                        target.rename(work / "failed")
                    old.rename(target)
                    install_units(original, touched)
                restart_services(original, before)
                keep = False
            except Exception as recovery:
                keep = True
                raise RuntimeError(f"{failure_message(cause)}. Возврат требует проверки: {failure_message(recovery)}. Сохранён каталог {work}") from cause
            raise RuntimeError(f"{failure_message(cause)}. Исходная установка возвращена и проверена.") from cause
    except Exception as error:
        write(job_id, "failed", max(1, int(update_manager.read_status().get("progress") or 1)), "failed",
              "Откат не завершён", error=failure_message(error), exit_code=1,
              finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return 1
    finally:
        if work is not None and not keep:
            shutil.rmtree(work, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--backup", required=True)
    args = parser.parse_args()
    return run(args.job_id, update_manager.validate_preupdate_backup(args.backup))


if __name__ == "__main__":
    raise SystemExit(main())
