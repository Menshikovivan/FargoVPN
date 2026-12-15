"""Verify libpq argv, environment isolation and passfile lifetime without real credentials."""
import os
from pathlib import Path
import shutil
import stat
import subprocess
import traceback

import pytest
from psycopg.conninfo import conninfo_to_dict

from pg_cli import connection_options, connection_url, pg_integer, postgres_cli, run_pg_cli

MARKER = "FixtureMarker5316"
URI = f"postgresql+psycopg://qa:{MARKER}%3Ax%5Cy%40z@[::1]:5433/demo?sslmode=verify-full&sslrootcert=%2Ftrusted%2Fca.pem"


@pytest.mark.parametrize("suffix", ["", "?"])
def test_queryless_uri_does_not_require_a_dummy_option(suffix):
    dsn = "postgresql://fixture@localhost/test" + suffix
    assert connection_options(dsn) == {"user": "fixture", "host": "localhost", "dbname": "test"}
    with postgres_cli(dsn) as (safe, env):
        assert conninfo_to_dict(safe) == connection_options(dsn)
        assert not Path(env["PGPASSFILE"]).read_bytes()


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_credentials_are_short_lived_and_never_reported(monkeypatch, outcome):
    for key in ("PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGOPTIONS", "DATABASE_URL", "FARGOVPN_DATABASE_URL",
                "XUI_DB_DSN", "BOT_TOKEN", "TEST_SECRET"):
        monkeypatch.setenv(key, MARKER)
    paths = []

    def run(command, *, env, **kwargs):
        assert command[0] == "psql" and "--no-password" in command and "--no-psqlrc" in command
        assert MARKER not in repr(command) + repr(env) and "PGPASSWORD" not in env
        cli = conninfo_to_dict(command[command.index("--dbname") + 1])
        assert cli["sslmode"] == "verify-full" and cli["sslrootcert"] == "/trusted/ca.pem"
        assert cli["host"] == "::1" and cli["port"] == "5433" and "password" not in cli
        path = Path(env["PGPASSFILE"])
        paths.append(path)
        if os.name == "posix":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert path.read_text().strip() == r"\:\:1:5433:demo:qa:" + MARKER + r"\:x\\y@z"
        if outcome == "failure":
            raise subprocess.CalledProcessError(2, command, stderr=MARKER)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 1, stderr=MARKER)
        return subprocess.CompletedProcess(command, 0, stdout="1\n")

    monkeypatch.setattr(subprocess, "run", run)
    if outcome == "success":
        assert pg_integer(URI, "SELECT 1", timeout=1) == 1
    else:
        with pytest.raises(RuntimeError) as error:
            pg_integer(URI, "SELECT 1", timeout=1)
        assert MARKER not in "".join(traceback.format_exception(error.value))
    assert len(paths) == 1 and not paths[0].exists() and not paths[0].parent.exists()


@pytest.mark.parametrize("dsn", [
    "postgresql://qa:secret@/demo?host=%2Ftmp%2Fpg&port=5544",
    "postgresql+psycopg2://qa:secret@%2Ftmp%2Fpg:5544/demo",
    "user=qa password='secret' dbname=demo host=/tmp/pg port=5544",
])
def test_socket_and_keyword_dsn(dsn):
    with postgres_cli(dsn) as (safe, env):
        details = conninfo_to_dict(safe)
        assert details == dict(host="/tmp/pg", port="5544", user="qa", dbname="demo")
        assert Path(env["PGPASSFILE"]).read_text().strip() == "*:5544:demo:qa:secret"
    assert conninfo_to_dict(connection_url(connection_options(dsn), with_password=True))["password"] == "secret"


@pytest.mark.parametrize("dsn", [
    f"postgresql://qa@localhost/demo?{key}={MARKER}"
    for key in ("password", "passfile", "sslpassword", "service", "options", "unknown", "user")
] + [
    f"postgresql://qa:{MARKER}%0Abad@localhost/demo",
    f"postgresql://qa:{MARKER}@localhost:bad/demo",
    f"postgresql://qa:{MARKER}@localhost/demo?sslmode=require&sslmode=disable",
    f"postgresql://qa:{MARKER}@localhost/demo?sslmode",
    f"bad={MARKER}",
])
def test_bad_inputs_do_not_reach_subprocess_or_diagnostics(dsn, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("invalid DSN reached libpq"))
    with pytest.raises(ValueError) as error:
        run_pg_cli(dsn, "pg_dump", "--schema-only", timeout=1)
    assert MARKER not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("transport", ["SOCKET", "TCP"])
def test_disposable_cli_roundtrip(transport, tmp_path):
    dsn = os.environ.get(f"FARGOVPN_TEST_CLI_{transport}_DSN")
    if not dsn or not all(shutil.which(exe) for exe in ("pg_dump", "psql")):
        pytest.skip("requires explicitly configured disposable CLI database and both client programs")
    options = connection_options(dsn)
    host = options.get("host") or options.get("hostaddr") or ""
    assert (not host or host.startswith("/")) == (transport == "SOCKET")
    assert pg_integer(dsn, "SELECT 1", timeout=30) == 1
    output = tmp_path / "schema.sql"
    run_pg_cli(dsn, "pg_dump", "--schema-only", "--no-owner", "--file", str(output), timeout=90)
    assert output.stat().st_size > 64


@pytest.mark.parametrize("detail", ["ERROR: 23503:", "violates foreign key constraint"])
def test_psql_foreign_key_diagnostic_is_a_fixed_category(monkeypatch, detail):
    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(3, command, stderr=detail + " " + MARKER)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="foreign key constraint") as error:
        run_pg_cli(URI, "psql", "--file", "fixture.sql", timeout=10)
    assert MARKER not in "".join(traceback.format_exception(error.value))
