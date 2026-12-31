"""Synthetic 3x-ui and FargoVPN identities, no network or real credentials."""
import asyncio
import sqlite3
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
import services
from services import alert_identity as identity
from services import cascade_monitor, node_alerts, server_alerts

USER, ROUTE = str(UUID(int=101)), str(UUID(int=102))
PERSON = (123456789, "label-a", "sub-a", "Фёдор", "fargo_example")


@pytest.fixture
def incident(tmp_path, monkeypatch):
    cfg = SimpleNamespace(BOT_TOKEN="fixture-only", ADMIN_IDS=[9], XUI_DB_PATH=tmp_path / "traffic.db")
    monkeypatch.setattr(services, "xui_api", SimpleNamespace(_xui_postgres_dsn=lambda: ""), raising=False)
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.executescript("""
            CREATE TABLE client_traffics (id INTEGER PRIMARY KEY, email TEXT,
                                          up INTEGER DEFAULT 0, down INTEGER DEFAULT 0);
            CREATE TABLE clients (uuid TEXT, email TEXT, sub_id TEXT, tg_id INTEGER);
            INSERT INTO client_traffics (id, email) VALUES (1, 'label-a'), (2, 'label-b'), (3, 'missing');
        """)
        c.executemany("INSERT INTO clients VALUES (?, ?, ?, ?)", [
            (USER, "label-a", "sub-a", None), (ROUTE, "label-b", "sub-b", 0)])
    monkeypatch.setattr(identity, "_profiles", lambda ids, private: ({USER: [PERSON]}, {PERSON[0]: PERSON[0]}))
    runtime = tmp_path / "runtime"
    runtime.touch()
    monkeypatch.setattr(cascade_monitor, "SOURCES", [runtime])
    monkeypatch.setattr(cascade_monitor, "_safe_file", lambda *args: {"outbounds": [
        {"protocol": "vless", "tag": "cascade-de-1", "settings": {"address": "test.invalid", "id": ROUTE}}
    ]})
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(suppress=nullcontext))
    window = node_alerts.ClientWindow(cfg)
    return cfg, [window._tag(1, USER, "label-a", "sub-a", None),
                 window._tag(2, ROUTE, "label-b", "sub-b", 0), window._tag(3)]


def test_dispatch_and_retry_resolve_only_in_private_chat(incident, tmp_path, monkeypatch, caplog):
    cfg, keys = incident
    path = tmp_path / "events"
    monitor = server_alerts.Monitor(cfg, path)
    now = 1_800_000_000
    updates = {k: (True, f"Клиент {k[7:15]}. Превышен порог.") for k in keys}
    monitor.outbox.enqueue(updates, now)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("private-error")))
    asyncio.run(monitor._send_group(bot, monitor.outbox.batch(now, False), now, False))
    target, text = bot.send_message.await_args.args
    assert target == 9
    assert "Клиент Фёдор @fargo_example. Превышен порог." in text
    assert "Каскад Москва → Германия. Превышен порог." in text
    assert f"Неопознанное подключение · {keys[2][7:15]}" in text
    entity, = bot.send_message.await_args.kwargs["entities"]
    assert entity.type == "text_link" and entity.url == f"tg://user?id={PERSON[0]}"
    assert entity.extract_from(text) == "Telegram"
    persisted = path.read_text() + repr(monitor.outbox.pending) + caplog.text
    assert all(value not in persisted for value in ("Фёдор", "fargo_example", "Германия", "private-error"))
    assert all(value not in persisted + text for value in (USER, ROUTE, "label-a", "sub-a", str(PERSON[0])))

    monkeypatch.setattr(identity, "_profiles", lambda ids, private: ({USER: [(*PERSON[:3], None, None)]}, {}))
    monitor = server_alerts.Monitor(cfg, path)
    bot.send_message.side_effect = None
    now += 60
    assert asyncio.run(monitor._send_group(bot, monitor.outbox.batch(now, False), now, False))
    text = bot.send_message.await_args.args[1]
    assert "Фёдор" not in text and f"Клиент · ID профиля {PERSON[0]}" in text
    assert "entities" not in bot.send_message.await_args.kwargs
    assert str(PERSON[0]) not in path.read_text() + repr(monitor.outbox.pending) + caplog.text
    assert "Каскад Москва → Германия. Предупреждение" in text
    assert not monitor.outbox.pending


def test_reassigned_counter_after_restart_cannot_redirect_a_pending_contact(incident, tmp_path, monkeypatch):
    cfg, (original, _, _) = incident
    history, events = tmp_path / "counters", tmp_path / "events"
    now = 1_800_000_000
    window = node_alerts.ClientWindow(cfg, history)
    assert node_alerts._client_sample(cfg, window, now) is None
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("UPDATE client_traffics SET up=? WHERE id=1", (11 * node_alerts.GIB,))
    reading = node_alerts._client_sample(cfg, window, now + 60)
    assert reading.high == {original: 11 * node_alerts.GIB}
    monitor = server_alerts.Monitor(cfg, events)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError()))
    asyncio.run(monitor.dispatch(bot, {"ts": now + 60, "client_window": reading}))
    assert "Фёдор" in bot.send_message.await_args.args[1]
    assert bot.send_message.await_args.kwargs["entities"][0].url == f"tg://user?id={PERSON[0]}"

    replacement = str(UUID(int=999))
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("INSERT INTO clients VALUES (?, 'label-c', 'sub-c', 52)", (replacement,))
        c.execute("UPDATE client_traffics SET email='label-c', up=up+? WHERE id=1", (12 * node_alerts.GIB,))
    profile = (52, "label-c", "sub-c", "Павел", "second_example")
    monkeypatch.setattr(identity, "_profiles", lambda ids, private: ({replacement: [profile]}, {52: 52}))
    restored = server_alerts.Monitor(cfg, events)
    assert set(restored.outbox.pending) == {original}
    bot.send_message.side_effect = None
    batch = restored.outbox.batch(now + 120, False)
    assert asyncio.run(restored._send_group(bot, batch, now + 120, False))
    call = bot.send_message.await_args
    assert f"Неопознанное подключение · {original[7:15]}" in call.args[1]
    assert "entities" not in call.kwargs and "Павел" not in call.args[1]
    window = node_alerts.ClientWindow(cfg, history)
    assert node_alerts._client_sample(cfg, window, now + 120) is None
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("UPDATE client_traffics SET up=up+? WHERE id=1", (11 * node_alerts.GIB,))
    new = node_alerts._client_sample(cfg, window, now + 180)
    current, = new.high
    assert current != original and new.high[current] == 11 * node_alerts.GIB
    assert identity.resolve(cfg, {original, current}) == ({current: "Клиент Павел @second_example"}, {current: 52})
    saved = events.read_text() + history.read_text() + repr(window.previous)
    for private in (USER, replacement, "label-a", "label-c", "sub-c", "Павел", "second_example", "tg://"):
        assert private not in saved


@pytest.mark.parametrize("change", [
    "UPDATE clients SET uuid='00000000-0000-0000-0000-000000000442' WHERE email='label-a'",
    "UPDATE clients SET sub_id='reassigned' WHERE email='label-a'",
    "UPDATE clients SET tg_id=123456789 WHERE email='label-a'",
    "INSERT INTO clients SELECT * FROM clients WHERE email='label-a'",
])
def test_old_events_and_changed_bindings_stay_anonymous(incident, change):
    cfg, (original, _, _) = incident
    legacy = node_alerts.ClientWindow(cfg)._tag(1)
    assert identity.resolve(cfg, {legacy}) == ({}, {})
    assert node_alerts.client_key(original) and node_alerts.client_key(legacy)
    assert not node_alerts.client_key(original + ":extra")
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute(change)
    assert identity.resolve(cfg, {original, legacy}) == ({}, {})
    window = node_alerts.ClientWindow(cfg)
    node_alerts._client_sample(cfg, window, 10)
    assert original not in window.history and len(window.history) == 3


def test_retire_only_acknowledged_reassigned_keys_without_false_recovery(incident, tmp_path):
    cfg, (original, other, _) = incident
    cfg.SERVER_ALERT_CLIENT_MINUTES = 1
    window = node_alerts.ClientWindow(cfg)
    legacy = window._tag(1)
    events = tmp_path / "events"
    monitor = server_alerts.Monitor(cfg, events)
    monitor.active = {original, legacy, other}
    now = 1_800_000_000
    monitor.outbox.enqueue({original: (False, "pending")}, now)
    pending = monitor.outbox.dump()
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("UPDATE clients SET sub_id='new-id' WHERE email='label-a'")
    for ts in (now, now + 60):
        sample = node_alerts._client_sample(cfg, window, ts)
        assert not monitor.changes({"ts": ts, "client_window": sample})
        if ts == now:
            assert monitor.active == {original, legacy, other}
    assert monitor.active == {original, other} and monitor.dirty
    monitor.persist()
    restored = server_alerts.Monitor(cfg, events)
    assert restored.active == {original, other}
    assert restored.outbox.dump() == pending


def test_legacy_schema_still_samples_anonymous_traffic(incident):
    cfg, _ = incident
    window = node_alerts.ClientWindow(cfg)
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("DROP TABLE clients")
    node_alerts._client_sample(cfg, window, 10)
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("UPDATE client_traffics SET down=? WHERE id=2", (12 * node_alerts.GIB,))
    reading = node_alerts._client_sample(cfg, window, 70)
    assert reading.high == {window._tag(2, None, "label-b"): 12 * node_alerts.GIB}
    assert window._tag(2, None, "label-b") != window._tag(2, None, "different")
    assert identity.resolve(cfg, set(reading.high)) == ({}, {})


@pytest.mark.parametrize(("tag", "country"), [
    ("cascade-belarus-7", "Беларусь"), ("cascade-lv-7", "Латвия"), ("cascade-de-7", "Германия"),
    ("cascade-device", None), ("cascade-lv-de", None),
])
def test_vnext_routes_and_recovery(incident, monkeypatch, tag, country):
    cfg, (_, key, _) = incident
    outbound = {"protocol": "vless", "tag": tag, "settings": {"vnext": [
        {"address": "test.invalid", "users": [{"id": ROUTE}]}
    ]}}
    monkeypatch.setattr(cascade_monitor, "_safe_file", lambda *args: {"outbounds": [outbound]})
    labels, contacts = identity.resolve(cfg, {key})
    assert not contacts
    prefix = f"Каскад Москва → {country}" if country else f"Неопознанное подключение · {key[7:15]}"
    assert identity.render(key, f"Клиент {key[7:15]}. Расход восстановлен.", labels) == prefix + ". Расход восстановлен."


@pytest.mark.parametrize("profiles", [
    [PERSON, PERSON], [(-1, *PERSON[1:])], [(PERSON[0], "other", *PERSON[2:])],
    [(*PERSON[:2], "other", *PERSON[3:])], [],
])
def test_ambiguous_or_unconfirmed_never_identifies_person(incident, monkeypatch, profiles):
    cfg, keys = incident
    monkeypatch.setattr(identity, "_profiles", lambda ids, private: ({USER: profiles}, {PERSON[0]: PERSON[0]}))
    assert identity.resolve(cfg, set(keys)) == ({keys[1]: "Каскад Москва → Германия"}, {})


def test_conflicting_routes_and_remote_tg_id(incident, monkeypatch):
    cfg, keys = incident
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("UPDATE clients SET tg_id=77 WHERE email='label-a'")
    monkeypatch.setattr(identity, "_routes", lambda: {ROUTE: {"lv", "by"}})
    assert identity.resolve(cfg, set(keys)) == ({}, {})


def test_pg_profiles_and_placeholder_names(monkeypatch):
    cfg = SimpleNamespace(BOT_TOKEN="fixture-only")
    key = node_alerts.ClientWindow(cfg)._tag(1)
    monkeypatch.setattr(identity, "_clients", lambda *_: {key: [(USER, "label-a", "sub-a", None, None)]})
    monkeypatch.setattr(identity, "_routes", dict)
    monkeypatch.setattr("db.database_url", lambda: "fixture")
    pg = MagicMock()
    monkeypatch.setattr(node_alerts, "alert_postgres", lambda dsn: nullcontext(pg))
    pg.execute.return_value = [(USER, *PERSON[:3], "tg://test", "id_123456789")]
    assert identity.resolve(cfg, {key}) == ({key: "Клиент без имени · " + key[7:15]}, {})
    assert pg.execute.call_args.args[1] == ([USER],)


def test_changed_admin_receives_nothing(incident, monkeypatch, tmp_path):
    cfg, keys = incident
    monitor = server_alerts.Monitor(cfg, tmp_path / "events")
    def rotate(*args):
        cfg.ADMIN_IDS = [10]
        return {keys[0]: "Клиент Фёдор"}, {keys[0]: PERSON[0]}
    monkeypatch.setattr(identity, "resolve", rotate)
    bot = SimpleNamespace(send_message=AsyncMock())
    assert not asyncio.run(monitor._send_group(bot, {keys[0]: (True, "test")}, 123, False))
    bot.send_message.assert_not_awaited()


def test_pg_traffic_looks_up_only_full_matching_keys(incident, monkeypatch):
    cfg, keys = incident
    pg = MagicMock()
    pg.execute.side_effect = [[(1,), (2,), (3,)], [(1, USER, "label-a", "sub-a", 0, "Мария")]]
    monkeypatch.setattr(services.xui_api, "_xui_postgres_dsn", lambda: "fixture")
    monkeypatch.setattr(node_alerts, "alert_postgres", lambda dsn: nullcontext(pg))
    wrong = keys[1][:15] + "0" * 16 + keys[1][31:]
    assert identity.resolve(cfg, {keys[0], wrong}) == ({keys[0]: "Клиент Фёдор @fargo_example"}, {keys[0]: PERSON[0]})
    assert pg.execute.call_args.args[1] == ([1],)
    assert "to_jsonb(c)->>'comment'" in pg.execute.call_args.args[0]


@pytest.mark.parametrize(("comment", "expected"), [
    ("Мария", "Мария"), ("Фёдор К.", "Фёдор К."), ("Виктор Орлов", "Виктор О."),
    ("Jane Smith", "Jane S."), ("Jane", "Jane"), ("Анна Петрова", "Анна П."),
    ("PILOT", "PILOT"), ("МЕТЕОР", "МЕТЕОР"), ("FAN", "FAN"), ("ASTRONAUTS", "ASTRONAUTS"),
])
def test_short_comment_is_last_resort_only(incident, monkeypatch, comment, expected):
    cfg, keys = incident
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("ALTER TABLE clients ADD COLUMN comment TEXT")
        c.execute("UPDATE clients SET comment=?", (comment,))
    monkeypatch.setattr(identity, "_profiles", lambda ids, private: ({USER: [(*PERSON[:3], "", None)]}, {}))
    assert identity.resolve(cfg, set(keys)) == ({
        keys[0]: f"Клиент {expected}", keys[1]: "Каскад Москва → Германия"}, {})
    cfg.ADMIN_IDS = [9, 10]
    cfg.SERVER_ALERT_ADMIN_ID = 9
    assert identity.resolve(cfg, {keys[0]}) == ({keys[0]: "Клиент без имени · " + keys[0][7:15]}, {})


@pytest.mark.parametrize("comment", [
    None, "", "Мария телефон", "Мария Оплатила", "Мария К. возврат", "secret", "Password",
    "Пароль", "Секрет", "Отложено", "id_123", "Логин", "Фёдор\nК.", "Фёдор П.\n",
    "Jane Doe Token", "+70000000000", "Jane@example.invalid", "Jane_100", "Мария\u202e",
    "PILOT VIP", "PILOT000", "PILOT\n", "MY", "SUPERPILOTS", "PИЛОТ", "PASSWORD", "СЕКРЕТ", "ЗАМЕТКА",
])
def test_never_copy_free_text_to_private_alert(comment):
    profile = (*PERSON[:3], None, None)
    assert identity._person(profile, "test", comment=comment, private=True) == f"Клиент · ID профиля {profile[0]}"


@pytest.mark.parametrize("change", [
    "DELETE FROM telegram_profile_links",
    "DELETE FROM user_events",
    "UPDATE users SET enable=0 WHERE tg_id=41",
    "UPDATE users SET telegram_available=0 WHERE tg_id=52",
    "UPDATE users SET registration_status='pending' WHERE tg_id=52",
    "UPDATE user_events SET direction='out'",
    "UPDATE user_events SET event_type='telegram_callback'",
    "UPDATE user_events SET telegram_chat_id=-52",
    "UPDATE user_events SET created_at='2024-01-01'",
    "UPDATE telegram_profile_links SET linked_at='invalid'",
    "INSERT INTO telegram_profile_links VALUES(41,99,'2025-01-01')",
    "INSERT INTO telegram_profile_links VALUES(21,41,'2025-01-01')",
])
def test_link_requires_one_current_private_conversation(change):
    class Local(sqlite3.Connection):
        def execute(self, query, params=()):
            # Adapt PostgreSQL's one array parameter to the local SQL fixture.
            if "ANY(%s)" in query:
                return super().execute(query.replace("=ANY(%s)", " IN (?)"), params[0])
            return super().execute(query, params)
    with sqlite3.connect(":memory:", factory=Local) as c:
        c.executescript("""
            CREATE TABLE users(tg_id INTEGER, enable INTEGER, registration_status TEXT, telegram_available INTEGER);
            CREATE TABLE telegram_profile_links(profile_tg_id INTEGER, telegram_id INTEGER, linked_at TEXT);
            CREATE TABLE user_events(id INTEGER, tg_id INTEGER, telegram_chat_id INTEGER, telegram_message_id INTEGER,
                                     created_at TEXT, direction TEXT, success INTEGER, actor TEXT, event_type TEXT);
            INSERT INTO users VALUES(41,1,'active',1), (52,1,'active',1);
            INSERT INTO telegram_profile_links VALUES(41,52,'2025-01-01');
            INSERT INTO user_events VALUES(1,52,52,31,'2025-01-02','in',1,'telegram_user','telegram_message');
        """)
        assert identity._confirmed_links(c, {41}) == {41: 52}
        c.execute(change)
        assert identity._confirmed_links(c, {41}) == {}


def test_different_telegram_number_is_private_and_never_uses_card_id(incident, monkeypatch, tmp_path, caplog):
    cfg, keys = incident
    with sqlite3.connect(cfg.XUI_DB_PATH) as c:
        c.execute("ALTER TABLE clients ADD COLUMN comment TEXT")
        c.execute("UPDATE clients SET comment='PILOT'")
    linked = 87654321
    monkeypatch.setattr(identity, "_profiles", lambda ids, private: (
        {USER: [(*PERSON[:3], None, None)]}, {PERSON[0]: linked}))
    monitor = server_alerts.Monitor(cfg, tmp_path / "events")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("test")))
    now = 1_800_000_000
    monitor.outbox.enqueue({"CPU": (True, "CPU"), keys[0]: (False, f"Клиент {keys[0][7:15]}. Готово.")}, now)
    asyncio.run(monitor._send_group(bot, monitor.outbox.batch(now, False), now, False))
    call = bot.send_message.await_args
    assert call.kwargs["parse_mode"] is None and "reply_markup" not in call.kwargs
    assert "Клиент PILOT" in call.args[1] and str(PERSON[0]) not in str(call)
    entity, = call.kwargs["entities"]
    assert entity.url == f"tg://user?id={linked}" and entity.extract_from(call.args[1]) == "Telegram"
    saved = monitor.path.read_text() + repr(monitor.outbox.pending) + caplog.text
    assert all(value not in saved for value in (str(PERSON[0]), str(linked), "PILOT", "tg://"))


def test_large_batch_reserves_space_for_utf16_labels(incident, monkeypatch, tmp_path):
    cfg, _ = incident
    monitor = server_alerts.Monitor(cfg, tmp_path / "events")
    window = node_alerts.ClientWindow(cfg)
    keys = [window._tag(i) for i in range(1, 60)]
    label = identity._person((*PERSON[:3], "𐌀" * 70, "x" * 32), "fixture")
    monkeypatch.setattr(identity, "resolve", lambda cfg, pending: (
        dict.fromkeys(pending, label), dict.fromkeys(pending, PERSON[0])))
    monitor.outbox.enqueue({k: (True, f"Клиент {k[7:15]}. Превышен порог.") for k in keys}, 123)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=True))
    group = monitor.outbox.batch(123, False)
    assert asyncio.run(monitor._send_group(bot, group, 123, False))
    text = bot.send_message.await_args.args[1]
    assert label in text and len(text.encode("utf-16-le")) // 2 <= 4096
    assert all(item.extract_from(text) == "Telegram" for item in bot.send_message.await_args.kwargs["entities"])
    assert set(monitor.outbox.pending) == set(keys) - set(group)
