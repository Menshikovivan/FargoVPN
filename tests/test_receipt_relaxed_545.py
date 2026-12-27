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


# Synthetic two-column slip. The second OCR view reads the minute over two lines.
FEE_DENSE = (
    "Квитанция о переводе\n250 RUR - Вал*****в Т. П.\n"
    "Комиссия Номер телефона получателя\nО RUR 900***0011\n"
    "Дата и время перевода Счёт списания\n02.01.2026 10:15:00 МСК 000000**********0000\n"
    "Номер операции\nAB123456"
)
FEE_SPARSE = (
    "Квитанция\n250 RUR\nВал*****в Т. П.\n"
    "Комиссия\nНомер телефона получателя\n0 RUR\n900***0011\n"
    "Дата и время перевода\n02.01.2026 10:1\n5:00 МСК\nНомер операции\nAB123456"
)


def fee_result(ocr, monkeypatch, dense=FEE_DENSE, sparse=FEE_SPARSE, **options):
    readings = {6: dense, 11: sparse}
    monkeypatch.setattr(ocr, "_prepare_image", lambda _: (11, 6))
    monkeypatch.setattr(ocr, "_read_light_text", lambda *_: "")
    module = types.SimpleNamespace(image_to_string=lambda tag, **kw: readings[tag])
    monkeypatch.setitem(sys.modules, "pytesseract", module)
    return read(ocr, None, **options)


def test_masked_fee_is_separate_and_fingerprint_stays_raw(ocr, monkeypatch):
    result = fee_result(ocr, monkeypatch)
    assert result.passed and result.missing_status_basis == "masked" and result.amount == 250
    assert not result.status_match and result.receipt_datetime.strftime("%H:%M") == "10:15"
    assert result.text == "\n".join(dict.fromkeys((FEE_DENSE + "\n" + FEE_SPARSE).splitlines()))
    assert not read(ocr, FEE_DENSE).passed
    assert not fee_result(ocr, monkeypatch, allow_missing_status=False).passed
    assert not fee_result(ocr, monkeypatch, allow_masked_phone=False).passed
    assert not fee_result(ocr, monkeypatch, minimum_amount=251, check_amount=False).passed
    assert not fee_result(ocr, monkeypatch, now=datetime(2026, 1, 3, 10, 30), max_age_hours=72).passed


@pytest.mark.parametrize("old,new", [
    ("250 RUR", "240 RUR"), ("250 RUR", "250 USD"), ("0 RUR\n900", "1 RUR\n900"),
    ("900***0011", "900***0012"), ("900***0011", "901***0011"),
    ("Вал", "Бал"), ("Т. П.", "Д. П."), ("5:00", "6:00"), ("5:00", "5:10"),
    ("Номер телефона получателя", "Номер телефона отправителя"),
    ("AB123456", "AB123456\nОтменено"), ("AB123456", "AB123456\nВ обработке"),
    ("AB123456", "AB123456\nПолучатель Другой А."),
    ("AB123456", "AB123456\nИтого 100 ₽"), ("AB123456", "AB123456\nСумма 200 RUR"),
    ("AB123456", "AB123456\n250 EUR"),
])
def test_masked_fee_requires_consensus(ocr, monkeypatch, old, new):
    other = FEE_SPARSE.replace(old, new)
    assert other != FEE_SPARSE
    assert not fee_result(ocr, monkeypatch, sparse=other).passed


SPLIT_FEE = (
    "250 RUR\nтекст\n*вТ. П.\n|\n1\nшуме\n|\n0 RUR\n900***0011\n"
    "02.01.2026 10:1\n5:00 МСК\nНомер операции\nAB123456"
)
COLOUR_GRID = (
    "Сформирована\n02.01.2026 10:15 МСК\nКвитанция о переводе\n"
    "Сумма перевода Получатель\n250 КИК Вал*****в Т. П.\n"
    "Комиссия Номер телефона получателя\n0 RUR 900***0011\n"
    "Дата и время перевода Счёт списания\n02.01.2026 10:15:00 МСК 000000**********0000\n"
    "Номер операции\nAB123456"
)


def test_colour_grid_checks_identity_after_split_columns(ocr, monkeypatch):
    dense = FEE_DENSE + "\nОтправить или сохранить"
    monkeypatch.setattr(ocr, "_read_colour_grid", lambda *_: COLOUR_GRID)
    result = fee_result(ocr, monkeypatch, dense, SPLIT_FEE)
    assert result.passed and result.missing_status_basis == "masked" and result.amount == 250
    assert result.receipt_datetime.strftime("%H:%M") == "10:15"
    assert not result.status_match and "КИК" not in result.text
    monkeypatch.setattr(ocr, "save_analysis", lambda db, key, decision: decision)
    assert ocr.analyze_payment_receipt(
        "", 1, b"synthetic", receiver=WHO, phone=PHONE, allow_missing_status=True,
        now=WHEN, check_duplicate=False,
    ).check_duplicate


@pytest.mark.parametrize("old,new", [
    ("КИК", "EUR"), ("КИК", "USD"), ("КИК", "ABC"), ("250", "249"), ("0 RUR", "8 RUR"),
    ("900***", "901***"), ("0011", "0012"), ("Т. П.", "И. П."), ("Вал", "Бал"),
    ("10:15:00", "10:16:00"), ("10:15 МСК", "10:14 МСК"), ("AB123456", "AB123455"),
    ("Квитанция", "Отменено\nКвитанция"), ("Квитанция", "К оплате\nКвитанция"),
    ("Номер телефона получателя", "Номер телефона отправителя"), ("Квитанция", "Отправитель"),
    (COLOUR_GRID, ""),
])
def test_unconfirmed_colour_grid_stays_manual(ocr, monkeypatch, old, new):
    monkeypatch.setattr(ocr, "_read_colour_grid", lambda *_: COLOUR_GRID.replace(old, new))
    assert not fee_result(ocr, monkeypatch, sparse=SPLIT_FEE).passed


@pytest.mark.parametrize("old,new", [
    ("250 RUR", "250 КИК"), ("250 RUR", "250 BYN"), ("250 RUR", "100 RUR"),
    ("0 RUR\n900", "8 RUR\n900"), ("*вТ.", "*вА."), ("0011", "0012"),
    ("5:00", "6:00"), ("AB123456", "AB123456\nВ обработке"),
    ("AB123456", "AB123456\nСумма перевода 50 ₽"), ("AB123456", "AB123456\nПолучатель Другой А."),
])
def test_split_columns_do_not_override_conflicts(ocr, monkeypatch, old, new):
    monkeypatch.setattr(ocr, "_read_colour_grid", lambda *_: COLOUR_GRID)
    assert not fee_result(ocr, monkeypatch, sparse=SPLIT_FEE.replace(old, new)).passed


# Fictitious account details, with balance and debit in different rows.
_DETAIL = (
    "11:01 сеть\n34567-250-р + 12345,67р\nТест В.\n+7 (900) 000-00-11\nПо операции Повторить платеж",
    "11:01\n3456725-0р +\n12 345,67 0\n-250 p\n+7 (900) 000-00-11\nПо операции",
    "11:01\nи абв €\nИконки\n3456725 р\n12 345,67 р\n-250 p\nТест В.\n+7 (900) 000-00-11",
)


def _screen(ocr, monkeypatch, scans, relaxed=True):
    def primary(data, languages, timeout, layouts):
        layouts.extend(scans[:2])
        return "\n".join(scans[:2])

    monkeypatch.setattr(ocr, "recognize_text", primary)
    monkeypatch.setattr(ocr, "_read_light_text", lambda *_: scans[2])
    return ocr.analyze_receipt(
        b"screen", WHO, PHONE, minimum_amount=250, allow_missing_status=relaxed,
    )


def test_operation_screen_preserves_fingerprint(ocr, monkeypatch):
    strict = _screen(ocr, monkeypatch, _DETAIL, relaxed=False)
    recovered = _screen(ocr, monkeypatch, _DETAIL)
    assert recovered.passed and recovered.amount == 250 and recovered.missing_status_basis == "name"
    assert not strict.passed and strict.text_sha256 == recovered.text_sha256
    assert strict.text == recovered.text


@pytest.mark.parametrize("old,new,which", [
    ("-250 p", "-249 p", (1, 2)), ("-250 p", "-251 p", (2,)),
    ("-250 p", "-250 €", (2,)), ("-250 p", "-250", (1, 2)),
    ("-250 p", "+250 p", (1,)), ("-250 p", "-250 p\n-150 p", (1,)),
    ("Тест В.", "Другой В.", (2,)), ("000-00-11", "000-00-12", (0,)),
    ("и абв €", "2 €", (2,)), ("По операции", "В обработке", (1,)),
    ("По операции", "Платёж отменён", (1,)), ("По операции", "Сумма перевода 10 р", (1,)),
])
def test_operation_screen_rejects_bad_evidence(ocr, monkeypatch, old, new, which):
    scans = [s.replace(old, new) if i in which else s for i, s in enumerate(_DETAIL)]
    assert not _screen(ocr, monkeypatch, scans).passed


@pytest.mark.parametrize(("extra", "expected"), [
    ("•2\n¥", True), ("12\n¥", False), ("•2\n¥\n50", False), ("10 ¥", False),
    ("¥ 10", False), ("Отменён\n¥", False), ("Платёж аннулирован", False), ("Перевод отозван", False), ("250 €", False),
])
def test_operation_screen_toolbar_vs_currency(ocr, monkeypatch, extra, expected):
    scans = [*_DETAIL[:2], _DETAIL[2] + "\n" + extra]
    assert _screen(ocr, monkeypatch, scans).passed is expected


def test_operation_screen_no_inferred_debit(ocr, monkeypatch):
    mismatch = [_DETAIL[0].replace("-250-", "-249-"), *_DETAIL[1:]]
    assert not _screen(ocr, monkeypatch, mismatch).passed



@pytest.mark.parametrize(("top", "height", "amount", "confidence", "currency", "ok"), [
    (142, 25, "-250", 94, "p", True),
    (101, 25, "-250", 94, "p", False),
    (142, 12, "-250", 94, "p", False),
    (142, 25, "-200", 94, "p", False),
    (142, 25, "-250", 55, "p", False),
    (142, 25, "-250", 94, "€", False),
])
def test_operation_screen_geometry(ocr, monkeypatch, top, height, amount, confidence, currency, ok):
    def positions(image, *, lang, config, **kwargs):
        if config.endswith("6"):
            return dict(text=["34567-873-р"], top=[100], height=[16], conf=[20])
        return dict(text=[amount, currency], top=[top, top], height=[height, height], conf=[confidence, 94])

    monkeypatch.setattr(ocr, "_prepare_image", lambda _: ("source", "gray"))
    fake = types.SimpleNamespace(image_to_data=positions, Output=types.SimpleNamespace(DICT="dict"))
    monkeypatch.setitem(sys.modules, "pytesseract", fake)
    scans = [_DETAIL[0].replace("-250-", "-873-"), *_DETAIL[1:]]
    result = _screen(ocr, monkeypatch, scans)
    assert result.passed is ok
    if ok:
        assert result.amount == 250

