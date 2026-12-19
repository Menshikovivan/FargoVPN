"""No network or real users. The entire calendar and delivery transport are synthetic."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
from types import SimpleNamespace
import pytest
from services import car_memes as m
from services import car_pictures, car_photos
from services.car_jokes import JOKES

OWNER = (11, "example_driver")
NOW = 1735700000


@pytest.fixture
def gallery(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "_known", lambda uid: OWNER[1] if uid == OWNER[0] else "")
    target = tmp_path / "recipient.json"
    target.write_text(json.dumps(dict(id=OWNER[0], username=OWNER[1])))
    target.chmod(0o600)
    monkeypatch.setattr(car_photos, "_CACHE", tmp_path / "cache")
    monkeypatch.setattr(car_photos, "_fetch", lambda *a: None)
    return target


def test_private_and_paused(gallery):
    assert not m.status(11)["enabled"]
    assert m.status(12) is None
    assert not m.toggle(12, OWNER[1], True, NOW)
    assert not m.toggle(11, "someone_else", True, NOW)
    assert m.toggle(*OWNER, True, NOW)
    assert m.toggle(*OWNER, False, NOW)
    assert not m.status(11)["enabled"]
    gallery.unlink()
    assert m.status(11) is None and not m.toggle(*OWNER, True, NOW)


def test_one_turn_races_restart_and_stop(gallery):
    assert m.toggle(*OWNER, True, NOW)
    for i in range(3):
        assert m.add(bytes([i]), "polo", str(i))
    with ThreadPoolExecutor(5) as pool:
        assert sum(r is not None for r in pool.map(lambda i: m._reserve(OWNER, NOW), range(6))) == 1
    assert not m.add(b"different", "rapid", "0")
    assert not m.add(bytes([0]), "polo", "unique")
    assert m.toggle(*OWNER, False, NOW + 1)
    assert m._reserve(OWNER, NOW + m.INTERVAL) is None
    assert m.toggle(*OWNER, True, NOW + 2)
    assert m._reserve(OWNER, NOW + m.INTERVAL - 1) is None
    assert m._reserve(OWNER, NOW + m.INTERVAL)
    assert m.status(11)["count"] == 1


def test_month_and_refill(gallery, monkeypatch):
    # Fast deterministic rendering stub, with real joke selection, storage and calendar.
    monkeypatch.setattr(car_pictures, "render", lambda raw, line, style: line.encode())
    monkeypatch.setattr(car_pictures, "photo", lambda *a: b"")
    assert min(map(len, JOKES.values())) >= 186
    assert len(set(JOKES["polo"] + JOKES["rapid"])) >= 372
    assert m.toggle(*OWNER, True, NOW)
    m.fill(180, now=NOW)
    assert m.status(11)["count"] == 180
    seen = {}
    for i in range(421):
        now = NOW + i * m.INTERVAL
        m.fill(1, now=now)
        assert m.status(11)["count"] == 180
        raw, item = m._reserve(OWNER, now)
        if i < 180:
            assert item["model"] == ("polo", "rapid")[i % 2]
        assert now - seen.get(raw, 0) >= 31 * 86400
        seen[raw] = now


def test_real_web_duplicates_and_corruption(gallery):
    a = car_photos.photo("polo", 0)
    assert m.internet(a, "polo", "https://example.invalid/a")
    assert not m.internet(a, "polo", "https://example.invalid/copy")
    assert m.toggle(*OWNER, True, NOW)
    next(m.ROOT.glob("*.jpg")).write_bytes(b"corrupted")
    assert not m._reserve(OWNER, NOW)
    assert not m.status(11)["count"]


@pytest.mark.parametrize("uid,handle,expected", [(11,"example_driver",1),(999,"example_driver",0),(11,"other_driver",0)])
def test_mock_bot_timeout_and_identity(gallery, uid, handle, expected):
    calls = []
    class Transport:
        async def get_chat(self, target, **kw):
            return SimpleNamespace(id=uid, type="private", username=handle)

        async def send_photo(self, **kw):
            calls.append(kw["chat_id"])
            raise TimeoutError

    assert m.add(b"demo", "rapid", "example")
    assert m.add(b"demo2", "polo", "example2")
    assert m.toggle(*OWNER, True, NOW)
    asyncio.run(m.deliver(Transport(), NOW))
    asyncio.run(m.deliver(Transport(), NOW + 60))
    assert calls == [11] * expected
    assert m.status(11)["result"] == ("unknown" if expected else "identity")


def test_changed_binding_requires_fresh_admin_approval_and_erasure(gallery):
    assert m.toggle(*OWNER, True, NOW)
    gallery.write_text(json.dumps({"id": 29, "username": "other_person"}))
    assert m.status(11) is None and not m.status(29)["enabled"]
    m.forget(11)
    assert gallery.exists()
    assert m.toggle(29, "other_person", True, NOW)
    m.forget(29)
    assert not gallery.exists() and m.status(29) is None
    with m._state() as data:
        assert not data["enabled"] and not data.get("approved") and not data["history"]


def test_previously_empty_queue_can_recover(gallery, monkeypatch):
    monkeypatch.setattr(car_pictures, "render", lambda raw, line, style: line.encode())
    monkeypatch.setattr(car_pictures, "photo", lambda *a: b"")
    assert m.toggle(*OWNER, True, NOW)
    m.fill(1, now=NOW)
    item = m._reserve(OWNER, NOW)[1]
    assert m.status(11)["count"] == 0
    m.fill(1, now=NOW + m.RETENTION + 1)
    with m._state() as data:
        assert len(data["queue"]) == 1 and data["queue"][0]["id"] == item["id"]
