"""Isolated panel security checks with synthetic buckets and verifier callbacks."""
from __future__ import annotations

import importlib.util
import os
import secrets
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
IP = "test-origin"
USER = "test-panel"


def _load(name, monkeypatch):
    spec = importlib.util.spec_from_file_location(f"isolated_547_{name}", APP / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


class _SQLite(sqlite3.Connection):
    """BEGIN IMMEDIATE emulates writer serialization for the offline unit tests."""

    def execute(self, sql, params=()):
        if sql.startswith("LOCK TABLE webauthn_credentials "):
            return super().execute("SELECT 1")
        return super().execute(sql.replace(" FOR UPDATE", ""), params)


@pytest.fixture
def panel(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        DB_PATH=str(tmp_path / "synthetic.db"), WEB_LOGIN_MAX_ATTEMPTS=3,
        WEB_LOGIN_WINDOW_SECONDS=60, WEB_LOGIN_BLOCK_SECONDS=30,
        WEB_LOGIN_MAX_BLOCK_SECONDS=45,
    )
    monkeypatch.setitem(sys.modules, "config", cfg)
    monkeypatch.setitem(sys.modules, "init_db", SimpleNamespace(migrate=lambda: None))
    monkeypatch.setitem(sys.modules, "db_transaction", _load("db_transaction", monkeypatch))
    current = threading.local()
    dsn = os.getenv("FARGOVPN_TEST_BILLING_DSN")
    if dsn:
        # Use only the opt-in disposable test DB and a private, empty schema.
        monkeypatch.setenv("FARGOVPN_DATABASE_URL", dsn)
        adapter = _load("db", monkeypatch)
        schema = "auth_test_" + secrets.token_hex(8)
        with adapter.connect() as setup:
            setup.execute(f"CREATE SCHEMA {schema}")

    def connect(path, timeout):
        if dsn:
            connection = adapter.connect()
            connection.execute(f"SET LOCAL search_path TO {schema}")
        else:
            connection = sqlite3.connect(path, timeout=timeout, factory=_SQLite)
            connection.execute("BEGIN IMMEDIATE")
        current.connection = connection
        return connection

    try:
        monkeypatch.setitem(sys.modules, "db", SimpleNamespace(connect=connect))
        auth = _load("auth_security", monkeypatch)
        keys = _load("webauthn_service", monkeypatch)
        with auth._connect() as connection:
            connection.execute(
                "CREATE TABLE login_security (identity TEXT PRIMARY KEY, failures INTEGER, "
                "first_failed_at BIGINT, last_failed_at BIGINT, blocked_until BIGINT, blocks INTEGER)"
            )
            connection.execute(
                "CREATE TABLE webauthn_credentials (credential_id TEXT PRIMARY KEY, user_name TEXT, "
                "public_key TEXT, sign_count BIGINT DEFAULT 0, last_used_at TEXT)"
            )
            connection.execute(
                "CREATE TABLE audit_log (id INTEGER DEFAULT 1, actor TEXT, action TEXT, details TEXT)"
            )
        yield SimpleNamespace(auth=auth, keys=keys, database=auth._connect, current=current)
    finally:
        if dsn:
            with adapter.connect() as cleanup:
                cleanup.execute(f"DROP SCHEMA {schema} CASCADE")
            adapter.dispose()


def test_reservation_precedes_verification_and_last_slot_can_succeed(panel):
    auth = panel.auth

    def reject():
        rows = panel.current.connection.execute("SELECT failures FROM login_security").fetchall()
        assert [row[0] for row in rows] == [1, 1]
        return False

    first = auth.login_attempt(IP, USER, reject, now=100)
    assert first.checked and not first.authenticated and first.state.allowed
    assert auth.login_attempt(IP, USER, lambda: False, now=101).state.failures == 2
    last = auth.login_attempt(IP, USER, lambda: True, now=102)
    assert last.authenticated and last.checked
    with panel.database() as connection:
        assert connection.execute("SELECT COUNT(*) FROM login_security").fetchone()[0] == 0


def test_parallel_failures_share_one_limit_and_block_does_not_extend(panel):
    auth = panel.auth
    start = threading.Barrier(8)
    calls = []

    def attempt(number):
        start.wait(timeout=10)

        def reject():
            calls.append(number)
            return False

        return auth.login_attempt(IP, f"account-{number}", reject, now=100)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert len(calls) == sum(result.checked for result in results) == 3
    assert sum(result.state.allowed for result in results) == 2
    assert {result.state.blocked_until for result in results if not result.state.allowed} == {130}
    blocked = auth.login_attempt(IP, USER, lambda: pytest.fail("unexpected check"), now=119)
    assert not blocked.checked and blocked.state.retry_after == 11
    with panel.database() as connection:
        assert connection.execute("SELECT COUNT(*) FROM login_security").fetchone()[0] == 4
    assert auth.login_attempt("another-origin", USER, lambda: True, now=119).authenticated


def test_pending_success_does_not_erase_concurrent_failure(panel):
    auth = panel.auth
    verifying, started, release = threading.Event(), threading.Event(), threading.Event()

    def accept():
        verifying.set()
        assert release.wait(timeout=10)
        return True

    def next_attempt():
        started.set()
        return auth.login_attempt(IP, USER, lambda: False, now=101)

    with ThreadPoolExecutor(max_workers=2) as pool:
        success = pool.submit(auth.login_attempt, IP, USER, accept, now=100)
        try:
            assert verifying.wait(timeout=10)
            failure = pool.submit(next_attempt)
            assert started.wait(timeout=10)
        finally:
            release.set()
        assert success.result().authenticated
        assert failure.result().state.failures == 1
    for name in (USER, auth.GLOBAL_USERNAME_KEY):
        assert auth.check_login(IP, name, now=102).failures == 1
    auth.record_success(IP, USER, reset_ip=True)
    for name in (USER, auth.GLOBAL_USERNAME_KEY):
        assert auth.check_login(IP, name, now=102).failures == 0


def test_window_expiry_username_block_and_capped_backoff(panel):
    auth = panel.auth
    auth.record_failure(IP, USER, now=100)
    assert auth.record_failure(IP, USER, now=161).failures == 1
    auth.record_failure(IP, USER, now=162)
    assert auth.record_failure(IP, USER, now=163).retry_after == 30
    blocked = auth.login_attempt(IP, USER, lambda: pytest.fail("unexpected check"), now=164)
    assert not blocked.checked and blocked.state.retry_after == 29
    assert auth.check_login(IP, auth.GLOBAL_USERNAME_KEY, now=165).failures == 0
    for stamp in (193, 194, 195):
        result = auth.login_attempt(IP, USER, lambda: False, now=stamp)
    assert result.checked and result.state.blocks == 2 and result.state.retry_after == 45


def _seed_keys(panel):
    with panel.database() as connection:
        for name in ("former", "current"):
            connection.execute(
                "INSERT INTO webauthn_credentials(credential_id,user_name,public_key) VALUES(?,?,?)",
                (f"key-{name}", name, "synthetic"),
            )


@pytest.mark.parametrize("form", [
    {},
    {"revoke_passkeys_present": "1", "revoke_passkeys": "1"},
], ids=["legacy", "checked"])
def test_password_change_removes_all_keys_and_logs_only_count(panel, form):
    _seed_keys(panel)
    saved = []
    with panel.database() as connection:
        panel.keys.confirm_authentication(connection, "key-current", "current", "synthetic", 1)
    count = panel.keys.save_with_passkey_revocation(form, lambda: saved.append(True), panel.database)
    assert count == 2 and saved == [True]
    with panel.database() as connection:
        assert connection.execute("SELECT COUNT(*) FROM webauthn_credentials").fetchone()[0] == 0
        log = connection.execute("SELECT actor,action,details FROM audit_log").fetchall()
        assert [tuple(row) for row in log] == [("security", "passkeys_revoked", "2")]
        with pytest.raises(ValueError):
            panel.keys.confirm_authentication(connection, "key-current", "current", "synthetic", 2)


def test_explicit_opt_out_keeps_keys_and_failed_save_rolls_back_revocation(panel):
    _seed_keys(panel)
    saved = []
    form = {"revoke_passkeys_present": "1"}
    assert panel.keys.save_with_passkey_revocation(form, lambda: saved.append(True), panel.database) is None
    assert saved == [True]

    def failed_save():
        raise OSError("synthetic write failure")

    with pytest.raises(OSError):
        panel.keys.save_with_passkey_revocation({}, failed_save, panel.database)
    with panel.database() as connection:
        assert connection.execute("SELECT COUNT(*) FROM webauthn_credentials").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
