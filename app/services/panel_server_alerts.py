"""Telegram server alerts in the authenticated panel's main settings form."""
import re
from html import escape

from fastapi import HTTPException

from services import cascade_alerts, node_alerts
from services.server_alerts import SWITCHES, THRESHOLDS, enabled, recipient, setting


_RULES = {
    "SERVER_ALERT_CPU_ENABLED": (
        "Загрузка CPU сервера", "Загрузка выше порога непрерывно в течение указанного времени.",
        (("SERVER_ALERT_CPU_PERCENT", "Порог, %"), ("SERVER_ALERT_CPU_SECONDS", "Длительность, с")),
    ),
    "SERVER_ALERT_DISK_ENABLED": (
        "Задержка системного диска",
        "Бот предупредит, если среднее время выполнения операций на системном диске "
        "превышает порог весь указанный период. После восстановления придёт одно сообщение.",
        (("SERVER_ALERT_DISK_MS", "Порог, мс"), ("SERVER_ALERT_DISK_SECONDS", "Длительность, с")),
    ),
    "SERVER_ALERT_GC_ENABLED": (
        "Сборка мусора в Xray", "За 30 секунд проходит больше циклов GC, чем указано.",
        (("SERVER_ALERT_GC_COUNT", "Порог, циклов GC"),),
    ),
    "SERVER_ALERT_GO_ENABLED": (
        "Память Go в Xray", "Объём памяти Go (Sys − HeapReleased) достигает заданной доли GOMEMLIMIT.",
        (("SERVER_ALERT_GO_PERCENT", "Доля лимита, %"),),
    ),
    "SERVER_ALERT_MEMORY_ENABLED": (
        "Ограничения памяти x-ui и Xray",
        "За 60 секунд один из счётчиков high, max, oom или oom_kill вырастает минимум на это число.",
        (("SERVER_ALERT_MEMORY_EVENTS", "Минимум событий"),),
    ),
    "SERVER_ALERT_DNS_ENABLED": (
        "Ошибки разрешения имён в DNS",
        "Xray не смог определить адрес по имени или не дождался ответа DNS.",
        (("SERVER_ALERT_DNS_COUNT", "Минимум ошибок за 60 с"),),
    ),
    "SERVER_ALERT_DNS_INVALID_ENABLED": (
        "Некорректные имена в DNS-запросах",
        "Xray не смог составить запрос из-за ошибки в имени, например двух точек подряд. "
        "Уведомление и сообщение о снижении числа ошибок приходят отдельно, без звука.",
        (("SERVER_ALERT_DNS_INVALID_COUNT", "Минимум ошибок за 60 с"),),
    ),
}

_CAPACITIES = (
    ("SERVER_ALERT_TRAFFIC_BY_MBIT", "Беларусь"),
    ("SERVER_ALERT_TRAFFIC_LV_MBIT", "Латвия"),
    ("SERVER_ALERT_TRAFFIC_DE_MBIT", "Германия"),
)
_AVAILABILITY = {
    "SERVER_ALERT_NODE_OFFLINE_ENABLED": (
        "Нет связи с выходом",
        "Узел недоступен или панель перестала получать от него данные. При общем сбое опроса придёт одно предупреждение.",
        (("SERVER_ALERT_NODE_OFFLINE_SECONDS", "Длительность, с"),),
    ),
    "SERVER_ALERT_XRAY_DOWN_ENABLED": (
        "Xray остановлен",
        "3x-ui сообщает об остановке или ошибке Xray на Москве либо на одном из выходов.",
        (("SERVER_ALERT_XRAY_DOWN_SECONDS", "Длительность, с"),),
    ),
}
_NODE_RULES = {
    **_AVAILABILITY,
    "SERVER_ALERT_NODE_HTTP405_ENABLED": (
        "HTTP 405 при удалении клиента",
        "Выход отклонил удаление клиента из 3x-ui. Бот сообщит один раз и подтвердит восстановление после синхронизации.",
        (),
    ),
    "SERVER_ALERT_NODE_CONFIG_ENABLED": (
        "Задержка применения настроек",
        "Центр ждёт подтверждения от выхода или Xray сообщает об ошибке применения настроек.",
        (("SERVER_ALERT_NODE_CONFIG_SECONDS", "Длительность, с"),),
    ),
    "SERVER_ALERT_TRAFFIC_ENABLED": (
        "Загрузка канала",
        "Приём или передача выше порога весь указанный период. В каждом замере учитывается большее из двух значений.",
        (("SERVER_ALERT_TRAFFIC_PERCENT", "Порог, %"), ("SERVER_ALERT_TRAFFIC_SECONDS", "Длительность, с"),
         *_CAPACITIES),
    ),
    "SERVER_ALERT_CLIENT_ENABLED": (
        "Расход трафика клиента",
        "Сумма загрузки и отправки за выбранный период. В личном сообщении администратор увидит направление каскада "
        "или имя и ник клиента. Если оба поля пусты, единственный администратор увидит короткое имя или псевдоним "
        "из комментария 3x-ui либо ID профиля. Ссылка на Telegram появится только для одного подтверждённого "
        "аккаунта. Если профиль не удалось определить, останется короткий код. "
        "Окно расхода сохраняется без имён и ID и переживает перезапуск бота.",
        (("SERVER_ALERT_CLIENT_GIB", "Порог, ГиБ"), ("SERVER_ALERT_CLIENT_MINUTES", "Период, мин")),
    ),
}
_CASCADE_RULES = {
    "SERVER_ALERT_CASCADE_RTT_ENABLED": (
        "Задержка до выхода",
        "Медиана RTT выше порога. Считаем отдельно для каждой страны при наличии от 10 сегментов за замер.",
        (("SERVER_ALERT_CASCADE_RTT_MS", "Порог, мс"), ("SERVER_ALERT_CASCADE_RTT_SECONDS", "Длительность, с")),
    ),
    "SERVER_ALERT_CASCADE_RETRANS_ENABLED": (
        "Повторные передачи TCP",
        "Доля повторов от этого сервера к выходу выше порога. Нужно от 100 сегментов за замер. "
        "Соединение устройства с этим сервером в расчёт не входит.",
        (("SERVER_ALERT_CASCADE_RETRANS_PERCENT", "Порог, %"),
         ("SERVER_ALERT_CASCADE_RETRANS_SECONDS", "Длительность, с")),
    ),
}
_LIMITS = {**THRESHOLDS, **node_alerts.THRESHOLDS, **cascade_alerts.THRESHOLDS}
_ALL_RULES = {**_RULES, **_NODE_RULES, **_CASCADE_RULES}


def _recipient_field(config):
    ids = dict.fromkeys(
        str(int(i)) for i in getattr(config, "ADMIN_IDS", ())
        if re.fullmatch(r"[0-9]{1,19}", str(i)) and int(i) > 0
    )
    selected = str(getattr(config, "SERVER_ALERT_ADMIN_ID", 0))
    stale = selected != "0" and selected not in ids
    options = "".join(
        f'<option value="{i}"{" selected" if i == selected else ""}>{i}</option>' for i in ids
    )
    return f"""<div class="setting server-recipient">
      <label for="setting-server_alert_admin_id">Получатель в Telegram</label>
      <select id="setting-server_alert_admin_id" name="server_alert_admin_id" required aria-describedby="server-recipient-warning">
        <option value="" disabled{" selected" if stale else ""}>Выберите получателя</option>
        <option value="0"{" selected" if selected == "0" else ""}>Авто · один администратор</option>
        <optgroup label="Telegram ID администраторов">{options}</optgroup>
      </select>
      <div id="server-recipient-warning" class="notice" role="status"{" hidden" if recipient(config) else ""}>
        Уведомления не отправляются. Укажите Telegram ID в разделе «Бот и сервис».
        Если администраторов несколько, выберите одного получателя.
      </div>
    </div>"""


def _number(config, key, label):
    _, minimum, maximum = _LIMITS[key]
    name = key.lower()
    reader = node_alerts.setting if key in node_alerts.THRESHOLDS else setting
    if key in cascade_alerts.THRESHOLDS:
        reader = cascade_alerts.setting
    value = reader(config, key)
    preview = ""
    if key not in THRESHOLDS and key.endswith("_SECONDS"):
        preview = f'<output for="setting-{name}" data-duration hidden></output>'
    return f"""<div class="setting"><label for="setting-{name}">{label}</label>
      <input id="setting-{name}" type="number" inputmode="numeric" name="{name}"
             value="{value}" min="{minimum}" max="{maximum}" step="1" required>{preview}</div>"""


def _rule(config, key, *, monitoring_url=""):
    title, hint, fields = _ALL_RULES[key]
    name = key.lower()
    active = node_alerts.enabled if key in _NODE_RULES else enabled
    if key in _CASCADE_RULES:
        active = cascade_alerts.enabled
    checked = " checked" if active(config, key) else ""
    numbers = "".join(_number(config, field, label) for field, label in fields if (field, label) not in _CAPACITIES)
    capacity = ""
    if key == "SERVER_ALERT_TRAFFIC_ENABLED":
        capacity = f"""<div class="node-capacities" role="group" aria-labelledby="node-capacity-title">
          <strong id="node-capacity-title">Скорость по тарифу, Мбит/с</strong>
          <small>Укажите 0, чтобы отключить проверку канала для отдельного выхода.</small>
          <div class="server-limits">{"".join(_number(config, *entry) for entry in _CAPACITIES)}</div>
          <output id="node-traffic-preview" hidden></output>
        </div>"""
    related = ""
    if key == "SERVER_ALERT_NODE_HTTP405_ENABLED" and monitoring_url:
        related = f"""<div class="notification-links">
          <a href="{escape(monitoring_url, quote=True)}" target="_blank" rel="noopener"
             aria-label="Мониторинг (в новой вкладке)">Мониторинг ↗</a>
          <a href="#settings-save">К сохранению</a>
        </div>"""
    controls = f'<div class="server-limits">{numbers}</div>' if numbers else related
    return f"""<div class="server-rule" role="group" aria-labelledby="{name}-title">
      <label class="server-switch" for="setting-{name}">
        <input id="setting-{name}" type="checkbox" role="switch" name="{name}" value="1"{checked}>
        <span><strong id="{name}-title">{title}</strong><small>{hint}</small></span>
      </label>
      {controls}
      {capacity}
    </div>"""


def form(config, *, monitoring_url=""):
    return f"""<section class="card full" id="server-telegram" aria-labelledby="server-telegram-title">
      <h2 id="server-telegram-title">Сервер · Telegram</h2>
      <p class="muted">Бот сообщит о проблеме на этом сервере один раз и пришлёт уведомление о восстановлении.</p>
      <input type="hidden" name="server_alerts_present" value="1">
      <input type="hidden" name="server_alerts_schema" value="3">
      {_recipient_field(config)}
      {"".join(_rule(config, key) for key in SWITCHES)}
      <p class="muted">Пороги сохраняются и для выключенных правил.
      Нажмите «Сохранить настройки» внизу страницы. Уведомления браузера настраиваются отдельно.</p>
    </section>
    <section class="card full" id="node-telegram" aria-labelledby="node-telegram-title">
      <h2 id="node-telegram-title" tabindex="-1">Выходы и клиенты · Telegram</h2>
      <p class="muted">Уведомления получит администратор, выбранный в блоке «Сервер · Telegram».</p>
      <input type="hidden" name="node_alerts_schema" value="3">
      {"".join(_rule(config, key, monitoring_url=monitoring_url) for key in node_alerts.SWITCHES)}
      <input type="hidden" name="cascade_alerts_schema" value="1">
      {"".join(_rule(config, key) for key in cascade_alerts.SWITCHES)}
    </section>"""


def form_values(form, admin_ids):
    # Older pages have no block. On current pages an unchecked switch is absent.
    new_fields = any(key.lower() in form for key in (*node_alerts.SWITCHES, *node_alerts.THRESHOLDS))
    with_nodes = "node_alerts_schema" in form
    with_cascades = "cascade_alerts_schema" in form
    if with_cascades or any(k.lower() in form for k in (*cascade_alerts.SWITCHES, *cascade_alerts.THRESHOLDS)):
        if not with_nodes or form.get("cascade_alerts_schema") != "1":
            raise HTTPException(400, "Обновите страницу настроек каскадов")
    if (new_fields or with_nodes) and (form.get("node_alerts_schema") not in ("1", "2", "3")
            or form.get("server_alerts_present") != "1" or form.get("server_alerts_schema") not in ("2", "3")):
        raise HTTPException(400, "Обновите страницу настроек уведомлений")
    if form.get("server_alerts_schema") != "3" or "server_alerts_present" not in form:
        if any(k in form for k in ("server_alert_disk_enabled", "server_alert_disk_ms", "server_alert_disk_seconds")):
            raise HTTPException(400, "Обновите страницу настроек сервера")
    if "server_alerts_present" not in form:
        return {}
    schema = form.get("server_alerts_schema")
    if form.get("server_alerts_present") != "1" or schema not in (None, "2", "3"):
        raise HTTPException(400, "Обновите страницу настроек сервера")
    if schema is None and ("server_alert_dns_invalid_enabled" in form or "server_alert_dns_invalid_count" in form):
        raise HTTPException(400, "Обновите страницу настроек сервера")

    raw_id = str(form.get("server_alert_admin_id", ""))
    if raw_id != "0" and (not re.fullmatch(r"[1-9][0-9]{0,18}", raw_id) or int(raw_id) not in admin_ids):
        raise HTTPException(400, "В разделе «Уведомления» выберите действующего администратора или режим «Авто»")
    values = {"SERVER_ALERT_ADMIN_ID": int(raw_id)}
    for key in (*SWITCHES, *(node_alerts.SWITCHES if with_nodes else ()),
                *(cascade_alerts.SWITCHES if with_cascades else ())):
        # Older tabs carry no disk controls. Preserve the saved choice on submission.
        if key == "SERVER_ALERT_DISK_ENABLED" and schema != "3":
            continue
        # A page opened in 5.4.3 cannot express a choice for the second DNS rule.
        if schema is None and key == "SERVER_ALERT_DNS_INVALID_ENABLED":
            continue
        if key == "SERVER_ALERT_NODE_HTTP405_ENABLED" and form.get("node_alerts_schema") != "3":
            if key.lower() in form:
                raise HTTPException(400, "Обновите страницу настроек уведомлений")
            continue
        if key in _AVAILABILITY and form.get("node_alerts_schema") == "1":
            if key.lower() in form or any(field.lower() in form for field, _ in _AVAILABILITY[key][2]):
                raise HTTPException(400, "Обновите страницу настроек уведомлений")
            continue
        title, _, fields = _ALL_RULES[key]
        if key.lower() in form and form[key.lower()] != "1":
            raise HTTPException(400, f"Проверьте переключатель «{title}»")
        values[key] = key.lower() in form
        for field, label in fields:
            _, minimum, maximum = _LIMITS[field]
            raw = str(form.get(field.lower(), "")).strip()
            if not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= maximum:
                raise HTTPException(400, f"«{title}», {label.lower()} — введите целое число от {minimum} до {maximum}")
            values[field] = int(raw)
    return values
