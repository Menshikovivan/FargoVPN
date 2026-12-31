"""Temporary PostgreSQL tables only; never use the application's DSN."""
from contextlib import contextmanager
import os
from types import SimpleNamespace as NS

import pytest

from services import alert_identity, node_alerts


def test_pg_client_alert_snapshot_identity_and_failures(monkeypatch):
    dsn = os.environ.get("FARGOVPN_TEST_ADMIN_DSN")
    if not dsn:
        pytest.skip("requires a disposable PostgreSQL test DSN")
    import psycopg

    cfg = NS(BOT_TOKEN="test-only", ADMIN_IDS=[17])
    calls = []

    with psycopg.connect(dsn) as conn:
        # Never resolve an unqualified table name outside this session's schema.
        conn.execute("SET LOCAL search_path = pg_temp, pg_catalog")
        conn.execute("""
            CREATE TEMP TABLE client_traffics(id int PRIMARY KEY, up bigint, down bigint, email text);
            CREATE TEMP TABLE clients(uuid text, email text, sub_id text, tg_id bigint);
            CREATE TEMP TABLE users(tg_id bigint, enable int, registration_status text, telegram_available int);
            CREATE TEMP TABLE telegram_profile_links(profile_tg_id bigint, telegram_id bigint, linked_at text);
            CREATE TEMP TABLE user_events(id bigint, tg_id bigint, telegram_chat_id bigint, telegram_message_id int,
                                         created_at text, direction text, success int, actor text, event_type text);
            INSERT INTO client_traffics VALUES (1,0,0,'alias');
            INSERT INTO clients VALUES ('00000000-0000-0000-0000-000000000101','alias','sub-a',0);
            INSERT INTO users VALUES (41,1,'active',1), (52,1,'active',1);
            INSERT INTO telegram_profile_links VALUES (41,41,'2020-01-01 02:00:00+02:00');
            INSERT INTO user_events VALUES
                (1,41,41,1,'2020-02-01 00:00:00+00:00','in',1,'telegram_user','telegram_message'),
                (2,52,52,2,'2020-02-01 00:00:00+00:00','in',1,'telegram_user','telegram_message');
        """)

        @contextmanager
        def snapshot(_):
            calls.append(True)
            with conn.transaction():  # savepoint for failed column lookups
                yield conn

        monkeypatch.setattr(node_alerts, "traffic_db", snapshot)
        w = node_alerts.ClientWindow(cfg)
        assert node_alerts._client_sample(cfg, w, 10) is None
        original, = w.history
        assert set(alert_identity._clients(cfg, {original})) == {original}
        links = alert_identity._confirmed_links(conn, {41})
        assert links == {41: 41} and links.since[41] == 1577836800
        conn.execute("UPDATE telegram_profile_links SET telegram_id=52")
        assert alert_identity._confirmed_links(conn, {41}) == {41: 52}
        conn.execute("INSERT INTO clients SELECT * FROM clients")
        assert not alert_identity._clients(cfg, {original})
        conn.execute("UPDATE client_traffics SET up=20000000000")
        assert node_alerts._client_sample(cfg, w, 70) is None
        assert set(w.history) == {w._tag(1, None, "alias")}

        conn.execute("ALTER TABLE pg_temp.clients DROP COLUMN sub_id")
        calls.clear()
        node_alerts._client_sample(cfg, w, 130)
        assert len(calls) == 2 and set(w.history) == {w._tag(1, None, "alias")}
        conn.execute("ALTER TABLE pg_temp.client_traffics DROP COLUMN email")
        calls.clear()
        node_alerts._client_sample(cfg, w, 190)
        assert len(calls) == 3 and set(w.history) == {w._tag(1)}

        @contextmanager
        def timeout(_):
            calls.append(True)
            with conn.transaction():
                conn.execute("SET LOCAL statement_timeout = '10ms'")
                conn.execute("SELECT pg_sleep(0.10)")
                yield conn

        calls.clear()
        monkeypatch.setattr(node_alerts, "traffic_db", timeout)
        with pytest.raises(psycopg.errors.QueryCanceled):
            node_alerts._client_sample(cfg, w, 250)
        assert len(calls) == 1 and w.observation.ts == 190
        conn.rollback()
