"""Read finished, captioned Russian memes from public Imgflip tags only."""
from __future__ import annotations

from collections.abc import Iterator
from html.parser import HTMLParser
from io import BytesIO
import re
import time

import httpx
from PIL import Image


_TAGS = {
    "polo": ("volkswagen+polo", "vw+polo", "volkswagen"),
    "rapid": ("skoda", "rapid"),
}
_TOPIC = {
    "polo": re.compile(r"(?<!\w)(?:volkswagen|vw|фольксваген(?:а|е|ом|у)?|фв)[ \-–—]+(?:polo|поло)\b"),
    "rapid": re.compile(r"(?<!\w)(?:[sš]koda|шкод[аыеу])[ \-–—]+(?:rapid|рапид(?:а|е|ом|у)?)\b"),
}
_EXCLUDE = re.compile(
    r"nsfw|nsfl|porn|nude|sex|gore|politic|election|\bwar\b|nazi|hitler|trump|putin|"
    r"порн|секс|эроти|голая|обнаж|убий|кров|насил|наркот|смерт|суицид|"
    r"хуй|ху[яеё]|пизд|бля|[её]б[ауё]|мудак|шлюх|сука|"
    r"полит|президент|депутат|кремл|выбор[аы]|путин|зеленск|трамп|росси|украин|"
    r"санкци|войн|военн|армия|фаши|наци|танк|\b(?:нато|сво|рф|сша|всу)\b|"
    r"подписывай|реклам|продам|звони|телефон|скидк|ссылк|https?://|www\.|@|18\+"
)
_IMAGE = re.compile(r"(?:https:)?//i\.imgflip\.com/([a-z0-9]{2,12})\.jpg")
_MAX_PAGE = 256 * 1024
_MAX_PHOTO = 2 * 1024 * 1024
_BUDGET = 12.0


def _matches(model: str, alt: str) -> bool:
    # The title and tags alone do not describe the text printed on the image.
    text = alt.casefold()
    if not text.endswith(" | made w/ imgflip meme maker") or _EXCLUDE.search(text):
        return False
    title, sep, body = text.partition(" | image tagged in ")[0].partition(" | ")
    if not sep or re.search(r"[\d@#/]", title + body) or not _TOPIC[model].search(body):
        return False
    words = _TOPIC[model].sub(" ", body)
    return bool(re.fullmatch(r"""[а-яё\s,.:;!?…«»"'()\-–—]+""", words)
                and len(re.findall(r"[а-яё]{2,}", words)) >= 3)


class _Cards(HTMLParser):
    def __init__(self, model):
        super().__init__()
        self.model = model
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag != "img":
            return
        values = dict(attrs)
        if values.get("class") != "base-img" or "data-nsfw" in values:
            return
        match = _IMAGE.fullmatch(values.get("src") or "")
        if match and _matches(self.model, values.get("alt") or ""):
            # Never follow a link supplied by a page. Only the image id is variable.
            self.urls.append(f"https://i.imgflip.com/{match[1]}.jpg")


def _read(client, url, mime, limit, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        client.cookies.clear()
        with client.stream("GET", url, headers={"Accept": mime}, timeout=min(3.0, remaining)) as response:
            headers = response.headers
            if (response.status_code != 200
                    or headers.get("content-type", "").partition(";")[0].strip().lower() != mime
                    or headers.get("content-encoding", "identity").lower() != "identity"):
                return None
            size = headers.get("content-length")
            if size is not None and (not size.isdecimal() or int(size) > limit):
                return None
            data = bytearray()
            for block in response.iter_bytes():
                if len(data) + len(block) > limit or time.monotonic() >= deadline:
                    return None
                data.extend(block)
            if size is None or len(data) == int(size):
                return bytes(data)
    except (httpx.HTTPError, OSError, ValueError):
        pass
    return None


def _valid_jpeg(data: bytes) -> bool:
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        return False
    try:
        with Image.open(BytesIO(data), formats=["JPEG"]) as image:
            if (image.width * image.height > 6_000_000 or min(image.size) < 120
                    or max(image.size) > 5 * min(image.size) or image.info.get("exif")):
                return False
            image.load()
        return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def ready(model: str, seen: set[str] | None = None) -> Iterator[tuple[str, bytes]]:
    """Best effort, at most five new download attempts per run. No auth, proxies or redirects."""
    if model not in _TAGS:
        return
    deadline = time.monotonic() + _BUDGET
    attempted = set()
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, headers={
            "User-Agent": "FargoVPN-MemeReader/1.0", "Accept-Encoding": "identity",
        }) as client:
            for tag in _TAGS[model]:
                page = _read(client, "https://imgflip.com/tag/" + tag, "text/html", _MAX_PAGE, deadline)
                if not page:
                    continue
                cards = _Cards(model)
                cards.feed(page.decode("utf-8"))
                cards.close()
                for url in cards.urls:
                    if url in attempted or (seen and url in seen):
                        continue
                    attempted.add(url)
                    data = _read(client, url, "image/jpeg", _MAX_PHOTO, deadline)
                    if data and _valid_jpeg(data):
                        yield url, data
                    if len(attempted) >= 5 or time.monotonic() >= deadline:
                        return
    except (httpx.HTTPError, OSError, ValueError, AssertionError, RecursionError):
        return
