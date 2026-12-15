"""Server-side list controls for large authenticated panel snapshots."""
from __future__ import annotations

import html
from urllib.parse import urlencode

from services import billing
from services.user_list import filter_status, registration_day


STATUS = {
    "all": "Все", "active": "Активные", "expired": "Истёкшие", "blocked": "Заблокированные",
    "family": "Семейные", "none": "Без подписки", "online": "Онлайн", "unregistered": "Не зарегистрированы",
}
SORT = {
    "remaining": "По остатку срока", "last_online": "По активности", "traffic": "По трафику",
    "quota": "По лимиту", "name": "По имени", "registration": "По дате регистрации",
}


def search_text(item, display_name):
    username = str(item.get("username") or "")
    return " ".join((
        str(display_name), str(item.get("email") or ""), username, "@" + username.lstrip("@"),
        str(item.get("tg_id") or 0), str(item.get("referred_by_username") or "").strip(),
        str(item.get("referred_by_tg_id") or 0),
    )).casefold()


def select_page(rows, *, q, status, sort, order, registered_from, registered_to,
                page_number, page_size, now_ms, label):
    status = status if status in STATUS else "all"
    q = q.strip()
    query = q.casefold()
    start, end = registration_day(registered_from), registration_day(registered_to)

    def matches(row):
        item = row.item
        if (start and (not row.day or row.day < start)) or (end and (not row.day or row.day > end)):
            return False
        if status == "online":
            if not item.get("online"):
                return False
        elif status != "all" and status not in filter_status(item, billing.has_subscription(item), now_ms).split():
            return False
        return not query or query in search_text(item, label(item))

    filtered = [row for row in rows if matches(row)]
    last = max(1, (len(filtered) + page_size - 1) // page_size)
    page_number = max(1, min(last, page_number))
    params = dict(q=q, status=status, sort=sort, order=order, registered_from=start, registered_to=end)

    def link(target, title):
        if not 1 <= target <= last:
            return ""
        url = html.escape(urlencode(dict(params, page_number=target)), quote=True)
        return f'<a class="button secondary" href="?{url}">{title}</a>'

    def options(field, choices):
        return "".join(
            f'<option value="{key}"{" selected" if key == params[field] else ""}>{text}</option>'
            for key, text in choices.items()
        )

    controls = f"""
    <form class="user-server-filter" role="search" method="get" action="/users">
      <div class="toolbar-filter" data-user-filter-form>
        <input id="user-filter-search" type="search" name="q" value="{html.escape(q, quote=True)}"
               placeholder="Имя, ID, @ник или email" aria-label="Поиск пользователей" autocomplete="off">
        <details class="user-tools" open><summary>Фильтры и сортировка</summary><div class="user-filter-options">
          <select name="status" aria-label="Статус подписки">{options("status", STATUS)}</select>
          <select name="sort" aria-label="Сортировка">{options("sort", SORT)}</select>
          <select name="order" aria-label="Порядок">{options("order", {"asc":"По возрастанию", "desc":"По убыванию"})}</select>
        </div></details>
      </div>
      <div class="actions">
        <label>Регистрация с <input type="date" name="registered_from" value="{html.escape(start)}"></label>
        <label>по <input type="date" name="registered_to" value="{html.escape(end)}"></label>
        <button type="submit">Найти</button><a class="button secondary" href="/users">Сбросить</a>
      </div>
    </form>
    <div class="users-list-summary">Найдено <span id="users-visible-count">{len(filtered)}</span>
    из <span id="users-total-count">{len(rows)}</span></div>
    <nav class="actions" aria-label="Страницы пользователей">{link(page_number - 1, "← Назад")}
    <span>Страница {page_number} из {last}</span>{link(page_number + 1, "Далее →")}</nav>"""
    offset = (page_number - 1) * page_size
    return filtered[offset:offset + page_size], controls
