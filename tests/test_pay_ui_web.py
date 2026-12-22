"""Use the real payment list and receipt handlers with an in-memory synthetic DB."""
from pathlib import Path
import re
import subprocess
import sys

import pytest


def _render(app):
    import base64
    import importlib.util
    import json
    import logging
    import sqlite3
    import types
    from unittest.mock import patch

    import psutil
    from fastapi.testclient import TestClient
    from itsdangerous import TimestampSigner

    sys.path.insert(0, str(app))
    spec = importlib.util.spec_from_file_location("config", app / "config.example.py")
    config = sys.modules["config"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    config.BOT_TOKEN = config.MASTER_API_TOKEN = config.WEB_PUBLIC_PREFIX = ""
    config.DB_PATH = ":memory:"
    from tempfile import TemporaryDirectory
    import atexit
    updates = TemporaryDirectory(prefix="fargo-panel-fixture-")
    atexit.register(updates.cleanup)
    config.UPDATE_DIR = Path(updates.name)
    if sys.platform == "win32":
        sys.modules["fcntl"] = types.ModuleType("fcntl")  # unused POSIX file locking
    with patch("logging.FileHandler", return_value=logging.NullHandler()), patch.object(
        psutil, "net_io_counters", return_value=types.SimpleNamespace(bytes_recv=0, bytes_sent=0)
    ):
        import webapp as web

    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE users(tg_id, username, display_name, notes);
        CREATE TABLE payments(
            id INTEGER PRIMARY KEY, tg_id DEFAULT 10, payer_tg_id DEFAULT 10,
            telegram_file_id DEFAULT 'sample', status DEFAULT 'pending', created_at DEFAULT CURRENT_TIMESTAMP,
            amount DEFAULT 300, expected_amount DEFAULT 300, receipt_amount, ocr_status, ocr_details,
            ocr_text, receipt_receiver, receipt_phone, receipt_date, last_error,
            quote_needs_review DEFAULT 0, auto_approved DEFAULT 0, purchased_days DEFAULT 30,
            activation_plan, activation_claim_v2
        );
        INSERT INTO payments(id, ocr_status, receipt_amount) VALUES
            (1, 'manual', 250), (2, 'error', NULL), (3, 'checking', NULL),
            (4, 'duplicate', 250), (5, 'passed', 600), (6, 'manual', NULL),
            (7, 'passed', 300), (8, 'not_checked', NULL), (9, 'manual', 0);
        UPDATE payments SET ocr_details='{"duplicate_payment_id":1}' WHERE id=4;
        UPDATE payments SET payer_tg_id=20, expected_amount=600, quote_needs_review=1 WHERE id=5;
        UPDATE payments SET ocr_text='250 USD', ocr_details='{"reasons":["Другая валюта"]}' WHERE id=6;
        UPDATE payments SET status='approved', auto_approved=1 WHERE id=7;
        UPDATE payments SET expected_amount=NULL WHERE id=8;
    """)
    web.database = lambda: db
    web.update_banner = lambda: ""
    web.user_events.unread_messages_summary = lambda **kw: {"total": 0}
    if "--check" in sys.argv:
        with patch.object(web, "migrate_database") as migrate:
            for starts in (1, 2):
                with TestClient(web.app):
                    assert migrate.call_count == starts
                assert migrate.call_count == starts
    client = TestClient(web.app)
    session = dict(auth=True, auth_version=web.auth_credentials_version(), user="demo", csrf_token="fixture")
    signature = TimestampSigner(config.WEB_SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode()))
    client.cookies.set("session", signature.decode())

    def save(name, url, headers=None):
        response = client.get(url, headers=headers)
        assert response.status_code == 200, (url, response.status_code)
        Path(f"{name}.html").write_bytes(response.content)

    save("queue", "/payments")
    save("fragment", "/payments", {"X-Fargo-Fragment": "payments"})
    save("history", "/payments?view=history")
    for payment_id in range(1, 10):
        save(payment_id, f"/payments/{payment_id}/receipt")
    save("review", "/payments/1/review?decision=approve")
    save("review-family", "/payments/5/review?decision=approve-original")
    save("review-decline", "/payments/1/review?decision=decline")
    if "--check" in sys.argv:
        from panel_flow_checks import check_decisions, check_paging, check_large_list, check_manual_sync
        check_manual_sync(client, web, db)
        check_decisions(client, web, db)
        check_paging(client, db)
        check_large_list(client, web)
    if "--browser" in sys.argv:
        from panel_flow_checks import browser_fixtures
        browser_fixtures(client, web, db, save)
    db.close()


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    directory = tmp_path_factory.mktemp("payments-ui")
    app = Path(__file__).resolve().parents[1] / "app"
    subprocess.run([sys.executable, "-I", "-B", __file__, app, "--check"], cwd=directory, check=True)
    return {p.stem: p.read_text(encoding="utf-8") for p in directory.glob("*.html")}


def _row(page, payment_id):
    return page.split(f'data-payment-id="{payment_id}"', 1)[1].split("</tr>", 1)[0]


@pytest.mark.parametrize("payment_id,price,observed", [
    (1, "300 ₽", "250 ₽"), (2, "300 ₽", "Не распознано"), (3, "300 ₽", "Сумма уточняется"),
    (4, "300 ₽", "250 ₽"), (5, "600 ₽", "600 ₽"), (6, "300 ₽", "Не распознано"),
    (7, "300 ₽", "300 ₽"), (8, "300 ₽", "Не распознано"), (9, "300 ₽", "0 ₽"),
])
def test_price_and_ocr_are_distinct(pages, payment_id, price, observed):
    locations = ("history",) if payment_id == 7 else ("queue", "fragment")
    for content in [pages[str(payment_id)], *(_row(pages[name], payment_id) for name in locations)]:
        body = " ".join(re.sub("<[^>]+>", " ", content).split())
        assert f"По тарифу {price} На чеке {observed}" in body
        if observed != price:
            assert body.count(price) == 1


def test_family_duplicate_foreign_currency_and_auto_history(pages):
    duplicate = _row(pages["queue"], 4)
    assert "Дубликат" in duplicate and "/approve" not in duplicate
    assert "платежом #1" in pages["4"]
    family = _row(pages["queue"], 5)
    assert "Плательщик" in family and "/payments/5/approve-original" in family
    assert 'name="confirm_original"' in pages["review-family"]
    assert "250 USD" in pages["6"] and "250 ₽" not in pages["6"]
    assert "Автоматически" in _row(pages["history"], 7)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    _render(Path(sys.argv[1]))
