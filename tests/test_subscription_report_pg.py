"""Verify the paged report against the scalar billing API on a disposable PostgreSQL."""
from test_billing_concurrency_pg import app, sample, pytestmark


def test_page_price_and_query_count_in_postgres(app, sample):
    from services import subscription_report

    ids, sql = sample
    billing = app["billing"]
    for member, owner in ((0, 0), (1, 0), (2, 0), (3, 3), (4, 3), (5, 5), (6, 5)):
        sql("INSERT INTO telegram_profile_links(telegram_id,profile_tg_id) VALUES(?,?)",
            (ids[member], ids[owner]))
    for idx, price in ((1, 333), (3, 777), (5, 0)):
        sql("UPDATE users SET custom_payment_price=? WHERE tg_id=?", (price, ids[idx]))
    expected = {user: billing.expected_payment_amount(user) for user in ids}
    assert list(expected.values()) == [600, 600, 600, 777, 777, 0, 0, 200]

    with app["db"].connect() as con:
        class Trace:
            def __init__(self):
                self.calls = []

            def execute(self, query, args=()):
                self.calls.append((query, args))
                return con.execute(query, args)

        trace = Trace()
        assert billing.expected_payment_amounts(trace, []) == {}
        assert trace.calls == []
        assert billing.expected_payment_amounts(trace, ids + ids) == expected
        assert len(trace.calls) == 1
        trace.calls.clear()
        text = subscription_report.render(trace)
        assert len(trace.calls) == 3
        assert len(trace.calls[-1][1]) <= 8
        assert "Страница 1/" in text
        # A query error in a best-effort lookup would leave the PG transaction aborted.
        assert con.execute("SELECT 1").fetchone()[0] == 1
