"""Read-only seasonal game views for authenticated panel operators."""
from datetime import date
from html import escape

from holiday_calendar import greeting


def enabled(mode, today):
    return bool(greeting(mode, today))


def _date(value):
    try:
        return date.fromisoformat(str(value)).strftime("%d.%m.%Y")
    except ValueError:
        return "—"


def _player(tg_id, name, url):
    label = str(name or "").strip() or f"Участник {int(tg_id)}"
    return f'<a href="{escape(url(f"/users/id/{int(tg_id)}"), quote=True)}">{escape(label)}</a>'


def _result(row):
    matched = row["guess"] == row["drawn"]
    return {
        "won": ("+1 день", "good"),
        "lost": ("Без выигрыша", ""),
        "pending": ("Ожидает начисления", "warn"),
        "vip": ("VIP · угадал" if matched else "VIP · не угадал", ""),
    }.get(row["state"], ("Проверить", "warn"))


def _list(rows, url, *, profile=False):
    items = []
    for row in rows:
        result, color = _result(row)
        player = _player(row["player_id"], row["player_name"], url)
        owner = _player(row["owner_id"], row["owner_name"], url)
        family = ""
        if row["owner_id"] != row["player_id"]:
            family = f'<small>Владелец подписки · {owner}</small>'
        if row["state"] == "vip":
            family += "<small>Без начисления дней</small>"
        head = _date(row["play_date"]) + f" · Попытка {int(row['attempt_no'])}"
        if not profile:
            head = player + f"<small>{head}</small>"
        items.append(f"""<li class="holiday-turn"><div>{head}{family}</div>
            <div class="game-numbers"><span>Выбор <b>{int(row['guess'])}</b></span>
            <span>Выпало <b>{int(row['drawn'])}</b></span></div>
            <span class="badge {color}">{result}</span></li>""")
    if not items:
        return '<p class="muted">Пока нет сыгранных партий.</p>'
    return '<ol class="holiday-turns">' + "".join(items) + "</ol>"


def render(connection, url, player=None, page=1, *, profile=False):
    """The owner is the recipient, never count a family member as the player."""
    size = 3 if profile else 30
    offset = (page - 1) * size
    where = " WHERE h.player_id=?" if player else ""
    params = (player,) if player else ()
    totals = connection.execute(
        """SELECT COUNT(*) AS played, COUNT(CASE WHEN state='won' THEN 1 END) AS granted,
                  COUNT(CASE WHEN state='pending' THEN 1 END) AS waiting,
                  COUNT(CASE WHEN guess=drawn THEN 1 END) AS matches
           FROM holiday_plays h""" + where, params).fetchone()
    if profile and not totals["played"]:
        return ""
    rows = connection.execute(
        """SELECT h.play_date,h.attempt_no,h.player_id,h.owner_id,h.state,h.guess,h.drawn,
                  COALESCE(NULLIF(u.username,''),u.display_name) AS player_name,
                  COALESCE(NULLIF(o.username,''),o.display_name) AS owner_name
           FROM holiday_plays h
           LEFT JOIN users u ON h.player_id=u.tg_id
           LEFT JOIN users o ON h.owner_id=o.tg_id""" + where +
        " ORDER BY h.play_date DESC, h.created_at DESC, h.player_id DESC, h.attempt_no DESC LIMIT ? OFFSET ?",
        (*params, size, offset)).fetchall()
    links = []
    def link(label, number=1, account=player):
        q = f"?page_number={number}" + (f"&player={account}" if account else "")
        path = escape(url("/logs/holiday") + q, quote=True)
        return f'<a class="button secondary small" href="{path}">{label}</a>'
    if profile:
        links.append(link("Все ходы игрока"))
    else:
        if page > 1:
            links.append(link("Назад", page - 1))
        if offset + len(rows) < totals["played"]:
            links.append(link("Дальше", page + 1))
        if player:
            links.append(link("Все игроки", account=None))
    title = "Новогодняя игра" if profile else "История игры"
    if player and not profile and rows:
        title += " · " + _player(player, rows[0]["player_name"], url)
    return f"""<section class="card" id="holiday-stats">
      <h2>{title}</h2><div class="game-totals"><span>Попыток <b>{totals['played']}</b></span>
      <span>Совпадений <b>{totals['matches']}</b></span>
      <span>Дней начислено <b>{totals['granted']}</b></span>
      <span>В ожидании <b>{totals['waiting']}</b></span></div>
      {_list(rows, url, profile=profile)}
      <nav class="actions" aria-label="История игры">{' '.join(links)}</nav></section>"""
