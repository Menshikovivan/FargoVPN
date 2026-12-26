"""Unknown expiry and explicit zero must stay distinct in the badge and cabinet."""
import pytest

from test_cabinet_status_render_542 import NOW, render


@pytest.mark.parametrize("family", [False, True])
@pytest.mark.parametrize("value,known", [
    (None, True), ("", True), ("invalid", True), (False, True), (0.25, True), (0, False),
])
def test_unknown_term_never_displays_unlimited(family, value, known):
    profile = dict(tg_id=102, uuid="fixture", expiry_known=known, expiry_time=0 if family else value,
                   family_subscription=family, family_owner_has_subscription=family,
                   family_owner_expiry_time=value if family else 0)
    original = dict(profile)
    output, billing = render(profile)
    label = "Семейная · срок не указан" if family else "Срок не указан"
    assert billing.subscription_label(profile, NOW) == label
    assert f'<span class="badge warn">{label}</span>' in output
    assert "∞" not in output and "бессроч" not in output.casefold()
    assert profile == original


@pytest.mark.parametrize("fields,expected", [
    ({}, "Срок не указан"),
    ({"expiry_time": 0}, "Бессрочная подписка"),
    ({"expiry_time": "0"}, "Бессрочная подписка"),
    ({"expiry_time": NOW + 1000}, "Подписка активна"),
    ({"enable": False}, "Доступ отключён"),
])
def test_ordinary_term_display(fields, expected):
    profile = dict(tg_id=102, sub_id="fixture", **fields)
    output, billing = render(profile)
    assert billing.subscription_label(profile, NOW) == expected
    assert expected in output
    assert ("∞" in output) == (expected == "Бессрочная подписка")


def test_deferred_start_remains_distinct_from_zero():
    _, billing = render({"tg_id": 102, "sub_id": "fixture"})
    assert billing.subscription_label({"uuid": "fixture", "expiry_time": -86400000}) == "Ожидает первого подключения"
