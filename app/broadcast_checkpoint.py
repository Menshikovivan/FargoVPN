"""Private, durable cursor for a sequential Telegram broadcast.

Only one sender may advance the cursor. An unresolved POST consumes its slot
on recovery because Telegram cannot deduplicate a second request for us.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


def sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_json(path: Path, data: dict[str, Any], *, durable: bool = True) -> None:
    fd, name = tempfile.mkstemp(prefix=".broadcast-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(name, path)
        if durable:
            sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def fingerprint(manifest: dict[str, Any]) -> str:
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class Cursor:
    manifest_hash: str
    delivered: int = 0
    failed: int = 0
    uncertain: int = 0
    in_flight: bool = False
    retry_at: int = 0
    resume_count: int = 0
    outages: int = 0
    file_id: str = ""

    @property
    def processed(self) -> int:
        return self.delivered + self.failed + self.uncertain

    def save(self, directory: Path) -> None:
        atomic_json(directory / "delivery.json", asdict(self))

    @classmethod
    def load(cls, directory: Path, manifest: dict[str, Any], status: dict[str, Any]) -> Cursor:
        # Never construct a fresh, empty cursor on a recovery path.
        data = json.loads((directory / "delivery.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid broadcast checkpoint")
        cursor = cls(**data)
        total = len(manifest["recipients"])
        if (cursor.manifest_hash != fingerprint(manifest)
                or type(cursor.in_flight) is not bool or not isinstance(cursor.file_id, str)
                or any(type(data[k]) is not int or data[k] < 0 for k in (
                    "delivered", "failed", "uncertain", "retry_at", "resume_count", "outages"))
                or any(status.get(k, 0) > data[k] for k in ("delivered", "failed", "uncertain"))
                or total != status.get("total") or not total
                or cursor.processed < status.get("processed", 0)
                or cursor.processed + int(cursor.in_flight) > total):
            raise ValueError("Inconsistent broadcast checkpoint")
        return cursor
