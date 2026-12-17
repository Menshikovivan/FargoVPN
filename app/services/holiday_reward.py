"""One-day holiday rewards on existing 3x-ui subscriptions only."""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import Any

from services import subscriptions, xui_api

_DAY_MS = 86_400_000


class RewardIneligible(RuntimeError):
    """The subscription is ineligible and no reward write was attempted."""


def _fingerprint(user: dict, inbounds: list[int]) -> str:
    fields = [user["tg_id"], user["email"], user["uuid"], user["sub_id"], sorted(inbounds)]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _verify(user: dict, record: dict, expiry: int, identity: str) -> None:
    xui_api.verify_created_client(record, dict(
        tg_id=user["tg_id"], email=user["email"], uuid=user["uuid"], sub_id=user["sub_id"],
        expiry=expiry, inbounds=record["inbound_ids"],
    ))
    if _fingerprint(user, record["inbound_ids"]) != identity:
        raise RuntimeError("У подписки изменились владелец, профиль или подключения")


def _check_owner(user: dict, db_path) -> None:
    with subscriptions._connect(db_path) as connection:
        if connection.execute(
            "SELECT 1 FROM payments WHERE tg_id=? AND status='processing' LIMIT 1",
            (user["tg_id"],),
        ).fetchone():
            raise RuntimeError("Сначала требуется сверить платёж")
        current = connection.execute(
            """SELECT 1 FROM users WHERE tg_id=? AND email=? AND uuid=? AND sub_id=?
               AND enable=1 AND COALESCE(registration_status,'active')='active' AND expiry_time=?""",
            (user["tg_id"], user["email"], user["uuid"], user["sub_id"], user["expiry_time"]),
        ).fetchone()
        if not current or user["expiry_time"] <= int(time.time() * 1000):
            raise RuntimeError("Состояние подписки изменилось до записи бонуса")


def _post_once(user: dict, save_plan: Callable[[dict], None], db_path) -> dict:
    email, before = user["email"], user["expiry_time"]
    _check_owner(user, db_path)
    try:
        record = xui_api.get_client_record_sync(email)
    except RuntimeError as error:
        if str(error) == f"Клиент {email} не найден в 3x-ui":
            raise RewardIneligible("Клиент отсутствует в 3x-ui") from None
        raise
    if (xui_api.require_client_record_expiry(record) <= int(time.time() * 1000)
            or not record["normalized"]["enable"] or record["client"].get("enable") is False):
        raise RewardIneligible("У клиента нет действующей подписки с датой окончания")
    target = before + _DAY_MS
    identity = _fingerprint(user, record["inbound_ids"])
    _verify(user, record, before, identity)
    plan = dict(before_ms=before, target_ms=target, identity_hash=identity)
    submitted = False

    def checkpoint(payload: dict[str, Any]) -> None:
        nonlocal submitted
        if (payload.get("id") != user["uuid"] or payload.get("subId") != user["sub_id"]
                or payload.get("email") != email or payload.get("tgId") != user["tg_id"]
                or payload.get("enable") is not True or payload.get("expiryTime") != target):
            raise RuntimeError("Изменение данных клиента при начислении бонуса запрещено")
        if save_plan(dict(plan)) is False:
            raise RuntimeError("План бонуса не сохранён")
        # A panel update replaces the full row. Don't overwrite a change made
        # while the durable checkpoint was being committed.
        fresh = xui_api.get_client_record_sync(email)
        _verify(user, fresh, before, identity)
        if fresh["editable_client"] != record["editable_client"]:
            raise RuntimeError("Карточка клиента изменилась до начисления бонуса")
        _check_owner(user, db_path)
        submitted = True

    try:
        xui_api.update_client_sync(email, {"expiryTime": target}, record=record, before_send=checkpoint)
    except Exception:
        if not submitted:
            raise
        # Lost POST response. Only the exact read-back below may confirm it.
        xui_api.invalidate_snapshot_cache()
    return plan


def grant_day_sync(owner_id: int, plan: dict | None, save_plan: Callable[[dict], None], db_path=None) -> int:
    """Caller holds the owner's identity lock and commits save_plan before POST.

    A persisted plan always means a possible write, even if the worker crashed
    just before sending. Never repeat the POST or derive a second target.
    """
    user = subscriptions.get_user_by_tg_id(owner_id, db_path)
    if (not user or owner_id <= 0 or user["enable"] != 1
            or user.get("registration_status") not in (None, "active")
            or any(not str(user.get(field) or "").strip() for field in ("email", "uuid", "sub_id"))
            or type(user.get("expiry_time")) is not int
            or (plan is None and user["expiry_time"] <= int(time.time() * 1000))):
        error = RewardIneligible if plan is None else RuntimeError
        raise error("У владельца нет действующего профиля с датой окончания")
    if plan is None:
        plan = _post_once(user, save_plan, db_path)
    before, target = plan.get("before_ms"), plan.get("target_ms")
    if (type(before) is not int or type(target) is not int or before <= 0
            or target != before + _DAY_MS or user["expiry_time"] not in (before, target)):
        raise RuntimeError("Срок подписки не соответствует плану бонуса")
    record = xui_api.get_client_record_sync(user["email"])
    _verify(user, record, target, plan.get("identity_hash"))
    with subscriptions._connect(db_path) as connection:
        xui_api.mark_panel_change(connection)
        result = connection.execute(
            """UPDATE users SET expiry_time=?,
                   last_reminder_days=CASE WHEN expiry_time=? THEN -1 ELSE last_reminder_days END
               WHERE tg_id=? AND email=? AND uuid=? AND sub_id=? AND enable=1
               AND COALESCE(registration_status,'active')='active' AND expiry_time IN (?,?)""",
            (target, before, owner_id, user["email"], user["uuid"], user["sub_id"], before, target),
        )
        if result.rowcount != 1:
            raise RuntimeError("Профиль изменился при подтверждении бонуса")
    xui_api.invalidate_snapshot_cache()
    return target
