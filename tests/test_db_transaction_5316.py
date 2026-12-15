import sqlite3
from unittest.mock import Mock
import pytest
from db_transaction import transaction


@pytest.mark.parametrize("timeout", [20, 30])
@pytest.mark.parametrize("fault", [None, "setup", "body", "commit"])
def test_adapter_transaction(tmp_path, timeout, fault):
    adapter = Mock()
    conn = adapter.connect.return_value
    if fault == "setup":
        conn.execute.side_effect = ValueError("setup")
    if fault == "commit":
        conn.commit.side_effect = ValueError("commit")
    path = tmp_path / "subdir" / "test.db"
    try:
        with transaction(adapter, path, timeout=timeout) as active:
            assert active is conn and conn.row_factory is sqlite3.Row
            if fault == "body":
                raise ValueError("body")
    except ValueError as exc:
        assert str(exc) == fault
    else:
        assert fault is None
    adapter.connect.assert_called_once_with(str(path), timeout=timeout)
    conn.execute.assert_called_once_with(f"PRAGMA busy_timeout={timeout*1000}")
    assert conn.commit.call_count == int(fault in {None, "commit"})
    assert conn.rollback.call_count == int(bool(fault))
    conn.close.assert_called_once()


def test_sqlite_roundtrip(tmp_path):
    path = tmp_path / "test.db"
    with transaction(sqlite3, path, timeout=20) as c:
        c.execute("CREATE TABLE sample (n INTEGER)")
        c.execute("INSERT INTO sample VALUES (1)")
    with pytest.raises(RuntimeError):
        with transaction(sqlite3, path, timeout=30) as c:
            c.execute("INSERT INTO sample VALUES (2)")
            raise RuntimeError("cancel")
    with transaction(sqlite3, path, timeout=20) as c:
        assert c.execute("SELECT COUNT(*) AS total FROM sample").fetchone()["total"] == 1
