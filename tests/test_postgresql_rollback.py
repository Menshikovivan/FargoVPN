import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid

import pytest
from pg_cli import postgres_cli

spec = importlib.util.spec_from_file_location("postgresql_rollback", Path(__file__).resolve().parents[1] / "app/postgresql_rollback.py")
rollback = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollback)


@pytest.fixture(autouse=True)
def isolate_database_selection(monkeypatch):
    # Never select an ambient developer or service database in these tests.
    monkeypatch.delenv("FARGOVPN_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)


@pytest.mark.parametrize("env,expected", [
    ({}, "last"),
    ({"DATABASE_URL": "general"}, "general"),
    ({"DATABASE_URL": "general", "FARGOVPN_DATABASE_URL": "specific"}, "specific"),
])
def test_snapshot_uses_the_effective_database(tmp_path, monkeypatch, env, expected):
    def address(name):
        return f"postgresql://qa:fixture@localhost/{name}"

    text = "DATABASE_URL = ''\nDATABASE_URL: str = " + repr(address("last")) + "\n"
    (tmp_path / "config.py").write_text(text, encoding="utf-8")
    for key, name in env.items():
        monkeypatch.setenv(key, address(name))
    addresses = []

    def dump(dsn, program, *args, stdout, **kwargs):
        addresses.append(dsn)
        stdout.write(b"synthetic " * 20)

    monkeypatch.setattr(rollback, "run_pg_cli", dump)
    rollback.snapshot(tmp_path, tmp_path / "candidate")
    assert addresses == [address(expected)]
    meta = json.loads((tmp_path / "candidate.json").read_text())
    assert meta["postgresql"] and meta["dsn"] == address(expected)


@pytest.mark.parametrize("mutation", [
    "DATABASE_URL = make_url('private-marker')",
    "if enabled:\n    DATABASE_URL = 'private-marker'",
    "DATABASE_URL += 'private-marker'",
    "globals()['DATABASE_URL'] = 'private-marker'",
    "from another_config import DATABASE_URL",
])
def test_dynamic_database_does_not_snapshot_an_earlier_value(tmp_path, mutation, monkeypatch):
    text = "DATABASE_URL = 'postgresql://qa@localhost/old'\n" + mutation
    (tmp_path / "config.py").write_text(text, encoding="utf-8")
    monkeypatch.setattr(rollback, "run_pg_cli", lambda *a, **k: pytest.fail("unverified database"))
    with pytest.raises(ValueError) as exc:
        rollback.snapshot(tmp_path, tmp_path / "candidate")
    assert "private-marker" not in str(exc.value)
    assert not list(tmp_path.glob("candidate.*"))
    override = "postgresql://qa@localhost/explicit"
    monkeypatch.setenv("FARGOVPN_DATABASE_URL", override)
    assert rollback.configured_dsn(tmp_path) == override


def test_environment_only_database_is_not_skipped(tmp_path, monkeypatch):
    value = "postgresql://qa@localhost/active"
    (tmp_path / "config.py").write_text("DATABASE_URL = ''\n", encoding="utf-8")
    monkeypatch.setenv("FARGOVPN_DATABASE_URL", value)
    assert rollback.configured_dsn(tmp_path) == value


def test_connection_hides_password_and_preserves_ssl():
    with postgres_cli("postgresql+psycopg://user:p%40ss@127.0.0.1:5432/app?sslmode=require") as (safe, env):
        assert safe == "postgresql://user@127.0.0.1:5432/app?sslmode=require"
        assert "PGPASSWORD" not in env and env["PGCONNECT_TIMEOUT"] == "10"
        path = Path(env["PGPASSFILE"])
        assert path.read_text().strip() == "127.0.0.1:5432:app:user:p@ss"
    assert not path.exists()


def test_snapshot_failure_never_commits_metadata(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.py").write_text("DATABASE_URL = 'postgresql://user:secret@localhost/app'\n")
    def fail(*args, **kwargs):
        kwargs["stdout"].write(b"incomplete")
        raise subprocess.CalledProcessError(1, "pg_dump")
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="pg_dump"):
        rollback.snapshot(app, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot.json").exists()
    assert not (tmp_path / "snapshot.sql.part").exists()


def test_restore_uses_one_transaction_and_cleans_private_script(tmp_path, monkeypatch):
    dump = tmp_path / "snapshot.sql"
    dump.write_text("CREATE SCHEMA public;\nCREATE TABLE public.old_data (id integer);\n")
    dump.chmod(0o600)
    metadata = tmp_path / "snapshot.json"
    metadata.write_text(json.dumps({"postgresql": True, "dsn": "postgresql://u:secret@localhost/db", "sha256": rollback.digest(dump)}))
    metadata.chmod(0o600)
    def check(command, **kwargs):
        assert "--single-transaction" in command
        assert "ON_ERROR_STOP=1" in command
        assert "secret" not in " ".join(command)
        content = Path(command[-1]).read_text()
        assert content.startswith("DROP SCHEMA IF EXISTS public CASCADE;\nCREATE SCHEMA public;")
        raise subprocess.CalledProcessError(1, "psql")
    monkeypatch.setattr(subprocess, "run", check)
    with pytest.raises(RuntimeError, match="psql"):
        rollback.restore(tmp_path / "snapshot")
    assert not list(tmp_path.glob(".rollback-*.sql"))


def test_tampered_dump_is_rejected_before_psql(tmp_path, monkeypatch):
    dump = tmp_path / "snapshot.sql"
    dump.write_text("original")
    dump.chmod(0o600)
    metadata = tmp_path / "snapshot.json"
    metadata.write_text(json.dumps({"postgresql": True, "dsn": "postgresql://u:p@localhost/db", "sha256": rollback.digest(dump)}))
    metadata.chmod(0o600)
    dump.write_text("tampered SQL")
    def forbidden(*args, **kwargs):
        raise AssertionError("psql must never run for a changed snapshot")
    monkeypatch.setattr(subprocess, "run", forbidden)
    with pytest.raises(ValueError, match="checksum mismatch"):
        rollback.restore(tmp_path / "snapshot")


def test_real_postgresql_rollback_and_failed_restore_atomicity(tmp_path):
    """Creates and drops its OWN temporary DB, never touches an existing DB."""
    admin_dsn = os.environ.get("FARGOVPN_TEST_ADMIN_DSN")
    if not admin_dsn or not shutil.which("pg_dump") or not shutil.which("psql"):
        pytest.skip("requires PostgreSQL client tools and FARGOVPN_TEST_ADMIN_DSN")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    name = "fargovpn_rollback_test_" + uuid.uuid4().hex[:12]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'rollback-test-password'").format(sql.Identifier(name)))
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(name)))
        try:
            dsn = make_conninfo(admin_dsn, dbname=name, user=name, password="rollback-test-password")
            # The installer uses URLs; integration may receive libpq conninfo.
            details = psycopg.conninfo.conninfo_to_dict(dsn)
            from urllib.parse import quote
            url = "postgresql://{}:{}@{}:{}/{}".format(quote(details["user"], safe=""), quote(details.get("password", ""), safe=""), details.get("host", "127.0.0.1"), details.get("port", "5432"), name)
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE TABLE users (id integer PRIMARY KEY, value text)")
                conn.execute("INSERT INTO users VALUES (1, 'before')")
                conn.execute("CREATE VIEW original_view AS SELECT * FROM users")
                app = tmp_path / "app"
                app.mkdir()
                (app / "config.py").write_text("DATABASE_URL = " + repr(url))
                prefix = tmp_path / "snapshot"
                rollback.snapshot(app, prefix)
                conn.execute("UPDATE users SET value='after'")
                conn.execute("ALTER TABLE users ADD COLUMN new_column integer")
                conn.execute("CREATE TABLE new_table (id integer)")
                rollback.restore(prefix)
                assert conn.execute("SELECT * FROM users").fetchall() == [(1, "before")]
                assert conn.execute("SELECT * FROM original_view").fetchall() == [(1, "before")]
                assert conn.execute("SELECT to_regclass('public.new_table')").fetchone()[0] is None
                with prefix.with_suffix(".sql").open("a") as stream:
                    stream.write("\nTHIS IS INVALID SQL;\n")
                # Re-sign the intentionally invalid trusted fixture to test SQL
                # transaction atomicity separately from integrity rejection.
                metadata_path = prefix.with_suffix(".json")
                metadata = json.loads(metadata_path.read_text())
                metadata["sha256"] = rollback.digest(prefix.with_suffix(".sql"))
                metadata_path.write_text(json.dumps(metadata))
                with pytest.raises(RuntimeError, match="psql"):
                    rollback.restore(prefix)
                assert conn.execute("SELECT * FROM users").fetchall() == [(1, "before")]
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))
