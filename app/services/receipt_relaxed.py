"""Evidence used only for the optional missing-status path.

Never infer success from a status we cannot interpret. A cropped or masked
field can be absent, but an explicitly different payee vetoes this path.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_BLOCK = re.compile(
    r"\b(?:статус|status|ожида\w*|ошиб\w*|отмен\w*|отказ\w*|отклон\w*|отлож\w*|"
    r"подтверди\w*|подтверждени[ея]|планиру\w*|проверьте|запрос на перевод|"
    r"к оплате|к отправке|отправить|отправка запланирована|по расписанию|предпросмотр|"
    r"создан[ао]?|принят[ао]? в работу|буд(?:ет|ут) (?:списан|выполнен|проведен|"
    r"переведен|отправлен|исполнен|зачислен|обработан)\w*|запланир\w*|"
    r"подписать|в пути|в очереди|на исполнении|не обработан\w*|не отправлен\w*|"
    r"в работе|выполняется|обработка|прерван\w*|не (?:оплачен|переведен|исполнен|списан)\w*|"
    r"для завершения|далее|запрос платежа|код из (?:смс|sms)|на согласовании|"
    r"не зачислен\w*|не завершен\w*|не прош\w*|не удало\w*|не проведен\w*|"
    r"перевести|оплатить|платежное поручение|недостаточно|pending|failed|processing|"
    r"cancel\w*|declin\w*|denied|draft|refused|refunded|on hold)\b"
)
_NON_RUB = re.compile(
    r"[$€£¥₴₸₾₿]|\b(?:usd|eur|kzt|byn|uah|cny|gbp|try|usdt|доллар\w*|евро|тенге|юан\w*)\b"
)
_PARTY = re.compile(
    r"\b(?:получатель(?!\s+получил)|(?:ф\.? ?и\.? ?о\.?|имя) получателя(?: перевода)?|кому|recipient)\b"
)
_OTHER = re.compile(r"\b(?:отправител\w*|плательщи\w*|от кого|sender|магазин|комментари\w*|назначение|поддержк\w*)\b")
_TEL = re.compile(r"\b(?:тел(?:ефон)?\.? получателя|номер (?:телефона )?получателя|получатель|кому|recipient)\b")
_MASK = re.compile(r"[*•●…]{2,}")
_FIELD = re.compile(r"\b(?:сумма|перевод|телефон|номер|банк|счет|карт[аы]|комиссия|итого|дата|сбп)\b")
_NUMBER = re.compile(r"(?<!\d)(?:\+?[78][\s().-]*)?(?:\d[\s().-]*){9}\d(?!\d)")


def _tokens(s: str) -> list[str]:
    return re.findall(r"[a-zа-я]+", s)


def _clean_lines(block: str) -> list[str]:
    return [" ".join(unicodedata.normalize("NFKC", s).lower().replace("ё", "е").split())
            for s in block.splitlines() if s.strip()]


def _blocked(lines, successful_status, failure):
    # Exporting a finished receipt and initiating a transfer are different actions.
    joined = " ".join(s for s in lines if s not in {
        "сохранить или отправить", "отправить чек", "отправить квитанцию",
    })
    return bool(_BLOCK.search(joined) or failure.search(joined) or _NON_RUB.search(joined)
                or any(successful_status(s) for s in lines))


def _matches(value: str, aliases: list[list[str]]) -> bool:
    # No approximate matching or first-name-only fallback for missing status.
    words = _tokens(value)
    for alias in aliases:
        if len(alias) < 2 or not any(len(w) > 1 for w in alias):
            continue
        if words == alias or (len(words) == 2 and words == alias[::-1]):
            return True
        if (len(alias) == 2 and len(words) == 3 and words[0] == alias[0]
                and len(words[1]) > 1 and words[2] == alias[1]):
            return True
    return False


def _recipient(lines: list[str], names: list[list[str]], target: str) -> tuple[bool, bool, bool]:
    named = numbered = False
    explicit = any(_PARTY.search(s) or _OTHER.search(s) for s in lines)
    for i, line in enumerate(lines):
        following = lines[i + 1] if i + 1 < len(lines) else ""
        for m in _PARTY.finditer(line):
            if _OTHER.search(line[:m.start()]) and not re.search(r"\b(?:отправител\w*|sender)\b", line[:m.start()]):
                continue
            value = line[m.end():].strip(" :—-")
            if not value:
                value = following
            value = _FIELD.split(_OTHER.split(value, 1)[0], 1)[0].strip()
            if _MASK.search(value) or not _tokens(value) or _NUMBER.fullmatch(value):
                continue
            if not _matches(value, names):
                return False, False, True
            named = True
        if not explicit and not re.search(r"\d|[*•]", line):
            named |= _matches(line, names)

        # A support, sender or reference number is never proof of a payee.
        for label in _TEL.finditer(line):
            if _OTHER.search(line[:label.start()]):
                continue
            segment = line[label.end():].strip(" :—-")
            if not segment:
                segment = following
            segment = _OTHER.split(segment, 1)[0].strip()
            segment = re.sub(r"\s+\(?сбп\)?$", "", segment).strip()
            if _MASK.search(segment):
                continue
            match = _NUMBER.fullmatch(segment)
            if not match:
                # An embedded different number still conflicts with a name.
                if _NUMBER.search(segment):
                    return False, False, True
                continue
            digits = re.sub(r"\D", "", match.group())
            if len(digits) == 10:
                digits = "7" + digits
            elif digits.startswith("8"):
                digits = "7" + digits[1:]
            if len(target) != 11:
                continue
            if digits != target:
                return False, False, True
            numbered = True
    return named, numbered, False


def missing_status_basis(
    layouts: Iterable[str], aliases: Iterable[str], phone: str, amount: float,
    *, extract_amount, successful_status, failure,
) -> str:
    """Require one intact reading containing both the sum and identity."""
    names = [_tokens(s) for s in aliases]
    proofs = set()
    for block in layouts:
        lines = _clean_lines(block)
        joined = " ".join(lines)
        if _blocked(lines, successful_status, failure):
            return ""
        named, numbered, conflict = _recipient(lines, names, phone)
        if conflict:
            return ""
        value = extract_amount(block)
        if value is None and re.search(r"\b(?:сумма|итого|к зачислению|всего списано)\b.{0,50}\d", joined):
            return ""
        if value is not None and value != amount:
            return ""
        if value == amount:
            if named:
                proofs.add("name")
            if numbered:
                proofs.add("phone")
    return "name" if "name" in proofs else "phone" if "phone" in proofs else ""


# OCR can interleave the two printed columns, or read each one vertically.
# Keep the two initials and the amount tied to the same payee row.
_MASKED_ROW = re.compile(
    r"(?m)^сумма перевода\s+получатель\n"
    r"(?P<amount>(?:\d{1,3}(?: \d{3})+|\d+)(?:[.,]\d{1,2})?) rur\s+"
    r"(?P<family>[а-яa-z]{1,3})[*•]{2,}[а-яa-z] (?P<first>[а-яa-z])\. ?[а-яa-z]\.?$"
)
_MASKED_PHONE = re.compile(r"(?<![\d*•])(\d{3})[*•]{3}(\d{4})(?![\d*•])")
_DATE = re.compile(r"(?<!\d)(\d{1,2}[./-]\d{1,2}[./-]\d{4}\s+\d{1,2}:\d\d)(?::([0-5]\d))?\b(?!:\d)")
_LOOKALIKE = str.maketrans("abcehkmoptxy", "авсенкмортху")


def trim_screen_noise(block: str) -> str:
    """Only for RUR slips. Never strip a currency near a payment field."""
    lines = block.splitlines()
    for i, line in enumerate(lines[:3]):
        if re.search(r"сумма|перевод|получатель|итого|валют|счет|rur", line, re.I):
            break
        if "$" in line and (re.fullmatch(r"\s*\D{0,8}\$\D{0,8}", line)
                           or re.fullmatch(r"\s*\d\d?:\d\d\s+[^$]{1,35}\d\$[; )]*\D{0,4}", line)):
            lines[i] = line.replace("$", "")
    return "\n".join(lines)


def masked_amount(
    layouts: list[str], aliases: Iterable[str], phone: str,
    *, extract_amount, successful_status, failure,
) -> float | None:
    """Require the full payment row and the same evidence in every reading."""
    if len(phone) != 11 or not phone.startswith("7"):
        return None
    initials = {(words[0][0], words[1][0]) for name in aliases
                if len(words := _tokens(name)) == 2 and len(words[0]) > 1}
    confirmed = None
    minutes, seconds = set(), set()
    for block in layouts:
        lines = _clean_lines(block)
        text = "\n".join(lines)
        timestamps = _DATE.findall(text)
        # A generated-at timestamp may have lower precision than the transfer.
        minutes.update(minute for minute, _ in timestamps)
        seconds.update(second for _, second in timestamps if second)
        if (_blocked(lines, successful_status, failure) or not timestamps
                or len(minutes) != 1 or len(seconds) > 1):
            return None
        if len(timestamps) != 1 and not (
                len(timestamps) == 2 and "сформирована" in lines and "дата и время перевода" in text):
            return None
        numbers = _MASKED_PHONE.findall(text)
        if numbers != [(phone[1:4], phone[-4:])]:
            return None
        rows = list(_MASKED_ROW.finditer(text))
        if len(rows) != 1 or len(re.findall(r"\brur\b", text)) != 1:
            return None
        row = rows[0]
        if (row["first"].translate(_LOOKALIKE), row["family"][0].translate(_LOOKALIKE)) not in initials:
            return None
        after = text[row.end():].strip().splitlines()
        label = next((i for i, s in enumerate(after[:2])
                      if re.search(r"\bномер телефона получателя$", s)), None)
        if label is None or not any(_MASKED_PHONE.search(s) for s in after[label+1:label+3]):
            return None
        converted = _MASKED_ROW.sub(r"сумма перевода \g<amount> ₽", text)
        if _PARTY.search(converted) or _NUMBER.search(after[0]):
            return None
        value = extract_amount(converted)
        if value is None or (confirmed is not None and value != confirmed):
            return None
        confirmed = value
    return confirmed
