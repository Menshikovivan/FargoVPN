"""Offline tests for daily prizes. No configuration, Telegram or 3x-ui calls.

Use the real game and schema with SQLite, a process-local per-owner lock in
place of PostgreSQL advisory locks and a panel double with a lost-reply mode.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import ModuleType, SimpleNamespace

import pytest


APP = Path(__file__).resolve().parents[1] / "app"
OWNER, MEMBER, OTHER, SECOND_OWNER = 410, 411, 412, 413
DAY = 86_400_000
CLOCK = datetime(2099, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=5)))
EXPIRY = int(CLOCK.timestamp() * 1000) + 60 * DAY
PAST = 1


def _load(name):
    spec = importlib.util.spec_from_file_location(name, APP / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Connection(sqlite3.Connection):
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


class RewardIneligible(RuntimeError):
    pass


class Game:
    def __init__(self, path, patch):
        self.path = str(path)
        self.now = CLOCK
        self.config = SimpleNamespace(BOT_NEW_YEAR_THEME="auto", DB_PATH=self.path)
        self.writes, self.verified = [], []
        self.remote = {OWNER: EXPIRY, SECOND_OWNER: EXPIRY}
        self.locks = {k: threading.RLock() for k in self.remote}
        self.active = threading.local()
        self.lose_reply = False

        services = ModuleType("services")
        services.__path__ = [str(APP / "services")]
        services.subscriptions = SimpleNamespace(_subscription_identity_lock_sync=self.lock)
        services.holiday_reward = SimpleNamespace(grant_day_sync=self.grant, RewardIneligible=RewardIneligible)
        patch.setitem(sys.modules, "config", self.config)
        patch.setitem(sys.modules, "db", SimpleNamespace(connect=self.connect))
        patch.setitem(sys.modules, "services", services)
        patch.setitem(sys.modules, "time_utils", SimpleNamespace(now_local=lambda: self.now))
        self.module = _load("holiday_game")
        self.module.secrets = SimpleNamespace(randbelow=self.draw)
        self.module.now_local = lambda: self.now

        ddl = _load("init_db").DDL
        tables = ("users", "telegram_profile_links", "holiday_plays")
        prefixes = tuple(f"CREATE TABLE IF NOT EXISTS {name} (" for name in tables)
        with self.connect() as c:
            for stmt in ddl.split(";"):
                if stmt.strip().startswith(prefixes):
                    c.execute(stmt)
            for identity in (OWNER, MEMBER, OTHER, SECOND_OWNER):
                own = identity in self.remote
                uid = f"synthetic-{identity}" if own else ""
                c.execute("""INSERT INTO users (tg_id, registration_status, expiry_time, uuid, email, sub_id)
                            VALUES (?, 'active', ?, ?, ?, ?)""",
                          (identity, EXPIRY if own else 0, uid, uid, uid))
                c.execute("INSERT INTO telegram_profile_links (telegram_id, profile_tg_id) VALUES (?, ?)",
                          (identity, identity if own else OWNER))

    def connect(self, *args, **kwargs):
        c = sqlite3.connect(self.path, factory=Connection)
        c.row_factory = sqlite3.Row
        return c

    @property
    def day(self):
        return self.now.date().isoformat()

    @staticmethod
    def draw(n):
        assert n == 9
        return 3

    @contextmanager
    def lock(self, owner_id, db_path=None):
        with self.locks[owner_id]:
            last = getattr(self.active, 'owner_id', None)
            self.active.owner_id = owner_id
            try:
                yield
            finally:
                self.active.owner_id = last

    def change(self, who, field, value):
        assert field in {"registration_status", "enable", "expiry_time"}
        with self.connect() as c:
            c.execute(f"UPDATE users SET {field}=? WHERE tg_id=?", (value, who))

    def move_member(self, destination):
        with self.connect() as c:
            c.execute("UPDATE telegram_profile_links SET profile_tg_id=? WHERE telegram_id=?",
                      (destination, MEMBER))

    def play(self, player, guess=4, expected_day=None):
        return self.module.play(player, guess, expected_day or self.day, self.path)

    def available(self, player):
        return self.module.available(player, self.path)

    def grant(self, owner_id, plan, save_plan, db_path=None):
        assert self.active.owner_id == owner_id
        current = self.remote[owner_id]
        if plan is not None:
            self.verified.append((owner_id, plan["target_ms"]))
            assert current == plan["target_ms"]
            self.change(owner_id, "expiry_time", current)
            return current

        target = current + DAY
        save_plan(dict(before_ms=current, target_ms=target, identity_hash="a" * 64))
        # Confirm durability from a different connection before the side effect.
        with self.connect() as c:
            plans = c.execute("SELECT plan FROM holiday_plays WHERE owner_id=? AND state='pending'",
                              (owner_id,)).fetchall()
            assert any(row[0] and json.loads(row[0])["target_ms"] == target for row in plans)
        self.writes.append((owner_id, target))
        self.remote[owner_id] = target
        if self.lose_reply:
            self.lose_reply = False
            raise TimeoutError("Lost panel response after successful extension")
        self.change(owner_id, "expiry_time", target)
        return target


@pytest.fixture
def game(tmp_path, monkeypatch):
    return Game(tmp_path / "synthetic.sqlite", monkeypatch)


def test_two_winners_in_one_family_add_two_days_without_duplicates(game):
    # Both family members and the owner have distinct chances on the shared VPN.
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(game.play, [MEMBER, OWNER] * 6))
    assert {r["status"] for r in results} == {"won"}
    assert sum(not r["repeat"] for r in results) == 2
    assert game.writes == [(OWNER, EXPIRY + DAY), (OWNER, EXPIRY + 2 * DAY)]
    assert not game.available(OWNER) and not game.available(MEMBER)
    assert game.available(OTHER)
    # A changed guess is not a new game and does not change the saved result.
    replay = game.play(MEMBER, 9)
    assert replay["repeat"] and replay["guess"] == replay["drawn"] == 4
    assert len(game.writes) == 2


def test_losing_guess_cannot_be_changed_or_redeemed_on_another_subscription(game):
    result = game.play(MEMBER, 1)
    assert (result["status"], result["guess"], result["drawn"]) == ("lost", 1, 4)
    game.move_member(SECOND_OWNER)
    assert not game.available(MEMBER)
    retry = game.play(MEMBER)
    assert retry["status"] == "ineligible" or (
        retry["repeat"] and retry["status"] == "lost" and retry["guess"] == 1
    )
    assert not game.writes


def test_stale_button_and_invalid_number_do_not_spend_todays_attempt(game):
    for guess in [0, 10, -1]:
        assert game.play(MEMBER, guess)["status"] == "invalid"
    first_day = game.day
    assert game.available(MEMBER) and game.play(MEMBER)["status"] == "won"
    game.now += timedelta(minutes=1)
    assert game.available(MEMBER) and game.day != first_day
    assert game.play(MEMBER, expected_day=first_day)["status"] == "stale"
    assert game.available(MEMBER)
    assert game.play(MEMBER)["status"] == "won"
    assert game.writes == [(OWNER, EXPIRY + DAY), (OWNER, EXPIRY + 2 * DAY)]


@pytest.mark.parametrize(("who", "field", "value"), [
    (MEMBER, "registration_status", "awaiting_invite"),
    (MEMBER, "registration_status", "banned"),
    (OWNER, "registration_status", "banned"),
    (OWNER, "enable", 0),
    (OWNER, "expiry_time", None),
    (OWNER, "expiry_time", -DAY),
    (OWNER, "expiry_time", PAST),
])
def test_both_player_and_owner_are_checked_before_the_draw(game, who, field, value):
    game.change(who, field, value)
    assert not game.available(MEMBER)
    assert game.play(MEMBER)["status"] == "ineligible"
    assert not game.writes


def test_season_does_not_wrap_between_years_incorrectly(game):
    game.now = game.now.replace(month=12, day=14)
    assert not game.available(MEMBER)
    game.now += timedelta(days=1)
    assert game.available(MEMBER)
    game.now = game.now.replace(year=game.now.year + 1, month=1, day=10)
    assert game.available(MEMBER)
    game.now += timedelta(days=1)
    assert not game.available(MEMBER)
    assert game.play(MEMBER)["status"] == "off"
    game.config.BOT_NEW_YEAR_THEME = "on"
    assert game.available(MEMBER)
    game.config.BOT_NEW_YEAR_THEME = "off"
    assert not game.available(MEMBER) and game.play(MEMBER)["status"] == "off"
    assert not game.writes


def test_lost_reply_is_reconciled_before_next_family_win(game):
    game.lose_reply = True
    assert game.play(MEMBER)["status"] == "pending"
    assert game.writes == [(OWNER, EXPIRY + DAY)]
    result = game.play(OTHER)
    assert result["status"] == "won" and result["expiry_time"] == EXPIRY + 2 * DAY
    assert game.verified == [(OWNER, EXPIRY + DAY)]
    retry = game.play(MEMBER, 9)
    assert retry["status"] == "won" and retry["repeat"]
    assert game.writes == [(OWNER, EXPIRY + DAY), (OWNER, EXPIRY + 2 * DAY)]
    assert game.remote[SECOND_OWNER] == EXPIRY


def test_repeated_guess_after_lost_reply_verifies_the_same_target(game):
    game.lose_reply = True
    assert game.play(MEMBER)["status"] == "pending"
    replay = game.play(MEMBER)
    assert replay["repeat"] and replay["status"] == "won"
    assert replay["expiry_time"] == EXPIRY + DAY
    assert game.verified == game.writes == [(OWNER, EXPIRY + DAY)]


def test_changing_family_cannot_redirect_a_saved_prize(game):
    game.lose_reply = True
    assert game.play(MEMBER)["status"] == "pending"
    game.move_member(SECOND_OWNER)
    retry = game.play(MEMBER)
    assert retry["status"] == "ineligible" or retry["repeat"]
    assert not retry.get("expiry_time")
    assert game.writes == [(OWNER, EXPIRY + DAY)]
    assert game.remote[SECOND_OWNER] == EXPIRY
    assert not game.available(MEMBER)


def test_reboot_reconciles_exact_target_without_a_second_write(game):
    game.lose_reply = True
    assert game.play(MEMBER)["status"] == "pending"
    assert not game.available(MEMBER)
    # A reboot may cross midnight. It must reconcile the previous day's turn
    # without consuming the next one or re-granting the prize on a second boot.
    yesterday = game.day
    game.now += timedelta(minutes=1)
    game.module.recheck_pending(game.path)
    game.module.recheck_pending(game.path)
    with game.connect() as c:
        row = c.execute(
            "SELECT state, expiry_time FROM holiday_plays WHERE player_id=? AND play_date=?",
            (MEMBER, yesterday),
        ).fetchone()
    assert tuple(row) == ("won", EXPIRY + DAY)
    assert game.verified == game.writes == [(OWNER, EXPIRY + DAY)]
    assert game.available(MEMBER)


@pytest.mark.parametrize("guess", range(1, 10))
@pytest.mark.parametrize("drawn", range(1, 10))
def test_equal_rules_for_all_nine_numbers(game, guess, drawn):
    calls = []

    def next_number(upper_bound):
        calls.append(upper_bound)
        return drawn - 1

    game.module.secrets.randbelow = next_number
    result = game.play(OWNER, guess)
    repeat = game.play(OWNER, 10 - guess)
    assert calls == [9]
    assert (result["guess"], result["drawn"]) == (guess, drawn)
    assert repeat == {**result, "repeat": True}
    assert result["status"] == ("won" if guess == drawn else "lost")
    assert game.writes == ([(OWNER, EXPIRY + DAY)] if guess == drawn else [])


def test_vip_draws_are_per_player_and_never_award_or_enqueue_days(game):
    game.change(OWNER, "expiry_time", 0)

    def unexpected(*args, **kwargs):
        pytest.fail("A VIP game must not call the panel")

    game.module.holiday_reward.grant_day_sync = unexpected
    for player, guess in ((OWNER, 4), (MEMBER, 2)):
        assert game.module.offer(player, game.path) == "vip"
        first = game.module.play(player, guess, game.day, game.path, expected_mode="vip")
        assert first == dict(status="vip", guess=guess, drawn=4, expiry_time=None, repeat=False)
        assert not game.available(player)
        assert game.play(player, 8) == {**first, "repeat": True}
    game.module.recheck_pending(game.path)
    with game.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM holiday_plays WHERE state='vip' AND plan IS NULL").fetchone()[0] == 2
        assert c.execute("SELECT expiry_time FROM users WHERE tg_id=?", (OWNER,)).fetchone()[0] == 0
    game.change(OWNER, "expiry_time", EXPIRY)
    assert not game.available(OWNER)
    assert game.play(MEMBER)["status"] == "vip"
    assert not game.writes


def test_changed_prize_terms_require_a_fresh_choice(game):
    for expiry, offered in ((0, "reward"), (EXPIRY, "vip")):
        game.change(OWNER, "expiry_time", expiry)
        assert game.module.play(MEMBER, 4, game.day, game.path, expected_mode=offered)["status"] == "ineligible"
        assert game.available(MEMBER)
    assert not game.writes
