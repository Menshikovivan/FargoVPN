"""Telegram identity recovery and idempotent subscription activation.

Telegram ID is the only authoritative user key. Usernames are presentation
metadata and may change. Legacy 2.x installations can be repaired from a
positive 3x-ui ``tgId`` or, only as a migration hint, the final ``_<tg_id>``
email suffix used by old releases.
"""
from __future__ import annotations

import db as database_adapter

import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

import config
import referral_rewards
from services import billing
from user_identity import build_unique_identity_index, is_generated_identity_comment, normalize_username
from services.xui_api import (
    add_client_sync,
    bind_client_tg_id_sync,
    change_client_days_sync,
    extend_client_sync,
    fetch_snapshot_sync,
    find_client_by_telegram_id_sync,
    get_client_record_sync,
    inbound_ids_sync,
    mark_panel_change,
    telegram_id_from_email,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubscriptionResult:
    tg_id: int
    username: str
    email: str
    uuid: str
    sub_id: str
    expiry_time: int
    created: bool
    recovered: bool = False


@dataclass(frozen=True)
class PaymentApprovalResult:
    success: bool
    message: str
    subscription: SubscriptionResult | None = None
    already_processed: bool = False
    referral: dict[str, Any] | None = None
    purchased_days: int | None = None
    payer_tg_id: int | None = None


class PaymentPanelCheckpoint(Protocol):
    def __call__(self, email: str, uuid_value: str, expiry: int, created: bool,
                 inbounds: tuple[int, ...], sub_id: str = "") -> None: ...


class ManualRequestAlreadyProcessed(RuntimeError):
    """The manual grant was already submitted, possibly with an unknown outcome."""


def clean_username(username: str | None, tg_id: int) -> str:
    value = str(username or "").strip().lstrip("@")
    value = re.sub(r"[\x00-\x1f\x7f]+", "", value)[:80]
    return value or f"id_{int(tg_id)}"


def panel_email_for(username: str | None, tg_id: int) -> str:
    """Build the visible 3x-ui client name.

    Manual/local users (negative internal IDs) should appear in 3x-ui by the
    nickname entered by the administrator, not by a generated numeric ID.
    Telegram-linked users keep the legacy unique suffix for backwards
    compatibility.
    """
    name = clean_username(username, tg_id)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._-") or f"id_{int(tg_id)}"
    if tg_id < 0:
        return safe[:120]
    suffix = f"+{int(tg_id)}"
    return f"{safe[: max(1, 120 - len(suffix))]}{suffix}"


def _db_path(db_path: str | Path | None = None) -> str:
    return str(db_path or config.DB_PATH)


def _connect(db_path: str | Path | None = None):
    from db_transaction import transaction
    return transaction(database_adapter, _db_path(db_path), timeout=30)


def ensure_telegram_user_shell_sync(
    tg_id: int,
    username: str | None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a lightweight local row as soon as Telegram contacts the bot.

    A new Telegram user can legitimately have no 3x-ui client yet (for example
    immediately after /start).  The web panel still needs a durable user row so
    incoming messages, unread badges and the conversation page have a target.
    Subscription creation later fills uuid/email/sub_id/expiry without changing
    the real Telegram ID.
    """
    tg_id = int(tg_id)
    if tg_id <= 0:
        raise ValueError("Telegram ID должен быть положительным")
    # Keep the display handle separate from the synthetic name used for 3x-ui
    # email generation. A Telegram user without a handle has username=NULL.
    display_name = normalize_username(username, tg_id) or None
    existing = get_user_by_tg_id(tg_id, db_path)
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _connect(db_path) as connection:
        if existing:
            raw_current = str(existing.get("username") or "")
            current_name = normalize_username(raw_current, tg_id) or None
            # Clear malformed placeholders (id, id_<TG ID>, numeric IDs) and
            # refresh the real handle even when Telegram reports no username.
            if display_name != current_name or (raw_current and not current_name):
                connection.execute(
                    "UPDATE users SET username=?,last_sync_at=? WHERE tg_id=?",
                    (display_name, now_text, tg_id),
                )
        else:
            connection.execute(
                """
                INSERT INTO users(
                    tg_id,username,uuid,email,expiry_time,enable,up,down,total,sub_id,
                    last_online,last_online_ts,last_sync_at,last_reminder_days
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,-1)
                ON CONFLICT(tg_id) DO NOTHING
                """,
                (tg_id, display_name, "", "", 0, 1, 0, 0, 0, "", "", 0, now_text),
            )
    result = get_user_by_tg_id(tg_id, db_path)
    if not result:
        raise RuntimeError("Не удалось создать локальную запись Telegram-пользователя")
    return result


def get_user_by_tg_id(tg_id: int, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with _connect(db_path) as connection:
        row = connection.execute("SELECT * FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
    return dict(row) if row else None


def _binding_digest(profile: dict[str, Any]) -> str:
    """Compare the complete binding, including empty fields on a first purchase."""
    identity = [str(profile.get(name) or "") for name in ("email", "uuid", "sub_id")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _upsert_user(
    tg_id: int,
    username: str,
    panel_client: dict[str, Any],
    db_path: str | Path | None = None,
    *,
    allow_seed_username: bool = True,
    observed_generation: int | None = None,
    payment_connection: Any = None,
    payment_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    email = str(panel_client.get("email") or "").strip()
    if not email:
        raise RuntimeError("3x-ui не вернула email клиента")
    uuid_value = str(panel_client.get("uuid") or panel_client.get("id") or "")
    sub_id = str(panel_client.get("sub_id") or panel_client.get("subId") or "")
    expiry = int(panel_client.get("expiry_time") or panel_client.get("expiryTime") or 0)
    enable = int(bool(panel_client.get("enable", True)))
    panel_comment = str(panel_client.get("comment") or "").strip()[:255]
    if tg_id > 0 and is_generated_identity_comment(panel_comment, tg_id, email):
        panel_comment = ""
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # Positive IDs are Telegram identities; never persist id_<TG ID> or an email
    # prefix as their username. Negative IDs are local panel users, whose typed
    # display names must remain intact for backward compatibility.
    incoming_username = (
        (normalize_username(username, tg_id) if allow_seed_username else None)
        if tg_id > 0 else clean_username(username, tg_id)
    )

    # A recovered payment must commit the verified user and the receipt in
    # one transaction. Other callers continue to own a separate transaction.
    with (nullcontext(payment_connection) if payment_connection is not None else _connect(db_path)) as connection:
        if payment_connection is None:
            connection.execute("BEGIN IMMEDIATE")
        if observed_generation is None:
            mark_panel_change(connection)
        else:
            # A background identity refresh is a panel read, never a new grant.
            # Do not let a delayed response revive an erased account or old term.
            current_query = connection.execute(
                """UPDATE xui_sync_state SET applied=? WHERE source='users'
                   AND applied<=? AND issued>=? RETURNING applied""", (observed_generation,) * 3,
            )
            if not current_query.fetchone():
                saved = connection.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
                return dict(saved) if saved else {}
        if payment_connection is not None:
            local = connection.execute(
                "SELECT uuid,sub_id,email FROM users WHERE tg_id=? FOR UPDATE", (int(tg_id),),
            ).fetchone()
            if not local:
                raise RuntimeError("Получатель платежа больше не найден. Требуется ручная сверка")
            if payment_plan is not None:
                # The worker may have died before or after its local projection.
                # No other profile, even a new shell for the same Telegram ID, is safe.
                matches = _binding_digest(dict(local)) in (
                    payment_plan["source_binding"], _binding_digest(payment_plan),
                )
            else:
                # Historical plans do not carry the original binding.
                matches = (not local[0] or str(local[0]).casefold() == uuid_value.casefold()) and (
                    not local[1] or local[1] == sub_id
                )
            if not matches:
                raise RuntimeError("Локальная привязка получателя изменилась. Требуется ручная сверка")
        current = connection.execute("SELECT username FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
        current_username = normalize_username(current[0], tg_id) if current and tg_id > 0 else (str(current[0] or "") if current else "")
        # For an existing Telegram-linked row, a subscription mutation is not a
        # new identity observation. Preserve the stored canonical username; the
        # Telegram middleware/contact refresh owns updates from Telegram itself.
        # A new row may be seeded from the supplied Telegram username.
        stored_username = (current_username or incoming_username) if tg_id > 0 else (incoming_username or current_username or clean_username(username, tg_id))
        # Legacy aliases may contain operator notes, prices and family history.
        # Merge only after the destination exists, using the conflict-aware path.
        aliases = connection.execute(
            "SELECT tg_id FROM users WHERE tg_id<=0 AND tg_id<>? AND (LOWER(email)=LOWER(?) OR (?<>'' AND LOWER(uuid)=LOWER(?)))",
            (int(tg_id), email, uuid_value, uuid_value),
        ).fetchall()
        connection.execute(
            """
            INSERT INTO users(
                tg_id,username,uuid,email,expiry_time,enable,sub_id,remote_comment,last_online,
                last_sync_at,last_reminder_days
            ) VALUES(?,?,?,?,?,?,?,?,?,?,-1)
            ON CONFLICT(tg_id) DO UPDATE SET
                username=excluded.username,
                uuid=excluded.uuid,
                email=excluded.email,
                expiry_time=excluded.expiry_time,
                enable=excluded.enable,
                sub_id=excluded.sub_id,
                notes=users.notes,
                remote_comment=excluded.remote_comment,
                last_online=excluded.last_online,
                last_sync_at=excluded.last_sync_at,
                last_reminder_days=CASE
                    WHEN users.expiry_time=excluded.expiry_time AND (
                        (excluded.uuid<>'' AND LOWER(users.uuid)=LOWER(excluded.uuid))
                        OR (excluded.uuid='' AND COALESCE(users.uuid,'')=''
                            AND LOWER(users.email)=LOWER(excluded.email))
                    ) THEN users.last_reminder_days
                    ELSE -1
                END
            """,
            (int(tg_id), stored_username, uuid_value, email, expiry, enable, sub_id, panel_comment, now_text, now_text),
        )
        if aliases:
            from identity_migration import _merge_duplicate_user
            for alias in aliases:
                _merge_duplicate_user(connection, int(tg_id), int(alias[0]), stored_username or "")
        if payment_connection is not None:
            return dict(connection.execute("SELECT * FROM users WHERE tg_id=?", (int(tg_id),)).fetchone())
    result = get_user_by_tg_id(tg_id, db_path)
    if not result:
        raise RuntimeError("Не удалось сохранить пользователя в локальной базе")
    return result


def _client_from_snapshot_by_email(
    email: str, force: bool = True, *, sync_target: str | None = None,
) -> dict[str, Any] | None:
    if not email:
        return None
    snapshot = fetch_snapshot_sync(force=force, sync_target=sync_target)
    if sync_target is not None and snapshot.get("stale"):
        return None
    value = snapshot.get("by_email", {}).get(email.strip().lower())
    if value and sync_target is not None:
        return dict(value, _generation=snapshot["generation"])
    return dict(value) if value else None


def recover_user_identity_sync(
    tg_id: int,
    username: str | None,
    db_path: str | Path | None = None,
    force: bool = True,
) -> dict[str, Any] | None:
    """Recover/refresh a local row without changing the subscription term."""
    tg_id = int(tg_id)
    if tg_id <= 0:
        return None
    display_name = normalize_username(username, tg_id) or None
    local = get_user_by_tg_id(tg_id, db_path)
    candidate: dict[str, Any] | None = None
    target = str(Path(db_path or config.DB_PATH).resolve())
    if local and local.get("email"):
        candidate = _client_from_snapshot_by_email(str(local["email"]), force=force, sync_target=target)
    if not candidate:
        candidate = find_client_by_telegram_id_sync(tg_id, force=force, sync_target=target)

    if not candidate or int(candidate.get("expiry_time") or 0) < 0:
        if local and username is not None and display_name != str(local.get("username") or ""):
            with _connect(db_path) as connection:
                connection.execute("UPDATE users SET username=? WHERE tg_id=?", (display_name, tg_id))
            local["username"] = display_name
        return local

    def safe_to_refresh(item: dict[str, Any]) -> bool:
        # Compact clients/list may omit credentials. Leave partial rows to
        # snapshot sync rather than erasing a known key or guessing a binding.
        from services.xui_api import _client_field_present

        owner = int(item.get("tg_id") or 0)
        if owner > 0 and owner != tg_id:
            return False
        if not str(item.get("email") or "").strip() or int(item.get("expiry_time") or 0) < 0:
            return False
        old = local or {}
        raw = item.get("raw") or {}
        for field, column, source in (
            ("uuid", "uuid", "uuid"),
            ("sub_id", "sub_id", "subId"),
            ("comment", "remote_comment", "comment"),
        ):
            if old.get(column) and not item.get(field) and not _client_field_present(raw, source):
                return False
        if owner != tg_id:
            if old.get("uuid") and str(old["uuid"]).lower() != str(item.get("uuid") or "").lower():
                return False
            if not old.get("uuid") and old.get("sub_id") and old["sub_id"] != item.get("sub_id"):
                return False
        return True

    if not safe_to_refresh(candidate):
        return local
    observed_generation = candidate.get("_generation")
    email = str(candidate["email"])
    if int(candidate.get("tg_id") or 0) != tg_id:
        try:
            candidate = bind_client_tg_id_sync(email, tg_id)
        except Exception as error:
            # Identity recovery should still make statistics usable when an older
            # panel cannot persist tgId. The email suffix remains the migration proof.
            logger.warning("Не удалось записать tgId=%s в 3x-ui для %s: %s", tg_id, email, error)
            candidate = dict(candidate)
            candidate["tg_id"] = tg_id
        if not safe_to_refresh(candidate) or str(candidate["email"]).lower() != email.lower():
            return local
    return _upsert_user(tg_id, display_name, candidate, db_path,
                        observed_generation=observed_generation) or None


def _candidate_for_subscription(
    tg_id: int,
    local: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if local and local.get("email"):
        candidate = _client_from_snapshot_by_email(str(local["email"]), force=True)
        if candidate:
            return candidate
    return find_client_by_telegram_id_sync(tg_id, force=True)


def _claim_manual_request(request_id: str, db_path: str | Path | None) -> None:
    """Commit before the panel call so an ambiguous response cannot trigger a retry."""
    if not request_id.strip():
        raise ValueError("Откройте форму выдачи заново")
    key = hashlib.sha256(request_id.encode()).hexdigest()
    now = int(time.time())
    with _connect(db_path) as connection:
        connection.execute(
            "DELETE FROM action_rate_limits WHERE action='manual_subscription' AND window_started<?",
            (now - 86400,),
        )
        claimed = connection.execute(
            """INSERT INTO action_rate_limits(identity,action,window_started,request_count)
               VALUES(?,'manual_subscription',?,1) ON CONFLICT(identity,action) DO NOTHING
               RETURNING identity""", (key, now),
        ).fetchone()
        if not claimed:
            raise ManualRequestAlreadyProcessed(
                "Запрос на выдачу уже принят. Проверьте карточку клиента перед повтором."
            )


def _new_local_identity(connection: Any, username: str) -> tuple[int, str]:
    """Keep the allocation lock through the panel write and local INSERT."""
    connection.execute("SELECT pg_advisory_xact_lock(498, 0)")
    # A previous account may have moved to Telegram while its links still exist.
    # Stay below the negative IDs generated by xui_api._stable_negative_id too.
    row = connection.execute(
        """SELECT LEAST(-9000000000,
                        (SELECT MIN(tg_id) FROM users WHERE tg_id<0),
                        (SELECT MIN(local_tg_id) FROM telegram_link_requests WHERE local_tg_id<0))"""
    ).fetchone()
    tg_id = int(row[0]) - 1
    snapshot = fetch_snapshot_sync(force=True)
    if snapshot.get("stale"):
        raise RuntimeError("Не удалось подтвердить актуальный список клиентов 3x-ui")
    used = {str(item[0]).strip().casefold() for item in connection.execute(
        "SELECT email FROM users WHERE email IS NOT NULL AND email<>''"
    ).fetchall()}
    used.update(str(email).casefold() for email in snapshot["by_email"])
    base = panel_email_for(username, tg_id)
    email = base
    suffix = 2
    while email.casefold() in used:
        email = f"{base}_{suffix}"
        suffix += 1
    return tg_id, email


@contextmanager
def _subscription_identity_lock_sync(tg_id: int, db_path: str | Path | None = None):
    """Serialize subscription mutations for one user across web/bot workers.

    The billing claim protects a single payment row, but a user can legitimately
    have two separate payments processed at once. PostgreSQL advisory locks keep
    the read/3x-ui-write/verify sequence for that Telegram ID from overlapping.
    """
    key = int(tg_id)
    if key == 0:
        yield
        return
    with _connect(db_path) as connection:
        locked = False
        family_locked = False
        try:
            # Session-level lock: it survives the commit performed by the
            # connection wrapper and is released explicitly before close.
            connection.execute("SELECT pg_advisory_lock(495, hashtext(?))", (str(key),))
            family_locked = True
            connection.execute(
                "SELECT pg_advisory_lock(hashtextextended(?, 0))",
                (str(key),),
            )
            locked = True
            yield
        finally:
            for acquired, statement in ((locked, "SELECT pg_advisory_unlock(hashtextextended(?, 0))"),
                                        (family_locked, "SELECT pg_advisory_unlock(495, hashtext(?))")):
                if acquired:
                    try:
                        connection.execute(statement, (str(key),))
                    except Exception:
                        logger.exception("Не удалось снять advisory lock для tg_id=%s", key)


def adjust_subscription_days_sync(
    tg_id: int,
    days_delta: int,
    *,
    expected_user: dict[str, Any],
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Keep the live read, manual adjustment and local write under the payment lock."""
    owner = int(tg_id)
    if not owner:
        raise ValueError("Для изменения срока выберите существующего клиента")
    with _subscription_identity_lock_sync(owner, db_path):
        user = get_user_by_tg_id(owner, db_path)
        if not user or not user.get("email") or any(
            (user.get(key) or "") != (expected_user.get(key) or "")
            for key in ("email", "uuid", "sub_id")
        ):
            raise RuntimeError("Карточка клиента изменилась. Обновите её перед изменением срока")
        result = change_client_days_sync(
            user["email"], days_delta, tg_id=owner, expected_profile=user,
        )
        try:
            with _connect(db_path) as connection:
                mark_panel_change(connection)
                updated = connection.execute(
                    """UPDATE users SET expiry_time=?,enable=?,last_reminder_days=-1
                       WHERE tg_id=? AND email=? AND COALESCE(uuid,'')=? AND COALESCE(sub_id,'')=?""",
                    (int(result["expiry_time"]), int(bool(result["enable"])), owner, user["email"],
                     user.get("uuid") or "", user.get("sub_id") or ""),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("Локальная привязка клиента изменилась")
        except Exception:
            # The panel has confirmed the write. A second submission would apply it twice.
            logger.warning("Изменение срока подтверждено 3x-ui, локальную запись требуется сверить")
            return {**result, "local_warning": True}
        return result


def ensure_subscription_sync(
    tg_id: int,
    username: str | None,
    days: int = 30,
    db_path: str | Path | None = None,
    *,
    trust_username: bool = True,
    before_write: PaymentPanelCheckpoint | None = None,
    manual_request_id: str | None = None,
) -> SubscriptionResult:
    """Extend/create a subscription while serializing concurrent renewals.

    ``trust_username=False`` is for admin-entered 3x-ui labels: they may be
    used for the panel comment/email but are not evidence of Telegram identity.
    """
    tg_id = int(tg_id)
    if tg_id == 0:
        if not str(username or "").strip():
            raise ValueError("Для ручной выдачи без Telegram необходимо указать имя пользователя")
        if int(days) <= 0:
            raise ValueError("Количество дней должно быть положительным")
        if manual_request_id is not None:
            _claim_manual_request(manual_request_id, db_path)
        with _connect(db_path) as connection:
            local_id, email = _new_local_identity(connection, str(username))
            return _create_subscription(
                local_id, clean_username(username, local_id), email, int(days), db_path,
                local=None, trust_username=trust_username, before_write=before_write, manual_connection=connection,
            )
    with _subscription_identity_lock_sync(tg_id, db_path):
        return _ensure_subscription_sync_unlocked(
            tg_id, username, days, db_path, trust_username=trust_username, before_write=before_write,
        )


def _ensure_subscription_sync_unlocked(
    tg_id: int,
    username: str | None,
    days: int = 30,
    db_path: str | Path | None = None,
    *,
    trust_username: bool = True,
    before_write: PaymentPanelCheckpoint | None = None,
) -> SubscriptionResult:
    """Implementation of :func:`ensure_subscription_sync` without the cross-worker lock.

    Telegram users use their real positive Telegram ID. Users without Telegram
    use a generated negative local ID; the local ID never becomes a 3x-ui
    display name and is not sent to Telegram.
    """
    tg_id = int(tg_id)
    days = int(days)
    if days <= 0:
        raise ValueError("Количество дней должно быть положительным")
    display_name = clean_username(username, tg_id)
    local = get_user_by_tg_id(tg_id, db_path)
    candidate = _candidate_for_subscription(tg_id, local)

    if candidate:
        email = str(candidate.get("email") or "")
        expiry = int(candidate.get("expiry_time") or 0)
        if expiry < 0:
            raise ValueError("Подписка ожидает первого подключения; продление требует ручной сверки")
        if expiry == 0:
            raise ValueError("Бессрочную подписку можно перевести на конечный срок только явным действием администратора")
        # A technical email can be reused. Reject conflicts in the list and
        # carry known credentials to the fresh GET that supplies the POST.
        owner = int(candidate.get("tg_id") or 0)
        if owner and owner != tg_id:
            raise RuntimeError("Владелец клиента в 3x-ui изменился. Требуется сверка")
        expected = dict(local or {})
        if (tg_id > 0 and not owner and not (expected.get("uuid") or expected.get("sub_id"))
                and telegram_id_from_email(email) != tg_id):
            raise RuntimeError("Недостаточно данных для привязки клиента. Требуется сверка")
        for key in ("uuid", "sub_id"):
            value = str(candidate.get(key) or "")
            if expected.get(key) and value:
                previous = str(expected[key])
                if (previous.casefold() != value.casefold() if key == "uuid" else previous != value):
                    raise RuntimeError("Идентификаторы клиента в 3x-ui изменились. Требуется сверка")
            elif value:
                expected[key] = value
        updated = extend_client_sync(
            email, days, tg_id=tg_id, before_write=before_write, expected_profile=expected,
        )
        user = _upsert_user(tg_id, display_name, updated, db_path, allow_seed_username=trust_username)
        return SubscriptionResult(
            tg_id=tg_id,
            username=(str(user.get("username") or "") if tg_id > 0 else str(user.get("username") or display_name)),
            email=str(user.get("email") or email),
            uuid=str(user.get("uuid") or updated.get("uuid") or ""),
            sub_id=str(user.get("sub_id") or updated.get("sub_id") or ""),
            expiry_time=int(user.get("expiry_time") or updated.get("expiry_time") or 0),
            created=False,
            recovered=local is None or str(local.get("email") or "").lower() != email.lower(),
        )

    email = str((local or {}).get("email") or panel_email_for(display_name, tg_id))
    if tg_id < 0 and not local:
        # Keep the exact nickname in 3x-ui whenever possible. If somebody
        # already used the same nickname, add the smallest numeric suffix.
        base_email = email
        existing = _client_from_snapshot_by_email(base_email, force=True)
        suffix = 2
        while existing:
            email = f"{base_email}_{suffix}"
            existing = _client_from_snapshot_by_email(email, force=True)
            suffix += 1
            if suffix > 1000:
                break
    return _create_subscription(tg_id, display_name, email, days, db_path, local=local,
                                trust_username=trust_username, before_write=before_write)


def _create_subscription(
    tg_id: int, display_name: str, email: str, days: int, db_path: str | Path | None,
    *, local: dict[str, Any] | None, trust_username: bool, before_write: PaymentPanelCheckpoint | None,
    manual_connection: Any = None,
) -> SubscriptionResult:
    client_uuid = str((local or {}).get("uuid") or uuid.uuid4())
    sub_id = str((local or {}).get("sub_id") or secrets.token_hex(8))
    expiry = int(time.time() * 1000) + days * 86_400_000
    client = {
        "email": email,
        "id": client_uuid,
        "uuid": client_uuid,
        "subId": sub_id,
        "expiryTime": expiry,
        "totalGB": 0,
        "limitIp": 0,
        "enable": True,
        "tgId": tg_id if tg_id > 0 else 0,
        "reset": 0,
        "comment": display_name,
        "flow": "",
        "security": "auto",
    }
    target_inbounds = inbound_ids_sync()
    if before_write is not None:
        before_write(email, client_uuid, expiry, True, tuple(target_inbounds), sub_id)
    if manual_connection is not None:
        # Fence snapshot sync until the new client and its local ID are published together.
        mark_panel_change(manual_connection)
    # A lost response must never turn a creation into an additional renewal.
    # Reconciliation reads the same saved plan and does not repeat the write.
    panel_client = add_client_sync(client, target_inbounds)

    if manual_connection is not None:
        # add_client_sync verifies the exact email, UUID, subId, expiry and enable.
        # Never upsert or merge another identity during a create-only operation.
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        manual_connection.execute(
            """INSERT INTO users(tg_id,username,uuid,email,expiry_time,enable,sub_id,
                                 remote_comment,last_online,last_sync_at,last_reminder_days)
               VALUES(?,?,?,?,?,1,?,?,?,?, -1)""",
            (tg_id, display_name, client_uuid, email, expiry, sub_id, panel_client.get("comment") or "",
             now_text, now_text),
        )
        return SubscriptionResult(tg_id, display_name, email, client_uuid, sub_id, expiry, created=True)
    user = _upsert_user(tg_id, display_name, panel_client, db_path, allow_seed_username=trust_username)
    return SubscriptionResult(
        tg_id=tg_id,
        username=(str(user.get("username") or "") if tg_id > 0 else str(user.get("username") or display_name)),
        email=str(user.get("email") or email),
        uuid=str(user.get("uuid") or client_uuid),
        sub_id=str(user.get("sub_id") or sub_id),
        expiry_time=int(user.get("expiry_time") or expiry),
        created=True,
        recovered=False,
    )



def _importable_subscription(user: dict[str, Any] | None) -> bool:
    """Only restore an active local VPN identity with a known, usable term."""
    if not user or int(user.get("tg_id") or 0) <= 0 or user.get("registration_status") != "active":
        return False
    if user.get("enable") != 1 or not billing.has_subscription(user):
        return False
    # PostgreSQL returns BIGINT as int. Never coerce NULL to unlimited access.
    # A negative term is pending first use and cannot be recreated as a deadline.
    expiry = user.get("expiry_time")
    return type(expiry) is int and (expiry == 0 or expiry > int(time.time() * 1000))


def _check_import_identity(
    user: dict[str, Any], client: dict[str, Any], previous: dict[str, Any] | None = None,
) -> None:
    """A matching email cannot override conflicting credentials or ownership."""
    if int(client.get("tg_id") or 0) not in (0, int(user["tg_id"])):
        raise RuntimeError("У клиента 3x-ui другой владелец. Требуется сверка")
    for expected in (user, previous or {}):
        for field in ("email", "uuid", "sub_id"):
            known = str(expected.get(field) or "").strip()
            actual = str(client.get(field) or "").strip()
            if known and (known != actual if field == "sub_id" else known.casefold() != actual.casefold()):
                raise RuntimeError("Идентификаторы клиента 3x-ui расходятся. Требуется сверка")


def _checked_import_record(
    user: dict[str, Any], client: dict[str, Any], db_path: str | Path | None,
) -> dict[str, Any]:
    """Verify the exact GET passed to the write, plus the latest local binding."""
    record = get_client_record_sync(client["email"])
    actual = record["normalized"]
    _check_import_identity(user, actual, client)
    if int(actual.get("tg_id") or 0) != int(client.get("tg_id") or 0):
        raise RuntimeError("Владелец клиента 3x-ui изменился. Требуется сверка")
    if type(actual.get("expiry_time")) is not int or actual["expiry_time"] < 0:
        raise RuntimeError("Срок клиента 3x-ui не подтверждён. Требуется сверка")
    current = get_user_by_tg_id(int(user["tg_id"]), db_path)
    if not _importable_subscription(current) or any(
        current.get(field) != user.get(field) for field in ("uuid", "email", "sub_id", "expiry_time")
    ):
        raise RuntimeError("Локальная подписка изменилась во время импорта. Требуется сверка")
    return record


def repair_panel_client_identities_sync(
    db_path: str | Path | None = None, *, for_import: bool = False,
) -> dict[str, Any]:
    """Repair unambiguous 3x-ui identities and fill empty local panel comments."""
    from services.xui_api import fill_empty_local_client_comment_sync, update_client_sync

    with _connect(db_path) as connection:
        rows = [dict(row) for row in connection.execute(
            """SELECT tg_id,username,email,uuid,notes,sub_id,enable,expiry_time,registration_status
               FROM users WHERE tg_id>0 ORDER BY tg_id"""
        ).fetchall()]
    _, duplicate_local_emails = build_unique_identity_index(rows, "email")
    _, duplicate_local_uuids = build_unique_identity_index(rows, "uuid")
    _, duplicate_local_sub_ids = build_unique_identity_index(rows, "sub_id")
    snapshot = fetch_snapshot_sync(force=True)
    if snapshot.get("stale"):
        raise RuntimeError("Не удалось подтвердить актуальный список клиентов 3x-ui")
    clients = [dict(item) for item in snapshot.get("clients", []) if isinstance(item, dict)]
    by_email, duplicate_emails = build_unique_identity_index(clients, "email")
    by_uuid, duplicate_uuids = build_unique_identity_index(clients, "uuid")
    by_sub_id, duplicate_sub_ids = build_unique_identity_index(clients, "sub_id")
    by_tg, duplicate_tg = build_unique_identity_index(clients, "tg_id")
    result: dict[str, Any] = {"checked": 0, "updated": 0, "unchanged": 0, "missing": 0, "errors": []}

    for row in rows:
        # A pre-import rename must not supply a /start shell with its first identity.
        if for_import and not _importable_subscription(row):
            continue
        tg_id = int(row["tg_id"])
        stored_username = normalize_username(row.get("username"), tg_id) or None
        desired = panel_email_for(stored_username or row.get("username"), tg_id)
        note = str(row.get("notes") or "").strip()[:255]
        current_email = str(row.get("email") or "").strip().casefold()
        current_uuid = str(row.get("uuid") or "").strip().casefold()
        current_sub_id = str(row.get("sub_id") or "").strip().casefold()
        keys = ((current_email, by_email, duplicate_emails), (current_uuid, by_uuid, duplicate_uuids),
                (str(tg_id), by_tg, duplicate_tg))
        if for_import:
            keys += ((current_sub_id, by_sub_id, duplicate_sub_ids),)
        result["checked"] += 1
        try:
            candidates = {id(index[key]): index[key] for key, index, _ in keys if key in index}
            if (
                current_email in duplicate_local_emails or current_uuid in duplicate_local_uuids
                or (for_import and current_sub_id in duplicate_local_sub_ids)
                or any(key in duplicates for key, _, duplicates in keys) or len(candidates) > 1
            ):
                raise RuntimeError("Неоднозначное совпадение клиента 3x-ui; требуется сверка")
            if not candidates:
                result["missing"] += 1
                continue
            client = next(iter(candidates.values()))
            if for_import:
                _check_import_identity(row, client)
            old_email = str(client.get("email") or "").strip()
            panel_uuid = str(client.get("uuid") or "").strip().casefold()
            panel_tg_id = int(client.get("tg_id") or 0)
            if (panel_tg_id > 0 and panel_tg_id != tg_id) or (current_uuid and panel_uuid and current_uuid != panel_uuid):
                raise RuntimeError("Идентификаторы клиента 3x-ui расходятся; требуется сверка")
            rename = (
                old_email.casefold() != desired.casefold()
                and desired.casefold() not in by_email and desired.casefold() not in duplicate_emails
            )
            backfill = bool(note and not str(client.get("comment") or "").strip())
            if not (rename or panel_tg_id == 0 or backfill):
                result["unchanged"] += 1
                continue

            record = (_checked_import_record(row, client, db_path) if for_import
                      else get_client_record_sync(old_email))
            actual = record["normalized"]
            if (
                actual.get("email") != old_email
                or (panel_uuid and str(actual.get("uuid") or "").casefold() != panel_uuid)
                or int(actual.get("tg_id") or 0) not in {0, tg_id}
            ):
                raise RuntimeError("Карточка 3x-ui изменилась во время проверки; требуется сверка")
            changes: dict[str, Any] = {}
            if rename:
                changes["email"] = desired
            if "tgId" in record["client"] and int(actual.get("tg_id") or 0) == 0:
                changes["tgId"] = tg_id
            if changes:
                update_client_sync(old_email, changes, record=record)
                with _connect(db_path) as connection:
                    connection.execute(
                        "UPDATE users SET email=?,username=?,last_sync_at=CURRENT_TIMESTAMP WHERE tg_id=?",
                        (changes.get("email", old_email), stored_username, tg_id),
                    )
                if rename:
                    by_email.pop(old_email.casefold(), None)
                    by_email[desired.casefold()] = client
                    client["email"] = desired
                if "tgId" in changes:
                    by_tg[str(tg_id)] = client
                    client["tg_id"] = tg_id
                result["updated"] += 1

            comment_filled = False
            if backfill and not str(actual.get("comment") or "").strip():
                comment_filled = fill_empty_local_client_comment_sync(changes.get("email", old_email), note)
                if comment_filled:
                    client["comment"] = note
            if not changes:
                result["updated" if comment_filled else "unchanged"] += 1
        except Exception as error:
            result["errors"].append(f"{tg_id}: {str(error)[:500]}")
    return result


def import_local_users_to_3xui_sync(db_path: str | Path | None = None) -> dict[str, Any]:
    """Restore eligible local subscriptions into the configured 3x-ui inbounds.

    Existing clients are reused by email/Telegram ID when possible; missing clients are
    recreated using the stored UUID/subId/expiry.  The 3x-ui database schema is not touched.
    """
    with _connect(db_path) as connection:
        rows = [dict(row) for row in connection.execute(
            "SELECT * FROM users WHERE tg_id > 0 ORDER BY tg_id"
        ).fetchall()]
    result = {"total": len(rows), "created": 0, "reused": 0, "updated": 0, "skipped": 0, "errors": [], "users": []}
    eligible = [row for row in rows if _importable_subscription(row)]
    result["skipped"] = len(rows) - len(eligible)
    if not eligible:
        return result
    inbounds = inbound_ids_sync()
    if not inbounds:
        raise RuntimeError("В 3x-ui не найдено ни одного inbound для добавления пользователей")
    for row in eligible:
        tg_id = int(row["tg_id"])
        username = clean_username(row.get("username"), tg_id)
        try:
            with _subscription_identity_lock_sync(tg_id, db_path):
                snapshot = fetch_snapshot_sync(force=True)
                if snapshot.get("stale"):
                    raise RuntimeError("Не удалось подтвердить актуальный список клиентов 3x-ui")
                # The import may take minutes. A ban or a changed term must take
                # precedence over the initial list, including while fetching 3x-ui.
                current = get_user_by_tg_id(tg_id, db_path)
                if not _importable_subscription(current):
                    result["skipped"] += 1
                    continue
                username = clean_username(current.get("username"), tg_id)
                email, reused = _restore_subscription(current, username, snapshot, inbounds, db_path)
            if reused:
                result["reused"] += 1
                result["updated"] += 1
                action = "восстановлен/обновлён"
            else:
                result["created"] += 1
                action = "создан"
            result["users"].append({"tg_id": tg_id, "username": username, "email": email, "action": action})
        except Exception as error:
            result["errors"].append({"tg_id": tg_id, "username": username, "error": str(error)[:500]})
    return result


def _restore_subscription(
    user: dict[str, Any], username: str, snapshot: dict[str, Any], inbounds: list[int],
    db_path: str | Path | None,
) -> tuple[str, bool]:
    tg_id = int(user["tg_id"])
    email = str(user.get("email") or "").strip() or panel_email_for(username, tg_id)
    uid = str(user.get("uuid") or "").strip()
    sub_id = str(user.get("sub_id") or "").strip()
    # A repair error does not stop the rest of the batch. Check the credentials
    # independently before any bind or creation, including direct imports.
    for client in snapshot.get("clients", snapshot.get("by_email", {}).values()):
        if str(client.get("email") or "").strip().casefold() == email.casefold():
            continue
        if (uid and str(client.get("uuid") or "").strip().casefold() == uid.casefold()
                or sub_id and client.get("sub_id") == sub_id):
            raise RuntimeError("UUID или subId уже принадлежит другому клиенту 3x-ui. Требуется сверка")
    existing = snapshot["by_email"].get(email.lower())
    owner_client = snapshot.get("by_tg_id", {}).get(tg_id)
    if owner_client and str(owner_client.get("email") or "").casefold() != email.casefold():
        raise RuntimeError("У пользователя уже есть другой клиент 3x-ui. Требуется сверка")
    if existing:
        _check_import_identity(user, existing)
        if type(existing.get("expiry_time")) is not int or existing["expiry_time"] < 0:
            raise RuntimeError("Срок клиента 3x-ui не подтверждён. Требуется сверка")
        record = _checked_import_record(user, existing, db_path)
        restored = record["normalized"]
        if not int(restored.get("tg_id") or 0):
            from services.xui_api import update_client_sync
            update_client_sync(existing["email"], {"tgId": tg_id}, record=record)
            restored = get_client_record_sync(existing["email"])["normalized"]
            _check_import_identity(user, restored, record["normalized"])
            if int(restored.get("tg_id") or 0) != tg_id:
                raise RuntimeError("3x-ui не подтвердила привязку владельца. Требуется сверка")
        if type(restored.get("expiry_time")) is not int or restored["expiry_time"] < 0:
            raise RuntimeError("Срок клиента 3x-ui не подтверждён. Требуется сверка")
    else:
        uid = uid or str(uuid.uuid4())
        restored = add_client_sync({
            "email": email, "id": uid, "uuid": uid, "subId": sub_id or secrets.token_hex(8),
            "expiryTime": user["expiry_time"], "totalGB": 0, "limitIp": 0,
            "enable": True, "tgId": tg_id, "reset": 0,
            "comment": str(user.get("notes") or "").strip()[:255] or username,
            "flow": "", "security": "auto",
        }, inbounds)
    _upsert_user(tg_id, username, restored, db_path)
    return email, bool(existing)


def release_stale_ocr_sync(payment_id: int, db_path: str | Path | None = None) -> bool:
    """Explicitly recover an abandoned OCR job, without granting any access."""
    with _connect(db_path) as connection:
        result = connection.execute(
            """UPDATE payments SET ocr_status='error', last_error=CONCAT_WS(' ', NULLIF(last_error,''), CAST(? AS TEXT))
               WHERE id=? AND COALESCE(status,'pending')='pending' AND ocr_status='checking'
                 AND CAST(created_at AS timestamptz) <= CURRENT_TIMESTAMP - INTERVAL '15 minutes'""",
            ("Автопроверка не завершилась за 15 минут. Сверьте поступление вручную.", int(payment_id)),
        )
        return result.rowcount == 1


def _activation_context(connection: Any, payment: dict[str, Any]) -> str:
    """Bind the plan to the checked receipt and family without copying their data."""
    owner = int(payment["tg_id"])
    links = connection.execute(
        """SELECT telegram_id,profile_tg_id FROM telegram_profile_links
           WHERE (profile_tg_id=? OR telegram_id=?) AND telegram_id<>profile_tg_id
           ORDER BY telegram_id""", (owner, owner),
    ).fetchall()
    fields = ("id", "processed_by", "tg_id", "payer_tg_id", "expected_amount", "amount",
              "purchased_days", "purchase_token", "quote_needs_review", "ocr_status",
              "telegram_file_id", "receipt_sha256", "receipt_text_sha256", "receipt_phash")
    values = [payment.get(name) for name in fields]
    values.append([(int(row[0]), int(row[1])) for row in links])
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _activation_checksum(context: str, plan: dict[str, Any]) -> str:
    target = {key: value for key, value in plan.items() if key != "checksum"}
    return hashlib.sha256(json.dumps([context, target], sort_keys=True).encode()).hexdigest()


def _check_activation_context(connection: Any, payment: dict[str, Any], plan: dict[str, Any]) -> None:
    expected = _activation_checksum(_activation_context(connection, payment), plan)
    if plan.get("version") != 3 or plan.get("checksum") != expected:
        raise RuntimeError("Изменились данные платежа, план выдачи или состав семьи. Требуется ручная сверка")


def approve_payment_sync(
    payment_id: int,
    processed_by: str,
    days: int = 30,
    db_path: str | Path | None = None,
    *,
    accept_original_quote: bool = False,
) -> PaymentApprovalResult:
    """Atomically claim a receipt and activate it exactly once per claim.

    PostgreSQL does not implement SQLite's ``BEGIN IMMEDIATE`` semantics.  The
    row lock stabilizes OCR evidence until the conditional UPDATE moves the
    row from ``pending`` to ``processing``. A retry after an interrupted
    activation may only read the panel and confirm the exact saved target.
    """
    payment_id = int(payment_id)
    claim_id = f"{str(processed_by)[:120]}:{secrets.token_hex(12)}"
    with _connect(db_path) as connection:
        pending = connection.execute("SELECT * FROM payments WHERE id=? FOR UPDATE", (payment_id,)).fetchone()
        if not pending:
            return PaymentApprovalResult(False, "Платёж не найден")
        saved_quote = dict(pending)
        if str(saved_quote.get("status") or "pending") == "pending":
            ocr_status = str(saved_quote.get("ocr_status") or "not_checked")
            if ocr_status == "checking":
                return PaymentApprovalResult(False, "Проверка чека ещё идёт. Дождитесь результата.")
            if ocr_status == "duplicate":
                return PaymentApprovalResult(False, "Этот чек уже использован. Повторная активация запрещена.")
            if ocr_status not in {"not_checked", "passed", "manual", "error"}:
                return PaymentApprovalResult(False, "Неизвестный статус проверки. Подтверждение остановлено.")
            if str(processed_by).startswith("ocr:") and (ocr_status != "passed" or not saved_quote.get("receipt_sha256")):
                return PaymentApprovalResult(False, "Автопроверка не пройдена. Нужна ручная сверка.")
            quoted_owner = int(saved_quote["tg_id"])
            connection.execute("SELECT pg_advisory_xact_lock(495, hashtext(?))", (str(quoted_owner),))
            # Registered shells may join a family after submitting a receipt.
            # Their previous purchase never silently changes beneficiary.
            mapping = connection.execute("SELECT profile_tg_id FROM telegram_profile_links WHERE telegram_id=?", (quoted_owner,)).fetchone()
            current_owner = int(mapping[0]) if mapping else quoted_owner
            owner_row = connection.execute("SELECT custom_payment_price FROM users WHERE tg_id=? FOR UPDATE", (quoted_owner,)).fetchone()
            count = connection.execute("SELECT COUNT(*) FROM telegram_profile_links WHERE profile_tg_id=? AND telegram_id<>?", (quoted_owner, quoted_owner)).fetchone()
            current_amount = billing.renewal_amount(owner_row[0] if owner_row else None, 1 + int(count[0] or 0))
            quoted_amount = int(saved_quote.get("expected_amount") if saved_quote.get("expected_amount") is not None else saved_quote.get("amount") or 0)
            payer = int(saved_quote.get("payer_tg_id") or quoted_owner)
            payer_mapping = connection.execute(
                "SELECT profile_tg_id FROM telegram_profile_links WHERE telegram_id=?", (payer,),
            ).fetchone()
            payer_owner = int(payer_mapping[0]) if payer_mapping else payer
            needs_review = (bool(saved_quote.get("quote_needs_review")) or
                            payer_owner != quoted_owner or current_amount != quoted_amount)
            manual_accept = accept_original_quote and not str(processed_by).startswith("ocr:")
            if current_owner != quoted_owner or not owner_row or (needs_review and not manual_accept):
                message = ("С момента заявки изменился владелец или стоимость семейного профиля. "
                           "Доступ не выдавался; требуется ручная сверка чека и исходного профиля в веб-панели. "
                           "Повторный перевод не требуется.")
                if saved_quote.get("quote_needs_review") and saved_quote.get("last_error"):
                    message = str(saved_quote["last_error"])
                connection.execute("UPDATE payments SET last_error=?,quote_needs_review=1 WHERE id=? AND (status='pending' OR status IS NULL)", (message, payment_id))
                return PaymentApprovalResult(False, message)
            from types import SimpleNamespace
            from services.receipt_ocr import find_duplicate_receipt, lock_receipt_fingerprints
            saved = saved_quote
            # Even without OCR (disabled or failed download), never grant the
            # same Telegram file twice, including submissions from different profiles.
            file_id = str(saved.get("telegram_file_id") or "")
            if file_id:
                connection.execute("SELECT pg_advisory_xact_lock(497, hashtext(?))", (file_id,))
                used = connection.execute(
                    """SELECT id FROM payments WHERE id<>? AND telegram_file_id=?
                       AND (status IN ('processing','approved') OR
                            (id<? AND status='declined' AND COALESCE(ocr_status,'')<>'duplicate'))
                       ORDER BY id LIMIT 1""",
                    (payment_id, file_id, payment_id),
                ).fetchone()
                if used:
                    return PaymentApprovalResult(False, f"Чек уже использован в платеже #{used[0]}. Повторная активация запрещена.")
            identity = SimpleNamespace(file_sha256=str(saved.get("receipt_sha256") or ""),
                                       text_sha256=str(saved.get("receipt_text_sha256") or ""),
                                       perceptual_hash=str(saved.get("receipt_phash") or ""),
                                       amount=saved.get("receipt_amount"), receipt_date_text=str(saved.get("receipt_date") or ""))
            if identity.file_sha256 or identity.text_sha256 or identity.perceptual_hash:
                lock_receipt_fingerprints(connection, identity)
                duplicate = find_duplicate_receipt(db_path, payment_id, identity, connection)
                if duplicate:
                    return PaymentApprovalResult(False, f"Чек уже использован в платеже #{duplicate}; повторная активация запрещена")
        row = connection.execute(
            """
            UPDATE payments
               SET status='processing',processed_at=CURRENT_TIMESTAMP,
                   processed_by=?,last_error=NULL,activation_claim_v2=1,activation_plan=NULL
             WHERE id=? AND (status='pending' OR status IS NULL)
               AND COALESCE(ocr_status, 'not_checked') NOT IN ('checking', 'duplicate')
         RETURNING *
            """,
            (claim_id, payment_id),
        ).fetchone()
        claimed = row is not None
        if not row:
            row = connection.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
        if not row:
            return PaymentApprovalResult(False, "Платёж не найден")
        payment = dict(row)
        status = str(payment.get("status") or "pending")
        if claimed:
            context = _activation_context(connection, payment)
            already_processed = False
        elif status == "approved":
            already_processed = True
        elif status == "processing":
            if not payment.get("activation_plan") or not _payment_ready_for_reconciliation(payment):
                return PaymentApprovalResult(
                    False,
                    "Платёж уже обрабатывается или требует сверки после ошибки 3x-ui. "
                    "Проверьте запись в разделе оплат веб-панели.",
                )
            already_processed = False
        elif status == "declined":
            return PaymentApprovalResult(False, "Платёж уже отклонён. Если перевод поступил, сверьте чек и выданный срок вручную.")
        elif status == "pending":
            logger.error("Payment %s remains pending after conditional claim returned no row; check database triggers, row security and database connection", payment_id)
            return PaymentApprovalResult(False, "Не удалось захватить ожидающий платёж. Проверьте журналы PostgreSQL, триггеры и права на таблицу payments; повторная активация не выполнялась")
        else:
            return PaymentApprovalResult(False, f"Платёж имеет неподдерживаемый статус: {status}")

    if already_processed:
        referral_result = referral_rewards.apply_referral_reward(
            int(payment["tg_id"]), payment_id=payment_id, db_path=db_path
        )
        return PaymentApprovalResult(
            True,
            "Платёж уже был подтверждён",
            already_processed=True,
            referral=referral_result,
            purchased_days=int(payment.get("purchased_days") or days),
            payer_tg_id=payment.get("payer_tg_id"),
        )

    if not claimed:
        # Release the row lock before waiting on a worker that may still hold
        # the owner's advisory lock and need this same row to commit.
        try:
            return finalize_payment_processing_sync(
                payment_id, processed_by, db_path, retry_claim=str(payment["processed_by"] or ""),
            )
        except Exception as error:
            logger.warning("Платёж %s требует сверки после повтора (%s)", payment_id, type(error).__name__)
            return PaymentApprovalResult(
                False, "Не удалось подтвердить исходную выдачу в 3x-ui. Сверьте платёж вручную. "
                "Повторного продления не было.",
            )

    saved_plan = None

    def remember_activation(email: str, uuid_value: str, expiry: int, created: bool,
                            inbounds: tuple[int, ...], sub_id: str = "") -> None:
        nonlocal saved_plan
        if (not email or not uuid_value or expiry <= 0 or not inbounds
                or any(type(value) is not int or value <= 0 for value in inbounds)):
            raise RuntimeError("Не удалось зафиксировать ожидаемый срок и личность клиента")
        plan = {
            "version": 3, "days": int(payment.get("purchased_days") or days),
            "email": email, "uuid": uuid_value, "expiry": expiry,
            "created": created, "inbounds": list(inbounds), "sub_id": sub_id,
            "tg_id": int(payment["tg_id"]),
        }
        with _connect(db_path) as connection:
            local = connection.execute(
                "SELECT * FROM users WHERE tg_id=? FOR UPDATE", (plan["tg_id"],),
            ).fetchone()
            if not local:
                raise RuntimeError("Невозможно зафиксировать привязку получателя платежа")
            plan["source_binding"] = _binding_digest(dict(local))
            plan["checksum"] = _activation_checksum(context, plan)
            saved_plan = json.dumps(plan)
            result = connection.execute(
                """UPDATE payments SET activation_plan=?
                   WHERE id=? AND status='processing' AND processed_by=? AND activation_plan IS NULL
                   RETURNING *""",
                (saved_plan, payment_id, claim_id),
            ).fetchone()
            if not result:
                raise RuntimeError("Платёж потерял право на изменение 3x-ui")
            _check_activation_context(connection, dict(result), plan)

    try:
        result = ensure_subscription_sync(
            int(payment["tg_id"]),
            str(payment.get("username") or ""),
            days=int(payment.get("purchased_days") or days),
            db_path=db_path,
            before_write=remember_activation,
        )
    except Exception as error:
        logger.exception("Не удалось подтвердить платёж %s", payment_id)
        with _connect(db_path) as connection:
            connection.execute(
                """
                UPDATE payments
                   SET last_error=?
                 WHERE id=? AND status='processing' AND processed_by=?
                """,
                ("Требуется ручная сверка 3x-ui: " + str(error)[:900], payment_id, claim_id),
            )
        return PaymentApprovalResult(
            False,
            f"{error}. Платёж оставлен в обработке, чтобы исключить двойное продление; требуется ручная сверка.",
        )

    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE payments
               SET status='approved',processed_at=CURRENT_TIMESTAMP,
                   processed_by=?,last_error=NULL,auto_approved=?
             WHERE id=? AND status='processing' AND processed_by=? AND tg_id=?
               AND activation_plan IS NOT DISTINCT FROM ?
             RETURNING *
            """,
            (str(processed_by), int(str(processed_by).startswith("ocr:")), payment_id, claim_id,
             payment["tg_id"], saved_plan),
        ).fetchone()
        if not cursor:
            current = connection.execute("SELECT status FROM payments WHERE id=?", (payment_id,)).fetchone()
            if current and current[0] == "approved":
                return PaymentApprovalResult(True, "Платёж уже был завершён при сверке", already_processed=True, payer_tg_id=payment.get("payer_tg_id"))
            raise RuntimeError("Платёж потерял атомарный claim до фиксации результата")
        if saved_plan:
            _check_activation_context(connection, dict(cursor, processed_by=claim_id), json.loads(saved_plan))
    action = "создана" if result.created else "продлена"
    referral_result = referral_rewards.apply_referral_reward(
        int(payment["tg_id"]), payment_id=payment_id, db_path=db_path
    )
    if referral_result.get("status") == referral_rewards.GRANTED:
        logger.info(
            "Реферальный бонус +%s дней начислен: referrer=%s referred=%s payment=%s",
            referral_rewards.REWARD_DAYS, referral_result.get("referrer_tg_id"),
            referral_result.get("referred_tg_id"), payment_id,
        )
    elif referral_result.get("status") == referral_rewards.SKIPPED_UNLIMITED:
        logger.info(
            "Реферальная конверсия подтверждена для бессрочного реферера: referrer=%s referred=%s payment=%s",
            referral_result.get("referrer_tg_id"), referral_result.get("referred_tg_id"), payment_id,
        )
    elif referral_result.get("status") == "failed":
        logger.warning("Реферальный бонус оставлен в pending для повторной обработки: %s", referral_result.get("message"))
    return PaymentApprovalResult(True, f"Подписка {action}", subscription=result, referral=referral_result,
                                 purchased_days=int(payment.get("purchased_days") or days),
                                 payer_tg_id=payment.get("payer_tg_id"))


def decline_payment_sync(
    payment_id: int,
    processed_by: str,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    with _connect(db_path) as connection:
        row = connection.execute(
            """
            UPDATE payments
               SET status='declined',processed_at=CURRENT_TIMESTAMP,
                   processed_by=?,last_error=NULL
             WHERE id=? AND (status='pending' OR status IS NULL)
         RETURNING *
            """,
            (str(processed_by), int(payment_id)),
        ).fetchone()
        if row:
            return dict(row)
        row = connection.execute("SELECT * FROM payments WHERE id=?", (int(payment_id),)).fetchone()
        if not row:
            raise LookupError("Платёж не найден")
        payment = dict(row)
        status = str(payment.get("status") or "pending")
        if status == "approved":
            raise RuntimeError("Подтверждённый платёж нельзя отклонить")
        if status == "processing":
            raise RuntimeError("Платёж уже обрабатывается другим администратором")
        if status == "declined":
            return {**payment, "already_processed": True}
        raise RuntimeError(f"Платёж нельзя отклонить из статуса {status}")


def _payment_ready_for_reconciliation(payment: dict[str, Any]) -> bool:
    if payment.get("last_error"):
        return True
    try:
        started = datetime.fromisoformat(str(payment["processed_at"]))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return time.time() - started.timestamp() >= 300
    except (KeyError, ValueError):
        logger.warning("Не удалось определить начало обработки платежа. Автоматическая сверка отложена")
        return False


def finalize_payment_processing_sync(
    payment_id: int,
    processed_by: str,
    db_path: str | Path | None = None,
    *,
    verified_legacy_expiry: int | None = None,
    retry_claim: str | None = None,
) -> PaymentApprovalResult:
    """Record an already-applied activation after verifying its exact outcome."""
    payment_id = int(payment_id)
    with _connect(db_path) as connection:
        row = connection.execute("SELECT tg_id FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not row:
        raise LookupError("Платёж не найден")
    owner = int(row[0])
    with _subscription_identity_lock_sync(owner, db_path):
        with _connect(db_path) as connection:
            row = connection.execute(
                "SELECT * FROM payments WHERE id=? AND tg_id=?", (payment_id, owner),
            ).fetchone()
        if not row:
            raise RuntimeError("Получатель платежа изменился. Обновите страницу и повторите сверку")
        payment = dict(row)
        if payment.get("status") == "approved":
            return PaymentApprovalResult(True, "Платёж уже подтверждён", already_processed=True, payer_tg_id=payment.get("payer_tg_id"))
        if payment.get("status") != "processing" or not _payment_ready_for_reconciliation(payment):
            raise RuntimeError("Обработка ещё выполняется. Обновите страницу через несколько минут")
        if (payment.get("ocr_status") or "not_checked") not in {"not_checked", "passed", "manual", "error"}:
            raise RuntimeError("Статус проверки чека не допускает подтверждения платежа")
        plan_raw = payment.get("activation_plan")
        legacy = plan_raw is None and not payment.get("activation_claim_v2")
        if legacy:
            local = get_user_by_tg_id(owner, db_path) or {}
            if not verified_legacy_expiry or not local.get("email") or not local.get("uuid"):
                raise RuntimeError("Укажите подтверждённый срок и проверьте привязку клиента")
            plan = {"email": local["email"], "uuid": local["uuid"],
                    "expiry": int(verified_legacy_expiry), "created": False, "inbounds": []}
        elif plan_raw:
            plan = json.loads(plan_raw)
        else:
            raise RuntimeError("Изменение срока в 3x-ui ещё не начиналось. Верните платёж в очередь")
        auto_approved = False
        if retry_claim is not None:
            if (not retry_claim or payment["processed_by"] != retry_claim
                    or not payment.get("activation_claim_v2") or plan.get("version") != 3):
                raise RuntimeError("Для этой выдачи требуется ручная сверка")
            # Keep the original decision, including who made it. A retry from
            # the OCR pipeline must never bypass a manual-only receipt.
            original_actor = retry_claim.rsplit(":", 1)[0]
            auto_approved = original_actor.startswith("ocr:")
            if str(processed_by).startswith("ocr:") and not auto_approved:
                raise RuntimeError("Для этой выдачи требуется ручная сверка")
            processed_by = original_actor
        if "version" in plan:
            with _connect(db_path) as connection:
                _check_activation_context(connection, payment, plan)
            if (str(payment["processed_by"]).startswith("ocr:") and
                    (payment.get("ocr_status") != "passed" or not payment.get("receipt_sha256"))):
                raise RuntimeError("Нет подтверждения автоматической проверки чека")
        record = get_client_record_sync(plan["email"])
        client = record["normalized"]
        if plan.get("created"):
            from services.xui_api import verify_created_client
            if plan.get("tg_id") != owner or not plan.get("sub_id"):
                raise RuntimeError("Не подтверждены владелец или subId в плане первой выдачи. Нужна ручная сверка")
            client = verify_created_client(record, plan)
        elif plan.get("version") == 3 and record.get("raw"):
            from services.xui_api import verify_paid_renewal
            client = verify_paid_renewal(record, plan)
        actual_expiry = int(client.get("expiry_time") or 0)
        actual_owner = int(client.get("tg_id") or 0)
        expiry_matches = actual_expiry == plan["expiry"]
        if legacy:
            expiry_matches = actual_expiry > 0 and actual_expiry // 1000 == plan["expiry"] // 1000
        if (str(client.get("email") or "").casefold() != plan["email"].casefold()
                or str(client.get("uuid") or "").casefold() != plan["uuid"].casefold()
                or (not legacy and plan.get("tg_id") != owner)
                or (actual_owner != owner and not (legacy and not actual_owner))
                or (plan.get("sub_id") and client.get("sub_id") != plan["sub_id"])
                or not expiry_matches
                or not client.get("enable")
                or (not legacy and set(plan["inbounds"]) != set(record["inbound_ids"]))):
            raise RuntimeError("3x-ui не подтвердила ожидаемый срок, клиента или его подключения")
        with _connect(db_path) as connection:
            result = connection.execute(
                """UPDATE payments SET status='approved',processed_at=CURRENT_TIMESTAMP,
                   processed_by=?,last_error=NULL,auto_approved=?
                   WHERE id=? AND tg_id=? AND status='processing' AND processed_by IS NOT DISTINCT FROM ? AND activation_plan IS NOT DISTINCT FROM ?
                     AND COALESCE(NULLIF(ocr_status,''),'not_checked') IN ('not_checked','passed','manual','error')
                   RETURNING *""",
                (str(processed_by), int(auto_approved), payment_id, owner, payment["processed_by"], plan_raw),
            ).fetchone()
            if not result:
                raise RuntimeError("Платёж изменился во время сверки")
            if "version" in plan:
                _check_activation_context(connection, dict(result, processed_by=payment["processed_by"]), plan)
            current = _upsert_user(owner, clean_username(payment.get("username"), owner), client, db_path,
                                   payment_connection=connection,
                                   payment_plan=plan if plan.get("version") == 3 else None)
    subscription = SubscriptionResult(
        owner, str(current.get("username") or ""), plan["email"], plan["uuid"],
        str(client.get("sub_id") or ""), actual_expiry, bool(plan["created"]),
    )
    referral_result = referral_rewards.apply_referral_reward(owner, payment_id=payment_id, db_path=db_path)
    return PaymentApprovalResult(True, "Срок подтверждён по данным 3x-ui", subscription=subscription,
                                 referral=referral_result, purchased_days=payment.get("purchased_days") or plan.get("days"),
                                 payer_tg_id=payment.get("payer_tg_id"))


def close_unapplied_payment_sync(
    payment_id: int,
    processed_by: str,
    db_path: str | Path | None = None,
) -> None:
    """Close an unresolved payment after the administrator settles it manually."""
    payment_id = int(payment_id)
    with _connect(db_path) as connection:
        match = connection.execute("SELECT tg_id FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not match:
        raise LookupError("Платёж не найден")
    owner = int(match[0])
    with _subscription_identity_lock_sync(owner, db_path):
        with _connect(db_path) as connection:
            row = connection.execute("SELECT * FROM payments WHERE id=? AND tg_id=?", (payment_id, owner)).fetchone()
            if not row or row["status"] != "processing" or not _payment_ready_for_reconciliation(dict(row)):
                raise RuntimeError("Платёж не ожидает ручной сверки")
            result = connection.execute(
                """UPDATE payments SET status='declined',processed_at=CURRENT_TIMESTAMP,
                       processed_by=?,last_error=?
                   WHERE id=? AND tg_id=? AND status='processing' AND processed_by IS NOT DISTINCT FROM ?""",
                (str(processed_by), "Закрыт администратором после ручной сверки; срок не изменялся",
                 payment_id, owner, row["processed_by"]),
            )
            if result.rowcount != 1:
                raise RuntimeError("Платёж изменился во время сверки")


def reset_payment_processing_sync(
    payment_id: int,
    processed_by: str,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Retry only when the operation could not have reached the panel."""
    payment_id = int(payment_id)
    with _connect(db_path) as connection:
        payment = connection.execute("SELECT tg_id FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not payment:
        raise LookupError("Платёж не найден")
    owner = int(payment[0])
    with _subscription_identity_lock_sync(owner, db_path):
        with _connect(db_path) as connection:
            row = connection.execute(
                """UPDATE payments SET status='pending',processed_at=NULL,processed_by=NULL,last_error=?
                    WHERE id=? AND tg_id=? AND status='processing'
                      AND activation_claim_v2=1 AND activation_plan IS NULL
                RETURNING *""",
                (f"Сброшено до отправки в 3x-ui: {str(processed_by)[:200]}", payment_id, owner),
            ).fetchone()
    if not row:
        raise RuntimeError("Повтор запрещён: запрос мог уже изменить срок. Сверьте платёж и срок в 3x-ui")
    return dict(row)


def bind_database_user_tg_id_sync(
    old_tg_id: int,
    new_tg_id: int,
    username: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Bind an old temporary row to a real Telegram ID."""
    old_tg_id = int(old_tg_id)
    new_tg_id = int(new_tg_id)
    if new_tg_id <= 0:
        raise ValueError("Новый Telegram ID должен быть положительным")
    with _connect(db_path) as connection:
        row = connection.execute("SELECT * FROM users WHERE tg_id=?", (old_tg_id,)).fetchone()
        if not row:
            raise LookupError("Пользователь не найден")
        existing = connection.execute("SELECT * FROM users WHERE tg_id=?", (new_tg_id,)).fetchone()
        if existing and old_tg_id != new_tg_id:
            raise RuntimeError("Этот Telegram ID уже привязан к другому пользователю")
        user = dict(row)

    email = str(user.get("email") or "")
    if email:
        bind_client_tg_id_sync(email, new_tg_id)
    display_name = normalize_username(username, new_tg_id) or None
    with _connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if old_tg_id != new_tg_id:
            from identity_migration import _rekey_referral_rows
            _rekey_referral_rows(connection, old_tg_id, new_tg_id)
            connection.execute("UPDATE users SET tg_id=?,username=? WHERE tg_id=?", (new_tg_id, display_name, old_tg_id))
            connection.execute("UPDATE payments SET tg_id=? WHERE tg_id=?", (new_tg_id, old_tg_id))
        else:
            connection.execute("UPDATE users SET username=? WHERE tg_id=?", (display_name, new_tg_id))
    result = get_user_by_tg_id(new_tg_id, db_path)
    if not result:
        raise RuntimeError("Не удалось сохранить Telegram ID")
    return result
