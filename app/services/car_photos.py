"""Read unchanged, reviewed 960 px Wikimedia Commons JPEG thumbnails (CC0 1.0).

The first file per model ships in app/static/cars for offline use.
https://commons.wikimedia.org/wiki/File:Moscow,_VW_Polo_sedan,_2022-05-11.jpg
https://commons.wikimedia.org/wiki/File:Moscow,_Audi_A4,_VW_Polo_Sedan,_Oct_2025_01.jpg
https://commons.wikimedia.org/wiki/File:Moscow,_Skoda_Rapid_bright-blue,_Nov_2026_01.jpg
https://commons.wikimedia.org/wiki/File:2017_Skoda_Rapid_green_front.jpg
https://commons.wikimedia.org/wiki/File:2017_Skoda_Rapid_Monte_Carlo_white_front.jpg
https://commons.wikimedia.org/wiki/File:2019_Skoda_Rapid_Hockey_Edition_blue_front.jpg
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import threading
import time

import httpx

_CACHE = Path("/var/lib/vpn-service/car-memes/photos")
_BUNDLED = Path(__file__).resolve().parents[1] / "static" / "cars"
_LIMIT = 800_000
_HOST = "https://thumb.wikimedia.org/wikipedia/commons/thumb/"
# Pin the bytes as well as the URL. A replacement upload must be reviewed again.
_SOURCES = {
    "polo": (
        ("6/6f/Moscow%2C_VW_Polo_sedan%2C_2022-05-11.jpg/960px-Moscow%2C_VW_Polo_sedan%2C_2022-05-11.jpg",
         "6b86468a85cf13826ed73a713d12f247b385b81d862a14f0182cfa3b6e58bd87"),
        ("a/a9/Moscow%2C_Audi_A4%2C_VW_Polo_Sedan%2C_Oct_2025_01.jpg/960px-Moscow%2C_Audi_A4%2C_VW_Polo_Sedan%2C_Oct_2025_01.jpg",
         "5e8dc4988af435e8557f9f7575fc4894254bcbdf59e9d3d8ddbe569df65f5ede"),
    ),
    "rapid": (
        ("0/0e/Moscow%2C_Skoda_Rapid_bright-blue%2C_Nov_2026_01.jpg/960px-Moscow%2C_Skoda_Rapid_bright-blue%2C_Nov_2026_01.jpg",
         "4693470df5cca1fc6933447c9256bf95812c6a049a4cdd3126b4ac6bbadd8f09"),
        ("4/42/2017_Skoda_Rapid_green_front.jpg/960px-2017_Skoda_Rapid_green_front.jpg",
         "f40a03bd11553cc47d86148c23923d92e7587b32e5aedd76de779eb9b914cc59"),
        ("2/26/2017_Skoda_Rapid_Monte_Carlo_white_front.jpg/960px-2017_Skoda_Rapid_Monte_Carlo_white_front.jpg",
         "c5a20a4ec1d8eb95fc021ab86d89e922b1ce7c9e2000a48d9e50f880b0d6b720"),
        ("5/5e/2019_Skoda_Rapid_Hockey_Edition_blue_front.jpg/960px-2019_Skoda_Rapid_Hockey_Edition_blue_front.jpg",
         "5031fa0b3baf45d0e6234b96666be68acc25537157ad57f98dedb6f43ff307e7"),
    ),
}
_LOCKS = {digest: threading.Lock() for rows in _SOURCES.values() for _, digest in rows}
_RETRY_AT: dict[str, float] = {}


def _verified(data: bytes, digest: str) -> bool:
    return len(data) <= _LIMIT and hashlib.sha256(data).hexdigest() == digest


def _read(path: Path, digest: str) -> bytes | None:
    try:
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as source:
                data = source.read(_LIMIT + 1)
            if _verified(data, digest):
                return data
    except OSError:
        pass
    return None


def _fetch(path: str, digest: str) -> bytes | None:
    deadline = time.monotonic() + 6
    headers = {"User-Agent": "FargoVPNCarPhotos/1.0", "Accept-Encoding": "identity"}
    with httpx.stream("GET", _HOST + path, headers=headers, trust_env=False,
                      follow_redirects=False, timeout=httpx.Timeout(3, connect=2)) as response:
        if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0] != "image/jpeg":
            return None
        if int(response.headers.get("content-length", "0")) > _LIMIT:
            return None
        data = bytearray()
        for block in response.iter_raw():
            if len(data) + len(block) > _LIMIT or time.monotonic() >= deadline:
                return None
            data.extend(block)
        return bytes(data) if _verified(data, digest) else None


def _publish(target: Path, data: bytes) -> None:
    _CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _CACHE.is_symlink():
        return
    with tempfile.NamedTemporaryFile(dir=_CACHE, delete=False) as handle:
        scratch = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            os.replace(scratch, target)
        finally:
            scratch.unlink(missing_ok=True)


def photo(model: str, index: int) -> bytes:
    """Return a reviewed photo by circular index, falling back to the bundled file."""
    if model not in _SOURCES or type(index) is not int:
        raise ValueError("Неизвестная модель или неверный номер фотографии")
    options = _SOURCES[model]
    path, digest = options[index % len(options)]
    default = options[0][1]
    if digest != default:
        target = _CACHE / (digest + ".jpg")
        with _LOCKS[digest]:
            cached = _read(target, digest)
            if cached:
                return cached
            if time.monotonic() >= _RETRY_AT.get(digest, 0):
                _RETRY_AT[digest] = time.monotonic() + 300
                try:
                    data = _fetch(path, digest)
                except (httpx.HTTPError, OSError, ValueError):
                    data = None
                if data:
                    try:
                        _publish(target, data)
                    except OSError:
                        pass
                    return data
    bundled = _read(_BUNDLED / (model + ".jpg"), default)
    if not bundled:
        raise FileNotFoundError("Не удалось прочитать встроенную фотографию автомобиля")
    return bundled
