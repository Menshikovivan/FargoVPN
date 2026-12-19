"""Telegram prompts and delivery for the New Year game. Only the backend draws."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import timedelta

from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
from holiday_calendar import greeting
from services import holiday_limit
from time_utils import format_subscription_expiry, now_local

logger = logging.getLogger(__name__)

OFF = "🎄 Новогодняя игра сейчас выключена."
STALE = "Наступил новый день. Откройте главное меню и начните игру заново."
INELIGIBLE = "Условия подписки изменились. Проверьте подписку и откройте главное меню заново."
UNAVAILABLE = (
    "Сегодня игра недоступна. Если попытки закончились, дождитесь следующего дня. "
    "Иначе проверьте подписку."
)
ERROR = "Не удалось проверить результат. Напишите в поддержку, и мы поможем разобраться."
INVALID = "Отправьте одну цифру от 1 до 9. Попытка осталась у вас."
VIP_NOTE = "👑 У вас уже есть VIP-привилегии. Подписка бессрочная, поэтому дни не начисляются."


def offer(player_id: int) -> str:
    """Keep the rest of the menu usable if the optional game is unavailable."""
    try:
        import holiday_game
        mode = holiday_game.offer(player_id)
        return mode if mode in ("vip", "reward") else ""
    except Exception as error:
        logger.warning("Не удалось проверить доступность игры (%s)", type(error).__name__)
        return ""


def _prompt(actor):
    if holiday_limit.read() == 1:
        mode = offer(actor)
        return (mode, 1, 1, None) if mode else None
    try:
        import holiday_game
        return holiday_game.invitation(actor)
    except Exception as error:
        logger.warning("Не удалось проверить число попыток (%s)", type(error).__name__)
        return None


def _actions(*, support: bool = False, again_day: str = ""):
    builder = InlineKeyboardBuilder()
    builder.button(text="📋 Моя подписка", callback_data="menu:stats")
    if support:
        builder.button(text="🆘 Поддержка", callback_data="menu:support")
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    if again_day:
        builder.button(text="🎄 Сыграть ещё", callback_data=f"holiday:start:{again_day}")
    return builder.adjust(2, 1).as_markup()


def _cancel(token: str):
    builder = InlineKeyboardBuilder()
    builder.button(text="↩️ В меню", callback_data=f"holiday:back:{token}")
    return builder.as_markup()


async def handle_button(call, state, waiting, acknowledge, theme) -> bool:
    """Return True only when the current player asked to return home."""
    actor = call.from_user.id
    msg = call.message
    if not msg or msg.chat.type != "private" or msg.chat.id != actor:
        await acknowledge(call, "Игра доступна в личном чате с ботом.")
        return False
    current = await state.get_state()
    if call.data.startswith("holiday:back:"):
        token = (await state.get_data()).get("holiday_token")
        if current != waiting.state or not token or call.data != f"holiday:back:{token}":
            await acknowledge(call, "Эта кнопка устарела.")
            return False
        await state.clear()
        await acknowledge(call)
        return True
    if not theme():
        await acknowledge(call, OFF, show_alert=True)
        return False
    today = now_local().date().isoformat()
    if call.data != f"holiday:start:{today}":
        await acknowledge(call, "Откройте свежее меню командой /start.", show_alert=True)
        return False
    if current:
        text = "Жду цифру от 1 до 9." if current == waiting.state else "Сначала завершите текущее действие."
        await acknowledge(call, text, show_alert=True)
        return False
    if not await acknowledge(call):
        return False
    prompt = await asyncio.to_thread(_prompt, actor)
    # A second tap or a switch to payment/support could have arrived while waiting.
    if await state.get_state():
        return False
    if not prompt:
        await msg.answer(UNAVAILABLE, reply_markup=_actions())
        return False
    mode, attempt, limit, profile = prompt
    token = secrets.token_hex(6)
    await state.set_data({"holiday_day": today, "holiday_token": token, "holiday_mode": mode,
                          "holiday_attempt": attempt, "holiday_profile": profile})
    await state.set_state(waiting)
    quota = "Одна попытка в день." if limit == 1 else (
        f"Попытка <b>{attempt} из {limit}</b>. Доступно сегодня с учётом этого хода — {limit - attempt + 1}."
    )
    if mode == "vip":
        rules = f"{VIP_NOTE}\nИграем для настроения! {quota}"
    else:
        rules = (
            "Угадаете — добавлю к подписке <b>1 день</b>!\n"
            f"{quota} В семье выигрыши складываются."
        )
    sent = None
    try:
        sent = await msg.answer(
            "🎄 <b>Угадай число</b>\n\n"
            "Отправьте в чат одну цифру <b>от 1 до 9</b>. 🐶 Я крутану рулетку.\n\n"
            f"{rules}",
            parse_mode="HTML", reply_markup=_cancel(token),
        )
    finally:
        if sent is None and (await state.get_data()).get("holiday_token") == token:
            await state.clear()
    return False


def _result_text(result: dict) -> str:
    heading = "Сегодня вы уже играли.\n\n" if result.get("repeat") else ""
    numbers = f"Ваше число <b>{int(result['guess'])}</b> · Выпало <b>{int(result['drawn'])}</b>"
    if result["status"] == "vip":
        match = int(result["guess"]) == int(result["drawn"])
        outcome = "🐶 <b>Угадали!</b> Давайте лапу! 🐾" if match else "🐾 В этот раз числа не совпали."
        outcome += f"\n{VIP_NOTE}"
    elif result["status"] == "won":
        expiry = format_subscription_expiry(int(result["expiry_time"]))
        outcome = f"🎁 <b>Угадали! +1 день</b>\nПодписка действует до {expiry}."
    elif result["status"] == "pending":
        outcome = (
            "🎁 <b>Угадали!</b> Выигрыш сохранён. Продление на 1 день пока не подтверждено.\n"
            "Проверьте срок в «Моей подписке». Если он не изменится, напишите в поддержку."
        )
    else:
        outcome = "🐾 В этот раз числа не совпали."
    remaining = result.get("remaining", 0)
    if remaining:
        return f"{heading}{numbers}\n\n{outcome}\n\nПопыток на сегодня осталось <b>{remaining}</b>."
    tomorrow = now_local().date() + timedelta(days=1)
    again = "Новая попытка завтра после 00:00." if greeting(
        getattr(config, "BOT_NEW_YEAR_THEME", "auto"), tomorrow
    ) else "С праздником! 🎄"
    return f"{heading}{numbers}\n\n{outcome}\n\n{again}"


async def _play(message, guess: int, expected_day: str, mode: str, attempt: int, profile: str | None) -> dict:
    import holiday_game
    options = {"expected_mode": mode}
    message_id = getattr(message, "message_id", None)
    if type(message_id) is int:
        options.update(message_id=message_id, expected_attempt=attempt, expected_profile=profile)
    elif holiday_limit.read() > 1:
        # Never consume a second slot without a durable idempotency key.
        return {"status": "invalid"}
    task = asyncio.create_task(asyncio.to_thread(
        holiday_game.play, message.from_user.id, guess, expected_day, **options,
    ))
    done, _ = await asyncio.wait({task}, timeout=0.8)
    if not done:
        try:
            await message.bot.send_chat_action(chat_id=message.chat.id, action="typing", request_timeout=2)
        except Exception:
            pass  # The result must still reach the player.
    return await task


async def handle_guess(message, state, waiting, theme) -> None:
    if message.chat.type != "private" or message.chat.id != message.from_user.id:
        return
    if await state.get_state() != waiting.state:
        return
    data = await state.get_data()
    today = now_local().date().isoformat()
    enabled = bool(theme())
    if not enabled or data.get("holiday_day") != today:
        await state.clear()
        await message.answer(STALE if enabled else OFF, reply_markup=_actions())
        return
    mode = data.get("holiday_mode")
    if mode not in ("reward", "vip"):
        await state.clear()
        await message.answer(INELIGIBLE, reply_markup=_actions())
        return
    text = (message.text or "").strip()
    if not re.fullmatch(r"[1-9]", text):
        await message.answer(INVALID, reply_markup=_cancel(data["holiday_token"]))
        return
    # Consume the prompt before yielding. The durable per-player lock lives in play().
    await state.clear()
    try:
        result = await _play(message, int(text), today, mode,
                             data.get("holiday_attempt", 1), data.get("holiday_profile"))
        status = result["status"]
        played = status in {"won", "lost", "pending", "vip"}
        notices = {"off": OFF, "stale": STALE, "ineligible": INELIGIBLE, "invalid": INVALID,
                   "exhausted": "На сегодня попытки закончились. Все предыдущие результаты сохранены."}
        result_html = _result_text(result) if played else notices.get(status, ERROR)
    except Exception as error:
        logger.warning("Не удалось получить результат игры (%s)", type(error).__name__)
        await message.answer(ERROR, reply_markup=_actions(support=True))
        return
    again_day = today if played and result.get("remaining", 0) > 0 else ""
    markup = _actions(support=status == "pending" or result_html == ERROR, again_day=again_day)
    if played and not result.get("repeat"):
        try:
            from holiday_media import show_spin
            if await show_spin(message, int(result["guess"]), int(result["drawn"]), result_html, markup):
                return
        except Exception as error:
            logger.warning("Анимация игры недоступна (%s)", type(error).__name__)
    await message.answer(result_html, parse_mode="HTML", reply_markup=markup)
