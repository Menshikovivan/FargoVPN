from html import escape

from services import panel_server_alerts
from services.push_preferences import EVENTS


def form():
    def item(key, label, hint):
        return f"""<label class="push-choice" for="push-{key}">
<input form="push-detached" type="checkbox" name="{key}" id="push-{key}" role="switch">
<span><strong>{escape(label)}</strong><small>{escape(hint)}</small></span></label>"""
    choices = "".join(item(key, label, hint) for key, (label, hint, _, _) in EVENTS.items())
    privacy = item("private", "Скрывать подробности", "Оставить только тип события. Имя, текст и сумма не появятся в уведомлении.")
    return f"""<section id="push-preferences" aria-labelledby="push-pref-heading" autocomplete="off">
<h3 id="push-pref-heading" tabindex="-1">Какие события присылать</h3>
<p class="muted">Выбор действует на всех устройствах вашей учётной записи.
Чтобы получать только спорные чеки, оставьте «Нужна проверка» и отключите «Новые чеки».</p>
<fieldset disabled><legend>События и конфиденциальность</legend>
<div class="push-options">{choices}</div><div class="push-privacy">{privacy}</div>
</fieldset>
<div class="actions"><button type="button" id="push-preferences-save" disabled>Сохранить выбор</button>
<button type="button" class="secondary" id="push-preferences-refresh">Загрузить заново</button>
<span id="push-preferences-note" role="status" aria-live="polite">Загружаем настройки…</span></div>
</section>"""


def settings_content(config, *, base_url, worker_url, monitoring_url):
    """Render the notification tab. Push choices stay outside the main form."""
    return f"""
    <nav class="notification-links" aria-label="Быстрые переходы по уведомлениям">
      <a href="#setting-server_alert_admin_id">Получатель</a>
      <a href="#node-telegram-title">Выходы</a>
      <a href="#setting-server_alert_node_http405_enabled">HTTP 405</a>
      <a href="#browser-notifications">Браузер и PWA</a>
      <a href="#push-pref-heading">События Push</a>
      <a href="#push-log-heading">Журналы</a>
    </nav>
    <div class="grid">
      {panel_server_alerts.form(config, monitoring_url=monitoring_url)}
      <div class="card full">
        <h2 id="browser-notifications" tabindex="-1">Браузерные и PWA уведомления</h2>
        <div class="notice">Подключите этот браузер по HTTPS. На iPhone сначала добавьте панель на экран «Домой» и откройте её с иконки. Тест придёт на все подключённые устройства вашей учётной записи.</div>
        <div class="two">
          <div class="setting"><label>Состояние</label><div id="panel-push-status" class="badge">Не проверено</div><div id="panel-push-help" class="muted" style="margin-top:8px">Нажмите «Проверить», чтобы получить фактическое состояние.</div></div>
          <div class="setting"><label for="setting-readonly-4">Публичный адрес Service Worker</label><input id="setting-readonly-4" value="{escape(base_url.rstrip('/') + worker_url, quote=True)}" readonly><a href="{escape(worker_url, quote=True)}" target="_blank" rel="noopener">Открыть Service Worker</a></div>
        </div>
        <div class="actions push-actions" style="display:flex;flex-wrap:wrap;gap:8px"><button type="button" id="panel-push-enable">Включить</button><button type="button" class="secondary" id="panel-push-test">Тест</button><button type="button" class="secondary" id="panel-push-disable">Выключить</button><button type="button" class="secondary" id="panel-push-check">Проверить</button><button type="button" class="secondary" id="panel-push-log-refresh">Обновить журнал</button></div>
        {form()}
        <div class="setting" style="margin-top:16px"><h3 id="push-log-heading" tabindex="-1">Журнал Push / Service Worker</h3><pre id="panel-push-log" aria-labelledby="push-log-heading" class="log-output" data-auto-scroll-bottom style="max-height:360px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere">Загрузка…</pre><div class="muted">Здесь фиксируются ответы backend и основные этапы регистрации браузерной подписки. Секреты и приватный VAPID-ключ в журнал не записываются.</div></div>
        <div class="setting" style="margin-top:16px"><h3 id="app-log-heading">Журнал приложения</h3><div class="muted">Файл: <span class="code">{escape(str(getattr(config, "APP_LOG_PATH", "/var/log/vpn_bot.log")))}</span></div><div class="actions" style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap"><button type="button" class="secondary" id="app-log-refresh">Обновить</button><select id="app-log-limit" aria-label="Объём журнала приложения"><option value="100">Последние 100 строк</option><option value="500" selected>Последние 500 строк</option><option value="1000">Последние 1000 строк</option></select></div><pre id="app-log-output" aria-labelledby="app-log-heading" class="log-output" style="max-height:420px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere">Загрузка…</pre></div>
      </div>
    </div>"""
