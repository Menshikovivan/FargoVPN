"""Consume admin notices committed with holiday wins, outside the game transaction."""
from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger(__name__)
TELEGRAM, PUSH = 1, 2
BOTH = TELEGRAM | PUSH
_BATCH = 20
_listener: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def wake():
    """Called from a game thread after commit. Startup also drains saved notices."""
    listener = _listener
    if listener:
        loop, event = listener
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            # The bot is shutting down. Pending bits survive until next start.
            pass


def _pending(db_path):
    import db
    with db.connect(db_path) as conn:
        rows = conn.execute(
            """SELECT h.player_id,h.owner_id,h.play_date,h.attempt_no,h.drawn,h.state,h.win_notice,
                      u.username,u.display_name
                 FROM holiday_plays h LEFT JOIN users u ON u.tg_id=h.player_id
                WHERE h.win_notice > 0 AND h.state IN ('won','vip') AND h.guess=h.drawn
                ORDER BY h.play_date,h.created_at,h.player_id,h.attempt_no LIMIT ?""",
            (_BATCH,),
        ).fetchall()
    return [dict(row) for row in rows]


def _claim(db_path, row, channel):
    # Commit each bit before contacting its provider. Never replay a send whose
    # result is uncertain, even when two workers picked up the same turn.
    import db
    with db.connect(db_path) as conn:
        updated = conn.execute(
            """UPDATE holiday_plays SET win_notice=win_notice-?
                WHERE player_id=? AND play_date=? AND attempt_no=? AND state=?
                  AND guess=drawn AND (win_notice & ?)<>0""",
            (channel, row["player_id"], row["play_date"], row["attempt_no"], row["state"], channel),
        )
        return updated.rowcount == 1


def _detail(row):
    # Both transports render plain text. Keep names on one line and strip
    # directional controls so that a name cannot impersonate the result.
    username = str(row["username"] or "").strip().lstrip("@")
    if re.fullmatch(r"[a-zA-Z0-9_]{1,32}", username):
        player = "@" + username
    else:
        name = " ".join(str(row["display_name"] or "").split())
        name = "".join(c for c in name if c.isprintable())[:64]
        player = name.replace("<", "‹").replace(">", "›") or "Участник"
    family = row["player_id"] != row["owner_id"]
    if row["state"] == "vip":
        outcome = "VIP · " + ("Семейная подписка · " if family else "") + "без начисления дней"
    else:
        outcome = "🎁 +1 день к " + ("семейной подписке" if family else "подписке")
    return (f"🎄 Новогодняя рулетка · {player}\n"
            f"Угадано число {row['drawn']} · Попытка {row['attempt_no']}\n{outcome}")


async def _telegram(bot, config, text):
    if getattr(config, "HOLIDAY_WIN_TELEGRAM_ENABLED", True) is not True:
        return
    admins = getattr(config, "ADMIN_IDS", ())
    if not isinstance(admins, (list, tuple, set)):
        return
    recipients = {int(v) for v in admins if re.fullmatch(r"[0-9]{1,19}", str(v)) and int(v) > 0}
    import message_journal
    for recipient in sorted(recipients):
        try:
            with message_journal.suppress():
                await bot.send_message(recipient, text, parse_mode=None, disable_web_page_preview=True,
                                       request_timeout=10)
        except Exception as error:
            log.warning("Не удалось отправить выигрыш в Telegram (%s)", type(error).__name__)


async def _send(bot, config, db_path, row, channel, text):
    if not await asyncio.to_thread(_claim, db_path, row, channel):
        return
    try:
        if channel == TELEGRAM:
            await _telegram(bot, config, text)
        else:
            import push_service
            await asyncio.to_thread(push_service.publish_event, "holiday-win", text)
    except Exception as error:
        log.warning("Не удалось отправить уведомление об игре (%s)", type(error).__name__)


async def drain(bot, config, db_path=None):
    while True:
        rows = await asyncio.to_thread(_pending, db_path)
        for row in rows:
            text = _detail(row)
            await asyncio.gather(*(_send(bot, config, db_path, row, channel, text)
                                   for channel in (TELEGRAM, PUSH) if row["win_notice"] & channel))
        if len(rows) < _BATCH:
            return


async def run(bot, config):
    global _listener
    event = asyncio.Event()
    _listener = asyncio.get_running_loop(), event
    try:
        while True:
            event.clear()
            try:
                await drain(bot, config, config.DB_PATH)
            except Exception as error:
                log.warning("Проверка уведомлений об игре отложена (%s)", type(error).__name__)
                await asyncio.sleep(30)
            else:
                await event.wait()
    finally:
        _listener = None
