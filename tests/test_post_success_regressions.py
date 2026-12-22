from __future__ import annotations

import ast
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1] / "app"
WEB = (ROOT / "webapp.py").read_text(encoding="utf-8")


def func(name: str) -> str:
    tree = ast.parse(WEB)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(WEB, node) or ""
    raise AssertionError(name)


def test_panel_message_success_is_not_coupled_to_compatibility_log():
    src = func("message_user")
    assert "_safe_message_log, actor, tg_id" in src
    assert "background_tasks.add_task(audit" in src
    assert "return_event=True" in src
    assert "_safe_event_for_id(" in WEB
    assert "return JSONResponse({\"ok\": True" in src
    assert "with database() as connection:" not in src


def test_message_transport_journal_is_best_effort():
    src = func("telegram_send")
    assert "_journal_outgoing(" in src
    assert "background_tasks: BackgroundTasks | None = None" in src


def test_media_transport_journal_is_best_effort():
    src = func("telegram_send_media")
    assert "_journal_outgoing(" in src
    assert "def journal_media" in src
    assert "message_journal.record_outgoing_sync(" not in src


def test_create_user_does_not_turn_post_creation_sync_failure_into_502():
    src = func("create_user")
    assert "ensure_subscription_sync(" in src
    assert "trust_username=(parsed <= 0)" in src
    assert "None if parsed > 0 else username" in src
    assert "fetch_and_sync(force=True" in src
    assert "sync_warning =" in src
    assert "auth_warning =" in src


def test_xui_placeholder_merge_never_promotes_a_local_display_name_to_telegram_username():
    source = (ROOT / "services/xui_api.py").read_text(encoding="utf-8")
    assert 'source_username = normalize_username(row.get("username")' not in source
    assert "Never promote it to a Telegram" in source
    assert "UPDATE users SET username=NULL WHERE tg_id=?" in source
    assert "or not old_identity_source" in source
    assert 'str(old.get("identity_source") or "") != "3x-ui"' not in source
    assert "Keep stronger identity provenance" in source


def test_adjust_days_distinguishes_remote_success_from_local_sync_failures():
    src = func("adjust_days")
    assert src.index("change_client_days_sync(") < src.index("local_warning =")
    assert "fetch_and_sync(force=True" in src
    assert "sync_warning =" in src
    assert "warning_text = local_warning + sync_warning" in src


def test_toggle_user_distinguishes_remote_success_from_refresh_failure():
    src = func("toggle_user")
    assert "set_client_status_sync(" in src
    assert "fetch_and_sync(force=True" in src
    assert "sync_warning =" in src


@pytest.mark.parametrize("failure", [None, "remote", "fence", "local"])
def test_delete_user_logs_deletion_only_after_primary_operation(monkeypatch, failure):
    src = func("delete_user")
    assert src.index("delete_client_sync(") < src.index('event_type="user_deleted"')
    calls = []
    events = []
    flashes = []
    logger = Mock()
    private = "private-error-do-not-echo"

    def operation(name):
        calls.append(name)
        if failure == name:
            raise OSError(private)

    def execute(sql, params):
        assert sql == "DELETE FROM users WHERE tg_id=?" and params == (42,)
        operation("local")

    db = SimpleNamespace(execute=execute)

    def mark(connection):
        assert connection is db
        operation("fence")

    def record(tg_id, **kwargs):
        assert tg_id == 42
        operation("event")
        events.append(kwargs)

    monkeypatch.setitem(sys.modules, "services.xui_api", SimpleNamespace(mark_panel_change=mark))
    scope = dict(
        Request=object, HTTPException=RuntimeError, config=SimpleNamespace(DB_PATH="unused"),
        require_auth=lambda req: None, public_path=str, RedirectResponse=lambda path, code: (path, code),
        subscriptions=SimpleNamespace(_subscription_identity_lock_sync=lambda *a: nullcontext()),
        database=lambda: nullcontext(db), _privacy_family_guard=lambda *a: None,
        get_user=lambda tg_id: {"email": "demo@example.test", "username": "demo"},
        delete_client_sync=lambda *a, **k: operation("remote"), LOGGER=logger,
        audit=lambda *a: operation("audit"), user_events=SimpleNamespace(safe_record_event=record),
        set_flash=lambda req, text, kind: flashes.append((text, kind)),
    )
    exec(compile(src, "actual-delete-user", "exec"), scope)
    request = SimpleNamespace(session={"user": "test-admin"})
    if failure == "remote":
        with pytest.raises(RuntimeError) as caught:
            scope["delete_user"](request, 42)
        assert caught.value.args[0] == 502 and private not in str(caught.value)
        assert calls == ["remote"] and not events and not flashes
        return
    assert scope["delete_user"](request, 42) == ("/users", 303)
    writes = ["fence"] if failure == "fence" else ["fence", "local"]
    assert calls == ["remote", *writes, "audit", "event"]
    assert len(events) == len(flashes) == 1 and events[0]["event_type"] == "user_deleted"
    message, kind = flashes[0]
    if failure:
        assert kind == "warn" and message.startswith("Профиль удалён в 3x-ui.")
        assert "Не удалось подтвердить удаление из локальной базы" in message
        assert "Сверьте запись" in message and "Пользователь удалён" not in message
        assert events[0]["metadata"]["local_warning"] == message
        assert "локальная запись требует сверки" in events[0]["text"]
        logger.warning.assert_called_once()
    else:
        assert (message, kind) == ("Пользователь удалён", "good")
        assert not events[0]["metadata"]["local_warning"]
        assert "из 3x-ui и локальной базы" in events[0]["text"]
    assert private not in str((events, flashes, logger.mock_calls))


def test_comment_update_distinguishes_3xui_from_local_bookkeeping():
    src = func("user_comment_update")
    assert "local_warning =" in src
    assert "3x-ui обновлён, но локальная заметка" in src


def test_bind_telegram_reports_partial_secondary_failures_as_warning():
    src = func("bind_telegram_user")
    assert "warnings: list[str] = []" in src
    assert "3x-ui не обновлена автоматически" in src
    assert "авторизация Telegram не обновлена" in src


def test_update_status_reads_are_best_effort_after_jobs_start():
    for name in ("updates_upload_and_apply", "updates_apply"):
        src = func(name)
        assert "start_update_job(" in src
        assert "update_manager.read_status()" in src
    src = func("updates_publish")
    assert "start_publish_job(" in src
    assert "audit(actor, " in src


def test_manual_rollback_routes_are_not_exposed_from_panel():
    assert 'def updates_force_version' not in WEB
    assert 'def updates_rollback' not in WEB
    assert '/updates/force-version' not in WEB
    assert '/updates/rollback' not in WEB
    assert '/api/updates/releases' not in WEB


def test_restart_service_does_not_emit_unhandled_500_on_systemd_run_failure():
    src = func("restart_service")
    assert "try:\n        schedule_restart(" in src
    assert "Не удалось запланировать перезапуск служб" in src


def test_audit_is_already_best_effort_and_remains_non_fatal():
    log = Mock()
    namespace = {"database": Mock(side_effect=RuntimeError("private-detail")), "LOGGER": log}
    exec(func("audit"), namespace)
    assert namespace["audit"]("private-actor", "private-action") is None
    log.warning.assert_called_once()
    assert "private" not in repr(log.warning.call_args)
    assert "RuntimeError" in repr(log.warning.call_args)
