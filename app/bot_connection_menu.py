"""Keyboards for choosing a device, VPN application and connection guide."""

from aiogram.utils.keyboard import InlineKeyboardBuilder

import cabinet_service
import config

INCY_APP_URL = str(
    getattr(config, "FAQ_INCY_URL", "https://apps.apple.com/ru/app/incy/id6756943388")
).strip() or "https://apps.apple.com/ru/app/incy/id6756943388"


def get_connection_platform_menu():
    """Compact Telegram menu: choose device first, then native VPN client."""
    builder = InlineKeyboardBuilder()
    builder.button(text="🍎 iPhone / iPad", callback_data="connect:ios")
    builder.button(text="🤖 Android", callback_data="connect:android")
    builder.button(text="🛟 Если VPN не подключается", callback_data="faq:troubleshoot")
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(2, 1, 1)
    return builder.as_markup()


def _connection_app_markup(user_id: int, *, platform: str = ""):
    builder = InlineKeyboardBuilder()
    app_order = ([("incy", "🟢 INCY — открыть и импортировать"), ("happ", "⚡ HAPP — открыть и импортировать")]
                 if platform == "ios" else
                 [("happ", "⚡ HAPP — открыть и импортировать"), ("incy", "🟢 INCY — открыть и импортировать")])
    for app_key, label in app_order:
        launch_url = cabinet_service.make_app_launch_url(user_id, app_key)
        if launch_url:
            builder.button(text=label, url=launch_url)
    builder.button(text="📱 Выбрать устройство", callback_data="menu:faq")
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(1, 1, 2)
    return builder.as_markup()


def get_faq_menu():
    return get_connection_platform_menu()


def get_instruction_menu(*, include_store: bool = False):
    builder = InlineKeyboardBuilder()
    if include_store:
        builder.button(text="📲 Открыть Incy в App Store", url=INCY_APP_URL)
    builder.button(text="📚 Все инструкции", callback_data="menu:faq")
    builder.button(text="🏠 Главное меню", callback_data="menu:home")
    builder.adjust(1)
    return builder.as_markup()
