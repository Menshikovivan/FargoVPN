"""Transient labels for traffic alerts. No profile cache, journal or outbox data."""
from __future__ import annotations

import hmac
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from uuid import UUID

from user_identity import normalize_username

from services import cascade_monitor, client_traffic, node_alerts


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except ValueError:
        return ""


def _routes():
    """Map VLESS credentials to exit codes using the monitor's trusted tag rules."""
    routes = defaultdict(set)
    path = next((p for p in cascade_monitor.SOURCES if p.is_file()), None)
    if path is None:
        return routes
    data = cascade_monitor._safe_file(path, 16 * 1024 * 1024)
    for outbound in data.get("outbounds", []):
        if outbound.get("protocol") != "vless":
            continue
        codes = cascade_monitor.extract({"outbounds": [outbound]})
        code = next(iter(codes)) if len(codes) == 1 else None
        settings = outbound.get("settings") or {}
        for endpoint in settings.get("vnext") or [settings]:
            for user in endpoint.get("users") or [endpoint]:
                if uid := _uuid(user.get("id")):
                    routes[uid].add(code)
    return routes


def _clients(config, keys):
    # Legacy alerts only contain the row fingerprint. Never attach a current
    # contact to them, even if the numeric row ID happens to match.
    wanted = {client_traffic.counter_key(k) for k in keys if client_traffic.verified(k)}
    if not wanted:
        return {}
    window = node_alerts.ClientWindow(config)
    rows = defaultdict(list)
    with node_alerts.traffic_db(config) as conn:
        ids = [tid for (tid,) in conn.execute("SELECT id FROM client_traffics")
               if window._tag(tid) in wanted]
        if not ids:
            return rows
        fields = "SELECT t.id, c.uuid, c.email, c.sub_id, c.tg_id, "
        source = " FROM client_traffics t JOIN clients c ON c.email=t.email WHERE t.id "
        if isinstance(conn, sqlite3.Connection):
            columns = {row[1] for row in conn.execute("PRAGMA table_info(clients)")}
            query = fields + ("c.comment" if "comment" in columns else "NULL") + source + "= ?"
            records = (row for tid in ids for row in conn.execute(query, (tid,)))
        else:
            # Missing keys produce NULL on older PostgreSQL-backed 3x-ui schemas.
            query = fields + "to_jsonb(c)->>'comment'" + source + "= ANY(%s)"
            records = conn.execute(query, (ids,))
        for tid, uid, email, sub_id, tg, comment in records:
            rows[tid].append((uid, email, sub_id, tg, comment))
    confirmed = {}
    for tid, matches in rows.items():
        if len(matches) != 1:
            continue
        uid, email, sub_id, tg, comment = matches[0]
        key = window._tag(tid, uid, email, sub_id, tg)
        if key in keys and key.count(":") == 2:
            confirmed[key] = [(_uuid(uid), email, sub_id, tg, comment)]
    return confirmed


class _Links(dict):
    """Keep SQL link times transient. The public mapping still contains IDs."""

    def __init__(self):
        super().__init__()
        self.since = {}
        self.cards = {}


def _confirmed_links(conn, ids):
    # init_db also creates automatic self-links for positive profile numbers.
    # Require a later incoming private message. Count all other links, even a
    # disabled member, before filtering out unavailable, stale or inactive rows.
    if not ids:
        return {}
    rows = conn.execute("""
        SELECT l.profile_tg_id, l.telegram_id, l.linked_at,
               (SELECT e.created_at FROM user_events e
                 WHERE e.tg_id=l.telegram_id AND e.telegram_chat_id=e.tg_id
                   AND e.telegram_message_id>0 AND e.direction='in' AND e.success=1
                   AND e.event_type<>'telegram_callback'
                   AND (lower(e.actor) LIKE 'telegram:%%' OR lower(e.actor)='telegram_user')
                 ORDER BY e.id DESC LIMIT 1)
          FROM telegram_profile_links l
          JOIN users p ON p.tg_id=l.profile_tg_id
          JOIN users u ON u.tg_id=l.telegram_id
         WHERE l.profile_tg_id=ANY(%s) AND p.enable=1 AND u.enable=1
           AND p.registration_status='active' AND u.registration_status='active'
           AND u.telegram_available=1
           AND NOT EXISTS (SELECT 1 FROM telegram_profile_links other
                            WHERE other.profile_tg_id=l.profile_tg_id AND other.telegram_id<>l.telegram_id)
           AND NOT EXISTS (SELECT 1 FROM telegram_profile_links other
                            WHERE other.telegram_id=l.profile_tg_id AND other.profile_tg_id<>l.profile_tg_id)
    """, (sorted(ids),))
    confirmed = _Links()
    for profile, contact, linked, seen in rows:
        # A link with malformed times must not be treated as "no link" when
        # deciding if it is safe to disclose a label from the current profile.
        confirmed.since[profile] = None
        if type(contact) is not int or not 0 < contact < 2**52 or not linked or not seen:
            continue
        # user_events uses the bot host's local clock. linked_at may include
        # an explicit PostgreSQL time zone, so comparing text is not safe.
        try:
            instant = datetime.fromisoformat(str(linked))
            start = instant.timestamp()
            message = datetime.fromisoformat(str(seen)).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        if start < message <= time.time():
            confirmed[profile] = contact
            if (instant.tzinfo is not None
                    and re.search(r"(?:Z|[+-](?:(?:0[0-9]|1[0-3])(?::?[0-5][0-9])?|14(?::?00)?))$", str(linked))):
                confirmed.since[profile] = start
    return confirmed


def _profiles(ids, private):
    import db
    profiles = defaultdict(list)
    with node_alerts.alert_postgres(db.database_url()) as conn:
        for uid, tg, email, sub_id, name, username in conn.execute(
                "SELECT uuid, tg_id, email, sub_id, display_name, username FROM users "
                "WHERE lower(uuid) = ANY(%s)", (sorted(ids),)):
            profiles[_uuid(uid)].append((tg, email, sub_id, name, username))
        try:
            links = _confirmed_links(conn, {rows[0][0] for rows in profiles.values()
                                           if len(rows) == 1 and rows[0][0] > 0}) if private else {}
        except Exception:  # noqa: BLE001 - older schemas can still provide plain labels
            links = {}
    return profiles, links


# Title case alone also accepts notes, passwords and account labels.
_NAMES = """
Александр Александра Алексей Алёна Алина Алиса Анастасия Андрей Анна Антон Арсений Артём Артем
Борис Вадим Валентина Валерий Василий Виктор Виктория Владимир Владислав Галина Георгий Григорий
Дарья Денис Диана Дмитрий Евгений Евгения Екатерина Елена Егор Елизавета Иван Игорь Илья Ирина
Кирилл Константин Ксения Лев Людмила Максим Марина Мария Михаил Надежда Наталья Никита Николай
Олег Ольга Павел Пётр Петр Полина Роман Руслан Светлана Семён Сергей София Станислав Татьяна
Фёдор Федор Юлия Юрий Яна Ярослав Алекс Ваня Витя Дима Женя Катя Лена Лёша Маша Миша Саша Таня
Alex Alexander Alexandr Alexey Aleksey Andrey Anna Anton Artem Boris Daniel Denis Dmitry Elena
Fedor Igor Ilya Irina Ivan Jack James Jane John Kate Maria Marina Mark Mary Max Michael Mike
Mikhail Nikita Olga Pavel Peter Roman Sergey Sergei Victor Vladimir
"""
_GIVEN_NAMES = frozenset(_NAMES.split())
_RESERVED = re.compile(
    r"PASS|SECRET|TOKEN|PASSWORD|CODE|KEY|PIN|LOGIN|EMAIL|NULL|NONE|NOTE|PAYMENT|EXPIRED|BLOCK|"
    r"ПАРОЛ|СЕКРЕТ|ТОКЕН|КЛЮЧ|КОД|ПИН|ЛОГИН|ПОЧТ|ЗАМЕТ|ПЛАТ|ДОЛГ|ДОЛЖ|БЛОК|ТЕЛЕФОН"
)


def _short_name(comment):
    if not isinstance(comment, str) or not 2 <= len(comment) <= 32:
        return ""
    if re.fullmatch(r"[A-Z]{3,10}|[А-ЯЁ]{3,10}", comment) and not _RESERVED.search(comment):
        return comment
    first, separator, last = comment.partition(" ")
    if first not in _GIVEN_NAMES:
        return ""
    if not separator:
        return first
    # Never extract a name from a longer note or reproduce a free-text surname.
    surname = (r"[A-Z](?:\.|[a-z]{1,12}(?:son|man|er|ov|in|ith))" if first.isascii() else
               r"[А-ЯЁ](?:\.|[а-яё]{2,12}(?:(?:ов|ев|ёв|ин|ын)а?|ский|ская|енко|ич))")
    return f"{first} {last[0]}." if re.fullmatch(surname, last) else ""


def _person(profile, code, *, comment=None, private=False, confirmed=False):
    tg, _, _, name, username = profile
    empty = not str(name or "").strip() and not str(username or "").strip()
    name = " ".join(str(name or "").split())
    if not name or not all(c.isalpha() or c in " -'’" for c in name):
        name = ""
    handle = normalize_username(username, tg)
    if str(tg) in handle or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", handle):
        handle = ""
    if handle:
        # A plain @handle is also clickable in Telegram. Avoid automatic
        # mentions of a stale or unrelated contact when no link was verified.
        handle = "@" + handle if confirmed else f"({handle})"
    identity = " ".join(part for part in (name[:32], handle) if part)
    if identity:
        return f"Клиент {identity}"
    if not private:
        return f"Клиент без имени · {code}"
    if empty and (short := _short_name(comment)):
        return f"Клиент {short}"
    return f"Клиент · ID профиля {tg}"


def resolve(config, keys):
    clients = _clients(config, keys)
    if not clients:
        return {}, {}
    try:
        routes = _routes()
    except (OSError, ValueError, TypeError, AttributeError):
        routes = {}
    labels, people = {}, {}
    for key, records in clients.items():
        if len(records) != 1:
            continue
        uid, email, *_ = records[0]
        if not uid or not email:
            continue
        if uid in routes:
            codes = routes[uid]
            if len(codes) == 1 and None not in codes:
                labels[key] = "Каскад Москва → " + node_alerts.EXITS[next(iter(codes))]
        else:
            people[key] = records[0]
    if not people:
        return labels, {}
    # The sender verifies the selected private recipient before and after the
    # lookup. Limit the extra fallbacks to installations with one administrator.
    from services.server_alerts import recipient
    admins = getattr(config, "ADMIN_IDS", ())
    admin = recipient(config) if isinstance(admins, (tuple, list, set)) and len(admins) == 1 else None
    try:
        profiles, links = _profiles({record[0] for record in people.values()}, bool(admin))
    except Exception:  # noqa: BLE001 - never log driver exceptions with identifying data
        # A separate FargoVPN DB outage does not invalidate confirmed routes.
        return labels, {}
    contacts = _Links()
    for key, (uid, email, sub_id, remote_tg, comment) in people.items():
        matches = profiles.get(uid, ())
        if len(matches) != 1:
            continue
        tg, local_email, local_sub, _, _ = matches[0]
        if (type(tg) is not int or tg <= 0 or email != local_email
                or (sub_id and local_sub and sub_id != local_sub)
                or str(remote_tg or "").strip() not in ("", "0", str(tg))):
            continue
        labels[key] = _person(matches[0], key[7:15], comment=comment, private=bool(admin),
                              confirmed=bool(admin and links.get(tg) == tg))
        contacts.cards[key] = tg
        if tg in getattr(links, "since", {}):
            contacts.since[key] = links.since[tg]
        if admin and tg in links:
            contacts[key] = links[tg]
    return labels, contacts


def check_delivery(config, outbox, keys, labels, contacts, now):
    """Deny a new or unverifiable contact, even on a retry after restart."""
    secret = str(getattr(config, "BOT_TOKEN", "") or "").encode()
    for key in keys:
        event = outbox.pending[key]
        if key not in labels or labels[key].startswith("Каскад Москва → "):
            continue
        card = getattr(contacts, "cards", {}).get(key)
        since = getattr(contacts, "since", {}).get(key, 0)
        contact = contacts.get(key)
        material = f"contact-v1:{key}:{event.first}:{card}:{contact or card}:{since}"
        stamp = hmac.digest(secret, material.encode(), "sha256")[:16].hex()
        previous = outbox.witness.get(key)
        immediate = event.first == now and event.count == 1 and event.detail and not previous
        if (not secret or since is None or since >= event.first
                or not immediate and (previous != stamp or not contact and labels[key] != f"Клиент · ID профиля {card}")):
            labels.pop(key, None)
            contacts.pop(key, None)
        elif immediate:
            outbox.witness[key] = stamp


def render(key, text, labels):
    code = key[7:15]
    label = labels.get(key, f"Неопознанное подключение · {code}")
    # The outbox rebuilds a different prefix after restarts and on retries.
    for prefix in (f"Клиент {code}", f"Расход трафика клиента · метка {code}"):
        if text.startswith(prefix):
            return label + text[len(prefix):]
    return text
