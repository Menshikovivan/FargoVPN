"""Reusable parts of the settings form. Authentication and network access stay in the route."""
from __future__ import annotations

import html
from typing import Any


def text(config, name: str, default: Any = "") -> str:
    return html.escape(str(getattr(config, name, default) or ""), quote=True)


def checked(config, name: str, default: bool = False) -> str:
    return "checked" if bool(getattr(config, name, default)) else ""


def updates(config, *, editable: bool, role_label: str, publisher_username: str,
            version: str, url: str) -> str:
    publisher_settings = f'''
    <div class="card half">
      <h2>GitHub Releases</h2>
      <div class="notice"><b>Текущая роль:</b> {html.escape(role_label)}.<br>Все панели получают обновления из последнего GitHub Release. Публикация доступна назначенной главной панели (<span class="code">{html.escape(publisher_username or 'не назначена')}</span>).</div>
      <div class="setting"><label for="setting-github_api_token">GitHub Personal Access Token</label><input id="setting-github_api_token" type="password" name="github_api_token" placeholder="{'Токен уже сохранён; пусто — не менять' if getattr(config, 'GITHUB_API_TOKEN', '') else 'Введите токен с Contents: write'}" autocomplete="new-password"><div class="muted">Токен не показывается обратно. Для публикации нужен доступ к Contents → Read and write.</div></div>
      <div class="setting"><label for="setting-github_repository_owner">Владелец репозитория</label><input id="setting-github_repository_owner" name="github_repository_owner" value="{html.escape(str(getattr(config, 'GITHUB_REPOSITORY_OWNER', '')))}" required></div>
      <div class="setting"><label for="setting-github_repository_name">Репозиторий</label><input id="setting-github_repository_name" name="github_repository_name" value="{html.escape(str(getattr(config, 'GITHUB_REPOSITORY_NAME', 'FargoVPN')))}" required></div>
      <div class="setting"><label for="setting-github_target_branch">Ветка для tag target</label><input id="setting-github_target_branch" name="github_target_branch" value="{html.escape(str(getattr(config, 'GITHUB_TARGET_BRANCH', 'main')))}" required></div>
    </div>
    <div class="card half">
      <h2>Настройки публикации</h2>
      <div class="setting"><label for="setting-github_release_tag_prefix">Префикс тега</label><input id="setting-github_release_tag_prefix" name="github_release_tag_prefix" value="{html.escape(str(getattr(config, 'GITHUB_RELEASE_TAG_PREFIX', 'v')))}" required></div>
      <div class="setting"><label for="setting-github_release_name_template">Имя релиза</label><input id="setting-github_release_name_template" name="github_release_name_template" value="{html.escape(str(getattr(config, 'GITHUB_RELEASE_NAME_TEMPLATE', 'FargoVPN {version}')))}" required></div>
      <div class="setting"><label for="setting-github_release_asset_name">Имя asset-архива</label><input id="setting-github_release_asset_name" name="github_release_asset_name" value="{html.escape(str(getattr(config, 'GITHUB_RELEASE_ASSET_NAME', 'VPN_Service_Platform_{version}_FULL.tar.gz')))}" required><div class="muted">Поддерживается переменная <span class="code">{{version}}</span>.</div></div>
      <label class="check-row"><input type="checkbox" name="github_release_make_latest" value="1" {checked(config, 'GITHUB_RELEASE_MAKE_LATEST', True)}> Делать релиз Latest</label>
      <label class="check-row"><input type="checkbox" name="github_release_draft" value="1" {checked(config, 'GITHUB_RELEASE_DRAFT', False)}> Создавать Draft</label>
      <label class="check-row"><input type="checkbox" name="github_release_prerelease" value="1" {checked(config, 'GITHUB_RELEASE_PRERELEASE', False)}> Отмечать как Pre-release</label>
      <div class="setting"><label for="setting-update_check_interval">Интервал проверки, секунд</label><input id="setting-update_check_interval" type="number" name="update_check_interval" value="{int(getattr(config, 'UPDATE_CHECK_INTERVAL', 60))}" min="15" max="86400"></div>
      <div class="setting"><label for="setting-update_max_archive_mb">Максимальный архив, МБ</label><input id="setting-update_max_archive_mb" type="number" name="update_max_archive_mb" value="{int(getattr(config, 'UPDATE_MAX_ARCHIVE_MB', 1024))}" min="64" max="4096"></div>
      <div class="setting"><label for="setting-update_stale_job_seconds">Считать задачу зависшей через, сек.</label><input id="setting-update_stale_job_seconds" type="number" name="update_stale_job_seconds" value="{int(getattr(config, 'UPDATE_STALE_JOB_SECONDS', 7200))}" min="900" max="86400"></div>
      <div class="setting"><label for="setting-publish_stale_job_seconds">Считать публикацию GitHub зависшей через, сек.</label><input id="setting-publish_stale_job_seconds" type="number" name="publish_stale_job_seconds" value="{int(getattr(config, 'PUBLISH_STALE_JOB_SECONDS', 1800))}" min="300" max="86400"></div>
    </div>
    ''' if editable else ""
    installed_version = html.escape(version)
    return f'''
  <section class="setting-section" role="tabpanel" aria-labelledby="settings-tab-updates" id="updates" data-tab-section="updates">
  <div class="grid">
    <div class="card full">
      <h2>Обновления FargoVPN</h2>
      <p>Установлена версия {installed_version}.</p>
      <p class="muted">В центре обновлений можно проверить новую версию, установить её и посмотреть журнал.</p>
      <a class="button secondary" href="{html.escape(url, quote=True)}">Открыть центр обновлений</a>
    </div>
    {publisher_settings}
  </div>
  </section>
    '''


def xui_fields(config, inbound_status, *, public_url: str, save_url: str) -> str:
    reminder_value = ",".join(map(str, getattr(config, "REMINDER_DAYS", [7, 3, 1, 0])))
    inbound_items = inbound_status.get("items", []) if isinstance(inbound_status, dict) else []
    inbound_selected = {int(value) for value in (inbound_status.get("selected", []) if isinstance(inbound_status, dict) else []) if str(value).isdigit()}
    inbound_missing = [int(value) for value in (inbound_status.get("missing", []) if isinstance(inbound_status, dict) else []) if str(value).isdigit()]
    inbound_cards = "".join(
        f'<label class="check-row"><input type="checkbox" name="xui_inbound_ids" value="{int(item["id"])}" {"checked" if int(item["id"]) in inbound_selected else ""}> <span>{html.escape(str(item.get("remark") or ("Inbound " + str(item["id"]))))}</span> <span class="muted">ID {int(item["id"])} · {html.escape(str(item.get("protocol") or "unknown"))}{(" · порт " + str(int(item.get("port") or 0))) if int(item.get("port") or 0) else ""}</span></label>'
        for item in inbound_items if isinstance(item, dict) and int(item.get("id") or 0) > 0
    )
    inbound_error = str(inbound_status.get("error") or "") if isinstance(inbound_status, dict) else ""
    inbound_notice = (f'<div class="notice">Не удалось получить список inbound. Сохранённая конфигурация новых клиентов остаётся без изменений. Причина: {html.escape(inbound_error[:500])}</div>' if inbound_error else '')
    missing_notice = (f'<div class="notice">Сохранённые inbound, которых сейчас нет или они отключены: {html.escape(", ".join(map(str, inbound_missing)))}. При наличии доступных выбранных inbound новые клиенты будут созданы только в них.</div>' if inbound_missing else '')
    xui_panel_href = html.escape(
        str(getattr(config, "XUI_PANEL_URL", "") or getattr(config, "BASE_URL", "")).rstrip("/"),
        quote=True,
    )
    bot_panel_href = html.escape(
        str(getattr(config, "BOT_PANEL_URL", "") or "").rstrip("/"),
        quote=True,
    )
    xui_panel_link = (
        f'<a class="button secondary" href="{xui_panel_href}" target="_blank" rel="noopener noreferrer">◈ Открыть 3x-ui</a>'
        if str(getattr(config, "XUI_PANEL_URL", "") or getattr(config, "BASE_URL", "")).strip()
        else ""
    )
    bot_panel_link = (
        f'<a class="button secondary" href="{bot_panel_href}" target="_blank" rel="noopener noreferrer">V Открыть FargoVPN</a>'
        if str(getattr(config, "BOT_PANEL_URL", "") or "").strip()
        else ""
    )
    return f'''    <div class="grid">
      <div class="card half xui-connection-card">
        <div class="section-title"><div><h2>Подключение к 3x-ui</h2><div class="muted">Единый адрес панели: браузерный переход и API используют одну настройку.</div></div></div>
        <div class="setting"><label for="setting-xui_panel_url">URL панели 3x-ui</label><input id="setting-xui_panel_url" type="text" inputmode="url" name="xui_panel_url" value="{text(config, 'XUI_PANEL_URL', getattr(config, 'BASE_URL', ''))}" placeholder="https://example.com:2053/panel/"><div class="muted">API-токен в ссылку не попадает.</div></div>
        <div class="setting"><label for="setting-readonly-1">Публичный URL FargoVPN</label><input id="setting-readonly-1" type="url" value="{html.escape(public_url or "")}" readonly><div class="muted">Адрес формируется автоматически: HTTPS 443 + уникальный путь. Он используется кнопками «Кабинет» и «Сообщения»; отдельный порт не настраивается.</div></div>
        <div class="setting"><label for="setting-sub_url">Базовый URL подписок</label><input id="setting-sub_url" type="text" inputmode="url" name="sub_url" value="{text(config, 'SUB_BASE_URL')}"></div>
        <div class="setting"><label for="setting-api_token">API-токен 3x-ui</label><input id="setting-api_token" type="password" name="api_token" placeholder="Пусто — оставить текущий" autocomplete="new-password"><div class="muted">{'Токен сохранён. ' if str(getattr(config, 'MASTER_API_TOKEN', '') or '').strip() else 'Токен ещё не задан. '}Значение не выводится в браузер; пустое поле оставляет сохранённый токен.</div></div>
        <div class="setting"><label for="setting-xui_username">Логин 3x-ui (cookie-сессия, если токен не поддерживается)</label><input id="setting-xui_username" name="xui_username" value="{text(config, 'XUI_USERNAME')}" autocomplete="off"></div>
        <div class="setting"><label for="setting-xui_password">Пароль 3x-ui</label><input id="setting-xui_password" type="password" name="xui_password" placeholder="Пусто — оставить текущий" autocomplete="new-password"></div>
        <div class="check-row"><label><input type="checkbox" name="xui_verify_tls" value="1" {checked(config, 'XUI_VERIFY_TLS', True)}> Проверять TLS-сертификат 3x-ui</label></div>
        <button type="submit" formaction="{html.escape(save_url, quote=True)}">Сохранить подключение 3x-ui</button>
        <div class="integration-actions">{xui_panel_link}{bot_panel_link}</div>
      </div>
      <div class="card full">
        <div class="section-title"><div><h2>Инбаунды для новых клиентов</h2><div class="muted">Настройка применяется только при создании нового клиента/подписки. Существующие клиенты не перебиндиваются.</div></div></div>
        {inbound_notice}{missing_notice}
        <div class="setting"><input type="hidden" name="xui_inbound_selection_present" value="1"><input type="hidden" name="xui_inbound_form_loaded" value="{'1' if bool(inbound_status.get('ok')) else '0'}"><input type="hidden" name="xui_inbound_count" value="{len(inbound_items)}"><div class="muted" style="margin-bottom:8px">По умолчанию выбраны все включённые inbound 3x-ui. Отметьте нужные строки и сохраните настройки. Должен остаться хотя бы один выбранный inbound.</div>{inbound_cards or '<div class="notice">Активные inbound сейчас не обнаружены.</div>'}</div>
      </div>
      <div class="card half">
        <h2>Синхронизация и уведомления</h2>
        <div class="setting"><label for="setting-cache_seconds">Кэш снимка 3x-ui, секунд</label><input id="setting-cache_seconds" name="cache_seconds" type="number" value="{int(getattr(config, 'XUI_CACHE_SECONDS', 15))}" min="1" max="300"></div>
        <div class="setting"><label for="setting-reminder_days">Дни напоминаний</label><input id="setting-reminder_days" name="reminder_days" value="{html.escape(reminder_value)}" required><div class="muted">Например: 7, 3, 1, 0.</div></div>
        <div class="notice">Общий трафик берётся из счётчиков inbound. Сумма по пользователям используется только для детализации и не складывает дубли одного клиента.</div>
      </div>
    </div>'''


def security_fields(config) -> str:
    return f'''    <div class="grid">
      <div class="card full">
        <h2>HTTPS / 443 и защита панели</h2>
        <div class="notice">TLS завершается внешним HTTPS reverse proxy на порту 443. FargoVPN не открывает отдельный публичный TCP-порт и не терминирует TLS самостоятельно. Публичный адрес панели использует отдельный уникальный путь на этом же HTTPS 443. Сертификат выбранного домена остаётся под управлением внешнего reverse proxy и системного Let's Encrypt.</div>
        <div class="two">
          <div class="setting"><label for="setting-readonly-2">Домен HTTPS</label><input id="setting-readonly-2" value="{text(config, 'WEB_DOMAIN') or text(config, 'WEB_TLS_SERVER_NAME')}" readonly></div>
          <div class="setting"><label for="setting-readonly-3">Публичный путь FargoVPN</label><input id="setting-readonly-3" value="{html.escape(str(getattr(config, 'WEB_PUBLIC_PREFIX', '') or ''))}" readonly></div>
        </div>
        <div class="notice">Отдельная выдача/выбор TLS-сертификата для FargoVPN отключены, чтобы не конфликтовать с внешней TLS-конфигурацией сервера. Для проверки существующего сертификата используйте диагностику сервера.</div>
        <div class="card" style="margin-top:16px">
          <h3>Параметры защиты веб-панели</h3>
          <div class="two">
            <div class="setting"><label for="setting-web_username">Логин панели</label><input id="setting-web_username" name="web_username" value="{text(config, 'WEB_USERNAME', 'admin')}" maxlength="100" required></div>
            <div class="setting"><label for="setting-web_password">Новый пароль</label><input id="setting-web_password" type="password" name="web_password" placeholder="Пусто — оставить текущий" autocomplete="new-password"></div>
            <div class="setting"><label for="setting-web_password_confirm">Подтверждение пароля</label><input id="setting-web_password_confirm" type="password" name="web_password_confirm" placeholder="Только при смене пароля" autocomplete="new-password"></div>
            <div class="setting">
              <input type="hidden" name="revoke_passkeys_present" value="1">
              <label class="check-row"><input type="checkbox" name="revoke_passkeys" value="1" checked> Отозвать все ключи</label>
              <div class="muted">Только при смене пароля. Для входа по Face ID или Touch ID потребуется заново добавить устройство.</div>
            </div>
            <div class="setting"><label for="setting-web_session_max_age_seconds">Срок сессии, сек.</label><input id="setting-web_session_max_age_seconds" type="number" name="web_session_max_age_seconds" value="{int(getattr(config, 'WEB_SESSION_MAX_AGE_SECONDS', 604800))}" min="900" max="604800"></div>
            <div class="setting"><label for="setting-web_login_max_attempts">Максимум ошибок входа</label><input id="setting-web_login_max_attempts" type="number" name="web_login_max_attempts" value="{int(getattr(config, 'WEB_LOGIN_MAX_ATTEMPTS', 5))}" min="2" max="20"></div>
            <div class="setting"><label for="setting-web_login_window_seconds">Окно ошибок, сек.</label><input id="setting-web_login_window_seconds" type="number" name="web_login_window_seconds" value="{int(getattr(config, 'WEB_LOGIN_WINDOW_SECONDS', 900))}" min="30" max="86400"></div>
            <div class="setting"><label for="setting-web_login_block_seconds">Первая блокировка, сек.</label><input id="setting-web_login_block_seconds" type="number" name="web_login_block_seconds" value="{int(getattr(config, 'WEB_LOGIN_BLOCK_SECONDS', 900))}" min="30" max="86400"></div>
            <div class="setting"><label for="setting-web_login_max_block_seconds">Максимальная блокировка, сек.</label><input id="setting-web_login_max_block_seconds" type="number" name="web_login_max_block_seconds" value="{int(getattr(config, 'WEB_LOGIN_MAX_BLOCK_SECONDS', 86400))}" min="30" max="604800"></div>
            <div class="setting"><label for="setting-web_login_security_retention_days">Хранить журнал входов, дней</label><input id="setting-web_login_security_retention_days" type="number" name="web_login_security_retention_days" value="{int(getattr(config, 'WEB_LOGIN_SECURITY_RETENTION_DAYS', 30))}" min="1" max="365"></div>
          </div>
          <div class="check-row"><label><input type="checkbox" checked disabled> Только HTTPS-cookie</label><div class="muted">Фиксировано: панель работает за HTTPS reverse proxy.</div></div>
          <div class="check-row"><label><input type="checkbox" checked disabled> Доверять X-Forwarded-* от reverse proxy</label><div class="muted">Фиксировано для внешнего HTTPS reverse proxy.</div></div>
        </div>
      </div>
    </div>'''


def data_fields(config) -> str:
    return f'''    <div class="grid">
      <div class="card half">
        <h2>Бэкапы</h2>
        <div class="two">
          <div class="setting"><label for="setting-backup_keep_days">Хранить локально, дней</label><input id="setting-backup_keep_days" type="number" name="backup_keep_days" value="{int(getattr(config, 'BACKUP_KEEP_DAYS', 14))}" min="1" max="365"></div>
          <div class="setting"><label for="setting-backup_interval_days">Интервал бэкапа, дней</label><input id="setting-backup_interval_days" type="number" name="backup_interval_days" value="{int(getattr(config, 'BACKUP_INTERVAL_DAYS', 3))}" min="1" max="30"><div class="muted">Служба проверяет необходимость ежедневно, но новый архив создаётся только по этому интервалу.</div></div>
          <div class="setting"><label for="setting-backup_retry_interval_seconds">Повтор неудачной доставки, сек.</label><input id="setting-backup_retry_interval_seconds" type="number" name="backup_retry_interval_seconds" value="{int(getattr(config, 'BACKUP_RETRY_INTERVAL_SECONDS', 900))}" min="60" max="86400"></div>
          <div class="setting"><label for="setting-backup_pending_keep_days">Хранить очередь доставки, дней</label><input id="setting-backup_pending_keep_days" type="number" name="backup_pending_keep_days" value="{int(getattr(config, 'BACKUP_PENDING_KEEP_DAYS', 30))}" min="1" max="365"></div>
          <div class="setting"><label for="setting-backup_telegram_part_mb">Часть Telegram, МБ</label><input id="setting-backup_telegram_part_mb" type="number" name="backup_telegram_part_mb" value="{int(getattr(config, 'BACKUP_TELEGRAM_PART_MB', 45))}" min="5" max="49"></div>
        </div>
        <div class="check-row"><label><input type="checkbox" name="backup_telegram" value="1" {checked(config, 'BACKUP_TELEGRAM', True)}> Отправлять резервные копии в Telegram</label></div>
        <div class="check-row"><label><input type="checkbox" name="backup_include_venv" value="1" {checked(config, 'BACKUP_INCLUDE_VENV', False)}> Включать Python-окружение</label></div>
      </div>
      <div class="card half">
        <h2>Нагрузка и хранение истории</h2>
        <div class="setting"><label for="setting-user_event_keep_days">Хранить чат и действия, дней</label><input id="setting-user_event_keep_days" type="number" name="user_event_keep_days" value="{int(getattr(config, 'USER_EVENT_KEEP_DAYS', 365))}" min="1" max="3650"></div>
        <div class="setting"><label for="setting-user_event_max_rows">Максимум записей истории</label><input id="setting-user_event_max_rows" type="number" name="user_event_max_rows" value="{int(getattr(config, 'USER_EVENT_MAX_ROWS', 250000))}" min="1000" max="5000000"></div>
        <div class="setting"><label for="setting-metrics_store_interval_seconds">Интервал записи метрик, сек.</label><input id="setting-metrics_store_interval_seconds" type="number" name="metrics_store_interval_seconds" value="{int(getattr(config, 'METRICS_STORE_INTERVAL_SECONDS', 60))}" min="15" max="3600"></div>
        <div class="setting"><label for="setting-identity_import_max_mb">Максимум архива импорта ID, МБ</label><input id="setting-identity_import_max_mb" type="number" name="identity_import_max_mb" value="{int(getattr(config, 'IDENTITY_IMPORT_MAX_MB', 512))}" min="10" max="2048"></div>
        <div class="two">
          <div class="setting"><label for="setting-chat_media_max_mb">Максимальный файл в чате, МБ</label><input id="setting-chat_media_max_mb" type="number" name="chat_media_max_mb" value="{int(getattr(config, 'CHAT_MEDIA_MAX_MB', 100))}" min="1" max="2000"></div>
          <div class="setting"><label for="setting-chat_media_cache_days">Хранить кэш медиа, дней</label><input id="setting-chat_media_cache_days" type="number" name="chat_media_cache_days" value="{int(getattr(config, 'CHAT_MEDIA_CACHE_DAYS', 30))}" min="1" max="3650"></div>
          <div class="setting"><label for="setting-chat_media_cache_max_mb">Максимальный кэш медиа, МБ</label><input id="setting-chat_media_cache_max_mb" type="number" name="chat_media_cache_max_mb" value="{int(getattr(config, 'CHAT_MEDIA_CACHE_MAX_MB', 512))}" min="16" max="10240"></div>
        </div>
        <div class="muted">История очищается без тяжёлого VACUUM. Фото и видео кэшируются отдельно и удаляются по возрасту и общему размеру.</div>
      </div>
    </div>'''
