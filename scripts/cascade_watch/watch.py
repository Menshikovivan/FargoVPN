#!/usr/bin/env python3
"""One external check of three fixed SOCKS5 routes. No panel dependencies."""
import argparse
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

ROUTES = {"by": "Беларусь", "lv": "Латвия", "de": "Германия"}
FAILURES = 3
RECOVERIES = 2
MAX_PENDING = 9999
STATE = Path("/var/lib/fargovpn-cascade-watch/state.json")
CONFIG = Path("/etc/fargovpn-cascade-watch/routes.json")


def load_config(path):
    config = json.loads(path.read_text(encoding="utf-8"))
    if set(config) != {"endpoint", "admin_id", "routes"} or set(config["routes"]) != set(ROUTES):
        raise ValueError("config keys")
    # Plain HTTPS URL only. No userinfo, query tokens, curl ranges or fragments.
    if not re.fullmatch(r"https://(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}(?:/[\w./-]*)?",
                        config["endpoint"], flags=re.ASCII):
        raise ValueError("endpoint")
    if type(config["admin_id"]) is not int or not 0 < config["admin_id"] < 2**52:
        raise ValueError("one private chat is required")
    ports, exits = set(), set()
    for route in config["routes"].values():
        if set(route) != {"port", "expected_ip"}:
            raise ValueError("route keys")
        port, expected = route["port"], route["expected_ip"]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("port")
        if not isinstance(expected, str) or "%" in expected:
            raise ValueError("expected IP")
        route["expected_ip"] = ipaddress.ip_address(expected)
        ports.add(port)
        exits.add(route["expected_ip"])
    if len(ports) != len(ROUTES) or len(exits) != len(ROUTES):
        raise ValueError("each exit must be distinct")
    return config


def probe(endpoint, route):
    command = [
        "/usr/bin/curl", "--disable", "--silent", "--fail", "--globoff",
        "--proto", "=https", "--connect-timeout", "4", "--max-time", "10",
        "--max-filesize", "128", "--noproxy", "",
        "--socks5-hostname", f"127.0.0.1:{route['port']}",
        "--write-out", "\n%{http_code}", "--url", endpoint,
    ]
    try:
        response = subprocess.run(command, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=12, check=False)
        if response.returncode:
            return "transport"
        body, _, code = response.stdout.rpartition(b"\n")
        if code != b"200" or len(body) > 128 or b"%" in body:
            return "response"
        actual = ipaddress.ip_address(body.decode("ascii").strip())
        return "ok" if actual == route["expected_ip"] else "mismatch"
    except (OSError, subprocess.TimeoutExpired):
        return "transport"
    except ValueError:
        return "response"


def telegram(token, admin, message):
    # Keep the token out of argv, environment, state, redirects and exception logs.
    connection = http.client.HTTPSConnection("api.telegram.org", timeout=8)
    try:
        connection.request("POST", "/bot" + token + "/sendMessage",
                           body=urlencode({"chat_id": admin, "text": message}),
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        response = connection.getresponse()
        if response.status != 200:
            return False
        result = json.loads(response.read(65536))
        return result["ok"] is True and result["result"]["chat"]["id"] == admin
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
        return False
    finally:
        connection.close()


def _owner(admin):
    return hashlib.sha256(f"telegram:{admin}".encode("ascii")).hexdigest()


def _initial():
    return {key: {"down": False, "streak": 0, "pending": 0} for key in ROUTES}


def load_state(path, admin):
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _initial()
    if not isinstance(saved, dict):
        raise ValueError("state")
    # Legacy files don't identify the recipient. Reconfirm current conditions
    # from scratch instead of forwarding another administrator's incidents.
    if set(saved) == set(ROUTES):
        return _initial()
    if set(saved) != {"owner", "routes"}:
        raise ValueError("state")
    if saved["owner"] != _owner(admin):
        return _initial()
    state = saved["routes"]
    if not isinstance(state, dict) or set(state) != set(ROUTES):
        raise ValueError("state")
    for item in state.values():
        if (not isinstance(item, dict) or set(item) != {"down", "streak", "pending"}
                or type(item["down"]) is not bool or type(item["streak"]) is not int
                or type(item["pending"]) is not int or not 0 <= item["pending"] <= MAX_PENDING
                or not 0 <= item["streak"] < (RECOVERIES if item["down"] else FAILURES)):
            raise ValueError("state")
    return state


def save_state(path, state, admin):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".watch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"owner": _owner(admin), "routes": state}, file, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def advance(item, failed):
    if failed == item["down"]:
        item["streak"] = 0
        return
    item["streak"] += 1
    if item["streak"] >= (FAILURES if failed else RECOVERIES):
        # Confirmed transitions alternate. Store a bounded count and last
        # state so even a short outage during Telegram downtime is reported.
        item.update(down=failed, streak=0, pending=min(MAX_PENDING, item["pending"] + 1))


def describe(item):
    status = "проверка не проходит" if item["down"] else "работа восстановлена"
    count = item["pending"]
    if count > 1:
        prior = "работа восстанавливалась" if item["down"] else "проверка не проходила"
        status = f"{prior}, затем {status}"
        if count > 2:
            total = f"не менее {count}" if count == MAX_PENDING else str(count)
            status = f"смен состояния за время задержки — {total}. Последние два события — {status}"
    return status


def check(config, token=None, state_path=STATE):
    dry_run = token is None
    state = None if dry_run else load_state(state_path, config["admin_id"])
    failures = False
    for key, name in ROUTES.items():
        result = probe(config["endpoint"], config["routes"][key])
        print(name, result, flush=True)
        failures |= result != "ok"
        if not dry_run:
            advance(state[key], result != "ok")
    if dry_run:
        return 1 if failures else 0

    save_state(state_path, state, config["admin_id"])
    changes = [key for key, item in state.items() if item["pending"]]
    if changes:
        lines = ["FargoVPN · проверка каскадов"]
        for key in sorted(changes):
            lines.append(f"{ROUTES[key]} — {describe(state[key])}")
        if not telegram(token, config["admin_id"], "\n".join(lines)):
            print("Уведомление отложено до следующей проверки.", file=sys.stderr)
            return 2
        for key in changes:
            state[key]["pending"] = 0
        save_state(state_path, state, config["admin_id"])
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Probe only, no Telegram or state access")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    try:
        if args.dry_run:
            return check(load_config(args.config or CONFIG))
        credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
        config = load_config(args.config or (credentials / "routes.json"))
        token = (credentials / "bot-token").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9]+:[\w-]{20,128}", token, flags=re.ASCII):
            raise ValueError("token")
        return check(config, token)
    except Exception:
        # Third-party errors may contain credentials, URLs or probe results.
        print("Сбой проверки. Проверьте конфигурацию, секрет и состояние службы.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
