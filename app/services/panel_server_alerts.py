"""Telegram server alerts in the authenticated panel's main settings form."""
import re

from fastapi import HTTPException

from services.server_alerts import SWITCHES, THRESHOLDS, enabled, recipient, setting


_RULES = {
    "SERVER_ALERT_CPU_ENABLED": (
        "Загрузка CPU сервера", "Загрузка выше порога непрерывно в течение указанного времени.",
        (("SERVER_ALERT_CPU_PERCENT", "Порог, %"), ("SERVER_ALERT_CPU_SECONDS", "Длительность, с")),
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
    _, minimum, maximum = THRESHOLDS[key]
    name = key.lower()
    value = setting(config, key)
    return f"""<div class="setting"><label for="setting-{name}">{label}</label>
      <input id="setting-{name}" type="number" inputmode="numeric" name="{name}"
             value="{value}" min="{minimum}" max="{maximum}" step="1" required></div>"""


def _rule(config, key):
    title, hint, fields = _RULES[key]
    name = key.lower()
    checked = " checked" if enabled(config, key) else ""
    numbers = "".join(_number(config, field, label) for field, label in fields)
    return f"""<div class="server-rule" role="group" aria-labelledby="{name}-title">
      <label class="server-switch" for="setting-{name}">
        <input id="setting-{name}" type="checkbox" role="switch" name="{name}" value="1"{checked}>
        <span><strong id="{name}-title">{title}</strong><small>{hint}</small></span>
      </label>
      <div class="server-limits">{numbers}</div>
    </div>"""


def form(config):
    return f"""<section class="card full" id="server-telegram" aria-labelledby="server-telegram-title">
      <h2 id="server-telegram-title">Сервер · Telegram</h2>
      <p class="muted">Бот сообщит о проблеме на этом сервере один раз и пришлёт уведомление о восстановлении.</p>
      <input type="hidden" name="server_alerts_present" value="1">
      <input type="hidden" name="server_alerts_schema" value="2">
      {_recipient_field(config)}
      {"".join(_rule(config, key) for key in SWITCHES)}
      <p class="muted">Пороги сохраняются и для выключенных правил.
      Нажмите «Сохранить настройки» внизу страницы. Уведомления браузера настраиваются отдельно.</p>
    </section>"""


def form_values(form, admin_ids):
    # Older pages have no block. On current pages an unchecked switch is absent.
    if "server_alerts_present" not in form:
        return {}
    schema = form.get("server_alerts_schema")
    if form.get("server_alerts_present") != "1" or schema not in (None, "2"):
        raise HTTPException(400, "Обновите страницу настроек сервера")
    if schema is None and ("server_alert_dns_invalid_enabled" in form or "server_alert_dns_invalid_count" in form):
        raise HTTPException(400, "Обновите страницу настроек сервера")

    raw_id = str(form.get("server_alert_admin_id", ""))
    if raw_id != "0" and (not re.fullmatch(r"[1-9][0-9]{0,18}", raw_id) or int(raw_id) not in admin_ids):
        raise HTTPException(400, "В разделе «Уведомления» выберите действующего администратора или режим «Авто»")
    values = {"SERVER_ALERT_ADMIN_ID": int(raw_id)}
    for key in SWITCHES:
        # A page opened in 5.4.3 cannot express a choice for the second DNS rule.
        if schema is None and key == "SERVER_ALERT_DNS_INVALID_ENABLED":
            continue
        title, _, fields = _RULES[key]
        if key.lower() in form and form[key.lower()] != "1":
            raise HTTPException(400, f"Проверьте переключатель «{title}»")
        values[key] = key.lower() in form
        for field, label in fields:
            _, minimum, maximum = THRESHOLDS[field]
            raw = str(form.get(field.lower(), "")).strip()
            if not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= maximum:
                raise HTTPException(400, f"«{title}», {label.lower()} — введите целое число от {minimum} до {maximum}")
            values[field] = int(raw)
    return values
