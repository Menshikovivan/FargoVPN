"""Show a recorded draw. Delivery must never change a play or touch a subscription."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from aiogram.types import FSInputFile, InputMediaPhoto

log = logging.getLogger(__name__)
_DIRECTORY = Path(__file__).resolve().parent / "static" / "winter"
_DURATION = 3.0


async def show_spin(message, guess: int, drawn: int, result_html: str, markup) -> bool:
    """Replace our animation with its last frame. False requests the text fallback."""
    if type(drawn) is not int or not 1 <= drawn <= 9:
        return False
    clip = _DIRECTORY / f"spin-{drawn}.mp4"
    frame = _DIRECTORY / f"result-{drawn}.jpg"
    if not clip.is_file() or not frame.is_file():
        return False
    try:
        sent = await message.answer_animation(
            animation=FSInputFile(clip), duration=3, width=900, height=650,
            caption=f"🎄 Ваше число — {guess}. Крутим!",
        )
    except Exception as exc:
        log.warning("Не удалось отправить анимацию (%s)", type(exc).__name__)
        return False
    await asyncio.sleep(_DURATION)
    try:
        await sent.edit_media(
            media=InputMediaPhoto(media=FSInputFile(frame), caption=result_html, parse_mode="HTML"),
            reply_markup=markup,
        )
        return True
    except Exception as exc:
        log.info("Не удалось закрепить кадр (%s)", type(exc).__name__)
    try:
        await sent.edit_caption(caption=result_html, parse_mode="HTML", reply_markup=markup)
        return True
    except Exception as exc:
        log.warning("Не удалось подписать результат игры (%s)", type(exc).__name__)
        return False
