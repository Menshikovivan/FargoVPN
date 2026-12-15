"""Synthetic HTTP checks run inside test_pay_ui_web's isolated process."""
from pathlib import Path
from contextlib import nullcontext
import re
from unittest.mock import patch


def browser_fixtures(client, web, db, save):
    db.execute("INSERT INTO payments(id,status,ocr_status) VALUES (10,'processing','manual')")
    save("editing", "/payments")
    save("edited-fragment", "/payments", {"X-Fargo-Fragment": "payments"})
    web.can_publish_update = lambda request: True
    web.update_manager.read_status = lambda: {"state":"idle"}
    web.update_manager.cached_update_info = lambda: {}
    web.update_manager.list_preupdate_backups = lambda: []
    web.update_manager.latest_local_update = lambda: None
    save("updates", "/updates")
    save("logs", "/logs")
    chat = dict(tg_id=123, username="demo", last_event_id=0, incoming_events=0, outgoing_events=0)
    web.user_events.conversation_users = lambda **kw: [chat]
    web.user_events.count_events = lambda **kw: 0
    web.user_events.all_events = lambda **kw: []
    web.get_user = lambda tg_id: chat
    web._safe_message_log = web.audit = lambda *a, **k: None
    web.telegram_send = lambda tg_id, text, **kw: (
        True, "ok", dict(id=9001, tg_id=tg_id, text=text, direction="out", message_kind="message"))
    save("messages", "/messages?tg_id=123")
    result = client.post("/users/123/message", data={"message":"Привет"},
                         headers={"X-CSRF-Token":"fixture", "Accept":"application/json"})
    assert result.status_code == 200 and result.json()["event"]["text"] == "Привет"
    Path("echo.json").write_bytes(result.content)
    check_large_list(client, web)


def check_manual_sync(client, web, db):
    db.executescript("""
        ALTER TABLE users ADD COLUMN enable INTEGER;
        ALTER TABLE users ADD COLUMN email TEXT;
        INSERT INTO users(tg_id,enable,email) VALUES (42,1,'local@example.test');
        CREATE TABLE telegram_profile_links(profile_tg_id,telegram_id);
        CREATE TABLE xui_sync_state(source TEXT PRIMARY KEY,issued INTEGER,applied INTEGER);
        INSERT INTO xui_sync_state VALUES ('users',1,0);
    """)
    web.get_user = lambda tg_id: dict(db.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone())
    web.subscriptions._subscription_identity_lock_sync = lambda *a: nullcontext()
    web.audit = web.user_events.safe_record_event = lambda *a, **k: None
    web.set_client_status_sync = web.delete_client_sync = lambda *a, **k: None
    csrf = {"X-CSRF-Token":"fixture"}
    with patch.object(web, "fetch_and_sync", side_effect=TimeoutError("PRIVATE-TIMEOUT")) as refresh:
        result = client.post("/users/42/toggle", headers=csrf, follow_redirects=False)
        assert result.status_code == 303 and refresh.call_count == 1
        assert db.execute("SELECT enable FROM users WHERE tg_id=42").fetchone()[0] == 0
        assert db.execute("SELECT applied FROM xui_sync_state").fetchone()[0] == 2
        assert not db.in_transaction
        result = client.post("/users/42/delete", headers=csrf, follow_redirects=False)
        assert result.status_code == 303
        assert db.execute("SELECT * FROM users WHERE tg_id=42").fetchone() is None
        assert db.execute("SELECT applied FROM xui_sync_state").fetchone()[0] == 3
        assert not db.in_transaction


def check_decisions(client, web, db):
    seen = []

    def finish(payment_id, decision):
        seen.append((payment_id, decision))
        db.execute("UPDATE payments SET status=? WHERE id=?", (decision, payment_id))

    def approve(payment_id, *, accept_original_quote=False):
        assert accept_original_quote == (payment_id == 5)
        finish(payment_id, "approved")
        return True, "ok"

    def decline(payment_id, *args, **kwargs):
        finish(payment_id, "declined")
        return {"tg_id": 10}

    web.approve_payment_logic = approve
    web.decline_payment_sync = decline
    web.telegram_send = lambda *a, **k: (True, "")
    web.audit = lambda *a: None
    csrf = {"csrf_token": "fixture"}

    def first(pid, action):
        path = f"/payments/{pid}/{action}"
        result = client.post(path, data=csrf)
        assert result.status_code == 200 and result.url.path == f"/payments/{pid}/review"
        token = re.search('name="review_token" value="([^"]+)"', result.text)[1]
        assert f"Заявка #{pid}" in result.text and "30 дн." in result.text
        assert "Профиль <strong>10" in result.text and "Плательщик <strong>" in result.text
        return path, {**csrf, "review_token": token,
                      "confirm_original" if action == "approve-original" else "confirmed": "1"}

    path, form = first(1, "approve")
    assert client.get("/payments").status_code == 200 and not seen  # cancel
    assert client.post(path, data={**form, "csrf_token": ""}).status_code == 403
    assert client.post(path, data={**form, "confirmed": ""}).status_code == 200
    client.post("/payments/1/decline", data=form)
    client.post("/payments/2/approve", data=form)
    client.post(path, data={**form, "review_token": "0.bad"})
    with patch("services.panel_payments.time") as clock:
        clock.time.return_value = 200
        old = first(1, "approve")[1]
    client.post(path, data=old)
    assert not seen
    for pid in (3, 4, 5, 7):
        assert client.post(f"/payments/{pid}/approve", data=csrf).url.path == "/payments"
    assert client.post("/payments/4/approve-original", data=csrf).url.path == "/payments"
    # A changed quote or decision by another operator invalidates the signed snapshot.
    db.execute("UPDATE payments SET expected_amount=900 WHERE id=1")
    client.post(path, data=form)
    db.execute("UPDATE payments SET expected_amount=300 WHERE id=1")
    path, form = first(6, "decline")
    db.execute("UPDATE payments SET status='approved' WHERE id=6")
    client.post(path, data=form)
    assert not seen
    for pid, action in ((1, "approve"), (2, "decline"), (5, "approve-original")):
        path, form = first(pid, action)
        before = len(seen)
        client.post(path, data=form)
        client.post(path, data=form)
        assert len(seen) == before + 1
    assert seen == [(1, "approved"), (2, "declined"), (5, "approved")]


def check_paging(client, db):
    db.executemany("INSERT INTO payments(id,status,ocr_status) VALUES (?,?, 'manual')",
                   [(i, "approved" if i < 160 else "pending") for i in range(100, 220)])
    for view in ("queue", "history"):
        suffix = f"?view={view}&page_number=2"
        page = client.get("/payments" + suffix)
        link = re.search(r'href="(/payments/\d+/receipt[^"]*)"', page.text)[1]
        assert link.endswith(suffix.replace("&", "&amp;"))
        detail = client.get(link.replace("&amp;", "&"))
        assert 'href="/payments' + suffix.replace("&", "&amp;") + '">Назад' in detail.text
    assert client.get("/payments/1/receipt?view=//outside.test&page_number=-2").text.find("outside.test") == -1
    assert client.get("/payments?page_number=overflow").status_code == 200
    assert client.get("/payments?page_number=800000").url.params["page_number"] == "2"
    keep = "/payments/218/decline?view=queue&page_number=2"
    preview = client.post(keep, data={"csrf_token": "fixture"}, headers={"X-Fargo-Navigate": "1"})
    assert preview.status_code == 200 and "/payments/218/review" in preview.headers["X-Fargo-Location"]
    step = client.get(preview.headers["X-Fargo-Location"])
    token = re.search('name="review_token" value="([^"]+)"', step.text)[1]
    saved = client.post(keep, data={"csrf_token": "fixture", "review_token":token, "confirmed":"1"})
    assert saved.url.params["page_number"] == "2" and saved.url.params["view"] == "queue"
    path = "/payments/219/decline?view=queue&page_number=2"
    step = client.post(path, data={"csrf_token": "fixture"})
    token = re.search('name="review_token" value="([^"]+)"', step.text)[1]
    db.execute("DELETE FROM payments WHERE id BETWEEN 160 AND 216")
    response = client.post(path, data={"csrf_token":"fixture", "review_token":token, "confirmed":"1"})
    assert response.url.path == "/payments" and not response.url.query


def check_large_list(client, web):
    rows = [
        dict(tg_id=i, username=f"client{i:05d}", email=f"mail{i:05d}@example.test",
             traffic_used=i, up=i, down=0, quota_remaining=None, remaining_days=100,
             enable=True, online=i % 2 == 0, registered_at="2026-12-15",
             sub_id="SECRET-SYNTHETIC", uuid="NOT-FOR-PANEL")
        for i in range(5511, 0, -1)
    ]
    web.live_users = lambda: (rows, {"stale": True, "error": "PRIVATE-ERROR"})
    page = client.get("/users")
    assert page.status_code == 200 and len(page.content) < 350_000
    assert page.text.count('class="user-row"') == 50
    assert 'data-user-tg-id="1"' in page.text and "client05511" not in page.text
    assert all(value not in page.text for value in ("SECRET-SYNTHETIC", "NOT-FOR-PANEL", "PRIVATE-ERROR"))
    assert 'action="/users/1/days"' in page.text and 'class="row-more"' in page.text
    assert 'href="/users">Сбросить' in page.text and 'method="get" action="/users"' in page.text
    Path("users.html").write_bytes(page.content)
    rows.reverse()
    page2 = client.get("/users?page_number=2&all_actions=1")
    assert page2.text.count('class="user-row"') == 50
    assert 'data-user-tg-id="51"' in page2.text and 'data-user-tg-id="50"' not in page2.text
    last = client.get("/users?q=CLIENT05511")
    Path("last-user.html").write_bytes(last.content)
    assert last.text.count('class="user-row"') == 1
    assert 'data-user-tg-id="5511"' in last.text and 'action="/users/5511/days"' in last.text
    assert 'data-user-tg-id="5511"' in client.get("/users?page_number=9999").text
    assert 'data-user-tg-id="5511"' not in client.get("/users?status=online").text
    assert 'class="user-row"' not in client.get("/users?registered_from=2026-12-16").text
    ordered = client.get("/users?sort=traffic&order=desc&registered_to=2026-12-15")
    assert 'data-user-tg-id="5511"' in ordered.text and 'order=desc' in ordered.text
    assert "<img src=x>" not in client.get("/users", params={"q": "<img src=x>"}).text
    client.cookies.clear()
    for route in ("/users", "/payments", "/payments/3/review?decision=decline"):
        denied = client.get(route, follow_redirects=False)
        assert denied.status_code in {302, 303, 307, 401}
        assert "client00001" not in denied.text and "review_token" not in denied.text
