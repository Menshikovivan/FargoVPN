"""Synthetic Imgflip cards. No network, client records or saved images."""
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from services import car_sources as sources


POLO = "Когда у тебя Фольксваген Поло; Друзья сразу просят подвезти"
RAPID = "Когда купил Škoda Rapid; Багажник больше моей кухни"
CDN = "https://i.imgflip.com/"


def card(key="abcde", text=POLO, src=None):
    return (f'<img class="base-img" src="{src or "//i.imgflip.com/" + key + ".jpg"}" '
            f'alt="Мем | {text} | image tagged in funny,cars | made w/ Imgflip meme maker"/>')


def jpeg():
    buffer = BytesIO()
    Image.new("RGB", (240, 180)).save(buffer, "JPEG")
    return buffer.getvalue()


def fake(monkeypatch, handler):
    requests = []
    real = httpx.Client

    def respond(request):
        requests.append(str(request.url))
        assert request.method == "GET" and request.url.scheme == "https"
        assert not {"authorization", "cookie"} & set(request.headers)
        if request.url.host == "imgflip.com":
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8",
                                                "Set-Cookie": "opt=1; Domain=imgflip.com"},
                                  text=handler[0])
        assert request.url.host == "i.imgflip.com"
        return handler[1]()

    def factory(**options):
        assert options["trust_env"] is options["follow_redirects"] is False
        return real(transport=httpx.MockTransport(respond), **options)

    monkeypatch.setattr(sources.httpx, "Client", factory)
    return requests


@pytest.mark.parametrize("model,caption", [
    ("polo", POLO), ("rapid", RAPID), ("rapid", "У моей Шкоды Рапид; Багажник как новый дом"),
    ("polo", "Мне нужен только VW Polo; А влезло всё с дачи"),
])
def test_exact_russian_captions_only(monkeypatch, model, caption):
    data = jpeg()
    page = card(text=caption) + card(text=caption) + card("already", caption)
    calls = fake(monkeypatch, (page, lambda: httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=data)))
    seen = {CDN + "already.jpg"}
    assert list(sources.ready(model, seen)) == [(CDN + "abcde.jpg", data)]
    assert [url for url in calls if url.startswith(CDN)] == [CDN + "abcde.jpg"]
    assert seen == {CDN + "already.jpg"}


def test_reject_unsafe_unrelated_and_untrusted_urls_before_fetch(monkeypatch):
    page = "".join(card(text=t) for t in (
        "Водное поло в бассейне", "Volkswagen Golf; Шкода рапид", "Играю в поло после работы",
        "VW Polo; Best car ever", POLO + " enjoy", "У меня фольксваген полотно без пробега",
        POLO + " @user", POLO + " 18+", POLO + " политика", POLO + " секс",
        POLO + " А123ВС", POLO + " https://example.invalid", "VW Polo",
    ))
    page += card().replace("base-img", "base-img nsfw") + card().replace("meme maker", "GIF maker")
    page += card(text="Посмотрите на это").replace("funny,cars", "volkswagen polo")
    page += "".join(card(src=url) for url in (
        "http://i.imgflip.com/abcd.jpg", "//i.imgflip.com.evil.invalid/abc.jpg", "//i.imgflip.com@evil.invalid/a.jpg",
        "//127.0.0.1/a.jpg", "//i.imgflip.com/../abc.jpg", CDN + "abcd.jpg?q", CDN + "abc.gif",
    ))
    calls = fake(monkeypatch, (page, lambda: pytest.fail("unexpected image fetch")))
    assert not list(sources.ready("arbitrary"))
    assert not calls
    assert not list(sources.ready("polo"))
    assert calls and all(u.startswith("https://imgflip.com/tag/") for u in calls)


@pytest.mark.parametrize("response", [
    lambda: httpx.Response(302, headers={"Location": "https://example.invalid/image.jpg"}),
    lambda: httpx.Response(200, headers={"Content-Type": "text/html"}, content=jpeg()),
    lambda: httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=b"\xff\xd8\xfftest\xff\xd9"),
    lambda: httpx.Response(200, headers={"Content-Type": "image/jpeg", "Content-Length": "999999999"}, content=jpeg()),
    lambda: httpx.Response(200, headers={"Content-Type": "image/jpeg"}, stream=httpx.ByteStream(b"x"*4097)),
])
def test_no_redirect_wrong_mime_oversize_or_bad_jpeg(monkeypatch, response):
    monkeypatch.setattr(sources, "_MAX_PHOTO", 4096)
    calls = fake(monkeypatch, (card(), response))
    assert not list(sources.ready("polo"))
    assert [u for u in calls if not u.startswith("https://imgflip.com/")] == [CDN + "abcde.jpg"]


def test_five_attempts_and_time_budget(monkeypatch):
    def timeout():
        raise httpx.ReadTimeout("offline")

    calls = fake(monkeypatch, ("".join(card(f"id{i}") for i in range(10)), timeout))
    assert not list(sources.ready("polo"))
    assert len([u for u in calls if u.startswith(CDN)]) == 5
    calls.clear()
    timestamps = iter([0.0])
    monkeypatch.setattr(sources, "time", SimpleNamespace(monotonic=lambda: next(timestamps, 30.0)))
    assert not list(sources.ready("polo"))
    assert not calls
