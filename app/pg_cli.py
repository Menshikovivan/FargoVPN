"""Short-lived credentials for pg_dump and psql, including pre-install rollback."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit


_OPTIONS = {
    "host", "hostaddr", "port", "dbname", "user", "connect_timeout", "target_session_attrs",
    "sslmode", "sslcert", "sslkey", "sslrootcert", "sslcrl", "sslcrldir", "sslsni",
    "ssl_min_protocol_version", "ssl_max_protocol_version", "sslnegotiation",
    "channel_binding", "gssencmode", "keepalives", "keepalives_idle", "keepalives_interval",
    "keepalives_count", "tcp_user_timeout",
}


def connection_options(dsn: str) -> dict[str, str]:
    """Parse only documented connection fields. Never include a bad input in errors."""
    try:
        if not dsn or any(ch in dsn for ch in "\0\r\n"):
            raise ValueError
        if "://" in dsn:
            # The installer calls the rollback helper before its venv is available.
            if re.search(r"%(?![0-9a-fA-F]{2})", dsn):
                raise ValueError
            url = urlsplit(dsn)
            if url.scheme not in {"postgres", "postgresql", "postgresql+psycopg", "postgresql+psycopg2"} or url.fragment:
                raise ValueError
            fields = {"user": url.username, "password": url.password, "host": url.hostname,
                      "port": str(url.port) if url.port is not None else None, "dbname": url.path[1:] or None}
            values = {k: unquote(v, errors="strict") for k, v in fields.items() if v is not None}
            # Python 3.10 treats an empty query as a bad field in strict mode.
            if url.query:
                for key, value in parse_qsl(url.query, strict_parsing=True, keep_blank_values=True, errors="strict"):
                    if key not in _OPTIONS or key in values:
                        raise ValueError
                    values[key] = value
        else:
            # 3x-ui also supports libpq keyword DSNs. Use libpq's own quoting rules.
            from psycopg.conninfo import conninfo_to_dict
            values = conninfo_to_dict(dsn)
        if not values.get("dbname") or set(values) - _OPTIONS - {"password"}:
            raise ValueError
        if any(any(c in value for c in "\0\r\n") for value in values.values()):
            raise ValueError
        if "port" in values and not 0 < int(values["port"]) <= 65535:
            raise ValueError
        if any("," in values.get(key, "") for key in ("host", "hostaddr")):
            raise ValueError
        if values.get("password") and not values.get("user"):
            raise ValueError
        return values
    except Exception:
        logging.getLogger(__name__).debug("Параметры подключения PostgreSQL отклонены")
    raise ValueError("Недопустимый адрес или неподдерживаемые параметры PostgreSQL")


def connection_url(options: dict[str, str], *, with_password: bool = False) -> str:
    """Build a fresh URI. Only in-process psycopg connections may use with_password."""
    query = {k: v for k, v in options.items() if k in _OPTIONS - {"host", "port", "dbname", "user"}}
    host = options.get("host", "")
    if host.startswith("/"):
        query["host"] = host
        host = ""
    elif ":" in host:
        host = "[" + quote(host, safe=":") + "]"
    else:
        host = quote(host, safe="")
    authority = ""
    if options.get("user"):
        authority = quote(options["user"], safe="")
        if with_password and options.get("password"):
            authority += ":" + quote(options["password"], safe="")
        authority += "@"
    if options.get("port"):
        host += ":" + str(int(options["port"]))
    uri = "postgresql://" + authority + host + "/" + quote(options["dbname"], safe="")
    return uri + ("?" + urlencode(query, quote_via=quote) if query else "")


def pg_environment() -> dict[str, str]:
    # Do not inherit DATABASE_URL, PG*, tokens or credential-bearing service settings.
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SystemRoot", "WINDIR", "PATHEXT")
    return {key: os.environ[key] for key in keep if key in os.environ}


@contextmanager
def postgres_cli(dsn: str):
    """Yield a password-free address and a private passfile for exactly one process."""
    options = connection_options(dsn)
    safe = connection_url(options)
    env = pg_environment()
    env["PGCONNECT_TIMEOUT"] = "10"
    with tempfile.TemporaryDirectory(prefix="fargovpn-pg-") as directory:
        path = Path(directory) / "pgpass"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
                if options.get("password"):
                    host = options.get("host") or options.get("hostaddr") or "localhost"
                    # libpq uses localhost for its default socket and the path for custom directories.
                    fields = ("*" if host.startswith("/") else host, options.get("port", "5432"),
                              options["dbname"], options["user"], options["password"])
                    out.write(":".join(s.replace("\\", "\\\\").replace(":", "\\:") for s in fields) + "\n")
            env["PGPASSFILE"] = str(path)
            yield safe, env
        finally:
            path.unlink(missing_ok=True)


def run_pg_cli(dsn: str, program: str, *args: str, timeout: int, stdout=subprocess.PIPE):
    if program not in {"pg_dump", "psql"}:
        raise ValueError("Unsupported PostgreSQL program")
    with postgres_cli(dsn) as (safe, env):
        command = [program, "--no-password"]
        if program == "psql":
            command.extend(["--no-psqlrc", "--set", "VERBOSITY=verbose"])
        command.extend(["--dbname", safe, *args])
        try:
            return subprocess.run(command, env=env, check=True, timeout=timeout, stdout=stdout,
                                  stderr=subprocess.PIPE, text=stdout == subprocess.PIPE, errors="replace")
        except subprocess.TimeoutExpired:
            failure = f"Превышено время ожидания {program}"
        except subprocess.CalledProcessError as error:
            failure = f"Ошибка {program}, код {error.returncode}"
            # SQLSTATE is stable across locales. Never echo SQL, DETAIL or row data.
            if re.search(r"\b23503\b|foreign key constraint", str(error.stderr or ""), re.I):
                failure += " (нарушена внешняя связь, foreign key constraint)"
        except OSError:
            failure = f"Не удалось запустить {program}"
    # stderr and original exceptions can contain private server diagnostics.
    raise RuntimeError(failure)


def pg_integer(dsn: str, query: str, *, timeout: int) -> int:
    result = run_pg_cli(dsn, "psql", "--tuples-only", "--no-align", "--command", query, timeout=timeout)
    value = (result.stdout or "").strip()
    if not re.fullmatch(r"[0-9]{1,15}", value):
        raise RuntimeError("PostgreSQL не вернула ожидаемое число")
    return int(value)
