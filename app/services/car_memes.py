"""Private, single-recipient car gallery. Neither files nor identity live in the public tree."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time

ROOT = Path("/var/lib/vpn-service/car-memes")
INTERVAL = 4 * 3600
RETENTION = 32 * 86400
CAPACITY = 180
MODELS = ("polo", "rapid")
log = logging.getLogger(__name__)
_guard = threading.Lock()


def _name(value):
    return str(value or "").strip().lstrip("@").lower()


def recipient():
    """Only a provisioned, owner-only file can nominate a chat. Never accept a target from the UI."""
    try:
        path = ROOT / "recipient.json"
        s = path.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_size > 512:
            return None
        if os.name == "posix" and (s.st_uid != os.geteuid() or s.st_mode & 0o077):
            return None
        row = json.loads(path.read_bytes())
        uid, name = row["id"], _name(row["username"])
        if type(uid) is int and uid > 0 and re.fullmatch(r"[a-z0-9_]{5,32}", name):
            return uid, name
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return None


def _write(path, payload):
    fd, temp = tempfile.mkstemp(dir=ROOT, prefix=".draft-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        if os.name == "posix":
            d = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(d)
            finally:
                os.close(d)
    finally:
        Path(temp).unlink(missing_ok=True)


@contextmanager
def _state():
    # Keep network, rendering, DB and Telegram calls outside the interprocess lock.
    with _guard, (ROOT / ".lock").open("a+b") as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        path = ROOT / "gallery.json"
        if path.exists():
            data = json.loads(path.read_bytes())
        else:
            data = dict(enabled=False, due=0, queue=[], history=[], result="", seq=0, search=0)
        if (type(data["enabled"]) is not bool or not isinstance(data["history"], list)
                or not isinstance(data["queue"], list) or type(data["due"]) is not int):
            raise ValueError("Invalid gallery")
        before = json.dumps(data)
        yield data
        if before != json.dumps(data):
            _write(path, json.dumps(data, separators=(",", ":")).encode())


def _enabled(data, who):
    return bool(who and data["enabled"] and data.get("approved") == list(who))


def forget(uid):
    """Called by the confirmed privacy operation, before deleting application data."""
    who = recipient()
    if not who or who[0] != uid:
        return
    with _state() as data:
        if recipient() != who:
            return
        data.update(enabled=False, due=0, result="", history=[])
        data.pop("approved", None)
        (ROOT / "recipient.json").unlink(missing_ok=True)


def status(uid):
    who = recipient()
    if not who or uid != who[0]:
        return None
    with _state() as data:
        return dict(enabled=_enabled(data, who), count=len(data["queue"]), due=data["due"],
                    ready=sum(bool(r.get("source")) for r in data["queue"]), result=data["result"])


def toggle(uid, username, enabled, now):
    who = recipient()
    if not who or who[0] != uid or (enabled and who[1] != _name(username)):
        return False
    with _state() as data:
        if recipient() != who:
            return False
        if enabled and not _enabled(data, who):
            data["due"] = max(now, data["due"])
            data["result"] = ""
        data["approved"] = list(who) if enabled else None
        data["enabled"] = bool(enabled)
    return True


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _file(key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid media reference")
    return ROOT / (key + ".jpg")


def _duplicate(items, candidate):
    for prior in items:
        if prior["sha"] == candidate["sha"] or prior["id"] == candidate["id"]:
            return True
        if prior.get("source") and candidate.get("source"):
            if (prior["source"] == candidate["source"]
                    or (int(prior["visual"], 16) ^ int(candidate["visual"], 16)).bit_count() <= 6):
                return True
    return False


def add(raw, model, item_id, *, source="", visual="", replace=False):
    key = _digest(raw)
    candidate = dict(model=model, id=item_id, sha=key, source=source, visual=visual)
    obsolete = None
    with _state() as data:
        q = data["queue"]
        if _duplicate(q + data["history"], candidate):
            return False
        if len(q) >= CAPACITY:
            old = next((r for r in reversed(q) if not r["source"] and r["model"] == model), None)
            if not (source and replace and old):
                return False
            q.remove(old)
            obsolete = _file(old["sha"])
        _write(_file(key), raw)
        q.append(candidate)
        data["seq"] += 1
    if obsolete:
        obsolete.unlink(missing_ok=True)
    return True


def internet(raw, model, url):
    """Sanitise unsigned Internet files. Do not retain metadata, remote paths or executable content."""
    from PIL import Image, ImageOps
    if not raw or len(raw) > 5_000_000:
        return False
    with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as img:
        if min(img.size) < 160 or img.width * img.height > 10_000_000 or getattr(img, "is_animated", False):
            return False
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((1200, 1200))
        gray = img.convert("L").resize((9, 8))
        bits = [gray.getpixel((x,y)) > gray.getpixel((x+1,y)) for y in range(8) for x in range(8)]
        visual = hex(sum(1 << i for i, bit in enumerate(bits) if bit))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=89)
    return add(out.getvalue(), model, _digest(url.encode()), source=url, visual=visual, replace=True)


def _known(uid):
    import config, db
    with db.connect(config.DB_PATH) as c:
        row = c.execute("SELECT username FROM users WHERE tg_id=?", (uid,)).fetchone()
        return _name(row[0]) if row else ""


def _reserve(who, now):
    if who != recipient() or _known(who[0]) != who[1]:
        return None
    with _state() as data:
        if not _enabled(data, who) or data["due"] > now:
            return None
        queue = data["queue"]
        history = data["history"]
        data["history"] = history = [r for r in history if r["at"] > now - RETENTION]
        last = history[-1]["model"] if history else "rapid"
        # Alternate models, prioritising finished downloads over generated stock.
        for item in sorted(queue, key=lambda x: (x["model"] == last, not x["source"])):
            queue.remove(item)
            path = _file(item["sha"])
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                continue
            if _digest(raw) != item["sha"] or _duplicate(history, item):
                continue
            data["due"] = now + INTERVAL
            data["result"] = "reserved"
            history.append(dict(item, at=now))
            return raw, item
        data["result"] = "empty"


def _finish(result, pause=False):
    with _state() as data:
        if pause:
            data["enabled"] = False
        data["result"] = result


async def deliver(bot, now):
    """At most one attempt. A timeout after Telegram accepts the upload must not create duplicates."""
    from aiogram.types import BufferedInputFile
    who = await asyncio.to_thread(recipient)
    if not who:
        return
    info = await asyncio.to_thread(status, who[0])
    if not info or not info["enabled"] or info["due"] > now or not info["count"]:
        return
    try:
        # A renamed/recycled handle cannot redirect a send. Require a live match of both fields.
        if await asyncio.to_thread(_known, who[0]) != who[1]:
            return await asyncio.to_thread(_finish, "identity", True)
        chat = await bot.get_chat(who[0], request_timeout=12)
        if chat.id != who[0] or chat.type != "private" or _name(chat.username) != who[1]:
            return await asyncio.to_thread(_finish, "identity", True)
    except Exception as exc:
        await asyncio.to_thread(_finish, "check", type(exc).__name__ in
                                {"TelegramForbiddenError", "TelegramBadRequest"})
        return
    reserved = await asyncio.to_thread(_reserve, who, now)
    if reserved is None:
        return
    raw, item = reserved
    try:
        state = await asyncio.to_thread(status, who[0])
        if not state or not state["enabled"] or await asyncio.to_thread(recipient) != who:
            return
        await bot.send_photo(chat_id=who[0], photo=BufferedInputFile(raw, filename="auto.jpg"),
                             request_timeout=35, disable_notification=True)
    except Exception as exc:
        await asyncio.to_thread(_finish, "unknown", type(exc).__name__ == "TelegramForbiddenError")
    else:
        await asyncio.to_thread(_finish, "sent")
    finally:
        _file(item["sha"]).unlink(missing_ok=True)


def fill(count=3, *, now=None):
    from services import car_pictures
    now = int(time.time()) if now is None else now
    for _ in range(count):
        with _state() as data:
            q = data["queue"]
            if len(q) >= CAPACITY:
                return
            previous = data["history"] = [r for r in data["history"] if r["at"] > now - RETENTION]
            known = {r["id"] for r in q + previous}
            seq = data["seq"]
            model = "polo" if sum(x["model"] == "polo" for x in q) * 2 <= len(q) else "rapid"
        for key in (model, "rapid" if model == "polo" else "polo"):
            result = car_pictures.create(key, known, seq)
            if result:
                tag, raw = result
                if add(raw, key, tag):
                    break
        else:
            return


def discover(now):
    from services import car_sources
    with _state() as data:
        if not data["enabled"] or data["search"] > now:
            return
        data["search"] = now + INTERVAL
        seen = {r["source"] for r in data["queue"] + data["history"] if r["source"]}
    for model in MODELS:
        try:
            for url, raw in car_sources.ready(model, seen=seen):
                if internet(raw, model, url):
                    break
        except Exception as exc:
            log.info("Поиск автомемов отложен (%s)", type(exc).__name__)


async def run(bot):
    while True:
        try:
            who = await asyncio.to_thread(recipient)
            info = await asyncio.to_thread(status, who[0]) if who else None
            if info and info["enabled"]:
                now = int(time.time())
                if info["count"]:
                    await deliver(bot, now)
                await asyncio.to_thread(discover, now)
                await asyncio.to_thread(fill)
                if not info["count"]:
                    await deliver(bot, int(time.time()))
        except Exception as exc:
            log.warning("Автомемы отложены (%s)", type(exc).__name__)
        await asyncio.sleep(60)
