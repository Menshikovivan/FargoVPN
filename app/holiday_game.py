"""Festive game. A Telegram player owns the turn, the shared profile owns the bonus."""
from __future__ import annotations

import hashlib
import json
import logging
import secrets

import config
import db
from holiday_calendar import greeting
from services import holiday_limit, holiday_notifications, holiday_reward, subscriptions
from time_utils import now_local

log = logging.getLogger(__name__)


def _enabled(now):
    return bool(greeting(getattr(config, "BOT_NEW_YEAR_THEME", "auto"), now.date()))


def _candidate(conn, player_id, now):
    row = conn.execute(
        """SELECT owner.tg_id,owner.uuid,owner.email,owner.sub_id,owner.expiry_time
             FROM users player
             LEFT JOIN telegram_profile_links link ON link.telegram_id=player.tg_id
             JOIN users owner ON owner.tg_id=COALESCE(link.profile_tg_id,player.tg_id)
             LEFT JOIN telegram_profile_links parent ON parent.telegram_id=owner.tg_id
            WHERE player.tg_id=? AND player.tg_id>0 AND owner.tg_id>0
              AND COALESCE(player.registration_status,'active')='active'
              AND COALESCE(owner.registration_status,'active')='active'
              AND COALESCE(parent.profile_tg_id,owner.tg_id)=owner.tg_id
              AND owner.enable=1 AND (owner.expiry_time=0 OR owner.expiry_time>?)""",
        (player_id, int(now.timestamp() * 1000)),
    ).fetchone()
    if not row or not all(str(value or "").strip() for value in tuple(row)[1:4]):
        return None
    owner, uid, email, sub_id, expiry = tuple(row)
    fingerprint = hashlib.sha256(json.dumps((owner, uid, email, sub_id)).encode()).hexdigest()
    return int(owner), fingerprint, "vip" if expiry == 0 else "reward"


def _profile(conn, player_id, now):
    """Only finite subscriptions can enter the award queue."""
    candidate = _candidate(conn, player_id, now)
    return candidate[:2] if candidate and candidate[2] == "reward" else None


def _turn(conn, player_id, day, attempt=None):
    if attempt is None:
        row = conn.execute(
            "SELECT * FROM holiday_plays WHERE player_id=? AND play_date=? ORDER BY attempt_no DESC LIMIT 1",
            (player_id, day),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM holiday_plays WHERE player_id=? AND play_date=? AND attempt_no=?",
            (player_id, day, attempt),
        ).fetchone()
    return dict(row) if row else None


def invitation(player_id: int, db_path=None):
    """Describe the next turn. Opening a prompt never reserves or spends it."""
    now = now_local()
    limit = holiday_limit.read()
    if not _enabled(now):
        return None
    with db.connect(db_path) as conn:
        candidate = _candidate(conn, player_id, now)
        if not candidate:
            return None
        last = _turn(conn, player_id, now.date().isoformat())
        attempt = int(last["attempt_no"]) + 1 if last else 1
        if attempt > limit:
            return None
        return candidate[2], attempt, limit, candidate[1]


def offer(player_id: int, db_path=None) -> str:
    prompt = invitation(player_id, db_path)
    return prompt[0] if prompt else ""


def available(player_id: int, db_path=None) -> bool:
    return bool(offer(player_id, db_path))


def _settle(row, db_path):
    key = (row["player_id"], row["play_date"], row["attempt_no"], row["owner_id"], row["profile_hash"])
    identity = (row["owner_id"], row["profile_hash"])

    def save_plan(plan):
        # Commit before calling 3x-ui. A saved plan is never a license to
        # retry a POST, even if the previous process died before the reply.
        with db.connect(db_path) as conn:
            if _profile(conn, row["player_id"], now_local()) != identity:
                raise RuntimeError("Профиль участника изменился")
            updated = conn.execute(
                """UPDATE holiday_plays SET plan=? WHERE player_id=? AND play_date=? AND attempt_no=?
                     AND owner_id=? AND profile_hash=? AND state='pending' AND plan IS NULL""",
                (json.dumps(plan, separators=(",", ":")), *key),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Повторная выдача приза запрещена")

    try:
        if not row["plan"]:
            with db.connect(db_path) as conn:
                if _profile(conn, row["player_id"], now_local()) != identity:
                    return False
        plan = json.loads(row["plan"]) if row["plan"] is not None else None
        if row["plan"] is not None and not isinstance(plan, dict):
            return False
        target = holiday_reward.grant_day_sync(row["owner_id"], plan, save_plan, db_path)
        with db.connect(db_path) as conn:
            updated = conn.execute(
                """UPDATE holiday_plays SET state='won',expiry_time=?,win_notice=?
                     WHERE player_id=? AND play_date=? AND attempt_no=? AND owner_id=? AND profile_hash=?
                     AND state='pending' AND plan IS NOT NULL""",
                (target, holiday_notifications.BOTH, *key),
            )
            won = updated.rowcount == 1
    except Exception as error:
        log.warning("Новогодний бонус ожидает сверки (%s)", type(error).__name__)
        return False
    if won:
        holiday_notifications.wake()
    return won


def _settle_queue(identity, db_path, *, verify_only=False):
    """Call only under the same advisory lock as payments and renewals."""
    with db.connect(db_path) as conn:
        pending = conn.execute(
            """SELECT * FROM holiday_plays WHERE owner_id=? AND profile_hash=? AND state='pending'
                ORDER BY CASE WHEN plan IS NOT NULL THEN 0 ELSE 1 END,play_date,created_at,player_id,attempt_no
                LIMIT 20""", identity,
        ).fetchall()
    for item in pending:
        row = dict(item)
        if not row["plan"]:
            if verify_only:
                break
            with db.connect(db_path) as conn:
                if _profile(conn, row["player_id"], now_local()) != identity:
                    continue
        if not _settle(row, db_path):
            # Two unresolved plans for the same profile could claim one
            # extension twice. Keep later winners safely recorded instead.
            break


def recheck_pending(db_path=None):
    """Boot reconciliation is read-only on 3x-ui. Never replay a draw."""
    if not _enabled(now_local()):
        return
    with db.connect(db_path) as conn:
        rows = conn.execute(
            """SELECT DISTINCT owner_id,profile_hash FROM holiday_plays
                WHERE state='pending' AND plan IS NOT NULL ORDER BY owner_id,profile_hash LIMIT 20"""
        ).fetchall()
    for row in rows:
        with subscriptions._subscription_identity_lock_sync(row[0], db_path):
            _settle_queue(tuple(row), db_path, verify_only=True)


def _by_message(conn, player_id, message_id):
    if message_id is None:
        return None
    row = conn.execute("SELECT * FROM holiday_plays WHERE player_id=? AND message_id=?",
                       (player_id, message_id)).fetchone()
    return dict(row) if row else None


def play(player_id: int, guess: int, expected_day: str, db_path=None, *,
         expected_mode: str | None = None, expected_attempt: int | None = None,
         message_id: int | None = None, expected_profile: str | None = None) -> dict:
    if message_id is not None and (type(message_id) is not int or message_id <= 0):
        return {"status": "invalid"}
    if expected_attempt is not None and (type(expected_attempt) is not int or not 1 <= expected_attempt <= 9):
        return {"status": "invalid"}
    if type(guess) is not int or not 1 <= guess <= 9:
        return {"status": "invalid"}
    now = now_local()
    if not _enabled(now):
        return {"status": "off"}
    if now.date().isoformat() != expected_day:
        return {"status": "stale"}
    with db.connect(db_path) as conn:
        candidate = _candidate(conn, player_id, now)
    if not candidate or (expected_mode is not None and candidate[2] != expected_mode):
        return {"status": "ineligible"}
    owner_id, fingerprint, mode = candidate
    if expected_profile is not None and expected_profile != fingerprint:
        return {"status": "ineligible"}
    profile = (owner_id, fingerprint)
    with subscriptions._subscription_identity_lock_sync(owner_id, db_path):
        now = now_local()
        if not _enabled(now):
            return {"status": "off"}
        if now.date().isoformat() != expected_day:
            return {"status": "stale"}
        with db.connect(db_path) as conn:
            if _candidate(conn, player_id, now) != candidate:
                return {"status": "ineligible"}
            # Keep the cap per Telegram player even if a family link changes.
            # The prompt pins a slot; message_id prevents spending a later slot
            # when Telegram resends the same private message.
            limit = holiday_limit.read()
            last = _turn(conn, player_id, expected_day)
            used = int(last["attempt_no"]) if last else 0
            attempt = expected_attempt or used + 1
            row = _by_message(conn, player_id, message_id)
            if row is None and attempt <= used:
                row = _turn(conn, player_id, expected_day, attempt)
            if row is None and used >= limit:
                if message_id is not None or expected_attempt is not None:
                    return {"status": "exhausted", "remaining": 0}
                # Legacy callers without a Telegram message expect the saved draw.
                row = last
            repeat = row is not None
            if row is None:
                if attempt != used + 1 or attempt > limit:
                    return {"status": "ineligible"}
                drawn = secrets.randbelow(9) + 1
                created = conn.execute(
                    """INSERT INTO holiday_plays
                         (player_id,play_date,attempt_no,message_id,owner_id,guess,drawn,state,profile_hash,win_notice)
                       VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    (player_id, expected_day, attempt, message_id, owner_id, guess, drawn,
                     "vip" if mode == "vip" else ("pending" if guess == drawn else "lost"), fingerprint,
                     holiday_notifications.BOTH if mode == "vip" and guess == drawn else 0),
                )
                repeat = created.rowcount != 1
                row = _turn(conn, player_id, expected_day, attempt)
                used = attempt
            if not row or (row["owner_id"], row["profile_hash"]) != profile:
                return {"status": "ineligible"}
            if row["play_date"] != expected_day:
                return {"status": "stale"}
        if not repeat and row["state"] == "vip" and row["win_notice"]:
            holiday_notifications.wake()
        if row["state"] == "pending":
            _settle_queue(profile, db_path)
            with db.connect(db_path) as conn:
                row = _turn(conn, player_id, expected_day, row["attempt_no"])
        result = dict(status=row["state"], guess=row["guess"], drawn=row["drawn"],
                      expiry_time=row["expiry_time"], repeat=repeat)
        if limit > 1 or expected_attempt is not None or message_id is not None:
            result.update(attempt_no=row["attempt_no"], limit=limit, remaining=max(0, limit - used))
        return result
