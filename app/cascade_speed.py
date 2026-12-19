#!/usr/bin/env python3
"""Hourly measurement initiated only by an explicitly provisioned systemd timer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time

ETC = Path("/etc/fargovpn-cascades")
RUN = Path("/run/fargovpn-cascades")
KEYS = ("by", "lv", "de")
ACCOUNT = "fargometric"
LENGTH = 8 * 1024 * 1024
SPEED_COMMAND = "fargo-speed-8"
ENV = {"LC_ALL": "C", "PATH": "/usr/bin:/bin", "HOME": "/"}


def root_file(path, allowed):
    st = path.lstat()
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) not in allowed):
        raise ValueError


def ssh_command(key):
    if key not in KEYS:
        raise ValueError
    host = "fargo-" + key
    args = ["/usr/bin/ssh", "-T", "-F", str(ETC / "ssh_config"), "-l", ACCOUNT]
    for opt in (
        "BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no", "VerifyHostKeyDNS=no",
        "IdentitiesOnly=yes", "IdentityAgent=none", "PasswordAuthentication=no",
        "KbdInteractiveAuthentication=no", "PreferredAuthentications=publickey", "ForwardAgent=no",
        "ClearAllForwardings=yes", "ForwardX11=no", "PermitLocalCommand=no", "ControlMaster=no",
        "ControlPath=none", "Compression=no", "ConnectTimeout=8", "ConnectionAttempts=1",
        "ServerAliveInterval=5", "ServerAliveCountMax=2", "GlobalKnownHostsFile=/dev/null",
        "HostKeyAlias=" + host, "UserKnownHostsFile=" + str(ETC / "known_hosts")
    ):
        args.extend(("-o", opt))
    return args + [host, SPEED_COMMAND]


def secure_dir(folder):
    st = folder.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_gid != 0
            or stat.S_IMODE(st.st_mode) != 0o700):
        raise PermissionError


def measure(proc, payload):
    if len(payload) != LENGTH or proc.stdout.readline(7) != b"READY\n":
        raise ValueError("handshake")
    start = time.perf_counter()
    if proc.stdin.write(payload) != LENGTH:
        raise IOError("short write")
    proc.stdin.flush()
    if proc.stdout.readline(4) != b"OK\n":
        raise ValueError("missing acknowledgement")
    turn = time.perf_counter()
    body = proc.stdout.read(LENGTH)
    finish = time.perf_counter()
    if (len(body) != LENGTH or payload != body or proc.stdout.read(1)
            or proc.wait(timeout=4) or not start < turn < finish):
        raise ValueError("incomplete echo")
    return {"to_exit_mbps": round(LENGTH * 8 / (turn - start) / 1e6, 3),
            "to_moscow_mbps": round(LENGTH * 8 / (finish - turn) / 1e6, 3)}


def run_one(key):
    for name in ("ssh_config", "known_hosts", key + ".key"):
        root_file(ETC / name, {0o600})
    payload = os.urandom(LENGTH)
    with subprocess.Popen(ssh_command(key), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=ENV) as proc:
        timer = threading.Timer(95, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            return measure(proc, payload)
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()


def collect():
    # A missing endpoint must not block tests to the other two.
    report = {"measured_at": int(time.time()), "nodes": {}}
    for key in KEYS:
        try:
            report["nodes"][key] = run_one(key)
        except (ValueError, OSError, subprocess.SubprocessError, EOFError):
            report["nodes"][key] = {}
            print(key + ": measurement unavailable", file=sys.stderr)
    return report


def publish(dest, report):
    with tempfile.NamedTemporaryFile(mode="w", dir=dest.parent, delete=False, encoding="ascii") as f:
        try:
            json.dump(report, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name, dest)
        finally:
            Path(f.name).unlink(missing_ok=True)


def main(args):
    if args != ["--run"]:
        return 64
    import fcntl
    if os.geteuid() != 0:
        return 77
    os.umask(0o077)
    RUN.mkdir(mode=0o700, exist_ok=True)
    secure_dir(RUN)
    secure_dir(ETC)
    fd = os.open(RUN / ".hourly", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        hour = str(int(time.time()) // 3600).encode("ascii")
        if lock.read(32) == hour:
            return 0
        lock.seek(0)
        lock.truncate()
        lock.write(hour)
        lock.flush()
        report = collect()
        publish(RUN / "speed.json", report)
        return 0 if all(report["nodes"].values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
