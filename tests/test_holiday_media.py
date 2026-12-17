"""Network-free Telegram media delivery tests for actual packaged scenes."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import holiday_media as media


def show(monkeypatch, n, *, no_photo=False, no_caption=False, no_upload=False):
    pause = AsyncMock()
    monkeypatch.setattr(media, "asyncio", SimpleNamespace(sleep=pause))
    sent = SimpleNamespace(edit_media=AsyncMock(), edit_caption=AsyncMock())
    message = SimpleNamespace(answer_animation=AsyncMock(return_value=sent))
    if no_upload:
        message.answer_animation.side_effect = TimeoutError()
    if no_photo:
        sent.edit_media.side_effect = TimeoutError()
    if no_caption:
        sent.edit_caption.side_effect = TimeoutError()
    markup = object()
    success = asyncio.run(media.show_spin(message, 4, n, "<b>готово</b>", markup))
    if message.answer_animation.await_count and not no_upload:
        pause.assert_awaited_once_with(3.0)
    else:
        pause.assert_not_awaited()
    return success, message, sent, markup


@pytest.mark.parametrize("n", range(1, 10))
def test_spin_matches_the_draw(monkeypatch, n):
    ok, msg, sent, keys = show(monkeypatch, n)
    assert ok
    args = msg.answer_animation.await_args.kwargs
    assert args["animation"].path.name == f"spin-{n}.mp4"
    assert args["animation"].path.read_bytes()[4:8] == b"ftyp"
    assert "4" in args["caption"]
    frame = sent.edit_media.await_args.kwargs
    assert frame["reply_markup"] is keys
    assert frame["media"].media.path.name == f"result-{n}.jpg"
    assert frame["media"].media.path.read_bytes().startswith(b"\xff\xd8")
    assert frame["media"].caption == "<b>готово</b>"
    sent.edit_caption.assert_not_called()


def test_fallback_to_caption_or_text(monkeypatch):
    ok, _, sent, keys = show(monkeypatch, 4, no_photo=True)
    assert ok
    sent.edit_caption.assert_awaited_once_with(caption="<b>готово</b>", parse_mode="HTML", reply_markup=keys)
    assert not show(monkeypatch, 4, no_upload=True)[0]
    assert not show(monkeypatch, 4, no_photo=True, no_caption=True)[0]
    assert not show(monkeypatch, 10)[0]
