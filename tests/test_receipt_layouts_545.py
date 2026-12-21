"""Synthetic bank receipts. No customer data, network requests or real OCR."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest


@pytest.fixture
def ocr(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "app/services/receipt_ocr.py"
    spec = importlib.util.spec_from_file_location("receipt_layouts_545", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, "db", types.ModuleType("db"))
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_prepare_image", lambda _: ("source", "gray"))
    monkeypatch.setattr(module, "_read_light_text", lambda *_: "")
    return module


NAME = "Тест Тестович Т."
OTHER = "Другой Валерьевич И."
PAYEE = f"Получатель {NAME}"
DENSE = f"Итого 1.0.0, р\nСтатус Успешно\nСумма 200 р\n{PAYEE}"
SPARSE = f"Итого\n200 р\nУспешно\nСтатус\nСумма\n200 р\nПолучатель\n{NAME}"


def scan(ocr, monkeypatch, dense, sparse, **options):
    def read(image, *, lang, config, timeout):
        assert config.endswith("6" if image == "gray" else "11")
        return dense if image == "gray" else sparse
    monkeypatch.setitem(sys.modules, "pytesseract", types.SimpleNamespace(image_to_string=read))
    return ocr.analyze_receipt(b"synthetic", NAME, options.pop("phone", ""), minimum_amount=200, **options)


@pytest.mark.parametrize("heading", ["ФИО получателя перевода", "Ф.И.О. получателя перевода:"])
def test_name_below_transfer_heading(ocr, heading):
    text = f"{heading}\n{NAME}\nФИО отправителя перевода\n{OTHER}\nСумма 200 ₽\nСтатус Успешно"
    result = ocr.analyze_receipt(b"synthetic", NAME, "", minimum_amount=200, ocr_text=text)
    assert result.name_match and result.passed


@pytest.mark.parametrize("value", [OTHER, "", "Банк получателя", "Отправитель", "Сумма 200 ₽"])
def test_sender_never_substitutes_for_transfer_recipient(ocr, value):
    text = f"ФИО получателя перевода\n{value}\nФИО отправителя перевода\n{NAME}"
    assert not ocr.match_receiver_name(text, NAME)[0]


@pytest.mark.parametrize("sparse", [SPARSE, SPARSE.replace("Успешно\nСтатус", "Статус\nУспешно")])
def test_distinct_ocr_passes_confirm_same_transfer(ocr, monkeypatch, sparse):
    result = scan(ocr, monkeypatch, DENSE, sparse)
    assert result.passed and result.amount == 200 and result.name_match
    assert "✓ Успешный статус" in result.compact_summary()
    # Do not silently change the fingerprint or audit text of an old image.
    legacy = "\n".join(dict.fromkeys((DENSE + "\n" + sparse).splitlines()))
    assert result.text == legacy
    assert result.text_sha256 == hashlib.sha256(ocr._normalize_space(legacy).encode()).hexdigest()


@pytest.mark.parametrize("dense,sparse", [
    (DENSE, ""), (DENSE, DENSE),
    (DENSE.replace("Статус Успешно", "Статус"), SPARSE),
    (DENSE.replace("Статус Успешно", "Статус Неизвестен"), SPARSE),
    (DENSE, SPARSE.replace("Статус\n", "Статус\nНеясно\n")),
    (DENSE + "\nУспешно", SPARSE), (DENSE, SPARSE + "\nВ обработке"),
    (DENSE, SPARSE + "\nОтменён"), (DENSE.replace("200 р", "100 р"), SPARSE),
    (DENSE.replace("1.0.0, р", "100 р"), SPARSE),
    (DENSE, SPARSE.replace("200 р", "300 р")),
    (DENSE, SPARSE.replace("200 р", "100 р", 1)),
    (DENSE, SPARSE.replace("200 р", "200")),
    (DENSE.replace("200 р", "200 USD"), SPARSE),
    (DENSE.replace("1.0.0, р", "1.0.0, USD"), SPARSE),
    (DENSE, SPARSE.replace("200 р", "200 USD")),
    (DENSE, SPARSE.replace(NAME, OTHER)),
    (DENSE.replace(NAME, OTHER), SPARSE),
    (DENSE.replace(PAYEE, ""), SPARSE),
    (DENSE, SPARSE.replace("Итого\n200 р\n", "")),
    (DENSE.replace("Сумма 200 р", ""), SPARSE),
    (DENSE + "\nСумма 199 р", SPARSE),
])
def test_ambiguous_or_conflicting_readings_need_review(ocr, monkeypatch, dense, sparse):
    result = scan(ocr, monkeypatch, dense, sparse)
    assert not result.passed and result.status == "manual"


def test_repeated_status_in_single_text_cannot_mimic_independent_readings(ocr):
    text = f"{PAYEE}\nСумма 200 р\nСтатус Успешно\nСтатус\nУспешно"
    result = ocr.analyze_receipt(b"synthetic", NAME, "", minimum_amount=200, ocr_text=text)
    assert not result.passed


THREE_DENSE = DENSE.replace("Сумма 200 р", "Сумма 200 р\nКомиссия отсутствует")
THREE_SPARSE = SPARSE.replace("200 р", "200. р", 1).replace("Успешно\nСтатус", "Статус\nУспешно")
THREE_PALE = SPARSE.replace("200 р", "200 p")


def test_three_layouts_confirm_dotted_and_damaged_totals(ocr, monkeypatch):
    monkeypatch.setattr(ocr, "_read_light_text", lambda *_: THREE_PALE)
    result = scan(ocr, monkeypatch, THREE_DENSE, THREE_SPARSE)
    assert result.passed and result.amount == 200 and result.name_match
    assert json.loads(result.details_json())["status_match"] is True
    assert "✓ Успешный статус" in result.compact_summary()


@pytest.mark.parametrize("dense,sparse,pale", [
    (THREE_DENSE, THREE_SPARSE, ""),
    (THREE_DENSE, THREE_SPARSE.replace("200.", "100."), THREE_PALE),
    (THREE_DENSE, THREE_SPARSE.replace("200.", "300."), THREE_PALE),
    (THREE_DENSE, THREE_SPARSE, THREE_PALE.replace("200 p", "300 p")),
    (THREE_DENSE, THREE_SPARSE, THREE_PALE.replace("200 p", "200 USD")),
    (THREE_DENSE, THREE_SPARSE, THREE_PALE.replace(NAME, OTHER)),
    (THREE_DENSE, THREE_SPARSE, THREE_PALE + "\nВ обработке"),
    (THREE_DENSE, THREE_SPARSE, THREE_PALE + "\nУспешно"),
    (THREE_DENSE, THREE_SPARSE + "\nСтатус Успешно", THREE_PALE),
    (THREE_DENSE, THREE_SPARSE.replace("Успешно", "Неизвестен"), THREE_PALE),
    (THREE_DENSE, THREE_SPARSE, THREE_PALE.replace("Статус", "Статус Отказано")),
    (THREE_DENSE.replace("200 р", "200 USD"), THREE_SPARSE, THREE_PALE),
])
def test_three_layouts_reject_conflicts(ocr, monkeypatch, dense, sparse, pale):
    monkeypatch.setattr(ocr, "_read_light_text", lambda *_: pale)
    result = scan(ocr, monkeypatch, dense, sparse)
    assert not result.passed and result.status == "manual"


@pytest.mark.parametrize("heading", ["ФИО получателя перевода", "1 ФИО получателя перевода"])
def test_name_comment_is_not_a_recipient(ocr, heading):
    text = f"{heading}\n{OTHER}\nКомментарий {NAME}\nСтатус Успешно\nСумма 200 ₽"
    assert not ocr.match_receiver_name(text, NAME)[0]


@pytest.mark.parametrize("amount_block", [
    "Сумма перевода Получатель\n200 RUR А*****в И. И.",
    "Сумма перевода\nПолучатель\n200 RUR\nА*****в И. И.",
])
def test_masked_recipient_rur_columns(ocr, amount_block):
    text = amount_block + "\nКомментарий " + NAME + "\nСтатус Успешно"
    result = ocr.analyze_receipt(b"synthetic", NAME, "", minimum_amount=200, ocr_text=text)
    assert result.amount == 200 and result.amount_match and not result.name_match and not result.passed
    assert ocr.extract_amount(amount_block.replace("RUR", "USD")) is None
    assert ocr.extract_amount(amount_block.replace("RUR", "")) is None
    assert ocr.extract_amount(amount_block + "\nСумма перевода 300 р") is None
    assert ocr.extract_amount(amount_block + "\nИтого 100 р") is None


@pytest.mark.parametrize("first,second,kwargs", [
    ("Номер операции 1111111", "Номер операции 2222222", {}),
    ("Квитанция №1", "Квитанция №2", {}),
    ("Номер операции 123\nНомер операции 456", "", {}),
    ("Валюта перевода USD", "", {}),
    ("", "USD 200", {}),
    ("", "Результат Не подтвержден", {}),
    ("", "Статус Успешно", {}),
    ("01.01.2026 10:00", "01.01.2026 10:01", {"check_date": True}),
    ("Телефон получателя +70000000001", "Телефон получателя +70000000002", {"check_phone": True, "phone": "+70000000001"}),
])
def test_conflicting_ordered_fields(ocr, monkeypatch, first, second, kwargs):
    from datetime import datetime
    kwargs["now"] = datetime(2026, 1, 1, 12, 0)
    dense = f"Сумма 200 р\n{PAYEE}\nСтатус Успешно\n{first}"
    sparse = f"Сумма 200 р\n{PAYEE}\nСтатус\nУспешно\n{second}"
    result = scan(ocr, monkeypatch, dense, sparse, **kwargs)
    assert not result.passed and result.status == "manual"


def test_original_light_text_fingerprint_and_cancellation(ocr, monkeypatch):
    headings = f"ФИО получателя перевода\n{NAME}\nСумма 200 ₽\nСтатус Успешно"
    pale = f"{PAYEE}\nСумма 200 ₽\nСтатус Успешно"
    monkeypatch.setattr(ocr, "_read_light_text", lambda *_: pale)
    result = scan(ocr, monkeypatch, headings, headings)
    legacy = headings + "\n" + pale
    assert result.text == legacy and result.passed
    assert result.text_sha256 == hashlib.sha256(ocr._normalize_space(legacy).encode()).hexdigest()
    for warning in (pale + "\nОтменено", "Отменено"):
        monkeypatch.setattr(ocr, "_read_light_text", lambda *_: warning)
        assert not scan(ocr, monkeypatch, headings, headings).passed
    assert not scan(ocr, monkeypatch, headings + "\nСтатус Успешно", headings).passed


def test_sender_phone_is_not_a_recipient_conflict(ocr, monkeypatch):
    numbers = "\nТелефон получателя +70000000001\nТелефон отправителя +70000000002"
    result = scan(ocr, monkeypatch, DENSE + numbers, SPARSE + numbers, check_phone=True, phone="+70000000001")
    assert result.passed
