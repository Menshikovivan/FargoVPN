"""Field parsing for the panel. No session access, database writes or service restarts."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException


def http_url(
    value: str,
    label: str,
    *,
    allow_empty: bool = False,
    trailing_slash: bool = False,
) -> str:
    clean = str(value or "").strip()
    if not clean and allow_empty:
        return ""
    parts = urlsplit(clean)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise HTTPException(400, f"{label}: нужен полный URL с http:// или https://")
    if parts.username or parts.password:
        raise HTTPException(400, f"{label}: логин и пароль нельзя хранить внутри URL")
    if len(clean) > 1000:
        raise HTTPException(400, f"{label}: URL слишком длинный")
    return clean.rstrip("/") + "/" if trailing_slash else clean.rstrip("/")


def form_int(form: Any, name: str, default: int, minimum: int, maximum: int, label: str) -> int:
    try:
        value = int(str(form.get(name, default)).strip())
    except (TypeError, ValueError) as error:
        raise HTTPException(400, f"{label}: требуется целое число") from error
    if not minimum <= value <= maximum:
        raise HTTPException(400, f"{label}: допустимо от {minimum} до {maximum}")
    return value


def form_float(form: Any, name: str, default: float, minimum: float, maximum: float, label: str) -> float:
    try:
        value = float(str(form.get(name, default)).strip().replace(",", "."))
    except (TypeError, ValueError) as error:
        raise HTTPException(400, f"{label}: требуется число") from error
    if not minimum <= value <= maximum:
        raise HTTPException(400, f"{label}: значение вне допустимого диапазона")
    return value


def xui_urls(raw: str, *, required: bool) -> tuple[str, str]:
    """The panel URL may end in /panel. The API URL must not."""
    if not raw:
        if required:
            raise HTTPException(400, "Укажите URL панели 3x-ui")
        return "", ""
    panel_url = http_url(raw, "URL панели 3x-ui")
    parts = urlsplit(panel_url)
    path = parts.path.rstrip("/")
    base = parts._replace(path=path[:-len("/panel")]).geturl() if path.lower().endswith("/panel") else panel_url
    return panel_url, http_url(base, "URL API 3x-ui", trailing_slash=True)


def admin_ids(raw_admin_ids: str) -> list[int]:
    try:
        admin_ids = sorted({int(value) for value in re.split(r"[,;\s]+", raw_admin_ids) if value})
    except ValueError as error:
        raise HTTPException(400, "Telegram ID администраторов должны быть целыми числами") from error
    if any(value <= 0 for value in admin_ids):
        raise HTTPException(400, "Telegram ID администраторов должны быть положительными")
    return admin_ids


def validate_login(web_username: str, web_password: str, password_confirm: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,64}", web_username):
        raise HTTPException(400, "Логин панели: 3–64 символа, латиница, цифры и . _ @ -")
    if web_password:
        if len(web_password) < 10 or len(web_password) > 200:
            raise HTTPException(400, "Новый пароль должен содержать от 10 до 200 символов")
        if web_password != password_confirm:
            raise HTTPException(400, "Повтор нового пароля не совпадает")


def reminder_days(raw: str) -> list[int]:
    try:
        reminder_days = sorted(
            {int(value) for value in re.split(r"[,;\s]+", raw) if value},
            reverse=True,
        )
    except ValueError as error:
        raise HTTPException(400, "Дни напоминаний должны быть целыми числами") from error
    if not reminder_days or any(day < 0 or day > 365 for day in reminder_days):
        raise HTTPException(400, "Некорректный список дней напоминаний")
    return reminder_days


def validate_timezones(web_timezone: str, receipt_timezone: str) -> None:
    try:
        ZoneInfo(web_timezone)
    except ZoneInfoNotFoundError as error:
        raise HTTPException(400, "Неизвестный часовой пояс панели") from error

    try:
        ZoneInfo(receipt_timezone)
    except ZoneInfoNotFoundError as error:
        raise HTTPException(400, "Неизвестный часовой пояс чеков") from error


def release_fields(text_value, config, *, editable: bool) -> dict[str, str]:
    """Use saved settings for fields hidden from the current panel."""
    if editable:
        github_owner = text_value("github_repository_owner")
        github_repo = text_value("github_repository_name", "FargoVPN") or "FargoVPN"
        github_branch = text_value("github_target_branch", "main")
        github_tag_prefix = text_value("github_release_tag_prefix", "v")
        github_name_template = text_value("github_release_name_template", "FargoVPN {version}")
        github_asset_template = text_value("github_release_asset_name", "VPN_Service_Platform_{version}_FULL.tar.gz")
    else:
        github_owner = str(getattr(config, "GITHUB_REPOSITORY_OWNER", ""))
        github_repo = str(getattr(config, "GITHUB_REPOSITORY_NAME", "FargoVPN"))
        github_branch = str(getattr(config, "GITHUB_TARGET_BRANCH", "main"))
        github_tag_prefix = str(getattr(config, "GITHUB_RELEASE_TAG_PREFIX", "v"))
        github_name_template = str(getattr(config, "GITHUB_RELEASE_NAME_TEMPLATE", "FargoVPN {version}"))
        github_asset_template = str(getattr(config, "GITHUB_RELEASE_ASSET_NAME", "VPN_Service_Platform_{version}_FULL.tar.gz"))
    if github_owner and not re.fullmatch(r"[A-Za-z0-9-]{1,39}", github_owner):
        raise HTTPException(400, "Владелец GitHub-репозитория указан некорректно")
    if github_repo and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", github_repo):
        raise HTTPException(400, "Имя GitHub-репозитория указано некорректно")
    if not re.fullmatch(r"[A-Za-z0-9_.\-/]{1,255}", github_branch):
        raise HTTPException(400, "Ветка GitHub указана некорректно")
    if not re.fullmatch(r"[A-Za-z0-9._+\- ]{1,64}", github_tag_prefix):
        raise HTTPException(400, "Префикс GitHub tag содержит недопустимые символы")
    if len(github_name_template) > 200 or "{version}" not in github_name_template:
        raise HTTPException(400, "Имя GitHub release должно содержать {version}")
    if len(github_asset_template) > 255 or not github_asset_template.endswith(".tar.gz") or "{version}" not in github_asset_template:
        raise HTTPException(400, "Имя GitHub asset должно содержать {version} и заканчиваться .tar.gz")
    return {
        "GITHUB_REPOSITORY_OWNER": github_owner,
        "GITHUB_REPOSITORY_NAME": github_repo,
        "GITHUB_TARGET_BRANCH": github_branch,
        "GITHUB_RELEASE_TAG_PREFIX": github_tag_prefix,
        "GITHUB_RELEASE_NAME_TEMPLATE": github_name_template,
        "GITHUB_RELEASE_ASSET_NAME": github_asset_template,
    }


def holiday_options(form, text_value, checked) -> dict[str, bool | str | int]:
    """Older forms may omit these controls. Only persist submitted values."""
    new_year_settings = {}
    if checked("holiday_win_telegram_present"):
        new_year_settings["HOLIDAY_WIN_TELEGRAM_ENABLED"] = checked("holiday_win_telegram")
    if "holiday_attempts" in form:
        attempts = text_value("holiday_attempts")
        if attempts not in tuple("123456789"):
            raise HTTPException(400, "Число попыток должно быть целым от 1 до 9")
        new_year_settings["BOT_HOLIDAY_ATTEMPTS"] = int(attempts)
    if "bot_new_year_theme" in form:
        mode = text_value("bot_new_year_theme")
        if mode not in {"auto", "on", "off"}:
            raise HTTPException(400, "Выберите режим новогодней темы Telegram")
        new_year_settings["BOT_NEW_YEAR_THEME"] = mode
    return new_year_settings


def managed_inbounds(form, current) -> list[int]:
    """Preserve saved IDs when the inbound selection did not load."""
    raw_inbound_ids = form.getlist("xui_inbound_ids") if hasattr(form, "getlist") else []
    inbound_form_loaded = str(form.get("xui_inbound_form_loaded") or "").strip() == "1"
    inbound_selection_present = str(form.get("xui_inbound_selection_present") or "").strip() == "1" and inbound_form_loaded
    inbound_ids: list[int] = []
    for raw_value in raw_inbound_ids:
        try:
            inbound_id = int(str(raw_value).strip())
        except (TypeError, ValueError) as error:
            raise HTTPException(400, "ID inbound 3x-ui должен быть целым числом") from error
        if inbound_id <= 0:
            raise HTTPException(400, "ID inbound 3x-ui должен быть положительным")
        inbound_ids.append(inbound_id)
    inbound_ids = sorted(set(inbound_ids))
    current_inbound_config = sorted({_id for _id in (current or []) if isinstance(_id, int) and _id > 0})
    if inbound_selection_present and not inbound_ids and str(form.get("xui_inbound_count") or "0") not in {"0", ""}:
        raise HTTPException(400, "Нужно выбрать хотя бы один inbound 3x-ui")
    return inbound_ids if inbound_selection_present else current_inbound_config
