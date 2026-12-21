"""Holiday draw, durable admin notification and offline delivery boundaries."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test_holiday_game_qa import DAY, EXPIRY, MEMBER, OTHER, OWNER, Game
from test_holiday_reward import reward


@pytest.fixture
def notices(tmp_path, monkeypatch):
    game = Game(tmp_path / "wins.sqlite", monkeypatch)
    game.config.ADMIN_IDS = [901, "901", 902, 902, -17, 0, True, "bad"]
    with game.connect() as conn:
        conn.execute("UPDATE users SET username='test_winner' WHERE tg_id=?", (MEMBER,))
        conn.execute("UPDATE users SET display_name=? WHERE tg_id=?", ("Второй\n<name>\u202e", OTHER))

    from services import holiday_notifications
    log = SimpleNamespace(telegram=[], push=[], suppressed=False, failing=False)

    def flags():
        with game.connect() as conn:
            return [r[0] for r in conn.execute(
                "SELECT win_notice FROM holiday_plays ORDER BY player_id, play_date, attempt_no")]

    async def send_message(chat_id, text, **kwargs):
        log.telegram.append((chat_id, text, kwargs.get("parse_mode", "default"), log.suppressed, flags()))
        if log.failing and chat_id == 901:
            raise TimeoutError("private-provider-error")

    def publish_event(event, detail):
        log.push.append((event, detail, flags()))
        if log.failing:
            raise RuntimeError("private-provider-error")

    monkeypatch.setitem(sys.modules, "push_service", SimpleNamespace(publish_event=publish_event))
    monkeypatch.setitem(sys.modules, "message_journal", SimpleNamespace(
        suppress=lambda: patch.object(log, "suppressed", True)))
    bot = SimpleNamespace(send_message=send_message)

    async def workers(count):
        await asyncio.gather(*(holiday_notifications.drain(bot, game.config, game.path) for _ in range(count)))

    log.game, log.flags, log.bot = game, flags, bot
    log.drain = lambda count=1: asyncio.run(workers(count))
    return log


def test_family_win_claims_each_channel_before_delivery_and_cannot_repeat(notices):
    game = notices.game
    with ThreadPoolExecutor(max_workers=3) as pool:
        turns = list(pool.map(game.play, [MEMBER] * 3))
    assert sum(not turn["repeat"] for turn in turns) == 1
    assert notices.flags() == [3] and game.writes == [(OWNER, EXPIRY + DAY)]
    notices.drain(2)
    assert game.play(MEMBER)["repeat"]
    notices.drain()
    assert notices.flags() == [0]
    assert sorted(row[0] for row in notices.telegram) == [901, 902]
    for _, text, mode, suppressed, flags in notices.telegram:
        assert mode is None and suppressed and not (flags[0] & 1)
        assert "test_winner" in text and "семейн" in text.lower() and "+1 день" in text
        assert "synthetic-" not in text
    (event, text, flags), = notices.push
    assert event == "holiday-win" and not (flags[0] & 2)
    assert "test_winner" in text and "+1 день" in text and "synthetic-" not in text


def test_unconfirmed_real_grant_is_announced_only_on_reconciliation(reward, notices, monkeypatch):
    # Real grant_day_sync and SQLite. Only the panel HTTP transport is a double.
    game = notices.game
    game.module.holiday_reward = reward.service
    reward.client.update(tgId=OWNER, expiryTime=EXPIRY)
    reward.after_post = lambda: None  # The first GET still returns the old term.
    transport = reward.service.xui_api.request_json_sync

    def request(method, path, payload=None):
        if method == "POST":
            # The panel double must see the game's already committed checkpoint.
            with game.connect() as conn:
                row = conn.execute("SELECT plan FROM holiday_plays WHERE state='pending'").fetchone()
                reward.plans.append(json.loads(row[0]))
        return transport(method, path, payload)

    monkeypatch.setattr(reward.service.xui_api, "request_json_sync", request)
    with game.connect() as conn:
        conn.execute("CREATE TABLE payments(tg_id INT, status TEXT)")
        conn.execute("CREATE TABLE xui_sync_state(source TEXT PRIMARY KEY, issued INT, applied INT)")
        conn.execute("UPDATE users SET email=?, uuid=?, sub_id=? WHERE tg_id=?",
                     (reward.client["email"], reward.client["uuid"], reward.client["subId"], OWNER))
    assert game.play(MEMBER)["status"] == "pending"
    assert notices.flags() == [0]
    notices.drain()
    assert not notices.telegram and not notices.push
    game.now += timedelta(minutes=1)
    reward.client["expiryTime"] = EXPIRY + DAY
    game.module.recheck_pending(game.path)
    assert notices.flags() == [3]
    notices.drain()
    game.module.recheck_pending(game.path)
    notices.drain()
    assert [r["expiryTime"] for r in reward.writes] == [EXPIRY + DAY]
    with game.connect() as conn:
        assert conn.execute("SELECT expiry_time FROM users WHERE tg_id=?", (OWNER,)).fetchone()[0] == EXPIRY + DAY
    assert len(notices.telegram) == 2 and len(notices.push) == 1 and notices.flags() == [0]


def test_independent_attempts_and_family_recovery_keep_the_actual_winners(notices):
    game = notices.game
    game.config.BOT_HOLIDAY_ATTEMPTS = 2
    game.lose_reply = True
    assert game.play(MEMBER)["status"] == "pending"
    assert game.play(OTHER)["status"] == "won"
    assert game.play(MEMBER)["status"] == "won"
    assert game.play(OTHER, 5)["status"] == "lost"
    assert notices.flags() == [3, 3, 3, 0]
    notices.drain()
    assert len(notices.telegram) == 6 and len(notices.push) == 3
    details = [row[1] for row in notices.push]
    assert sum("test_winner" in s for s in details) == 2
    assert sum("Второй" in s for s in details) == 1
    assert all("<" not in s and "\u202e" not in s and "\n‹name" not in s for s in details)
    assert game.remote[OWNER] == EXPIRY + 3 * DAY


def test_vip_match_only_once_without_a_prize(notices):
    game = notices.game
    game.change(OWNER, "expiry_time", 0)
    assert game.play(MEMBER, 4)["status"] == game.play(OTHER, 2)["status"] == "vip"
    assert notices.flags() == [3, 0]
    notices.drain()
    assert game.play(MEMBER, 1)["repeat"] and game.play(OTHER, 4)["repeat"]
    notices.drain()
    assert not game.writes and notices.flags() == [0, 0]
    assert len(notices.telegram) == 2 and len(notices.push) == 1
    for _, text, *_ in notices.telegram + notices.push:
        assert "VIP" in text and "без начисления" in text.lower() and "+1" not in text


def test_telegram_switch_and_old_wins_do_not_backfill(notices):
    game = notices.game
    game.config.HOLIDAY_WIN_TELEGRAM_ENABLED = False
    with game.connect() as conn:
        conn.execute("""INSERT INTO holiday_plays
            (player_id,play_date,owner_id,guess,drawn,state,plan,expiry_time,profile_hash)
            VALUES (?, '2099-12-30', ?, 1, 1, 'won', '{}', ?, 'old')""", (OWNER, OWNER, EXPIRY))
    assert game.play(MEMBER)["status"] == "won"
    assert notices.flags() == [0, 3]
    notices.drain()
    game.config.HOLIDAY_WIN_TELEGRAM_ENABLED = True
    notices.drain()
    assert not notices.telegram and len(notices.push) == 1 and notices.flags() == [0, 0]


def test_worker_handles_startup_and_new_wins_without_polling(notices):
    game = notices.game
    game.config.ADMIN_IDS = [901]
    assert game.play(MEMBER)["status"] == "won"

    async def verify():
        delivered = asyncio.Queue()

        async def send(chat_id, text, **kwargs):
            delivered.put_nowait(text)

        notices.bot.send_message = send
        worker = asyncio.create_task(game.module.holiday_notifications.run(notices.bot, game.config))
        try:
            assert "test_winner" in await asyncio.wait_for(delivered.get(), timeout=5)
            assert (await asyncio.to_thread(game.play, OTHER))["status"] == "won"
            assert "Второй" in await asyncio.wait_for(delivered.get(), timeout=5)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(verify())


@pytest.mark.parametrize("remaining", [1, 2, 3])
def test_restart_and_provider_errors_do_not_repeat_spent_channels(notices, remaining, caplog):
    game = notices.game
    assert game.play(MEMBER)["status"] == "won"
    with game.connect() as conn:
        conn.execute("UPDATE holiday_plays SET win_notice=?", (remaining,))
    notices.failing = True
    notices.drain()
    notices.failing = False
    notices.drain()
    assert sorted(r[0] for r in notices.telegram) == ([901, 902] if remaining & 1 else [])
    assert len(notices.push) == int(bool(remaining & 2))
    assert notices.flags() == [0] and game.writes == [(OWNER, EXPIRY + DAY)]
    assert "private-provider-error" not in caplog.text and "test_winner" not in caplog.text
