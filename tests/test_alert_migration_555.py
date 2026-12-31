"""FargoVPN 5.5.4. Тесты контракта для следующего патча."""
import asyncio
import hashlib
import hmac
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from uuid import UUID

from services import alert_identity as identity
from services import node_alerts as fleet
from services import server_alerts as srv

T = 1_800_000_000
G = 2**30
U, V = str(UUID(int=101)), str(UUID(int=202))
TOKEN = "synthetic-only-555"
ADMIN = 701234567


class Delayed(Exception):
    retry_after = 960


class Migration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "active.json"
        self.hist = self.root / "client-window.json"
        self.cfg = NS(BOT_TOKEN=TOKEN, ADMIN_IDS=[ADMIN],
                      XUI_DB_PATH=str(self.root / "fixture.db"),
                      SERVER_ALERT_CLIENT_MINUTES=15, SERVER_ALERT_CLIENT_GIB=10)
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE client_traffics(id INTEGER PRIMARY KEY, up INTEGER,
                                         down INTEGER, email TEXT);
            CREATE TABLE clients(uuid TEXT, email TEXT, sub_id TEXT, tg_id INTEGER);
            INSERT INTO client_traffics VALUES(1,0,0,'alias-A');
        """)
        self.db.executemany("INSERT INTO clients VALUES(?,?,?,?)", [
            (U, "alias-A", "sub-A", 0), (V, "alias-B", "sub-B", 0)])
        self.bot = NS(send_message=AsyncMock(return_value=True))
        self.profiles = {}
        self.links = {}
        for ctx in (
            patch.object(fleet, "traffic_db", lambda cfg: nullcontext(self.db)),
            patch.object(identity, "_routes", dict),
            patch.object(identity, "_profiles",
                         lambda *a, **k: (self.profiles, self.links)),
            patch.dict(sys.modules, {"message_journal": NS(suppress=nullcontext)}),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.restart()
        self.a = self.w._tag(1, U, "alias-A", "sub-A", 0)
        self.b = self.w._tag(1, V, "alias-B", "sub-B", 0)
        self.legacy = self.w._tag(1)

    def restart(self):
        self.m = srv.Monitor(self.cfg, self.state)
        self.w = fleet.ClientWindow(self.cfg, self.hist)

    def save(self):
        self.m.dirty = True
        self.m.persist()

    def legacy_file(self, active=(), pending=None, retry=None):
        # Схема 5.5.3 задаётся независимо от текущего метода persist.
        scope = hmac.digest(TOKEN.encode(), b"alert-client-scope-v1", "sha256")
        raw = dict(owner=hashlib.sha256(str(ADMIN).encode()).hexdigest(),
                   active=list(active), dns_schema=2, client_scope=scope[:12].hex(),
                   pending=pending or {}, retry=retry or {})
        self.state.write_text(json.dumps(raw), encoding="utf-8")
        self.state.chmod(0o600)
        self.restart()

    def read(self, t, owner="A", up=0):
        self.db.execute("UPDATE client_traffics SET email=?, up=? WHERE id=1",
                        ("alias-" + owner, up * G))
        return fleet._client_sample(self.cfg, self.w, T+t)

    def send(self, t, reading=None):
        asyncio.run(self.m.dispatch(self.bot, dict(ts=T+t, client_window=reading)))

    def step(self, t, owner="A", up=0):
        self.send(t, self.read(t, owner, up))

    def message(self):
        return self.bot.send_message.await_args.args[1]

    def spike(self):
        self.step(0)
        self.step(60, "A", 11)
        self.assertIn(self.a, self.m.active)

    def delayed(self):
        self.step(0)
        self.bot.send_message.side_effect = Delayed()
        self.step(60, "A", 11)
        self.assertIn(self.a, self.m.outbox.pending)
        self.bot.send_message.side_effect = None
        self.restart()

    def clean_b(self):
        for t in range(120, 1021, 60):
            self.step(t, "B", 11)

    def test_T01_old_active(self):
        self.legacy_file([self.legacy, "CLIENT", "CPU", "CLIENT:bad"])
        self.assertEqual(self.m.active, {self.legacy, "CPU", "CLIENT"})
        self.assertEqual(identity.resolve(self.cfg, {self.legacy}), ({}, {}))
        self.save()
        self.restart()
        self.assertIn(self.legacy, self.m.active)

    def test_T02_old_retry(self):
        self.legacy_file(pending={self.legacy: [T,T,1,True]},
                         retry={"0": [2,T+120]})
        self.send(119)
        self.bot.send_message.assert_not_awaited()
        self.restart()
        self.send(120)
        self.bot.send_message.assert_awaited_once()
        self.assertIn(self.legacy[7:15], self.message())
        self.assertFalse(self.bot.send_message.await_args.kwargs.get("entities"))
        self.assertFalse(self.m.outbox.pending)

    def test_T03_old_transitions(self):
        k = self.w._tag(2)
        rows = {self.legacy: [T,T+60,3,True], k: [T,T+30,2,False]}
        self.legacy_file(pending=rows)
        self.save()
        self.restart()
        for key, row in rows.items():
            e = self.m.outbox.pending[key]
            self.assertEqual([e.first, e.last, e.count, e.alarm], row)
        self.assertEqual(self.m.outbox.observed(self.m.active), {self.legacy})
        self.send(120)
        self.assertFalse(self.m.outbox.pending)
        self.assertEqual(self.m.active, {self.legacy})

    def test_T04_separate_windows(self):
        self.spike()
        self.restart()
        self.assertIsNone(self.read(120, "B", 23))
        self.assertNotEqual(self.a, self.b)
        self.assertEqual(self.read(180, "B", 34).high, {self.b: 11*G})

    def test_T05_busy_replacement(self):
        self.spike()
        self.restart()
        for t in range(120, 1201, 60):
            self.step(t, "B", 12*(t//60))
        self.restart()
        self.assertEqual(self.m.active, {self.b})
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertNotIn("Восстановление", self.message())

    def test_T06_returning_A(self):
        self.spike()
        for t in range(120, 1201, 60):
            self.step(t, "B", 12*(t//60))
        self.restart()
        self.step(1260, "A", 250)
        count = self.bot.send_message.await_count
        self.step(1320, "A", 270)
        self.assertEqual(self.bot.send_message.await_count, count+1)
        self.assertIn(self.a, self.m.active)
        self.assertNotIn("Восстановление", self.message())

    def test_T07_removed_counter(self):
        self.spike()
        self.db.execute("DELETE FROM client_traffics WHERE id=1")
        self.db.execute("INSERT INTO client_traffics VALUES(2,0,0,'alias-B')")
        self.restart()
        # Полные успешные опросы. Ускоряем запись истории для длинной серии.
        w = fleet.ClientWindow(self.cfg)
        for t in range(120, 25*3600+1, 60):
            r = fleet._client_sample(self.cfg, w, T+t)
            updates = self.m.changes(dict(ts=T+t, client_window=r))
            self.assertNotIn(self.a, updates)
        self.save()
        self.restart()
        self.assertNotIn(self.a, self.m.active)
        self.bot.send_message.assert_awaited_once()

    def test_T08_old_event_anonymous(self):
        self.delayed()
        self.profiles[V] = [(52,"alias-B","sub-B","Павел","second_example")]
        self.links[52] = 52
        self.step(120, "B", 11)
        self.restart()
        self.assertIn(self.a, self.m.outbox.pending)
        self.send(1020)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertNotIn("Павел", self.message())
        self.assertNotIn("second_example", self.message())
        self.assertFalse(self.bot.send_message.await_args.kwargs.get("entities"))
        self.assertNotIn(self.a, self.m.outbox.pending)

    def test_T09_ack_after_retirement(self):
        self.delayed()
        self.clean_b()
        self.assertFalse(self.m.outbox.pending)
        self.assertNotIn(self.a, self.m.active)
        self.restart()
        self.step(1080, "B", 22)
        self.assertEqual(self.m.active, {self.b})

    def test_T10_restart_before_ack(self):
        self.delayed()
        # Вторая отсрочка оставляет время сохранить уже завершённый инцидент.
        self.bot.send_message.side_effect = TimeoutError()
        self.clean_b()
        self.assertIn(self.a, self.m.outbox.pending)
        self.restart()
        self.bot.send_message.side_effect = None
        self.send(1140)
        self.assertFalse(self.m.outbox.pending)
        self.restart()
        self.assertNotIn(self.a, self.m.active)

    def test_T11_two_visible_incidents(self):
        self.spike()
        for t in range(120, 961, 60):
            self.step(t, "A", 11)
        self.bot.send_message.side_effect = TimeoutError()
        self.step(1020, "A", 11)
        self.step(1080, "B", 11)
        self.restart()
        self.bot.send_message.side_effect = None
        self.step(1140, "B", 22)
        self.step(1200, "B", 33)
        self.assertEqual(self.m.active, {self.b})
        text = self.message()
        self.assertIn("Восстановление", text)
        self.assertIn("Предупреждение", text)
        # Предлагаемый формат «Инцидент #<код>» для двух записей одного ID.
        codes = re.findall(r"Инцидент #([a-f0-9]{6,16})\b", text, re.I)
        self.assertEqual(len(set(codes)), 2)
        self.assertLess(text.index("Восстановление"), text.rindex("Предупреждение"))

    def test_T12_relinked_contact(self):
        self.profiles[U] = [(41,"alias-A","sub-A","Артём","first_example")]
        self.links[41] = 41
        self.delayed()
        first = self.bot.send_message.await_args.kwargs.get("entities", [])
        self.assertTrue(any(e.url == "tg://user?id=41" for e in first))
        self.links[41] = 52
        self.send(1020)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertFalse(self.bot.send_message.await_args.kwargs.get("entities"))
        self.assertNotIn("@first_example", self.message())
        self.assertNotIn("Артём", self.message())

    def test_T13_schema_fallback(self):
        self.db.execute("DROP TABLE clients")
        self.step(0)
        self.restart()
        self.step(60, "A", 12)
        self.bot.send_message.assert_awaited_once()
        self.assertNotIn("alias-A", self.message())
        self.assertFalse(self.bot.send_message.await_args.kwargs.get("entities"))

    def test_T14_unknown_owner_change(self):
        self.legacy_file([self.legacy])
        for t in range(0, 900, 60):
            self.step(t, "unknown1", 0)
        self.restart()
        self.step(900, "unknown2", 0)
        self.step(960, "unknown2", 0)
        with self.subTest(case="no_false_recovery"):
            self.bot.send_message.assert_not_awaited()
        w = fleet.ClientWindow(self.cfg)
        self.db.execute("UPDATE client_traffics SET email='x',up=0")
        fleet._client_sample(self.cfg, w, T)
        self.db.execute("UPDATE client_traffics SET email='y',up=?", (30*G,))
        reading = fleet._client_sample(self.cfg, w, T+60)
        with self.subTest(case="no_mixed_delta"):
            self.assertFalse(reading and reading.high)

    def test_T15_unknown_is_not_healthy(self):
        self.spike()
        self.restart()
        self.step(120, "A", 0)
        self.send(180)
        for t in range(300, 1200, 60):
            self.step(t, "A", 0)
        self.assertIn(self.a, self.m.active)
        self.bot.send_message.assert_awaited_once()
        self.step(1200, "A", 0)
        self.assertIn(self.a, self.m.active)
        self.step(1260, "A", 0)
        self.assertNotIn(self.a, self.m.active)
        self.assertEqual(self.bot.send_message.await_count, 2)

    def test_T16_restart_history(self):
        self.step(0)
        self.step(60, "A", 10)
        self.bot.send_message.assert_not_awaited()
        self.restart()
        self.db.execute("UPDATE client_traffics SET up=?", (10*G+1,))
        r = fleet._client_sample(self.cfg, self.w, T+120)
        self.assertEqual(r.high, {self.a: 10*G+1})
        self.send(120, r)
        self.bot.send_message.assert_awaited_once()

    def test_T17_large_snapshot(self):
        pending = {self.w._tag(i, U, "alias-A", "sub-A", 0): (True, "")
                   for i in range(1, 11101)}
        self.m.active = {"CPU"}
        self.m.outbox.enqueue(pending, T)
        self.save()
        self.restart()
        self.assertEqual(len(self.m.outbox.pending), len(pending))
        self.assertEqual(set(self.m.outbox.pending), set(pending))
        self.assertIn("CPU", self.m.active)

    def test_T18_write_failure_before_send(self):
        self.step(0)
        self.bot.send_message.side_effect = TimeoutError()
        with patch.object(self.m, "persist", side_effect=OSError("test")):
            with self.assertLogs(srv.log, level="WARNING") as logs:
                self.step(60, "A", 11)
        self.assertTrue(any("памяти" in x or "запис" in x for x in logs.output))
        self.assertIn(self.a, self.m.outbox.pending)
        # Хранилище снова доступно. Целевой срок повтора составляет до 30 с.
        import time
        future = time.monotonic() + 31
        with patch.object(srv.time, "monotonic", return_value=future):
            asyncio.run(self.m.checkpoint())
        self.restart()
        self.assertIn(self.a, self.m.outbox.pending)

    def test_T19_write_failure_after_ack(self):
        self.step(0)
        real = self.m.persist
        def fail_after_ack():
            if self.a in self.m.active and self.a not in self.m.outbox.pending:
                raise OSError("test")
            real()
        with patch.object(self.m, "persist", side_effect=fail_after_ack):
            self.step(60, "A", 11)
        self.bot.send_message.assert_awaited_once()
        self.restart()
        self.send(70)
        self.restart()
        self.send(80)
        self.assertIn(self.bot.send_message.await_count, (1, 2))
        self.assertFalse(self.m.outbox.pending)
        self.assertIn(self.a, self.m.active)
        for call in self.bot.send_message.await_args_list:
            self.assertNotIn("Восстановление", call.args[1])

    def test_T20_owner_and_token(self):
        self.m.active = {self.a, self.legacy, "CPU"}
        self.m.outbox.enqueue({self.b: (True, "test")}, T)
        self.save()
        for delta in (dict(ADMIN_IDS=[ADMIN+1]), dict(BOT_TOKEN="rotated"),
                      dict(SERVER_ALERT_CLIENT_ENABLED=False)):
            cfg = NS(**{**vars(self.cfg), **delta})
            m = srv.Monitor(cfg, self.state)
            self.assertFalse({self.a,self.legacy,self.b} & m.active)
            self.assertFalse(m.outbox.pending)
            self.assertEqual("CPU" in m.active, "ADMIN_IDS" not in delta)

    def test_T21_mixed_rules(self):
        rules = {"CPU", "DNS", "NODE_OFFLINE:by"}
        self.legacy_file(active=[self.legacy], pending={
            k: [T,T,1,True] for k in rules}, retry={"0": [1,T+1200]})
        for t in range(0, 961, 60):
            self.step(t, "B", 0)
        self.restart()
        self.assertNotIn(self.legacy, self.m.active)
        self.assertEqual(set(self.m.outbox.pending), rules)
        self.send(1200)
        self.assertEqual(self.m.active, rules)
        self.assertFalse(self.m.outbox.pending)

    def test_T22_no_identity_on_disk(self):
        self.profiles[U] = [(701234568,"alias-A","sub-A","Артём","first_example")]
        self.links[701234568] = 701234568
        self.delayed()
        self.assertIn(self.a, self.m.outbox.pending)
        self.assertTrue(self.state.is_file() and self.hist.is_file())
        for path in self.root.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            for word in (TOKEN, U, V, "alias-A", "sub-A", str(ADMIN), "701234568",
                         "Артём", "first_example", "tg://", "user?id="):
                self.assertNotIn(word.encode(), data)
                self.assertNotIn(json.dumps(word)[1:-1].encode(), data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
