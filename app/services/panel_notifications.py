from html import escape
from services.push_preferences import EVENTS


def form():
    def item(key, label, hint):
        return f"""<label class="push-choice" for="push-{key}">
<input form="push-detached" type="checkbox" name="{key}" id="push-{key}" role="switch">
<span><strong>{escape(label)}</strong><small>{escape(hint)}</small></span></label>"""
    choices = "".join(item(key, label, hint) for key, (label, hint, _, _) in EVENTS.items())
    privacy = item("private", "Скрывать подробности", "Оставить только тип события. Имя, текст и сумма не появятся в уведомлении.")
    return f"""<section id="push-preferences" aria-labelledby="push-pref-heading" autocomplete="off">
<h3 id="push-pref-heading">Какие события присылать</h3>
<p class="muted">Выбор действует на всех устройствах вашей учётной записи.
Чтобы получать только спорные чеки, оставьте «Нужна проверка» и отключите «Новые чеки».</p>
<fieldset disabled><legend>События и конфиденциальность</legend>
<div class="push-options">{choices}</div><div class="push-privacy">{privacy}</div>
</fieldset>
<div class="actions"><button type="button" id="push-preferences-save" disabled>Сохранить выбор</button>
<button type="button" class="secondary" id="push-preferences-refresh">Загрузить заново</button>
<span id="push-preferences-note" role="status" aria-live="polite">Загружаем настройки…</span></div>
</section>"""
