"""Persistent login rate limiting for the web control panel."""
from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import config
import db as database_adapter
from init_db import migrate as migrate_database

# A separate per-IP bucket prevents attackers from bypassing the limit by
# changing the submitted username on every request. The leading NUL keeps this
# namespace distinct from any ordinary form value.
GLOBAL_USERNAME_KEY = "\x00__all_panel_users__"
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY: set[str] = set()


@dataclass(frozen=True)
class LoginState:
    allowed: bool
    failures: int = 0
    blocked_until: int = 0
    retry_after: int = 0
    blocks: int = 0


@dataclass(frozen=True)
class LoginAttempt:
    checked: bool
    authenticated: bool
    state: LoginState


def _db_path(db_path: str | Path | None = None) -> str:
    return str(db_path or config.DB_PATH)


def _connect(db_path: str | Path | None = None):
    from db_transaction import transaction
    return transaction(database_adapter, _db_path(db_path), timeout=20)


def ensure_schema(db_path: str | Path | None = None) -> None:
    key = str(db_path or config.DB_PATH)
    if key in _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if key in _SCHEMA_READY:
            return
        migrate_database()
        _SCHEMA_READY.add(key)


def _identity(ip_address: str, username: str) -> str:
    value = f"{str(ip_address or 'unknown').strip().lower()}\0{str(username or '').strip().lower()}"
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def _settings() -> tuple[int, int, int, int]:
    attempts = max(2, int(getattr(config, "WEB_LOGIN_MAX_ATTEMPTS", 5)))
    window = max(30, int(getattr(config, "WEB_LOGIN_WINDOW_SECONDS", 900)))
    base_block = max(30, int(getattr(config, "WEB_LOGIN_BLOCK_SECONDS", 900)))
    max_block = max(base_block, int(getattr(config, "WEB_LOGIN_MAX_BLOCK_SECONDS", 86_400)))
    return attempts, window, base_block, max_block


def check_login(
    ip_address: str,
    username: str,
    *,
    now: int | None = None,
    db_path: str | Path | None = None,
) -> LoginState:
    ensure_schema(db_path)
    now = int(now or time.time())
    key = _identity(ip_address, username)
    with _connect(db_path) as connection:
        row = connection.execute("SELECT * FROM login_security WHERE identity=?", (key,)).fetchone()
    return _state(row, now)


def _state(row, now: int) -> LoginState:
    if not row:
        return LoginState(True)
    blocked_until = int(row["blocked_until"] or 0)
    retry = max(0, blocked_until - now)
    return LoginState(
        allowed=retry <= 0,
        failures=int(row["failures"] or 0),
        blocked_until=blocked_until,
        retry_after=retry,
        blocks=int(row["blocks"] or 0),
    )


def _lock_bucket(connection, key: str):
    row = connection.execute(
        "SELECT * FROM login_security WHERE identity=? FOR UPDATE", (key,)
    ).fetchone()
    if row is not None:
        return row
    # A concurrent first attempt may insert the same identity. The upsert
    # locks that row and returns its current counters, including any block.
    return connection.execute(
        """
        INSERT INTO login_security(
            identity,failures,first_failed_at,last_failed_at,blocked_until,blocks
        ) VALUES(?,0,0,0,0,0)
        ON CONFLICT(identity) DO UPDATE SET identity=excluded.identity
        RETURNING *
        """,
        (key,),
    ).fetchone()


def _reserve(connection, row, now: int, settings: tuple[int, int, int, int]) -> LoginState:
    attempts, window, base_block, max_block = settings
    state = _state(row, now)
    if not state.allowed:
        return state
    failures = state.failures
    first = int(row["first_failed_at"] or 0)
    blocks = state.blocks
    if first <= 0 or now - first > window:
        failures = 0
        first = now
    failures += 1
    duration = 0
    blocked_until = 0
    if failures >= attempts:
        blocks += 1
        duration = min(max_block, base_block * (2 ** max(0, blocks - 1)))
        blocked_until = now + duration
        failures = 0
        first = 0
    connection.execute(
        """
        UPDATE login_security SET failures=?,first_failed_at=?,last_failed_at=?,
            blocked_until=?,blocks=? WHERE identity=?
        """,
        (failures, first, now, blocked_until, blocks, row["identity"]),
    )
    return LoginState(duration == 0, failures, blocked_until, duration, blocks)


def login_attempt(
    ip_address: str,
    username: str,
    verify: Callable[[], bool],
    *,
    now: int | None = None,
    db_path: str | Path | None = None,
) -> LoginAttempt:
    """Reserve both counters before calling the local password verifier.

    Always lock the IP first. Keep both locks through verification and reset
    so a success cannot erase a later concurrent failure. The last available
    attempt can still succeed, even when its reservation starts a block.
    """
    ensure_schema(db_path)
    ip_key = _identity(ip_address, GLOBAL_USERNAME_KEY)
    user_key = _identity(ip_address, username)
    with _connect(db_path) as connection:
        ip_row = _lock_bucket(connection, ip_key)
        stamp = int(now if now is not None else time.time())
        ip_state = _state(ip_row, stamp)
        if not ip_state.allowed:
            # Do not create a bucket for each new name sent by a blocked IP.
            user_row = connection.execute(
                "SELECT * FROM login_security WHERE identity=?", (user_key,)
            ).fetchone()
            state = max(ip_state, _state(user_row, stamp), key=lambda item: item.retry_after)
            return LoginAttempt(False, False, state)
        rows = [ip_row]
        if user_key != ip_key:
            user_row = _lock_bucket(connection, user_key)
            user_state = _state(user_row, stamp)
            if not user_state.allowed:
                return LoginAttempt(False, False, user_state)
            rows.append(user_row)
        settings = _settings()
        charged = [_reserve(connection, row, stamp, settings) for row in rows]
        if verify():
            connection.execute(
                "DELETE FROM login_security WHERE identity IN (?,?)", (ip_key, user_key)
            )
            return LoginAttempt(True, True, LoginState(True))
        return LoginAttempt(True, False, max(charged, key=lambda item: item.retry_after))


def record_failure(
    ip_address: str,
    username: str,
    *,
    now: int | None = None,
    db_path: str | Path | None = None,
) -> LoginState:
    ensure_schema(db_path)
    key = _identity(ip_address, username)
    with _connect(db_path) as connection:
        row = _lock_bucket(connection, key)
        return _reserve(connection, row, int(now if now is not None else time.time()), _settings())


def record_success(
    ip_address: str,
    username: str,
    *,
    reset_ip: bool = False,
    db_path: str | Path | None = None,
) -> None:
    ensure_schema(db_path)
    with _connect(db_path) as connection:
        if reset_ip:
            ip_key = _identity(ip_address, GLOBAL_USERNAME_KEY)
            _lock_bucket(connection, ip_key)
            connection.execute("DELETE FROM login_security WHERE identity=?", (ip_key,))
        connection.execute("DELETE FROM login_security WHERE identity=?", (_identity(ip_address, username),))


def prune(*, now: int | None = None, db_path: str | Path | None = None) -> int:
    ensure_schema(db_path)
    now = int(now or time.time())
    cutoff = now - max(86_400, int(getattr(config, "WEB_LOGIN_SECURITY_RETENTION_DAYS", 30)) * 86_400)
    with _connect(db_path) as connection:
        cursor = connection.execute(
            "DELETE FROM login_security WHERE last_failed_at<? AND blocked_until<?",
            (cutoff, now),
        )
        return max(0, int(cursor.rowcount or 0))
