"""Read the panel host's service state without relying on 3x-ui integration."""
import subprocess
import threading
import time

_LOCK = threading.Lock()
_snapshot = None
_LABELS = {
    "active": "Активен", "inactive": "Остановлен", "failed": "Сбой",
    "activating": "Запускается", "deactivating": "Останавливается",
    "reloading": "Перезагружается", "not-found": "Служба не найдена",
    "masked": "Заблокирован", "unknown": "Нет данных",
}


def _read_state() -> str:
    try:
        result = subprocess.run(
            ["systemctl", "show", "fail2ban.service", "--property=LoadState,ActiveState"],
            capture_output=True, timeout=2, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if result.returncode:
        return "unknown"
    fields = dict(line.split("=", 1) for line in result.stdout.decode("utf-8", "replace").splitlines() if "=" in line)
    load, state = fields.get("LoadState"), fields.get("ActiveState")
    if load in {"not-found", "masked"} and state != "active":
        return load
    if load == "loaded" and state in {"active", "inactive", "failed", "activating", "deactivating", "reloading"}:
        return state
    return "unknown"


def host_fail2ban() -> dict:
    """One bounded, read-only host probe shared by concurrent panel requests."""
    global _snapshot
    with _LOCK:
        if _snapshot is None or time.monotonic() >= _snapshot[0]:
            state = _read_state()
            _snapshot = (time.monotonic() + 10, state)
        state = _snapshot[1]
    return {"source": "systemd", "status": state, "label": _LABELS[state]}
