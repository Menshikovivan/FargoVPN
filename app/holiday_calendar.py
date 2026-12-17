"""One calendar for both the Telegram decorations and the daily game."""
from datetime import date


def greeting(mode: str | None, today: date) -> str:
    mode = str(mode or "auto").strip().lower()
    season = (today.month == 12 and today.day >= 15) or (today.month == 1 and today.day <= 10)
    if mode == "off" or (mode != "on" and not season):
        return ""
    return "С наступающим Новым годом!" if today.month == 12 else "С Новым годом!"
