"""Local OCR and conservative automatic receipt validation.

The module intentionally treats OCR as an assistant, not as proof of a bank
transaction. Automatic approval is allowed only when every configured rule is
met and the receipt has not been seen before. Any uncertainty leaves the
payment in the normal manual-review queue.
"""
from __future__ import annotations

import db as database_adapter

import hashlib
import io
import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

_PHONE_WORDS = ("телефон", "номер", "сбп", "получател", "перевод", "карта")
# Applied to NFKC-normalized text, including any supplementary OCR pass.
_UNSETTLED = re.compile(
    r"\b(?:отклонен[аоы]?|отменен[аоы]?|не\s*успешн[аоы]?|не\s+(?:выполнен|проведен|"
    r"завершен|исполнен|зачислен)[аоы]?|не\s+прош(?:ел|ла|ло)|ошибка перевода|недостаточно средств|"
    r"в обработке|в процессе|на проверке|обрабатывается|ожидает|ожидани[еи]|запланирован[аоы]?|"
    r"отказ(?:ано)?|не\s+удал(?:ся|ась|ось)|черновик|возвращен[аоы]?|возврат|на уточнении|"
    r"pending|processing|failed|declined|rejected|cancelled|canceled)\b"
)
_STATUS_FIELD = re.compile(r"статус\b(?: (?:платежа|перевода|операции))?\s*[:\-—]?\s*")
_SUCCESS = re.compile(
    r"(?:(?:перевод|платеж|операция) )?(?:(?:успешно )?(?:выполнен|исполнен|проведен|завершен)[оа]?|успешно)"
)
_PAYEE = re.compile(r"\b(?:получатель(?!\s+получил)|(?:имя|фио)\s+получателя|кому|recipient)\b")
_SENDER = re.compile(r"\b(?:отправитель|плательщик|(?:имя|фио)\s+отправителя|от кого|sender)\b")
_FIELD_BREAK = re.compile(
    rf"{_PAYEE.pattern}|{_SENDER.pattern}|"
    r"\b(?:сумма|перевод|итого|комиссия|статус|банк|номер|телефон|карта|счет|операция|дата)\b"
)
_RUSSIAN_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}


def payment_amounts(expected_amount, receipt_amount, ocr_status: str | None) -> tuple[str, str]:
    """Keep the original quote distinct from the amount read in rubles."""
    def rubles(value) -> str:
        return f"{float(value):.2f}".rstrip("0").rstrip(".").replace(".", ",") + " ₽"

    price = rubles(expected_amount) if expected_amount is not None else "—"
    if ocr_status == "checking":
        return price, "Сумма уточняется"
    if receipt_amount is None:
        return price, "Не распознано"
    return price, rubles(receipt_amount)


@dataclass(frozen=True)
class ReceiptAnalysis:
    passed: bool
    status: str
    text: str
    file_sha256: str
    text_sha256: str
    perceptual_hash: str
    amount: float | None
    receipt_datetime: datetime | None
    phone_match: bool
    name_match: bool
    amount_match: bool
    date_match: bool
    explicit_failure: bool
    phone_evidence: str = ""
    name_evidence: str = ""
    duplicate_payment_id: int | None = None
    check_name: bool = True
    check_phone: bool = False
    check_amount: bool = True
    check_date: bool = False
    check_status: bool = True
    check_duplicate: bool = True
    reasons: tuple[str, ...] = ()
    error: str = ""
    status_match: bool | None = None
    missing_status_basis: str = ""

    @property
    def receipt_date_text(self) -> str:
        if not self.receipt_datetime:
            return ""
        return self.receipt_datetime.isoformat(timespec="minutes")

    def details_json(self) -> str:
        payload = {
            "passed": self.passed,
            "status": self.status,
            "amount": self.amount,
            "receipt_datetime": self.receipt_date_text,
            "phone_match": self.phone_match,
            "name_match": self.name_match,
            "amount_match": self.amount_match,
            "date_match": self.date_match,
            "explicit_failure": self.explicit_failure,
            "missing_status_basis": self.missing_status_basis,
            "status_match": self.status_match,
            "phone_evidence": self.phone_evidence,
            "name_evidence": self.name_evidence,
            "duplicate_payment_id": self.duplicate_payment_id,
            "filters": {
                "name": self.check_name,
                "phone": self.check_phone,
                "amount": self.check_amount,
                "date": self.check_date,
                "status": self.check_status,
                "duplicate": self.check_duplicate,
            },
            "reasons": list(self.reasons),
            "error": self.error,
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def compact_summary(self) -> str:
        date = self.receipt_datetime.strftime("%d.%m.%Y %H:%M") if self.receipt_datetime else "не найдена"

        def mark(enabled: bool, matched: bool) -> str:
            return "○" if not enabled else ("✓" if matched else "✗")

        rows = [
            f"{mark(self.check_name, self.name_match)} Имя получателя" + (" (фильтр выкл.)" if not self.check_name else ""),
            f"{mark(self.check_phone, self.phone_match)} Номер получателя" + (" (фильтр выкл.)" if not self.check_phone else ""),
            f"{mark(self.check_amount, self.amount_match)} " + ("Сумма по тарифу или выше" if self.amount is not None
             else "Не удалось определить сумму в рублях") + (" (фильтр выкл.)" if not self.check_amount else ""),
            f"{mark(self.check_date, self.date_match)} Дата: {date}" + (" (фильтр выкл.)" if not self.check_date else ""),
        ]
        if self.missing_status_basis:
            proof = {"phone": "Совпадает полный телефон", "name": "Совпадает имя",
                     "masked": "Совпадают инициалы и видимые цифры телефона"}[self.missing_status_basis]
            rows[:3] = [f"✓ {proof} получателя", "✓ Сумма по тарифу или выше"]
            rows.append("○ Нет статуса банка · мягкая проверка")
        elif self.check_status:
            success = self.status_match if self.status_match is not None else _successful_status(self.text)
            rows.append("✗ Платёж не завершён или отклонён" if self.explicit_failure else
                        "✓ Успешный статус на чеке" if success else "✗ Неясный статус на чеке")
        else:
            rows.append("○ Фильтр статуса отключён")
        if self.check_duplicate:
            if self.duplicate_payment_id:
                rows.append(f"✗ Дубликат платежа #{self.duplicate_payment_id}")
            else:
                rows.append("✓ Дубликат не найден")
        else:
            rows.append("○ Проверка дубликатов отключена")
        if self.error:
            rows.append(f"⚠ OCR: {self.error[:180]}")
        return "\n".join(rows)


def _normalize_space(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).lower().replace("ё", "е")
    return re.sub(r"\s+", " ", value).strip()


def _successful_status(text: str) -> bool:
    """Require one unambiguous success, including a status on the following line."""
    lines = iter(filter(None, map(_normalize_space, text.splitlines())))
    seen = False
    for line in lines:
        field = _STATUS_FIELD.match(line)
        if field:
            line = line[field.end():] or next(lines, "")
        elif not _SUCCESS.fullmatch(line):
            continue
        if seen or not _SUCCESS.fullmatch(line):
            return False
        seen = True
    return seen


def _word_text(value: str) -> str:
    value = _normalize_space(value)
    return re.sub(r"[^0-9a-zа-я]+", " ", value, flags=re.IGNORECASE).strip()


def _phone_digits(value: str) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 10:
        digits = "7" + digits
    elif len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    return digits


def _split_aliases(receiver: str, aliases: str | Iterable[str] | None) -> list[str]:
    values = [str(receiver or "").strip()]
    if isinstance(aliases, str):
        values.extend(re.split(r"[;,\n]+", aliases))
    elif aliases:
        values.extend(str(item) for item in aliases)
    result: list[str] = []
    for value in values:
        clean = _word_text(value)
        if clean and clean not in result:
            result.append(clean)
    return result


def _edit_distance_at_most_one(left: str, right: str) -> bool:
    if left == right:
        return True
    if abs(len(left) - len(right)) > 1:
        return False
    i = j = differences = 0
    while i < len(left) and j < len(right):
        if left[i] == right[j]:
            i += 1
            j += 1
            continue
        differences += 1
        if differences > 1:
            return False
        if len(left) > len(right):
            i += 1
        elif len(right) > len(left):
            j += 1
        else:
            i += 1
            j += 1
    return differences + (i < len(left) or j < len(right)) <= 1


def match_receiver_name(
    text: str, receiver: str, aliases: str | Iterable[str] | None = None, *, legacy: bool = False,
) -> tuple[bool, str]:
    # OCR may put the value on the next line, or both parties on the same line.
    # An explicitly named recipient takes precedence over any unrelated mention.
    lines = [_word_text(line) for line in text.splitlines() if line.strip()]
    if not legacy:
        if _MASKED_RUR.search(text):
            return False, ""
        lines = [re.sub(r"\bф и о (?=получателя|отправителя)", "фио ", line) for line in lines]
    candidates: list[str] = []
    sender_present = False
    for i, line in enumerate(lines):
        sender_present |= bool(_SENDER.search(line))
        for label in _PAYEE.finditer(line):
            # A bare surname/alias can itself end in "Получатель".
            if (label.start() and not line[label.end():].strip() and not _SENDER.search(line)
                    and (legacy or label.group() == "получатель")):
                continue
            value = line[label.end():].strip()
            if not legacy and label.group().endswith("получателя") and value == "перевода":
                value = ""
            if not value and i + 1 < len(lines):
                value = lines[i + 1]
            value = _FIELD_BREAK.split(value, maxsplit=1)[0].strip()
            candidates.append(value)
    names = _split_aliases(receiver, aliases)
    if not candidates:
        if sender_present:
            return False, ""
        return _match_name_tokens(_word_text(text), names)
    evidence = ""
    for value in candidates:
        matched, evidence = _match_name_tokens(value, names)
        if not matched:
            return False, ""
    return True, evidence


def _match_name_tokens(normalized: str, names: list[str]) -> tuple[bool, str]:
    words = normalized.split()
    word_set = set(words)
    for alias in names:
        tokens = alias.split()
        if not tokens:
            continue
        if re.search(rf"(?<![0-9a-zа-я]){re.escape(alias)}(?![0-9a-zа-я])", normalized):
            return True, alias
        if all(token in word_set for token in tokens):
            return True, alias
        if len(tokens) >= 2:
            first, surname = tokens[0], tokens[-1]
            first_matches = [word for word in words if word == first or (len(first) >= 4 and _edit_distance_at_most_one(word, first))]
            surname_matches = [word for word in words if word == surname or (len(surname) >= 4 and _edit_distance_at_most_one(word, surname))]
            if first_matches and surname_matches and first_matches[0] != surname_matches[0]:
                return True, f"{first_matches[0]} {surname_matches[0]}"
            initial = surname[:1]
            if first in word_set and initial in word_set:
                return True, f"{first} {initial}."
            if surname in word_set and first[:1] in word_set:
                return True, f"{first[:1]}. {surname}"
    return False, ""


def _digit_pattern(digits: str) -> re.Pattern[str]:
    separator = r"[\s().+\-–—_*•·]*"
    return re.compile(separator.join(map(re.escape, digits)))


def match_recipient_phone(text: str, configured_phone: str, allow_masked: bool = True) -> tuple[bool, str]:
    target = _phone_digits(configured_phone)
    if len(target) < 10:
        return False, ""
    variants = {target, "8" + target[1:] if target.startswith("7") else target}
    for variant in variants:
        match = _digit_pattern(variant).search(text)
        if match:
            return True, match.group(0).strip()
    if not allow_masked:
        return False, ""
    last_four = target[-4:]
    for raw_line in text.splitlines():
        line = _normalize_space(raw_line)
        if not line:
            continue
        phone_context = any(word in line for word in _PHONE_WORDS) or "+7" in line or re.search(r"\*{2,}|•{2,}", line)
        if not phone_context:
            continue
        match = _digit_pattern(last_four).search(line)
        if match and ("*" in line or "•" in line or "+7" in line):
            return True, raw_line.strip()
    return False, ""


def _parse_decimal(raw: str) -> float | None:
    clean = raw.replace("\u00a0", " ").replace(" ", "").replace(",", ".")
    clean = re.sub(r"[^0-9.]", "", clean)
    if clean.count(".") > 1:
        return None
    try:
        value = float(clean)
    except ValueError:
        return None
    return value if 0 <= value <= 10_000_000 else None


# Grouping separators require a full group, so 1200 cannot match just "120".
_MONEY = r"(?<!\d)(\d{1,3}(?: \d{3})+|\d+)(?:[.,](\d{1,2}))?(?!\d|[.,:/-]\d)"
_RUBLE = r"(?:₽|rub\b|[рp](?:уб(?:лей|ля|ль)?)?\b\.?)"
_CURRENCY = re.compile(_MONEY + r"\s*" + _RUBLE)
_RUBLE_SUFFIX = re.compile(r"\s*" + _RUBLE + r"\s*$")
_TRANSFER = re.compile(
    r"\b(?:сумма(?:\s+(?:перевода|платежа|операции|к зачислению))?|к зачислению|"
    r"зачислено|получено|получатель получил)\b"
)
_TOTAL = re.compile(r"\b(?:итого|всего списано|сумма списания|сумма с комиссией)\b")
_EXTRA = re.compile(r"\b(?:комисси[яию]|баланс|остаток|доступно|на счету|к[эе]шбэк|возврат)\b")
_LABELLED_MONEY = re.compile(r"[\s:₽=+\-−–—]*" + _MONEY + r"(?!\s+\d)")
_AMOUNT_SPLIT = re.compile(rf"(?={_TOTAL.pattern}|{_EXTRA.pattern}|{_TRANSFER.pattern})")


# Two adjacent columns. Do not treat a masked surname and initials as identity.
_MASKED_RUR = re.compile(
    r"^[ \t]*сумма[ \t]+перевода\s+получатель[ \t]*\r?\n[ \t]*"
    r"(?P<rub>\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?P<frac>[.,]\d{1,2})?[ \t]+rur\s+"
    r"[а-яё][*•]{2,}[а-яё][ \t]+[а-яё]\.[ \t]*[а-яё]\.?[ \t]*\r?$", re.I | re.M,
)
_FOREIGN_CURRENCY = re.compile(r"[$€¥£₸₴]|\b(?:usd|eur|gbp|kzt|byn|uah|cny|gel|amd|try|chf|aed)\b", re.I)


def extract_amount(text: str, *, legacy: bool = False) -> float | None:
    """Prefer the actual transfer over the payer's total including fees."""
    if not legacy:
        if _FOREIGN_CURRENCY.search(text):
            return None
        text = _MASKED_RUR.sub(r"Сумма перевода \g<rub>\g<frac> ₽", text)
    transfers: set[float] = set()
    totals: set[float] = set()
    standalone: set[float] = set()
    fee = False
    pending_label = ""
    for raw_line in text.splitlines():
        for fragment in _AMOUNT_SPLIT.split(_normalize_space(raw_line)):
            line = fragment.strip()
            if not line:
                continue
            if pending_label:
                if _LABELLED_MONEY.match(line):
                    line = pending_label + " " + line
                elif not _EXTRA.match(pending_label):
                    return None
                pending_label = ""
            extra = _EXTRA.match(line)
            total = _TOTAL.match(line)
            label = extra or total or _TRANSFER.match(line)
            if "->" in line or "→" in line:
                continue
            if label:
                fee |= "с комиссией" in label.group()
                tail = line[label.end():]
                if not tail.strip(" :₽="):
                    pending_label = label.group()
                    continue
                amount = _LABELLED_MONEY.match(tail)
                if extra:
                    if line.startswith("комисси"):
                        fee |= not amount or _parse_decimal(amount.group()) != 0
                    continue
                # Never borrow the currency from the fee, total or next OCR pass.
                if not amount or not _RUBLE_SUFFIX.fullmatch(tail[amount.end():]):
                    return None
                value = _parse_decimal(amount.group())
                if value is None:
                    return None
                (totals if total else transfers).add(value)
                line = tail[amount.end():]
            for match in _CURRENCY.finditer(line):
                value = _parse_decimal(match.group(1) + "." + (match.group(2) or "0"))
                if value is not None:
                    standalone.add(value)
    if pending_label and not _EXTRA.match(pending_label):
        return None
    if transfers:
        if len(transfers) != 1 or standalone - transfers - totals:
            return None
        transfer = next(iter(transfers))
        return None if any(total < transfer for total in totals) else transfer
    if fee and totals:
        return None
    candidates = standalone | totals
    return next(iter(candidates)) if len(candidates) == 1 else None


def _timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "Europe/Moscow"))
    except ZoneInfoNotFoundError:
        logger.warning("Неизвестный часовой пояс OCR %s, используется Europe/Moscow", name)
        return ZoneInfo("Europe/Moscow")


def _valid_datetime(year: int, month: int, day: int, hour: int, minute: int, zone: ZoneInfo) -> datetime | None:
    try:
        return datetime(year, month, day, hour, minute, tzinfo=zone)
    except ValueError:
        return None


def extract_receipt_datetime(text: str, timezone_name: str = "Europe/Moscow", now: datetime | None = None) -> datetime | None:
    zone = _timezone(timezone_name)
    now = now.astimezone(zone) if now and now.tzinfo else (now.replace(tzinfo=zone) if now else datetime.now(zone))
    candidates: list[datetime] = []
    numeric = re.compile(
        r"(?<!\d)([0-3]?\d)[./-]([01]?\d)[./-](\d{2,4})(?:\s*(?:,|в)?\s*([0-2]?\d):([0-5]\d)(?::[0-5]\d)?)?",
        re.IGNORECASE,
    )
    for match in numeric.finditer(text):
        day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if year < 100:
            year += 2000
        hour = int(match.group(4) or 12)
        minute = int(match.group(5) or 0)
        value = _valid_datetime(year, month, day, hour, minute, zone)
        if value:
            candidates.append(value)

    month_names = "|".join(map(re.escape, _RUSSIAN_MONTHS))
    named = re.compile(
        rf"(?<!\d)([0-3]?\d)\s+({month_names})\s+(\d{{4}})(?:\s*(?:,|в)?\s*([0-2]?\d):([0-5]\d))?",
        re.IGNORECASE,
    )
    for match in named.finditer(_normalize_space(text)):
        value = _valid_datetime(
            int(match.group(3)),
            _RUSSIAN_MONTHS[match.group(2).lower()],
            int(match.group(1)),
            int(match.group(4) or 12),
            int(match.group(5) or 0),
            zone,
        )
        if value:
            candidates.append(value)

    relative = re.compile(r"\b(сегодня|вчера)\b(?:\s*(?:,|в)?\s*([0-2]?\d):([0-5]\d))?", re.IGNORECASE)
    for match in relative.finditer(_normalize_space(text)):
        base = now.date() - (timedelta(days=1) if match.group(1).lower() == "вчера" else timedelta())
        value = _valid_datetime(base.year, base.month, base.day, int(match.group(2) or 12), int(match.group(3) or 0), zone)
        if value:
            candidates.append(value)

    if not candidates:
        return None
    acceptable = [item for item in candidates if item <= now + timedelta(minutes=30)]
    if acceptable:
        return min(acceptable, key=lambda item: abs((now - item).total_seconds()))
    return min(candidates, key=lambda item: abs((now - item).total_seconds()))


# Match the receipt images accepted by services.media, regardless of filename or MIME.
_RECEIPT_IMAGE_FORMATS = ("JPEG", "PNG", "GIF", "BMP", "TIFF", "WEBP")


def _prepare_image(content: bytes):
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 30_000_000
    with Image.open(io.BytesIO(content), formats=_RECEIPT_IMAGE_FORMATS) as image:
        if image.width * image.height > 30_000_000:
            raise ValueError("Изображение чека содержит слишком много пикселей")
        image.load()
        source = ImageOps.exif_transpose(image).convert("RGB")
    width, height = source.size
    if width < 1400:
        scale = min(3.0, 1600 / max(1, width))
        source = source.resize((int(width * scale), int(height * scale)))
    if source.width > 3200:
        scale = 3200 / source.width
        source = source.resize((3200, max(1, int(source.height * scale))))
    grayscale = ImageOps.autocontrast(ImageOps.grayscale(source))
    return source, grayscale


def perceptual_hash(content: bytes) -> str:
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(content), formats=_RECEIPT_IMAGE_FORMATS) as source:
            if source.width * source.height > 30_000_000:
                return ""
            source.load()
            image = ImageOps.exif_transpose(source).convert("L").resize((9, 8))
        pixels = image.get_flattened_data()
        bits = []
        for row in range(8):
            start = row * 9
            bits.extend(pixels[start + column] > pixels[start + column + 1] for column in range(8))
        value = 0
        for bit in bits:
            value = (value << 1) | int(bit)
        return f"{value:016x}"
    except Exception:
        return ""


class _NoReceiptText(RuntimeError):
    """OCR completed without reading any characters."""


def recognize_text(
    content: bytes, languages: str = "rus+eng", timeout_seconds: int = 20,
    layouts: list[str] | None = None,
) -> str:
    if not content:
        raise ValueError("Пустой файл чека")
    if len(content) > 20 * 1024 * 1024:
        raise ValueError("Изображение чека превышает 20 МБ")
    try:
        import pytesseract
    except ImportError as error:
        raise RuntimeError("Python-модуль pytesseract не установлен") from error

    source, grayscale = _prepare_image(content)
    timeout_seconds = max(5, min(int(timeout_seconds), 120))
    attempts = [(grayscale, 6), (source, 11)]
    texts: list[str] = []
    last_error: Exception | None = None
    for image, psm in attempts:
        try:
            value = pytesseract.image_to_string(
                image,
                lang=str(languages or "rus+eng"),
                config=f"--oem 1 --psm {psm}",
                timeout=timeout_seconds,
            )
            if value.strip():
                texts.append(value.strip())
        except RuntimeError as error:
            last_error = error
            if "Failed loading language" in str(error) or "Error opening data file" in str(error):
                try:
                    value = pytesseract.image_to_string(
                        image,
                        lang="eng",
                        config=f"--oem 1 --psm {psm}",
                        timeout=timeout_seconds,
                    )
                    if value.strip():
                        texts.append(value.strip())
                except Exception as fallback_error:
                    last_error = fallback_error
        except Exception as error:
            last_error = error
    if not texts:
        if last_error is not None:
            raise RuntimeError(str(last_error)) from last_error
        raise _NoReceiptText("OCR не нашёл текст")
    # Keep the original reading order for field validation. The merged text
    # below is also the fingerprint for older receipts and must stay stable.
    if layouts is not None:
        layouts.extend(texts)
    unique_lines: list[str] = []
    seen: set[str] = set()
    for block in texts:
        for line in block.splitlines():
            clean = line.strip()
            key = _normalize_space(clean)
            if clean and key not in seen:
                seen.add(key)
                unique_lines.append(clean)
    return "\n".join(unique_lines)


def _read_colour_grid(content: bytes, languages: str, timeout_seconds: int) -> str:
    """Recheck the transfer and recipient columns together when sparse OCR loses the name."""
    try:
        import pytesseract

        source, _ = _prepare_image(content)
        grid = source.crop((0, 0, source.width, source.height // 2))
        return pytesseract.image_to_string(
            grid, lang=languages or "rus+eng", config="--oem 1 --psm 6",
            timeout=max(5, min(int(timeout_seconds), 20)),
        ).strip()
    except Exception:
        logger.warning("Дополнительная сверка колонок квитанции недоступна")
        return ""


def _read_light_text(content: bytes, languages: str, timeout_seconds: int) -> str:
    """Isolate pale lettering on coloured banking screens for sparse-text OCR."""
    import pytesseract
    from PIL import Image, ImageChops, ImageOps

    with Image.open(io.BytesIO(content), formats=_RECEIPT_IMAGE_FORMATS) as source:
        if source.width * source.height > 30_000_000:
            return ""
        source.thumbnail((1600, 2000))
        rgb = ImageOps.exif_transpose(source).convert("RGB")
    red, green, blue = rgb.split()
    light = ImageChops.darker(ImageChops.darker(red, green), blue)
    mask = light.point(lambda value: 0 if value >= 196 else 255)
    if mask.getextrema() != (0, 255):
        return ""
    scale = min(2.0, 2400 / max(mask.size))
    image = mask.resize((max(1, round(mask.width * scale)), max(1, round(mask.height * scale))),
                        Image.Resampling.LANCZOS)
    return pytesseract.image_to_string(image, lang=languages or "rus+eng",
                                       config="--oem 1 --psm 11",
                                       timeout=max(5, min(int(timeout_seconds), 20))).strip()


_BROKEN_TOTAL = re.compile(r"итого\s*[:=]?\s*\d(?:[.,]\d){2,}[.,]?\s*" + _RUBLE)
_DOTTED_TOTAL_VALUE = re.compile(r"(\d+)\.\s+" + _RUBLE)
_REFERENCE = re.compile(
    r"\b(?:(?:номер|идентификатор|id)\s+(операции|перевода|платежа|транзакции|квитанции)\s*[:№#-]?\s*"
    r"|(квитанция|операция|перевод|платеж|транзакция)\s*[№#]\s*)([a-z0-9-]+)\b", re.I,
)
_RECIPIENT_NUMBER = re.compile(
    r"\b(?:телефон|номер телефона)\s+получателя\s*[:\-]?\s*\+?([78](?:[ ().-]*\d){10})(?!\d)", re.I,
)


def _layout_conflict(
    layouts: list[str], *, check_amount: bool, check_date: bool, check_phone: bool,
    phone: str, timezone_name: str, now: datetime | None,
) -> bool:
    """Keep adverse evidence even if it is absent from the accepted reading."""
    references = {}
    dates = set()
    amounts = set()
    for raw in layouts:
        for label, kind, value in _REFERENCE.findall(raw.lower().replace("ё", "е")):
            key = (label or kind).rstrip("ияа")
            if references.setdefault(key, value) != value:
                return True
        if check_amount:
            if _FOREIGN_CURRENCY.search(raw):
                return True
            amount = extract_amount(raw)
            if amount is not None:
                amounts.add(amount)
        if check_date:
            date = extract_receipt_datetime(raw, timezone_name, now=now)
            if date:
                dates.add(date)
        if check_phone:
            for number in _RECIPIENT_NUMBER.findall(raw):
                if not match_recipient_phone(number, phone, allow_masked=False)[0]:
                    return True
    return len(dates) > 1 or len(amounts) > 1


def _agreed_layout(layouts: list[str], receiver: str, aliases: str | Iterable[str] | None) -> str | None:
    """Recover a complete reading, never a payment assembled from different passes."""
    if len(layouts) < 2:
        return None
    amounts: set[float] = set()
    totals: set[float] = set()
    damaged = False
    chosen = None
    for raw in layouts:
        lines = list(filter(None, map(_normalize_space, raw.splitlines())))
        if _UNSETTLED.search(" ".join(lines)):
            return None
        # A dotted OCR artifact in the redundant total can only be set aside
        # if this pass has an explicit transfer and another confirms its total.
        indices = [i for i, line in enumerate(lines) if re.match(r"итого\b", line)]
        if len(indices) > 1:
            return None
        if indices:
            i = indices[0]
            separate = lines[i] == "итого" and i + 1 < len(lines)
            dotted = _DOTTED_TOTAL_VALUE.fullmatch(lines[i + 1]) if separate else None
            if dotted or _BROKEN_TOTAL.fullmatch(lines[i]):
                if not any(_TRANSFER.match(line) for line in lines):
                    return None
                damaged = True
                if dotted:
                    # The number is legible; a lower or conflicting total is a veto.
                    amounts.add(float(dotted[1]))
                del lines[i:i + (2 if dotted else 1)]
            else:
                field = lines[i] + " " + lines[i + 1] if separate else lines[i]
                total = extract_amount(field)
                if total is None:
                    return None
                totals.add(total)
        ordered = "\n".join(lines)
        amount = extract_amount(ordered)
        if amount is None:
            return None
        amounts.add(amount)
        if not match_receiver_name(ordered, receiver, aliases)[0]:
            return None
        if _successful_status(ordered):
            chosen = chosen or ordered
            continue
        # Sparse OCR sometimes reads the right column before the left.
        # This can corroborate an independent success, never establish it.
        markers = [i for i, line in enumerate(lines) if _STATUS_FIELD.match(line)]
        if len(markers) != 1:
            return None
        idx = markers[0]
        if (not 0 < idx < len(lines) - 1 or lines[idx] != "статус"
                or not _SUCCESS.fullmatch(lines[idx - 1]) or not _TRANSFER.match(lines[idx + 1])
                or not _successful_status("\n".join(lines[:idx] + lines[idx + 1:]))):
            return None
    if len(amounts) != 1 or len(totals) > 1 or (damaged and amounts != totals):
        return None
    return chosen




def _separate_debit(content, languages, timeout, account, debit):
    """Check that the garbled account expression belongs to a different row."""
    try:
        import pytesseract

        _, gray = _prepare_image(content)

        def words(psm):
            table = pytesseract.image_to_data(
                gray, lang=languages or "rus+eng", config=f"--oem 1 --psm {psm}",
                timeout=max(5, min(timeout, 10)), output_type=pytesseract.Output.DICT,
            )
            return [(_normalize_space(word), int(table["top"][i]), int(table["height"][i]),
                     float(table["conf"][i])) for i, word in enumerate(table["text"]) if word.strip()]

        dense = words(6)
        top = [(y, h) for word, y, h, _ in dense if word == account.split()[0]]
        if len(top) != 1:
            return False
        y, h = top[0]
        sparse = words(11)
        hits = []
        for (number, sy, sh, score), (currency, cy, ch, confidence) in zip(sparse, sparse[1:]):
            if (not re.fullmatch(r"[-−–—]\d+", number)
                    or not re.fullmatch(r"[рp₽]", currency) or abs(cy - sy) > sh / 3):
                continue
            hits.append(min(score, confidence) >= 80 and extract_amount(number + currency) == debit
                        and sy > y + h and min(ch, sh) >= 1.2 * h)
        return hits == [True]
    except Exception:
        logger.warning("Не удалось разделить строки операции и остатка при проверке чека")
        return False

def analyze_receipt(
    content: bytes,
    receiver: str,
    phone: str,
    minimum_amount: float = 150,
    max_age_hours: int = 24,
    aliases: str | Iterable[str] | None = None,
    allow_masked_phone: bool = True,
    timezone_name: str = "Europe/Moscow",
    languages: str = "rus+eng",
    timeout_seconds: int = 20,
    check_name: bool = True,
    check_phone: bool = False,
    check_amount: bool = True,
    check_date: bool = False,
    check_status: bool = True,
    now: datetime | None = None,
    ocr_text: str | None = None,
    allow_missing_status: bool = False,
) -> ReceiptAnalysis:
    check_status = check_status or allow_missing_status
    if aliases is not None and not isinstance(aliases, str):
        aliases = tuple(aliases)
    file_hash = hashlib.sha256(content).hexdigest()
    phash = perceptual_hash(content)
    text = ""
    error = ""
    layouts: list[str] = []
    try:
        text = ocr_text if ocr_text is not None else recognize_text(content, languages, timeout_seconds, layouts)
    except _NoReceiptText:
        pass
    except Exception as exc:
        error = str(exc)[:500]
    if text and not layouts:
        layouts.append(text)

    # A two-column receipt has no unmasked name to recover with the pale-text
    # filter. Only stop after BOTH primary scans have the complete bank row.
    # Keep the original text for duplicate detection, even when removing noise.
    masked_candidate = (allow_missing_status and allow_masked_phone and not _successful_status(text)
                        and any(re.search(r"\brur\b", raw, re.I) for raw in layouts))
    masked_value = None
    fee_proof = None
    if masked_candidate and (len(layouts) == 2 or ocr_text is not None):
        from services.receipt_relaxed import masked_amount, masked_fee_amount, trim_screen_noise
        layouts = [trim_screen_noise(raw) for raw in layouts]
        masked_value = masked_amount(
            layouts, _split_aliases(receiver, aliases), _phone_digits(phone),
            extract_amount=extract_amount, successful_status=_successful_status, failure=_UNSETTLED,
        )
        if masked_value is None and ocr_text is None:
            fee_proof = masked_fee_amount(
                layouts, _split_aliases(receiver, aliases), _phone_digits(phone),
                extract_amount=extract_amount, successful_status=_successful_status, failure=_UNSETTLED,
                rescan=lambda: _read_colour_grid(content, languages, timeout_seconds),
            )
            if fee_proof is not None:
                # Only the validation copies may repair a split timestamp. Preserve
                # text and its fingerprint exactly as in previous versions.
                masked_value, layouts = fee_proof

    # A second OCR pass may recover a field, but must never override a known
    # underpayment, conflicting amount or cancellation from the first pass.
    if ocr_text is None and not error:
        aliases = aliases if isinstance(aliases, (str, type(None))) else tuple(aliases)
        # Preserve the old conditions for including the third pass in the
        # duplicate-detection text, even when newer parsers can recover a field.
        primary_amount = extract_amount(text, legacy=True)
        missing_amount = check_amount and primary_amount is None
        missing_name = check_name and not match_receiver_name(text, receiver, aliases, legacy=True)[0]
        known_underpayment = check_amount and primary_amount is not None and primary_amount < float(minimum_amount)
        cancelled = check_status and bool(_UNSETTLED.search(_normalize_space(text)))
        if (missing_amount or missing_name) and not known_underpayment and not cancelled and masked_value is None:
            try:
                light_text = _read_light_text(content, languages, timeout_seconds)
            except Exception:
                logger.warning("Дополнительный проход OCR для светлого текста недоступен")
            else:
                if light_text:
                    layouts.append(light_text)
                light_amount = extract_amount(light_text, legacy=True)
                agrees = primary_amount is None or light_amount == primary_amount
                if (light_text and agrees and (not check_amount or light_amount is not None)
                        and (not check_name or match_receiver_name(light_text, receiver, aliases, legacy=True)[0])):
                    text = "\n".join(filter(None, (text, light_text)))
        if not text:
            error = "OCR не нашёл текст"

    debit = None
    if (allow_missing_status and ocr_text is None and not masked_candidate and not error
            and len(layouts) == 3 and not _successful_status(text)):
        from services.receipt_relaxed import debit_screen
        debit = debit_screen(
            layouts, _split_aliases(receiver, aliases), _phone_digits(phone),
            extract_amount=extract_amount, successful_status=_successful_status, failure=_UNSETTLED,
            separate=lambda row, value: _separate_debit(content, languages, timeout_seconds, row, value),
        )
        if debit:
            layouts = debit

    normalized_text = _normalize_space(text)
    text_hash = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest() if normalized_text else ""
    recovered = None
    if len(layouts) >= 2 and (extract_amount(text) is None or not _successful_status(text)):
        recovered = _agreed_layout(layouts, receiver, aliases)
    # The merged audit text may include a date stripped of its time in sparse OCR.
    # Use the verified dense timestamp rather than a synthetic noon in that case.
    reading = layouts[0] if fee_proof else recovered or text
    if debit:
        reading = "\n".join(debit)
    conflict = _layout_conflict(
        layouts, check_amount=check_amount or allow_missing_status,
        check_date=check_date or masked_candidate, check_phone=check_phone or masked_candidate,
        phone=phone, timezone_name=timezone_name, now=now,
    )
    name_match, name_evidence = match_receiver_name(reading, receiver, aliases)
    phone_match, phone_evidence = match_recipient_phone(reading, phone, allow_masked_phone)
    amount = extract_amount(reading)
    receipt_datetime = extract_receipt_datetime(reading, timezone_name, now=now) if reading else None
    zone = _timezone(timezone_name)
    reference = now.astimezone(zone) if now and now.tzinfo else (now.replace(tzinfo=zone) if now else datetime.now(zone))
    if receipt_datetime:
        age = reference - receipt_datetime
        date_match = -timedelta(minutes=30) <= age <= timedelta(hours=max(1, int(max_age_hours)))
    else:
        date_match = False
    amount_match = amount is not None and amount >= float(minimum_amount)
    all_readings = _normalize_space("\n".join(layouts))
    explicit_failure = bool(_UNSETTLED.search(all_readings) or re.search(r"\bне подтвержден[аоы]?\b", all_readings))
    status_ok = not explicit_failure and _successful_status(reading)
    if status_ok and not recovered:
        # A repeated success inside one scan can disappear during line deduplication.
        for raw in layouts:
            markers = any(_STATUS_FIELD.match(line) or _SUCCESS.fullmatch(line)
                          for line in map(_normalize_space, raw.splitlines()))
            if markers and not _successful_status(raw):
                status_ok = False
                break

    basis = ""
    if (masked_candidate and not error and not conflict and not explicit_failure
            and date_match and age <= timedelta(hours=24)):
        value = masked_value
        if value is not None and value > 0 and value >= float(minimum_amount) and amount in (None, value):
            amount, amount_match, check_date, basis = value, True, True, "masked"
    elif (allow_missing_status and not status_ok and not explicit_failure and not masked_candidate
            and amount_match and amount > 0 and not conflict and not error
            and (not check_date or date_match)):
        from services.receipt_relaxed import missing_status_basis
        basis = missing_status_basis(
            layouts, _split_aliases(receiver, aliases), _phone_digits(phone), amount,
            extract_amount=extract_amount, successful_status=_successful_status, failure=_UNSETTLED,
        )
    reasons: list[str] = []
    enabled_checks = [
        (bool(check_name) and not basis, name_match, "не найдено имя получателя"),
        (bool(check_phone) and not basis, phone_match, "не найден номер получателя"),
        (bool(check_amount), amount_match, "не удалось прочитать сумму" if amount is None
         else f"сумма должна быть не меньше {float(minimum_amount):g} ₽"),
        (bool(check_date), date_match, f"дата должна быть не старше {int(max_age_hours)} ч"),
    ]
    for enabled, matched, reason in enabled_checks:
        if enabled and not matched:
            reasons.append(reason)
    if check_status and explicit_failure:
        reasons.append("платёж не завершён, отменён или отклонён")
    elif check_status and not status_ok and not basis:
        reasons.append("нет однозначного статуса успешного перевода")
    if check_amount and amount is None:
        reasons.append("сверьте сумму и валюту перевода в рублях")
    if error:
        reasons.append("OCR не смог надёжно прочитать изображение")
    if conflict:
        reasons.append("расходятся реквизиты или данные перевода, нужна сверка")

    passed = (
        bool(text)
        and not error
        and not conflict
        and all((not enabled) or matched for enabled, matched, _reason in enabled_checks)
        and (not check_status or status_ok or bool(basis))
    )
    return ReceiptAnalysis(
        passed=passed,
        status="passed" if passed else ("error" if error else "manual"),
        text=text,
        file_sha256=file_hash,
        text_sha256=text_hash,
        perceptual_hash=phash,
        amount=amount,
        receipt_datetime=receipt_datetime,
        phone_match=phone_match,
        name_match=name_match,
        amount_match=amount_match,
        date_match=date_match,
        explicit_failure=explicit_failure,
        phone_evidence=phone_evidence[:250],
        name_evidence=name_evidence[:250],
        check_name=bool(check_name),
        check_phone=bool(check_phone),
        check_amount=bool(check_amount),
        check_date=bool(check_date),
        check_status=bool(check_status),
        status_match=status_ok,
        missing_status_basis=basis,
        reasons=tuple(reasons),
        error=error,
    )


def _connect(db_path: str | Path) -> sqlite3.Connection:
    connection = database_adapter.connect(str(db_path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


def find_duplicate_receipt(
    db_path: str | Path,
    payment_id: int,
    analysis: ReceiptAnalysis,
    connection: Any = None,
) -> int | None:
    owned_connection = connection is None
    connection = _connect(db_path) if owned_connection else connection
    try:
        rows = connection.execute(
            """
            SELECT id,receipt_sha256,receipt_text_sha256,receipt_phash,receipt_amount,receipt_date
            FROM payments
            WHERE id<>? AND COALESCE(ocr_status,'')<>'duplicate' AND (
                (?<>'' AND receipt_sha256=?) OR
                (?<>'' AND receipt_text_sha256=?) OR
                (?<>'' AND receipt_phash=?)
            )
            ORDER BY id DESC
            """,
            (
                int(payment_id),
                analysis.file_sha256,
                analysis.file_sha256,
                analysis.text_sha256,
                analysis.text_sha256,
                analysis.perceptual_hash,
                analysis.perceptual_hash,
            ),
        ).fetchall()
    finally:
        if owned_connection:
            connection.close()
    for row in rows:
        if analysis.file_sha256 and row["receipt_sha256"] == analysis.file_sha256:
            return int(row["id"])
        if analysis.text_sha256 and row["receipt_text_sha256"] == analysis.text_sha256:
            return int(row["id"])
        # A visual hash alone is intentionally insufficient; bank templates are
        # similar. Require the same extracted amount and minute as corroboration.
        if analysis.perceptual_hash and row["receipt_phash"] == analysis.perceptual_hash:
            same_amount = row["receipt_amount"] is not None and analysis.amount is not None and abs(float(row["receipt_amount"]) - analysis.amount) < 0.01
            same_date = bool(row["receipt_date"] and analysis.receipt_date_text and str(row["receipt_date"]) == analysis.receipt_date_text)
            if same_amount and same_date:
                return int(row["id"])
    return None


def save_analysis(
    db_path: str | Path, payment_id: int, analysis: ReceiptAnalysis, connection: Any = None,
) -> ReceiptAnalysis:
    """Reserve matching fingerprints and publish the decision in the same transaction."""
    owned_connection = connection is None
    connection = _connect(db_path) if owned_connection else connection
    try:
        # Same order as approve_payment_sync: payment row, then shared fingerprint locks.
        # OCR runs before this transaction, never while a remote request is pending.
        row = connection.execute(
            "SELECT status,ocr_status,receipt_sha256 FROM payments WHERE id=? FOR UPDATE",
            (int(payment_id),),
        ).fetchone()
        if not row:
            raise LookupError("Платёж не найден")
        current = row["ocr_status"] or "not_checked"
        if (row["status"] or "pending") != "pending" or current not in {"checking", "not_checked"}:
            # An exact retry is read-only. Never reopen a duplicate, a timed-out
            # job released for manual review, or a terminal/claimed payment.
            if ((row["status"] or "pending") == "pending" and current == "passed"
                    and analysis.passed and analysis.file_sha256 and row["receipt_sha256"] == analysis.file_sha256):
                return analysis
            return replace(analysis, passed=False, status="ignored",
                           reasons=("Статус заявки уже изменился. Поздний результат не применён.",))
        lock_receipt_fingerprints(connection, analysis)
        duplicate = find_duplicate_receipt(db_path, payment_id, analysis, connection) if analysis.check_duplicate else None
        if duplicate:
            analysis = replace(analysis, passed=False, status="duplicate", duplicate_payment_id=duplicate,
                               reasons=(*analysis.reasons, f"чек уже использован в платеже #{duplicate}"))
        connection.execute(
            """
            UPDATE payments SET
                receipt_sha256=?,receipt_text_sha256=?,receipt_phash=?,receipt_amount=?,
                receipt_date=?,receipt_phone=?,receipt_receiver=?,ocr_status=?,ocr_text=?,
                ocr_details=?,auto_approved=COALESCE(auto_approved,0)
            WHERE id=?
            """,
            (
                analysis.file_sha256,
                analysis.text_sha256,
                analysis.perceptual_hash,
                analysis.amount,
                analysis.receipt_date_text or None,
                analysis.phone_evidence or None,
                analysis.name_evidence or None,
                analysis.status,
                analysis.text[:12000],
                analysis.details_json(),
                int(payment_id),
            ),
        )
        if owned_connection:
            connection.commit()
        return analysis
    except Exception:
        if owned_connection:
            connection.rollback()
        raise
    finally:
        if owned_connection:
            connection.close()


def lock_receipt_fingerprints(connection: Any, analysis: ReceiptAnalysis) -> None:
    """Serialize all matching receipt identities until their reservation commits.

    Saved payments are the durable reservation, including pending requests.
    Sorted keys avoid deadlocks when files and OCR text differ independently.
    """
    keys = []
    if analysis.file_sha256:
        keys.append("file:" + analysis.file_sha256)
    if analysis.text_sha256:
        keys.append("text:" + analysis.text_sha256)
    if analysis.perceptual_hash and analysis.amount is not None and analysis.receipt_date_text:
        keys.append(f"visual:{analysis.perceptual_hash}:{analysis.receipt_date_text}")
    for key in sorted(set(keys)):
        connection.execute("SELECT pg_advisory_xact_lock(496, hashtext(?))", (key,))


def analyze_payment_receipt(
    db_path: str | Path,
    payment_id: int,
    content: bytes,
    check_duplicate: bool = True,
    **kwargs: Any,
) -> ReceiptAnalysis:
    analysis = analyze_receipt(content, **kwargs)
    analysis = replace(analysis, check_duplicate=bool(check_duplicate or analysis.missing_status_basis))
    return save_analysis(db_path, payment_id, analysis)
