"""Migration argument and report checks. No PostgreSQL or actual user config."""
import ast
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import traceback
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


APP = Path(__file__).resolve().parents[1] / "app"
INSTALLER = (APP / "install.sh").read_text(encoding="utf-8")
MARKER = "FAKE_MIGRATION_MARKER"
DSN = f"postgresql+psycopg://user:{MARKER}@host/demo?tag={MARKER}"


@pytest.fixture
def migration(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    fake_db = SimpleNamespace(dispose=Mock(), connect=Mock(side_effect=RuntimeError(DSN)))
    monkeypatch.setitem(sys.modules, "db", fake_db)
    spec = importlib.util.spec_from_file_location("migration_under_test", APP / "migration_tool.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with sqlite3.connect("fixture.db") as db:
        db.execute("CREATE TABLE fixture(id INTEGER PRIMARY KEY)")
    db.close()
    monkeypatch.setattr(sys, "argv", ["migration_tool.py", "--sqlite", "fixture.db", "--failure-report", "failure.json"])
    return module


@pytest.mark.parametrize("legacy", [False, True])
def test_failure_redacts_cli_reports_and_environment(migration, monkeypatch, capsys, legacy):
    monkeypatch.setenv("DATABASE_URL", "prior-database")
    monkeypatch.setenv("FARGOVPN_DATABASE_URL", "prior-override")
    if legacy:
        sys.argv.extend(["--dsn", DSN])
    else:
        sys.argv.append("--dsn-stdin")
        monkeypatch.setattr(sys, "stdin", io.StringIO(DSN + "\n"))
    with pytest.raises(SystemExit) as failure:
        migration.main()
    migration.database_adapter.connect.assert_called_once()
    assert os.environ["DATABASE_URL"] == "prior-database"
    assert os.environ["FARGOVPN_DATABASE_URL"] == "prior-override"
    output = "".join(capsys.readouterr()) + "".join(traceback.format_exception(failure.value))
    assert MARKER not in output
    for filename in ("failure.json", "migration_report.json"):
        content = Path(filename).read_text(encoding="utf-8")
        assert MARKER not in content
        report = json.loads(content)
        assert report["error"]["type"] == "RuntimeError" and report["stage"] == "connect_postgresql"


@pytest.mark.parametrize("legacy", [False, True])
def test_stdin_and_old_flag_keep_the_same_target(migration, monkeypatch, legacy):
    invoke = Mock(return_value={"status": "PASS"})
    monkeypatch.setattr(migration, "migrate", invoke)
    if legacy:
        sys.argv.extend(["--dsn", DSN])
    else:
        sys.argv.append("--dsn-stdin")
        monkeypatch.setattr(sys, "stdin", io.StringIO(DSN))
    assert migration.main() == 0
    assert invoke.call_args.args[1] == DSN


@pytest.mark.parametrize("payload", ["", "\n", DSN + "\n" + DSN, DSN + "\0"])
def test_empty_or_ambiguous_stdin_cannot_start_migration(migration, monkeypatch, payload):
    sys.argv.append("--dsn-stdin")
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    with pytest.raises(SystemExit):
        migration.main()
    migration.database_adapter.connect.assert_not_called()


def test_manifest_only_does_not_read_credentials(migration):
    sys.argv.append("--manifest-only")
    assert migration.main() == 0
    migration.database_adapter.connect.assert_not_called()


def installer_helpers(**env):
    section = INSTALLER.split('export FARGOVPN_DATABASE_URL="$DATABASE_URL"', 1)[1]
    code = section.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    tree = ast.parse(code)
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {"postgres_driver_url", "run_migration", "probe_configured_postgresql"}]
    exec(compile(tree, "installer_helpers", "exec"), env)
    return SimpleNamespace(**env)


def test_installer_does_not_put_dsn_in_argv_or_env():
    assert INSTALLER.count('"--dsn-stdin"') == 2 and '"--dsn", dsn' not in INSTALLER
    run = Mock()
    env = dict(TARGET="test", FARGOVPN_DATABASE_URL=DSN, DATABASE_URL=DSN)
    helper = installer_helpers(os=SimpleNamespace(environ=env), subprocess=SimpleNamespace(run=run), re=re)
    helper.run_migration(["python", "migration_tool.py", "--dsn-stdin"], DSN)
    assert MARKER not in repr(run.call_args.args) and MARKER not in repr(run.call_args.kwargs["env"])
    assert run.call_args.kwargs["input"] == DSN
    assert helper.postgres_driver_url(DSN + "+psycopg") == DSN.replace("+psycopg://", "://") + "+psycopg"


def test_unavailable_database_is_not_replaced(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=Mock(side_effect=ValueError(DSN))))
    helpers = installer_helpers(re=re, sys=sys)
    assert helpers.probe_configured_postgresql(DSN) == (False, 0, 0)
    stderr = capsys.readouterr().err
    assert MARKER not in stderr and "ValueError" in stderr
    guard = INSTALLER.split("if configured_dsn and not pg_reachable:", 1)[1].split("\n\n", 1)[0]
    assert "raise SystemExit" in guard
