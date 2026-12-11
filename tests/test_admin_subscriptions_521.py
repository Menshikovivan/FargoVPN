from datetime import datetime, timedelta, timezone
import sys
from types import SimpleNamespace
from unittest.mock import patch

with patch.dict(sys.modules, {"config": sys.modules.get("config", SimpleNamespace())}):
    from services import subscription_report as report_service


NOW_SECONDS = 1_800_000_000
NOW_MS = NOW_SECONDS * 1000
DAY_MS = 86_400_000
YEKATERINBURG = timezone(timedelta(hours=5))


def _report(rows, expected_price=None):
    class Connection:
        def execute(self, sql, _params=()):
            return SimpleNamespace(fetchall=lambda: rows if "FROM users u" in sql else [])

    def render(page_no=1, filter_key="all"):
        prices = {row[2]: expected_price for row in rows}
        with patch.object(report_service.billing, "expected_payment_amounts", return_value=prices):
            return report_service.render(Connection(), page_no, filter_key, now_ms=NOW_MS)

    return render


def _row(tg_id, username="", notes="", expiry=0, *, has_sub=False, enabled=True, reminder=-1, family=False):
    return (username, "", tg_id, expiry, reminder, int(enabled), "uuid" if has_sub else "", "", "",
            tg_id, "", "uuid" if has_sub else "", "", 0, None, reminder, notes, tg_id if family else None)


def test_admin_report_groups_soon_active_expired_and_unpaid_with_safe_identity_links():
    rows = [
        _row(110, "expired", "", NOW_MS - DAY_MS, has_sub=True),
        _row(120, "active", "", NOW_MS + 20 * DAY_MS, has_sub=True),
        _row(130, "soon", "", NOW_MS + 2 * DAY_MS, has_sub=True),
        _row(140, "", "Ops <review>", 0, has_sub=False),
        _row(-1, "", "invalid id", 0, has_sub=True),
    ]
    text = _report(rows)()

    assert text.index("@soon") < text.index("@active") < text.index("@expired") < text.index("Ops &lt;review&gt;")
    assert 'href="tg://user?id=130"' in text
    assert 'href="tg://user?id=-1"' not in text
    assert "<code>-1</code>" in text
    assert "Период 30 дн." not in text  # no invented per-user tariff
    assert "Без подписки" in text


def test_subscription_pages_clamp_to_total_page():
    rows = [_row(100 + index, f"user{index}", has_sub=True, expiry=NOW_MS + (20 + index) * DAY_MS) for index in range(10)]
    report = _report(rows)
    assert "Страница 2/2" in report(999)
    assert "user9" in report(999)

def test_filters_narrow_report_but_active_includes_soon():
    rows = [_row(111,'soon',expiry=NOW_MS+2*DAY_MS,has_sub=True),
            _row(112,'active',expiry=NOW_MS+20*DAY_MS,has_sub=True),
            _row(113,'expired',expiry=NOW_MS-DAY_MS,has_sub=True)]
    report = _report(rows)
    active = report(1, 'active')
    assert '@soon' in active and '@active' in active and '@expired' not in active
    expired = report(1, 'expired')
    assert '@expired' in expired and '@soon' not in expired


def test_long_operator_note_is_bounded_before_html_rendering():
    text = _report([_row(777, notes="<comment>" * 1000)])()
    assert text.count("&lt;comment&gt;") <= 34
    assert "<comment>" not in text
    assert 'href="tg://user?id=777"' in text


def test_zero_day_reminder_is_not_misreported_as_not_sent():
    text = _report([_row(778, "active", expiry=NOW_MS + 30 * DAY_MS, has_sub=True, reminder=0)])()
    assert "Уведомление: за 0 дн." in text
    assert "Уведомление: не отправлялось" not in text


def test_report_distinguishes_two_expiries_on_the_same_local_date():
    morning = int(datetime(2027, 2, 1, 10, 25, 41, tzinfo=YEKATERINBURG).timestamp() * 1000)
    evening = morning + 13 * 3600 * 1000
    text = _report([
        _row(781, "morning", expiry=morning, has_sub=True, enabled=False),
        _row(782, "evening", expiry=evening, has_sub=True),
    ])()
    assert "01.02.2027 10:25:41 (Екатеринбург)" in text
    assert "01.02.2027 23:25:41 (Екатеринбург)" in text


def test_family_custom_renewal_amount_is_shown_without_claiming_purchase_period():
    text = _report([_row(779, "member", expiry=NOW_MS + 30 * DAY_MS, has_sub=True, family=True)], expected_price=400)()
    assert "Тип: Семейная · 400 ₽ к продлению · 🔔 Уведомление:" in text
    assert "Период 30 дн." not in text


def test_splitter_keeps_utf16_length_under_telegram_limit_at_boundary():
    text = ("🙂&amp;" * 900) + "\n"
    chunks = report_service.split_subscription_report(text, max_length=4096)
    assert "".join(chunks) == text
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 4096 for chunk in chunks)

def test_deferred_expiry_is_active_but_not_lifetime():
    text = _report([_row(790, "deferred", expiry=-30 * DAY_MS, has_sub=True)])(1, "active")
    assert "@deferred" in text
    assert "Ожидает первого подключения" in text and "После первого подключения" in text
    assert "Осталось: —" in text and "∞" not in text and "Активна · бессрочно" not in text
