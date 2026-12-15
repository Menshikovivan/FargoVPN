"""Shared adapter transaction for the modules that still use sqlite-compatible rows."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3


@contextmanager
def transaction(adapter, db_path, *, timeout: int):
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = adapter.connect(str(path), timeout=timeout)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={int(timeout) * 1000}")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
