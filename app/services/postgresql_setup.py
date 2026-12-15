"""Verify that the two supported PostgreSQL bootstrap paths are identical."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path


def verify_postgresql_setup(read_bytes: Callable[[str], bytes]) -> None:
    paths = ("scripts/setup_postgresql.sh", "app/scripts/setup_postgresql.sh")
    try:
        primary, bundled = map(read_bytes, paths)
    except (OSError, KeyError) as error:
        raise ValueError("Не найдены обе копии scripts/setup_postgresql.sh") from error
    if not primary or not isinstance(primary, bytes) or not isinstance(bundled, bytes) or primary != bundled:
        raise ValueError("Пустые или различающиеся копии scripts/setup_postgresql.sh")


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    verify_postgresql_setup(lambda path: (root / path).read_bytes())
