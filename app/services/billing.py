"""Shared subscription status and family billing helpers."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any
import config
import db


def has_subscription(user: dict | None) -> bool:
    if user and user.get('family_subscription'):
        return bool(user.get('family_owner_has_subscription'))
    return bool(user and any(str(user.get(key) or '').strip()
                             for key in ('uuid', 'email', 'sub_id')))


def subscription_label(user: dict | None, now_ms: int | None = None) -> str:
    if not user:
        return "Нет профиля"
    registration = str(user.get('registration_status') or 'active').strip().lower()
    if registration in {'new', 'awaiting_invite', 'unregistered'}:
        return "Не зарегистрирован"
    if registration == 'banned':
        return "Заблокирован"
    family = bool(user.get('family_subscription'))
    if not has_subscription(user):
        return "Семейная · без подписки" if family else "Без подписки"
    enabled = user.get('family_owner_enable', True) if family else user.get('enable', True)
    prefix = "Семейная · " if family else ""
    if not bool(enabled):
        return prefix + ("доступ отключён" if family else "Доступ отключён")
    raw = user.get('family_owner_expiry_time') if family else user.get('expiry_time')
    try:
        # A missing term or a placeholder zero is not evidence of unlimited access.
        expiry = int(str(raw).strip()) if user.get('expiry_known', True) else None
    except (TypeError, ValueError, OverflowError):
        expiry = None
    if expiry is None:
        return "Семейная · срок не указан" if family else "Срок не указан"
    if expiry < 0:
        return prefix + ("ожидает первого подключения" if family else "Ожидает первого подключения")
    if expiry == 0:
        return prefix + ("бессрочная подписка" if family else "Бессрочная подписка")
    import time
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if expiry <= now_ms:
        return prefix + ("подписка истекла" if family else "Подписка истекла")
    return prefix + ("подписка активна" if family else "Подписка активна")


def subscription_status_tone(label: str | None) -> str:
    normalized = str(label or "").casefold()
    if any(marker in normalized for marker in ("заблокирован", "отключён")):
        return "bad"
    if any(marker in normalized for marker in ("нет профиля", "не зарегистрирован", "без подписки", "истек", "срок не указан")):
        return "warn"
    return "good"


def subscription_status_emoji(label: str | None) -> str:
    return {"bad": "🔴", "warn": "🟡", "good": "🟢"}[subscription_status_tone(label)]


def get_display_name(user: Any, tg_id: int | None = None) -> str:
    """Canonical display name shared by bot, panel, chats and notifications."""
    from user_identity import get_display_name as _get_display_name
    return _get_display_name(user, tg_id=tg_id)


def telegram_identity_label(
    tg_id: int, username: str = "", display_name: str = "", comment: str = ""
) -> str:
    # display_name is retained for API compatibility; it is Telegram profile
    # metadata, not the operator's explicit comment and is not used as a label.
    return get_display_name(
        {"tg_id": tg_id, "username": username, "display_name": display_name, "notes": comment}
    )


def family_profile_map(
    db_path: str | None = None, *, telegram_ids: Iterable[int] | None = None
) -> dict[int, dict[str, Any]]:
    """Resolve owners for the requested members, or all links if unfiltered."""
    ids: tuple[int, ...] = ()
    where = ""
    if telegram_ids is not None:
        ids = tuple(dict.fromkeys(int(value) for value in telegram_ids))
        if not ids:
            return {}
        where = " WHERE l.telegram_id IN (" + ",".join("?" for _ in ids) + ")"
    with db.connect(db_path) as connection:
        rows = connection.execute(
            """SELECT l.telegram_id,l.profile_tg_id,
                      p.uuid,p.email,p.sub_id,p.expiry_time,p.enable
                 FROM telegram_profile_links l
                 LEFT JOIN users p ON p.tg_id=l.profile_tg_id""" + where,
            ids,
        ).fetchall()
    profiles: dict[int, dict[str, Any]] = {}
    for row in rows:
        telegram_id = int(row[0] or 0)
        profile_tg_id = int(row[1] or 0)
        if telegram_id <= 0 or profile_tg_id <= 0 or telegram_id == profile_tg_id:
            continue
        profile = {
            "family_subscription": True,
            "family_owner_tg_id": profile_tg_id,
            "family_owner_expiry_time": row[5],
            "family_owner_enable": bool(row[6]) if row[6] is not None else False,
            "family_owner_has_subscription": any(
                str(row[index] or "").strip() for index in (2, 3, 4)
            ),
        }
        profiles[telegram_id] = profile
    return profiles


def profile_owner(tg_id: int, db_path: str | None = None) -> int:
    with db.connect(db_path) as connection:
        row = connection.execute(
            "SELECT profile_tg_id FROM telegram_profile_links WHERE telegram_id=?", (int(tg_id),)
        ).fetchone()
    return int(row[0]) if row and int(row[0] or 0) > 0 else int(tg_id)


def linked_count(tg_id: int, db_path: str | None = None) -> int:
    owner = profile_owner(tg_id, db_path)
    with db.connect(db_path) as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM telegram_profile_links WHERE profile_tg_id=? AND telegram_id<>?", (owner, owner)
        ).fetchone()
    return 1 + int(row[0] or 0)


def expected_payment_amount(tg_id: int, db_path: str | None = None) -> int:
    owner = profile_owner(tg_id, db_path)
    with db.connect(db_path) as connection:
        row = connection.execute(
            "SELECT custom_payment_price FROM users WHERE tg_id=?", (owner,)
        ).fetchone()
    override = row[0] if row else None
    return renewal_amount(override, 1 if override is not None else linked_count(owner, db_path))


def renewal_amount(override: int | None, accounts: int) -> int:
    if override is not None:
        return max(0, int(override))
    base = max(0, int(round(float(getattr(config, 'PAYMENT_PRICE', 0) or 0))))
    return base * accounts


def expected_payment_amounts(connection: Any, profile_ids: Iterable[int]) -> dict[int, int]:
    """Batch the scalar price lookup for a page of profiles, using the same connection."""
    ids = tuple(dict.fromkeys(int(value) for value in profile_ids))
    if not ids:
        return {}
    values = ",".join("(CAST(? AS BIGINT))" for _ in ids)
    # Mirror profile_owner(id) for the override and linked_count(owner) for
    # the number of participants. Ignore self-links when counting relatives.
    rows = connection.execute(
        f"""WITH requested(id) AS (VALUES {values}),
                 owners AS (
                     SELECT r.id, COALESCE(l.profile_tg_id, r.id) AS owner_id
                       FROM requested r
                       LEFT JOIN telegram_profile_links l ON l.telegram_id=r.id AND l.profile_tg_id>0
                 )
            SELECT o.id, u.custom_payment_price, 1 + COUNT(m.telegram_id)
              FROM owners o
              LEFT JOIN users u ON u.tg_id=o.owner_id
              LEFT JOIN telegram_profile_links parent
                     ON parent.telegram_id=o.owner_id AND parent.profile_tg_id>0
              LEFT JOIN telegram_profile_links m
                     ON m.profile_tg_id=COALESCE(parent.profile_tg_id, o.owner_id)
                    AND m.telegram_id<>m.profile_tg_id
             GROUP BY o.id, u.custom_payment_price""",
        ids,
    ).fetchall()
    return {int(row[0]): renewal_amount(row[1], int(row[2])) for row in rows}


def payment_profile_id(tg_id: int, db_path: str | None = None) -> int:
    return profile_owner(tg_id, db_path)


def expected_payment_amount_for_payment(payment_id: int, db_path: str | None = None) -> int:
    with db.connect(db_path) as connection:
        row = connection.execute("SELECT COALESCE(expected_amount,amount,0) FROM payments WHERE id=?", (int(payment_id),)).fetchone()
    return max(0, int(row[0] or 0)) if row else 0


def profile_accounts(tg_id: int, db_path: str | None = None) -> list[dict[str, Any]]:
    owner = profile_owner(tg_id, db_path)
    with db.connect(db_path) as connection:
        rows = connection.execute(
            """SELECT u.tg_id,
                      COALESCE(NULLIF(TRIM(u.username),''),'') AS username,
                      COALESCE(NULLIF(TRIM(u.display_name),''),'') AS display_name,
                      COALESCE(NULLIF(TRIM(u.notes),''),'') AS notes
                 FROM users u
                WHERE u.tg_id=? OR u.tg_id IN (SELECT telegram_id FROM telegram_profile_links WHERE profile_tg_id=?)
                ORDER BY CASE WHEN u.tg_id=? THEN 0 ELSE 1 END,u.tg_id""",
            (owner, owner, owner),
        ).fetchall()
    return [
        {
            "tg_id": int(row[0]),
            "username": str(row[1] or ""),
            "display_name": str(row[2] or ""),
            "notes": str(row[3] or ""),
            "label": telegram_identity_label(int(row[0]), str(row[1] or ""), str(row[2] or ""), str(row[3] or "")),
        }
        for row in rows
    ]


def _has_own_vpn_identity(user_row: Any) -> bool:
    """Whether a Telegram account already owns a separate VPN identity.

    Legacy rows can retain a positive expiry timestamp after a client was
    removed. Expiry alone is not a credential and should not block an invited
    account from joining a family profile.
    """
    return any(str(user_row[index] or "").strip() for index in (2, 3, 4))


def approve_profile_link_sync(token: str, telegram_id: int, db_path: str | None = None) -> int:
    """Consume a short-lived request only when the invited account starts the bot."""
    import hashlib, time
    digest = hashlib.sha256(str(token).encode()).hexdigest()
    with db.connect(db_path) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(494, hashtext(?))", (digest,))
        row = connection.execute(
            "SELECT profile_tg_id,expires_at,consumed_at FROM telegram_profile_link_requests WHERE token_hash=?",
            (digest,),
        ).fetchone()
        if not row or row[2] or int(row[1] or 0) < int(time.time()):
            raise ValueError("Ссылка привязки недействительна, истекла или уже использована")
        owner = int(row[0])
        if owner == int(telegram_id):
            raise ValueError("Нельзя привязать основной аккаунт к самому себе")
        # Serialize membership changes for one profile so concurrent invites
        # cannot exceed the four-account cap.
        for identity in sorted({owner, int(telegram_id)}):
            connection.execute("SELECT pg_advisory_xact_lock(495, hashtext(?))", (str(identity),))
        owner_link = connection.execute("SELECT profile_tg_id FROM telegram_profile_links WHERE telegram_id=?", (owner,)).fetchone()
        if owner_link and int(owner_link[0]) != owner:
            raise ValueError("Основной аккаунт уже связан с другим профилем; создайте новую ссылку")
        users = connection.execute(
            "SELECT tg_id,COALESCE(registration_status,'active'),COALESCE(uuid,''),COALESCE(email,''),COALESCE(sub_id,''),COALESCE(expiry_time,0) FROM users WHERE tg_id IN (?,?) ORDER BY tg_id FOR UPDATE",
            (owner, int(telegram_id)),
        ).fetchall()
        by_id = {int(item[0]): item for item in users}
        if owner not in by_id or int(telegram_id) not in by_id:
            raise ValueError("Оба аккаунта должны начать диалог с ботом")
        if str(by_id[owner][1]).lower() != 'active':
            raise ValueError("Основной аккаунт должен пройти проверку PIN-кода")
        existing = connection.execute(
            "SELECT profile_tg_id FROM telegram_profile_links WHERE telegram_id=?", (int(telegram_id),)
        ).fetchone()
        if existing and int(existing[0]) != int(telegram_id):
            if int(existing[0]) not in {owner, int(telegram_id)}:
                raise ValueError("Этот аккаунт уже связан с другим профилем")
            # A new, valid invite from the same owner is safe to acknowledge
            # for an already-linked member, even when the family is full.
            # Consume only after ownership has been confirmed.
            connection.execute(
                "UPDATE telegram_profile_link_requests SET consumed_at=? WHERE token_hash=? AND consumed_at IS NULL",
                (int(time.time()), digest),
            )
            return owner
        in_flight = connection.execute("SELECT id FROM payments WHERE tg_id IN (?,?) AND status='processing' LIMIT 1", (owner, int(telegram_id))).fetchone()
        if in_flight:
            raise ValueError("Платёж профиля сейчас обрабатывается или требует сверки; повторите привязку после завершения обработки")
        count = connection.execute(
            "SELECT COUNT(*) FROM telegram_profile_links WHERE profile_tg_id=? AND telegram_id<>?", (owner, owner)
        ).fetchone()
        if 1 + int(count[0] or 0) >= 4:
            raise ValueError("В одном профиле может быть не более 4 Telegram аккаунтов")
        alias = by_id[int(telegram_id)]
        own_members = connection.execute(
            "SELECT COUNT(*) FROM telegram_profile_links WHERE profile_tg_id=? AND telegram_id<>?",
            (int(telegram_id), int(telegram_id)),
        ).fetchone()
        if int(own_members[0] or 0):
            raise ValueError("У приглашённого аккаунта уже есть своя семья; автоматическое объединение запрещено")
        if _has_own_vpn_identity(alias):
            raise ValueError("У дополнительного аккаунта уже есть данные VPN-подписки; сначала разберите профиль в панели")
        connection.execute(
            "INSERT INTO telegram_profile_links(telegram_id,profile_tg_id,linked_at) VALUES(?,?,CURRENT_TIMESTAMP) ON CONFLICT(telegram_id) DO UPDATE SET profile_tg_id=excluded.profile_tg_id,linked_at=CURRENT_TIMESTAMP WHERE telegram_profile_links.profile_tg_id=telegram_profile_links.telegram_id",
            (int(telegram_id), owner),
        )
        current = connection.execute(
            "SELECT profile_tg_id FROM telegram_profile_links WHERE telegram_id=?", (int(telegram_id),)
        ).fetchone()
        if not current or int(current[0]) != owner:
            raise ValueError("Этот аккаунт уже связан с другим профилем")
        # Keep pending PIN state intact. Once it becomes active, the alias is
        # eligible for broadcasts and shared subscription access.
        connection.execute(
            "UPDATE telegram_profile_link_requests SET consumed_at=? WHERE token_hash=? AND consumed_at IS NULL",
            (int(time.time()), digest),
        )
        return owner


def create_profile_link_request_sync(owner_tg_id: int, db_path: str | None = None, ttl_seconds: int = 1800) -> str:
    """Create a one-use family invitation for the profile owner."""
    import hashlib
    import secrets
    import time
    owner = profile_owner(int(owner_tg_id), db_path)
    if owner != int(owner_tg_id):
        raise ValueError("Создать ссылку может только владелец профиля")
    with db.connect(db_path) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(495, hashtext(?))", (str(owner),))
        user = connection.execute(
            "SELECT COALESCE(registration_status,'active') FROM users WHERE tg_id=?", (owner,)
        ).fetchone()
        count = connection.execute(
            "SELECT COUNT(*) FROM telegram_profile_links WHERE profile_tg_id=? AND telegram_id<>?", (owner, owner)
        ).fetchone()
        if not user or str(user[0]).lower() != 'active':
            raise ValueError("Основной аккаунт должен пройти проверку PIN-кода")
        if 1 + int(count[0] or 0) >= 4:
            raise ValueError("Достигнут лимит: максимум 4 аккаунта вместе с основным")
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        connection.execute(
            "DELETE FROM telegram_profile_link_requests WHERE expires_at<? OR consumed_at IS NOT NULL", (now,)
        )
        connection.execute(
            "INSERT INTO telegram_profile_link_requests(token_hash,profile_tg_id,created_at,expires_at,created_by) VALUES(?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), owner, now, now + max(60, int(ttl_seconds)), owner),
        )
    return token


def unlink_profile_member_sync(owner_tg_id: int, telegram_id: int, db_path: str | None = None) -> None:
    owner = profile_owner(int(owner_tg_id), db_path)
    if owner != int(owner_tg_id):
        raise ValueError("Отвязать участника может только владелец профиля")
    if int(telegram_id) == owner:
        raise ValueError("Основной аккаунт нельзя отвязать от собственного профиля")
    with db.connect(db_path) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(495, hashtext(?))", (str(owner),))
        row = connection.execute(
            "SELECT profile_tg_id FROM telegram_profile_links WHERE telegram_id=?", (int(telegram_id),)
        ).fetchone()
        if not row or int(row[0]) != owner:
            raise ValueError("Аккаунт не привязан к этому профилю")
        in_flight = connection.execute("SELECT id FROM payments WHERE tg_id IN (?,?) AND status='processing' LIMIT 1", (owner, int(telegram_id))).fetchone()
        if in_flight:
            raise ValueError("Платёж профиля сейчас обрабатывается или требует сверки; повторите отвязку после завершения обработки")
        connection.execute("DELETE FROM telegram_profile_links WHERE telegram_id=?", (int(telegram_id),))


def list_payment_page(connection, *, history: bool, page_number: int, page_size: int):
    """Read one page plus a lookahead row for navigation."""
    status_filter = ("payments.status NOT IN ('pending','processing')" if history else
                     "(payments.status IN ('pending','processing') OR payments.status IS NULL)")
    direction = "DESC" if history else "ASC"
    return connection.execute(
            f"""SELECT payments.*,
                      COALESCE(users.username,'') AS current_username,
                      COALESCE(users.display_name,'') AS current_display_name,
                      COALESCE(users.notes,'') AS user_notes
                 FROM payments LEFT JOIN users ON users.tg_id=payments.tg_id
                WHERE {status_filter} ORDER BY payments.id {direction} LIMIT ? OFFSET ?""",
            (page_size + 1, (page_number - 1) * page_size),
    ).fetchall()
