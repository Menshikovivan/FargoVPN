"""Compose Russian car memes at run time, with no external text or image generation service."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import io
import os

from PIL import Image, ImageDraw, ImageFont, ImageOps

from services.car_jokes import JOKES
from services.car_photos import photo


@lru_cache(maxsize=60)
def _font(kind, size):
    linux = ("DejaVuSerif.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf", "DejaVuSerif-Bold.ttf")
    windows = ("times.ttf", "impact.ttf", "arial.ttf", "timesbd.ttf")
    for filename in ((windows if os.name == "nt" else linux)[kind], "DejaVuSans-Bold.ttf",
                     "LiberationSans-Bold.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(filename, size)
        except OSError:
            pass
    raise RuntimeError("Нужен шрифт с кириллицей")


def _line(draw, text, kind, size, cy, width, *, edge=False, rows=2):
    # Centre by ink extents, so capitals, descenders and Cyrillic accents all stay in bounds.
    words = text.split()
    choices = [text]
    if len(words) >= 3 and rows == 2:
        choices.append(min((" ".join(words[:i]) + "\n" + " ".join(words[i:])
                            for i in range(1, len(words))), key=lambda s: max(map(len, s.splitlines()))))
    for px in range(size, 14, -2):
        for phrase in choices:
            font = _font(kind, px)
            st = max(2, px // 18) if edge else 0
            args = dict(font=font, align="center", spacing=2, stroke_width=st)
            x, y, r, b = draw.multiline_textbbox((0, 0), phrase, **args)
            if r-x <= width and b-y <= (112 if rows == 2 else size+4):
                draw.multiline_text(((960-r-x)/2, cy-(b+y)/2), phrase, fill="white",
                                    stroke_fill="black", **args)
                return
    raise ValueError("Шутка не помещается на карточке")


def render(photo_bytes, joke, style):
    top, bottom = joke.split("|")
    with Image.open(io.BytesIO(photo_bytes), formats=("JPEG",)) as original:
        car = original.convert("RGB")
    if style == 0:
        canvas = Image.new("RGB", (960, 744), "black")
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((57, 34, 902, 551), outline="white", width=3)
        canvas.paste(ImageOps.fit(car, (832, 504)), (64, 41))
        _line(draw, top, 0, 72, 616, 908, rows=1)
        _line(draw, bottom, 2, 39, 688, 900, rows=1)
    elif style == 1:
        canvas = Image.new("RGB", (960, 780), "#202d3b")
        draw = ImageDraw.Draw(canvas)
        canvas.paste(ImageOps.fit(car, (960, 550)), (0, 146))
        _line(draw, top, 2, 55, 74, 896)
        _line(draw, bottom, 1, 44, 738, 912, rows=1)
    else:
        canvas = ImageOps.fit(car, (960, 678))
        draw = ImageDraw.Draw(canvas)
        for text, y in ((top, 75), (bottom, 603)):
            _line(draw, text.upper() if style == 2 else text, 1 if style == 2 else 3,
                  86, y, 914, edge=True)
    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=86)
    return out.getvalue()


def create(model, known, seq):
    for line in JOKES[model]:
        key = hashlib.sha256(" ".join(line.lower().split()).encode()).hexdigest()
        if key not in known:
            turn = seq // 2
            # Consecutive requests usually alternate cars. Do not select only even photo indices.
            image = photo(model, turn)
            try:
                return key, render(image, line, (turn + turn // 4 + (model == "rapid") * 2) % 4)
            except ValueError:
                continue
    return None
