"""Only an actual legacy game paired with the migrated database needs a guard."""
from contextlib import contextmanager
import sys
from types import SimpleNamespace

import pytest

from test_rollback_worker_safety import APP, archive, fixture


# Same SQL shape as the shipped 5.4.0 module. Never run archived Python.
LEGACY = b'''raise AssertionError("archived module executed")
sql = """INSERT INTO holiday_plays(player_id,play_date,owner_id,guess,drawn,state,profile_hash)
         VALUES(?,?,?,?,?,?,?) ON CONFLICT(player_id,play_date) DO NOTHING"""
'''


def stage(f, game):
    archive(f.side.with_name("pre_update_1.tar.gz"), {
        "app/main.py": b"# previous", "app/config.py": b"DATABASE_URL = 'invalid-staged-target'",
        "app/holiday_game.py": game, "app/VERSION": b"5.3.15",
    })


@pytest.fixture
def database(fixture, monkeypatch):
    f = fixture
    monkeypatch.delenv("FARGOVPN_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    f.installed_config = "DATABASE_URL = 'postgresql+psycopg://tester@localhost/installed'"
    (f.target / "config.py").write_text(f.installed_config)
    f.probes = []
    f.multiple = True

    @contextmanager
    def connect(**options):
        assert options["dbname"] == "installed"
        assert "default_transaction_read_only=on" in options["options"]
        assert options["connect_timeout"] == 5 and "statement_timeout=" in options["options"]

        def execute(query):
            assert query.strip().startswith("SELECT EXISTS")
            assert "public.holiday_plays" in query and "attempt_no" in query and "contype='p'" in query
            f.probes.append(query)
            if f.multiple is None:
                raise RuntimeError("PRIVATE_DRIVER_DETAIL")
            return SimpleNamespace(fetchone=lambda: (f.multiple,))
        yield SimpleNamespace(execute=execute)

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))
    return f


@pytest.mark.parametrize("multiple", [True, None])
def test_old_game_blocked_before_service_stop(database, multiple):
    f = database
    f.multiple = multiple
    stage(f, LEGACY)
    assert f.run() == 1
    assert len(f.probes) == 1 and not f.calls
    assert (f.target / "config.py").read_text() == f.installed_config
    assert (f.target / "main.py").read_text() == "# original"
    assert {p.name: p.read_bytes() for p in f.units.iterdir()} == f.original
    assert f.reports[-1]["state"] == "failed"
    error = f.reports[-1]["error"]
    assert "Службы не остановлены" in error
    if multiple:
        assert "5.4.1" in error and "отдельном стенде" in error and "оплаты и призы" in error
    else:
        assert "Проверьте подключение" in error
    assert "PRIVATE_DRIVER_DETAIL" not in repr(f.reports)
    assert "tester@" not in repr(f.reports)


def test_old_game_allowed_with_original_key(database):
    f = database
    f.multiple = False
    stage(f, LEGACY)
    assert f.run() == 0
    assert len(f.probes) == 1 and f.reports[-1]["state"] == "completed"


def test_current_game_needs_no_query_even_with_old_version_label(database):
    f = database
    stage(f, (APP / "holiday_game.py").read_bytes() + b"\n# INSERT INTO holiday_plays(player_id,play_date)")
    assert f.run() == 0
    assert not f.probes and f.reports[-1]["state"] == "completed"
