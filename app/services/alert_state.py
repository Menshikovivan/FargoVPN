"""Atomic snapshot of server incidents and the pending delivery queue."""

import errno
import json
import os
from pathlib import Path
import stat
import tempfile


MAX_BYTES = 16 * 1024 * 1024


def _check(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or (os.name == "posix" and (info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022))):
        raise PermissionError("unsafe alert snapshot")
    _size(info.st_size)


def _size(n):
    if n > MAX_BYTES:
        raise OSError(errno.EFBIG, "alert snapshot exceeds byte limit")


def _validate(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("active"), list):
        raise ValueError("invalid alert snapshot")
    return payload


def load(path):
    path = Path(path)
    original = path.lstat()
    _check(original)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as stream:
        current = os.fstat(stream.fileno())
        _check(current)
        if not os.path.samestat(original, current):
            raise PermissionError("alert snapshot changed during open")
        raw = stream.read(MAX_BYTES + 1)
    _size(len(raw))
    return _validate(json.loads(raw))


def save(path, payload):
    """Keep the previous snapshot on capacity, serialization or staging failure."""
    path = Path(path)
    try:
        raw = json.dumps(_validate(payload), separators=(",", ":"), ensure_ascii=False,
                         allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise OSError(errno.EINVAL, "invalid alert snapshot") from exc
    _size(len(raw))
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        pass
    else:
        _check(existing)
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(temporary.name)
    try:
        with temporary:
            temporary.write(raw)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)
