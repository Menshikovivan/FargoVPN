"""Use real image decoders with synthetic receipts and an offline OCR stub."""
import importlib.util
import io
from pathlib import Path
import sys
import types
from unittest.mock import Mock

from PIL import Image, UnidentifiedImageError
import pytest


FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
NAME = "Тестов Иван"
RECEIPT = f"Получатель {NAME}\nСумма перевода 200 ₽\nСтатус Выполнено"


@pytest.fixture
def ocr(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "app/services/receipt_ocr.py"
    spec = importlib.util.spec_from_file_location("receipt_formats_547", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, "db", types.ModuleType("db"))
    spec.loader.exec_module(module)
    # Restore the global Pillow limit changed by _prepare_image after each case.
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", Image.MAX_IMAGE_PIXELS)
    read = Mock(side_effect=["", "", RECEIPT])
    monkeypatch.setitem(sys.modules, "pytesseract", types.SimpleNamespace(image_to_string=read))
    return module, read


@pytest.mark.parametrize("fmt", FORMATS)
def test_receipt_formats_support_hash_and_all_ocr_passes(ocr, fmt):
    module, read = ocr
    data = io.BytesIO()
    image = Image.new("RGB", (32, 24), "black")
    image.paste("white", (0, 0, 16, 24))
    image.save(data, format=fmt)

    result = module.analyze_receipt(data.getvalue(), NAME, "", minimum_amount=200)

    assert len(result.perceptual_hash) == 16
    assert read.call_count == 3
    assert result.passed and result.amount == 200


@pytest.mark.parametrize("content", [
    b"P6\n2 1\n255\n\xff\xff\xff\x00\x00\x00",  # Valid PPM, readable by unrestricted Pillow.
    b"%PDF-1.7\n%%EOF",
    b"<svg></svg>",
], ids=["ppm", "pdf", "svg"])
def test_unsupported_content_never_reaches_ocr(ocr, monkeypatch, content):
    module, read = ocr
    opened = Mock(wraps=Image.open)
    monkeypatch.setattr(Image, "open", opened)

    result = module.analyze_receipt(content, NAME, "")
    assert not result.passed and result.status == "error"
    assert result.perceptual_hash == "" and result.amount is None
    # The normal failure stops before the extra pass. Check that entry point too.
    with pytest.raises(UnidentifiedImageError):
        module._read_light_text(content, "rus+eng", 5)
    read.assert_not_called()
    assert opened.call_count == 3
    for call in opened.call_args_list:
        assert set(call.kwargs["formats"]) == set(FORMATS)
