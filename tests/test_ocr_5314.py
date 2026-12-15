"""Synthetic, offline regression cases for receipt field selection."""
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def ocr(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "app/services/receipt_ocr.py"
    spec = importlib.util.spec_from_file_location("receipt_ocr_5314", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, "db", types.ModuleType("db"))
    spec.loader.exec_module(module)
    return module


NAME = "Тестов Иван"
PAYEE = "Получатель " + NAME
GOOD = PAYEE + "\nСумма перевода 200 ₽"


def analyze(ocr, text, minimum=200, **options):
    return ocr.analyze_receipt(b"synthetic", NAME, "", minimum_amount=minimum, ocr_text=text, **options)


@pytest.mark.parametrize("status", [
    "В обработке", "Перевод отклонён", "Операция отклонена", "Отменено",
    "Ожидает подтверждения", "Не выполнено", "Перевод не выполнен", "Ошибка перевода",
    "В обработке\nВыполнено", "На проверке", "Статус: pending",
])
def test_unsettled_payment(ocr, status):
    result = analyze(ocr, GOOD + "\n" + status)
    assert result.status == "manual" and result.explicit_failure and not result.passed


@pytest.mark.parametrize("parties,valid", [
    ("Отправитель Тестов Иван\nПолучатель Петров Андрей", False),
    ("Получатель Петров Андрей Отправитель Тестов Иван", False),
    ("Отправитель Тестов Иван", False),
    ("Отправитель Тестов Иван\nПолучатель Тестов Андрей", False),
    ("Отправитель Тестов Иван\nПолучатель\nПетров Андрей", False),
    ("Отправитель Петров Андрей\nПолучатель:\nИван Тестов", True),
    ("Кому: Тестов И.\nОт кого: Петров Андрей", True),
    ("ФИО получателя: Иван Т.", True),
    ("Получатель Тестов Иван\nПолучатель Петров Андрей", False),
    ("Тестов Иван", True),
])
def test_receiver_role(ocr, parties, valid):
    result = analyze(ocr, parties + "\nСумма перевода 200 ₽\nВыполнено")
    assert result.passed is valid and result.name_match is valid


@pytest.mark.parametrize("money,expected,minimum", [
    ("Сумма перевода 190 ₽\nКомиссия 10 ₽\nИтого 200 ₽", 190, 200),
    ("Сумма перевода 190 ₽ Комиссия 10 ₽ Итого 200 ₽", 190, 200),
    ("Итого 200 ₽\nСумма перевода 190 ₽", 190, 200),
    ("Сумма перевода 200 ₽\nКомиссия 10 ₽\nИтого 210 ₽", 200, 200),
    ("Сумма перевода 1200", None, 1200),
    ("Сумма перевода 1200,50 руб.", 1200.50, 1200),
    ("Сумма перевода\n1\u202f200,00 ₽", 1200, 1200),
    ("Сумма перевода 1199,99", None, 1200),
    ("-200 P", 200, 200),
    ("Итого: 200 ₽", 200, 200),
    ("Сумма перевода 190 ₽\nСумма перевода 200 ₽", None, 200),
    ("190 ₽\n200 ₽", None, 200),
    ("Итого 200 ₽\nКомиссия 10 ₽", None, 200),
    ("Комиссия\n10 ₽\nИтого 200 ₽", None, 200),
    ("Комиссия\n0 ₽\nИтого 200 ₽", 200, 200),
    ("Сумма перевода\n190 ₽\nКомиссия\n10 ₽\nИтого\n200 ₽", 190, 200),
    ("Сумма перевода 200 ₽\nИтого 150 ₽", None, 200),
    ("Сумма перевода 200 ₽\n190 ₽", None, 200),
    ("Сумма перевода 200 ₽\nСумма перевода 200,00 ₽", 200, 200),
    ("Комиссия 200 ₽", None, 200),
    ("Комиссия\n200 ₽", None, 200),
    ("Баланс 300 ₽\n−200 ₽", 200, 200),
    ("−150 P\nБаланс 1500 ₽", 150, 150),
    ("Перевод 12.12.2026", None, 200),
    ("Сумма перевода 12.12.2026", None, 200),
])
def test_transfer_amount(ocr, money, expected, minimum):
    result = analyze(ocr, PAYEE + "\n" + money + "\nВыполнено", minimum)
    assert result.amount == expected
    assert result.passed == (expected is not None and expected >= minimum)


def test_filters_are_respected(ocr):
    assert analyze(ocr, GOOD + "\nВ обработке", check_status=False).passed
    assert analyze(ocr, "Получатель Петров Андрей\n200 ₽\nВыполнено", check_name=False).passed
    assert analyze(ocr, GOOD + "\nВыполнено", aliases="Другой Псевдоним").passed
    assert analyze(ocr, "Получатель Иванов Пётр\n200 ₽\nВыполнено", aliases="Пётр Иванов").passed


@pytest.mark.parametrize("primary", [
    "Сумма перевода 190 ₽\nКомиссия 10 ₽\nИтого 200 ₽",
    "Перевод отклонён", "В обработке", "Получатель Петров Андрей\n200 ₽",
    "Сумма перевода 190 ₽\nСумма перевода 200 ₽",
    "190 ₽\n200 ₽",
])
def test_alternate_ocr_cannot_override_conflicts(ocr, monkeypatch, primary):
    monkeypatch.setattr(ocr, "recognize_text", Mock(return_value=primary))
    monkeypatch.setattr(ocr, "_read_light_text", Mock(return_value=GOOD))
    assert analyze(ocr, None).status == "manual"


@pytest.mark.parametrize("money", ["USD 300", "$300", "\nUSD 300", "300 USD", "300", "300 XYZ", "300 ₽ / 300 USD"])
def test_total_cannot_supply_missing_currency(ocr, money):
    text = f"{PAYEE}\nСумма перевода: {money}\nИтого 300 ₽\nСтатус Выполнено"
    result = analyze(ocr, text)
    assert not result.passed and result.amount is None
