"""Regression cases for white text on coloured bank screenshots."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def ocr(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "app/services/receipt_ocr.py"
    spec = importlib.util.spec_from_file_location("receipt_ocr_under_test", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, "db", types.ModuleType("db"))
    spec.loader.exec_module(module)
    return module


NAME = "Тестовый Получатель"
AMOUNT = "200 ₽"
COMPLETE = NAME + "\n" + AMOUNT + "\nСтатус Выполнено"


@pytest.mark.parametrize("primary,light,expected,retry", [
    ("Получить чек", COMPLETE, True, True),
    (COMPLETE, "", True, False),
    ("Получить чек", AMOUNT, False, True),
    ("Получить чек", NAME, False, True),
    ("Перевод отменен", COMPLETE, False, False),
    ("Получить чек", COMPLETE + "\nОперация отменена", False, True),
    ("100 ₽", COMPLETE, False, False),
    (AMOUNT, NAME + "\n300 ₽", False, True),
    (AMOUNT, COMPLETE, True, True),
])
def test_decision(ocr, monkeypatch, primary, light, expected, retry):
    monkeypatch.setattr(ocr, "recognize_text", Mock(return_value=primary))
    alternate = Mock(return_value=light)
    monkeypatch.setattr(ocr, "_read_light_text", alternate)
    result = ocr.analyze_receipt(b"synthetic", NAME, "", minimum_amount=200)
    assert result.passed is expected
    assert alternate.call_count == int(retry)


def test_blank_first_pass(ocr, monkeypatch):
    monkeypatch.setattr(ocr, "recognize_text", Mock(side_effect=ocr._NoReceiptText()))
    monkeypatch.setattr(ocr, "_read_light_text", Mock(return_value=COMPLETE))
    assert ocr.analyze_receipt(b"synthetic", NAME, "", minimum_amount=200).passed


def test_fallback_error_keeps_manual_review(ocr, monkeypatch):
    monkeypatch.setattr(ocr, "recognize_text", Mock(return_value="Получить чек"))
    monkeypatch.setattr(ocr, "_read_light_text", Mock(side_effect=RuntimeError("timeout")))
    result = ocr.analyze_receipt(b"synthetic", NAME, "", minimum_amount=200)
    assert not result.passed and "не удалось прочитать сумму" in result.reasons
