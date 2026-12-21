"""Offline examples exercising the optional receipt path, never real transactions."""
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest


@pytest.fixture
def ocr(monkeypatch):
    app = Path(__file__).resolve().parents[1] / "app"
    monkeypatch.syspath_prepend(str(app))
    spec = importlib.util.spec_from_file_location("receipt_relaxed_test", app / "services/receipt_ocr.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, "db", types.ModuleType("db"))
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "perceptual_hash", lambda _: "")
    return module


WHEN = datetime(2026, 1, 2, 10, 30)
WHO = "Тест В."
PHONE = "+79000000011"
RUB = "Сумма перевода\n250.00 р"
PAYEE = "ФИО получателя перевода\nТест Примерович В."
TEL = "Номер телефона получателя\n+7 900 000-00-11"
MASKED = ("Сформирована\n02.01.2026 10:00 МСК\nСумма перевода Получатель\n"
          "250 RUR Вал*****в Т. П.\nНомер телефона получателя\n900***0011\n"
          "Дата и время перевода\n02.01.2026 10:00:15 МСК")
BASIC = f"{PAYEE}\n{TEL}\n{RUB}\nСохранить или отправить"


def read(ocr, text, **kwargs):
    opts = dict(receiver=WHO, phone=PHONE, minimum_amount=250,
                allow_missing_status=True, now=WHEN, ocr_text=text)
    opts.update(kwargs)
    return ocr.analyze_receipt(b"synthetic", **opts)


@pytest.mark.parametrize("text,proof", [
    (BASIC, "name"), (f"{PAYEE}\n{RUB}", "name"), (f"{TEL}\n{RUB}", "phone"),
    ("Квитанция\nТест В.\n-300 ₽", "name"), (MASKED, "masked"),
])
def test_evidence_without_false_status(ocr, text, proof):
    result = read(ocr, text)
    assert result.passed and not result.status_match and result.amount_match
    assert result.missing_status_basis == proof
    assert json.loads(result.details_json())["missing_status_basis"] == proof
    assert "мягкая проверка" in result.compact_summary()
    assert not read(ocr, text, allow_missing_status=False).passed


@pytest.mark.parametrize("tail", [
    "Платёж отменён", "Операция в работе", "Отправить", "К оплате", "В обработке",
    "Будет исполнен завтра", "Статус неизвестен", "Не исполнен", "Нужен код из СМС",
    "Телефон получателя +79000000012 СБП", "Ф.И.О. получателя перевода\nДругой Н.",
    "Сумма перевода 210 ₽", "Итого 110 ₽", "Сумма перевода 250 USD",
    "Номер операции 11111\nНомер операции 22222",
])
def test_negative_signals_always_win(ocr, tail):
    assert not read(ocr, BASIC + "\n" + tail, check_status=False).passed


@pytest.mark.parametrize("other", [
    "Отправитель\nТелефон " + PHONE, "Контакты поддержки\nТелефон " + PHONE,
    "Номер операции\n" + PHONE, "Комментарий\n" + WHO, "Телефон получателя ***0011",
    "Телефон отправителя " + PHONE, "Получатель Тест", "Получатель Теск В.",
])
def test_weak_evidence(ocr, other):
    assert not read(ocr, other + "\n" + RUB).passed


@pytest.mark.parametrize("old,new", [
    ("900***0011", "901***0011"), ("900***0011", "900***0012"), ("900***", "***"),
    ("Вал", "Бал"), ("Т. П.", "Д. П."), ("250 RUR", "240 RUR"),
    ("10:00 МСК", "10:00:02 МСК"), ("02.01", "30.12"),
    ("Номер телефона получателя", "Номер телефона отправителя"),
])
def test_masked_mismatch(ocr, old, new):
    assert not read(ocr, MASKED.replace(old, new)).passed


def test_masked_controls(ocr):
    assert not read(ocr, MASKED, allow_masked_phone=False).passed
    assert not read(ocr, MASKED, now=datetime(2026, 1, 3, 10, 5), max_age_hours=72).passed
    assert not read(ocr, MASKED, max_age_hours=1, now=datetime(2026, 1, 2, 12)).passed
    assert not read(ocr, MASKED + "\nТелефон получателя +79000000012").passed
    assert not read(ocr, MASKED + "\nКомиссия 20 ₽", minimum_amount=270).passed


def test_masked_requires_two_complete_scans(ocr, monkeypatch):
    sparse = MASKED.replace("перевода Получатель", "перевода\nПолучатель").replace("RUR ", "RUR\n")
    readings = {6: MASKED, 11: sparse}
    monkeypatch.setattr(ocr, "_prepare_image", lambda _: (11, 6))
    monkeypatch.setattr(ocr, "_read_light_text", lambda *_: "")
    module = types.SimpleNamespace(image_to_string=lambda tag, **kw: readings[tag])
    monkeypatch.setitem(sys.modules, "pytesseract", module)
    assert read(ocr, None).passed
    for other in ("", sparse.replace("10:00:15", "10:00:35"), sparse.replace("Т. П.", "И. П."),
                  sparse.replace("Вал", "Бал"), sparse.replace("250", "300")):
        readings[11] = other
        assert not read(ocr, None).passed


def test_forced_duplicate_filter(ocr, monkeypatch):
    monkeypatch.setattr(ocr, "save_analysis", lambda db, key, decision: decision)
    result = ocr.analyze_payment_receipt(
        "", 1, b"synthetic", receiver=WHO, phone=PHONE, ocr_text=BASIC,
        allow_missing_status=True, check_duplicate=False,
    )
    assert result.passed and result.check_duplicate


def test_strict_success_unchanged(ocr):
    result = read(ocr, PAYEE + "\n" + RUB + "\nСтатус Успешно")
    assert result.passed and result.status_match and not result.missing_status_basis
    assert not read(ocr, BASIC, check_date=True).passed
    assert not read(ocr, BASIC, minimum_amount=300, check_amount=False).passed
