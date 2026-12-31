#!/usr/bin/env python3
"""Detached Telegram broadcast worker used by the web panel."""
from __future__ import annotations

import db as database_adapter

import argparse
import json
import os
import re
import signal
import math
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

import broadcast_manager
from broadcast_checkpoint import Cursor, file_digest
import config
import message_journal
from worker_push import worker_notifier


def _extract_file_id(kind: str, payload: dict[str, Any]) -> str:
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        return ""
    if kind == "photo":
        photos = result.get("photo")
        if isinstance(photos, list) and photos and isinstance(photos[-1], dict):
            return str(photos[-1].get("file_id") or "")
    item = result.get(kind)
    return str(item.get("file_id") or "") if isinstance(item, dict) else ""


def _telegram_call(
    client: httpx.Client,
    method: str,
    *,
    data: dict[str, Any],
    files: dict[str, Any] | None = None,
    retry=None,
) -> tuple[bool, dict[str, Any], str]:
    endpoint = f"https://api.telegram.org/bot{config.BOT_TOKEN}/{method}"
    last_error = "Неизвестная ошибка Telegram"
    for attempt in range(4):
        try:
            if files:
                for value in files.values():
                    try:
                        handle = value[1] if isinstance(value, tuple) and len(value) > 1 else None
                        if handle is not None and hasattr(handle, "seek"):
                            handle.seek(0)
                    except (OSError, ValueError):
                        pass
            response = client.post(endpoint, data=data, files=files)
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            if not isinstance(payload, dict) or response.status_code >= 500:
                return False, {"_uncertain": True}, "Ответ Telegram не подтверждён"
            if response.status_code == 200 and payload.get("ok") is True:
                return True, payload, "OK"
            if payload.get("ok") is not False or not 400 <= response.status_code < 500:
                return False, {"_uncertain": True}, "Ответ Telegram не подтверждён"
            description = str(payload.get("description") or f"Telegram HTTP {response.status_code}")
            if isinstance(payload, dict):
                payload["_http_status"] = int(response.status_code)
            last_error = description
            retry_after = 0
            parameters = payload.get("parameters") if isinstance(payload, dict) else None
            if isinstance(parameters, dict):
                try:
                    retry_after = int(parameters.get("retry_after") or 0)
                except (TypeError, ValueError):
                    retry_after = 0
            if response.status_code == 429:
                delay = max(1, retry_after)
                if delay > 3600 or attempt == 3:
                    # Do not bypass the cooldown by POSTing to the next recipient.
                    return False, {"_http_status": 429, "_cooldown": delay}, description
                (retry or time.sleep)(delay)
                continue
            return False, payload, description
        except httpx.RequestError as error:
            # A read/write failure may occur after Telegram accepted the POST.
            # Only pre-send failures are safe to retry.
            if not isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                return False, {"_uncertain": True}, "Нет подтверждения Telegram"
            last_error = "Не удалось подключиться к Telegram"
            if attempt < 3:
                (retry or time.sleep)(1 + attempt)
                continue
            return False, {"_offline": True}, last_error
    return False, {}, last_error


def _is_terminal_recipient_error(status_code: int, detail: str) -> bool:
    """Return True for Telegram errors that prove the chat is unavailable."""
    if int(status_code or 0) == 403:
        return True
    value = str(detail or "").lower()
    return any(
        phrase in value
        for phrase in (
            "bot was blocked",
            "chat not found",
            "user is deactivated",
            "bot was kicked",
            "forbidden",
        )
    )


def _set_telegram_delivery_state(tg_id: int, *, available: bool, reason: str = "") -> None:
    """Persist chat availability; failure here must never fail the broadcast."""
    try:
        connection = database_adapter.connect(str(config.DB_PATH), timeout=20)
        try:
            if available:
                connection.execute(
                    "UPDATE users SET telegram_available=1, telegram_unavailable_at=NULL, telegram_unavailable_reason=NULL WHERE tg_id=?",
                    (int(tg_id),),
                )
            else:
                connection.execute(
                    "UPDATE users SET telegram_available=0, telegram_unavailable_at=CURRENT_TIMESTAMP, telegram_unavailable_reason=? WHERE tg_id=?",
                    (str(reason or "Telegram chat недоступен")[:1200], int(tg_id)),
                )
            connection.commit()
        finally:
            connection.close()
    except Exception:
        # Delivery result remains authoritative; availability is observability only.
        traceback.print_exc()


def _record_result(manifest: dict[str, Any], cursor: Cursor) -> None:
    """Write one compact broadcast audit row; per-recipient message rows are journalled inline."""
    if not cursor.processed:
        return
    job_id = str(manifest.get("job_id") or "")
    try:
        connection = database_adapter.connect(str(config.DB_PATH), timeout=30)
        try:
            connection.execute(
                "INSERT INTO audit_log(actor,action,details) VALUES(?,?,?)",
                (str(manifest.get("actor") or "web"), "broadcast_finished", json.dumps({"job_id": job_id, "delivered": cursor.delivered, "failed": cursor.failed, "uncertain": cursor.uncertain}, ensure_ascii=False)[:4000]),
            )
            connection.commit()
        finally:
            connection.close()
    except Exception:
        pass


def _journal_text(manifest: dict[str, Any]) -> str:
    kind = str(manifest.get("kind") or "text")
    message = str(manifest.get("message") or "")
    filename = str(manifest.get("filename") or "")
    return message or {
        "photo": f"[Массовая рассылка: фото {filename}]",
        "video": f"[Массовая рассылка: видео {filename}]",
        "document": f"[Массовая рассылка: документ {filename}]",
    }.get(kind, "[Массовая рассылка]")

def _journal_message_id(payload: dict[str, Any]) -> int | None:
    result = payload.get("result") if isinstance(payload, dict) else None
    if isinstance(result, dict):
        try:
            return int(result.get("message_id") or 0) or None
        except (TypeError, ValueError):
            return None
    return None


_stopping = False


class _Paused(Exception):
    """Stop before taking the next recipient when systemd shuts down."""


def _stop(signum, frame) -> None:
    global _stopping
    _stopping = True


def _wait(seconds: float) -> None:
    while seconds > 0 and not _stopping:
        part = min(1.0, seconds)
        time.sleep(part)
        seconds -= part
    if _stopping:
        raise _Paused


def _send(client, manifest, cursor: Cursor, directory: Path, tg_id: int):
    kind = manifest["kind"]
    text = manifest["message"]
    data = {"chat_id": tg_id}

    def begin():
        _wait(max(0, cursor.retry_at - time.time()))
        cursor.retry_at = 0
        cursor.in_flight = True
        cursor.save(directory)
        if _stopping:
            cursor.in_flight = False
            cursor.save(directory)
            raise _Paused

    def retry(seconds):
        # A confirmed rate-limit rejection (or pre-connect failure) leaves
        # this recipient pending. A restart must also respect the cooldown.
        cursor.in_flight = False
        cursor.retry_at = math.ceil(time.time() + seconds)
        cursor.save(directory)
        begin()

    if kind == "text":
        data["text"] = text
        begin()
        return _telegram_call(client, "sendMessage", data=data, retry=retry)
    method = {"photo": "sendPhoto", "video": "sendVideo", "document": "sendDocument"}[kind]
    if text:
        data["caption"] = text
    if cursor.file_id:
        data[kind] = cursor.file_id
        begin()
        return _telegram_call(client, method, data=data, retry=retry)
    attachment = Path(manifest["payload_path"])
    if (attachment.parent != directory or attachment.is_symlink()
            or file_digest(attachment) != manifest["payload_sha256"]):
        raise ValueError("Invalid broadcast attachment")
    with attachment.open("rb") as handle:
        files = {kind: (manifest["filename"], handle, manifest["content_type"] or "application/octet-stream")}
        begin()
        return _telegram_call(client, method, data=data, files=files, retry=retry)


def _observe(manifest, item, outcome, payload, detail):
    """Observers cannot roll back a recorded send or cause another POST."""
    tg_id = int(item["tg_id"])
    ok = outcome == "delivered"
    if ok:
        _set_telegram_delivery_state(tg_id, available=True)
    elif outcome == "failed" and _is_terminal_recipient_error(payload.get("_http_status", 0), detail):
        _set_telegram_delivery_state(tg_id, available=False, reason=detail)
    try:
        message_journal.record_outgoing_sync(
            tg_id, username=str(item.get("username") or ""), event_type="broadcast_message",
            text=_journal_text(manifest), actor=manifest.get("actor") or "web", success=ok,
            message_kind="service", delivery_status="unknown" if outcome == "uncertain" else outcome,
            delivery_error="" if ok else detail,
            metadata={"broadcast_job": manifest["job_id"], "kind": manifest["kind"]},
            telegram_message_id=_journal_message_id(payload) if ok else None,
        )
    except Exception:
        print("Не удалось дополнить журнал рассылки", flush=True)


_push_result = worker_notifier(__name__)


def _report_to_admin(manifest, text, counts):
    """Update the confirmation message only. Never send another broadcast."""
    chat = manifest.get("admin_chat_id")
    message = manifest.get("admin_message_id")
    if not chat or not message:
        return
    try:
        with httpx.Client(timeout=8.0) as client:
            client.post(f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText",
                        data={"chat_id": chat, "message_id": message, "text": text + "\n\nМеню — /admin"})
    except Exception:
        print("Не удалось обновить сообщение администратора", flush=True)
    if counts:
        try:
            import user_events
            actor = manifest["actor"]
            user_events.safe_record_event(
                int(actor.removeprefix("admin:")), direction="system", event_type="broadcast_completed",
                text=text, actor=actor, metadata=counts, db_path=config.DB_PATH,
            )
        except Exception:
            print("Не удалось дополнить журнал администратора", flush=True)


def _counts(cursor, total):
    return dict(total=total, processed=cursor.processed, delivered=cursor.delivered,
                failed=cursor.failed, uncertain=cursor.uncertain, resume_count=cursor.resume_count)


def _progress(cursor, total, message):
    return dict(progress=max(3, min(99, cursor.processed * 100 // total)),
                message=message, **_counts(cursor, total))

def _deliver(job_id, manifest, status, *, resume):
    directory = broadcast_manager.job_dir(job_id)
    recipients = manifest["recipients"]
    total = len(recipients)
    cursor = Cursor.load(directory, manifest, status)
    if resume or status["state"] == "running":
        cursor.resume_count += 1
        cursor.save(directory)

    if cursor.in_flight:
        # A POST was possible. Retrying could duplicate it, even if the
        # previous process died before recording an entry in the DB.
        item = recipients[cursor.processed]
        cursor.in_flight = False
        cursor.uncertain += 1
        cursor.save(directory)
        _observe(manifest, item, "uncertain", {}, "Перезагрузка во время отправки")

    broadcast_manager.write_status(
        job_id, "running", **_progress(cursor, total, f"Обработано {cursor.processed} из {total}"),
        worker_pid=os.getpid(), started_at=status.get("started_at") or _now(), error="",
    )
    with httpx.Client(timeout=httpx.Timeout(120.0, connect=20.0)) as client:
        for item in recipients[cursor.processed:]:
            _wait(0)
            ok, payload, detail = _send(client, manifest, cursor, directory, int(item["tg_id"]))
            cursor.in_flight = False
            if not ok and payload.get("_http_status") == 429:
                # The request was explicitly rejected. Keep the current recipient
                # pending and preserve the cooldown if interrupted before status save.
                delay = payload["_cooldown"]
                cursor.retry_at = math.ceil(time.time()) + delay
                cursor.save(directory)
                message = f"Рассылка остановлена. Telegram ограничил отправку на {delay} с."
                broadcast_manager.write_status(
                    job_id, "failed", finished_at=_now(), **_progress(cursor, total, message),
                    error="Проверьте доставку. Повтор всей рассылки может создать дубли.",
                )
                return 1
            if payload.get("_offline"):
                # The boot unit allows at most three starts. Do not lose one
                # recipient per retry or leave the panel blocked at its limit.
                if resume and cursor.outages < 2:
                    cursor.outages += 1
                    cursor.save(directory)
                    broadcast_manager.write_status(job_id, "running", message="Ждём подключения к Telegram")
                    return 75
                cursor.save(directory)
                message = "Рассылка остановлена. Нет соединения с Telegram."
                broadcast_manager.write_status(job_id, "failed", message=message, finished_at=_now(),
                    error="Проверьте журнал. Повторный запуск всей рассылки может создать дубли.")
                return 1
            if ok:
                cursor.delivered += 1
                cursor.file_id = cursor.file_id or _extract_file_id(manifest["kind"], payload)
                outcome = "delivered"
            elif payload.get("_uncertain"):
                cursor.uncertain += 1
                outcome = "uncertain"
            else:
                cursor.failed += 1
                outcome = "failed"
            cursor.save(directory)
            _observe(manifest, item, outcome, payload, detail)
            message = f"Обработано {cursor.processed} из {total}. Доставлено {cursor.delivered}"
            broadcast_manager.write_status(job_id, "running", **_progress(cursor, total, message))
            if cursor.processed < total:
                _wait(max(0.02, float(getattr(config, "BROADCAST_SEND_DELAY_SECONDS", 0.04))))

    text = (f"Рассылка завершена. Доставлено {cursor.delivered} из {total}. "
            f"Ошибок {cursor.failed}. Без подтверждения {cursor.uncertain}.")
    counts = _counts(cursor, total)
    broadcast_manager.write_status(job_id, "completed", progress=100, **counts,
                                   message=text, error="", finished_at=_now())
    _record_result(manifest, cursor)
    _push_result("broadcast-complete", text)
    _report_to_admin(manifest, text, counts)
    if manifest.get("payload_path"):
        path = Path(manifest["payload_path"])
        if path.parent == directory and path.name.startswith("payload"):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                print("Вложение будет очищено вместе с историей рассылки", flush=True)
    return 0


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _run_locked(job_id: str | None, startup_delay: float) -> int:
    latest = broadcast_manager.read_status()
    resume = job_id is None
    if latest.get("state") not in broadcast_manager.BUSY_STATES:
        return 0
    selected = str(latest.get("job_id") or "")
    if not re.fullmatch(r"mail-\d+-[a-f0-9]{8}", selected) or (not resume and selected != job_id):
        return 0
    status = broadcast_manager.read_status(selected)
    if status.get("job_id") == selected and status.get("state") in {"failed", "completed"}:
        # Interrupted between replacing the per-job and the public snapshot.
        broadcast_manager.checkpoint.atomic_json(broadcast_manager.latest_status_path(), status)
        return 0
    manifest = broadcast_manager.read_manifest(selected)
    if latest.get("resume_version") != 1:
        # Upgrading must never replay a legacy announcement.
        if resume:
            broadcast_manager.write_status(selected, "failed", finished_at=_now(),
                message="Старая рассылка остановлена. У неё нет безопасной точки продолжения.",
                error="Проверьте журнал перед созданием новой рассылки.")
        return 0
    try:
        if (status.get("job_id") != selected or status.get("state") not in broadcast_manager.BUSY_STATES
                or status.get("revision", 0) < latest.get("revision", 0)
                or manifest.get("job_id") != selected or manifest.get("resume_version") != 1):
            raise ValueError("Invalid job state")
        _wait(min(10.0, max(0.0, startup_delay)))
        return _deliver(selected, manifest, status, resume=resume)
    except _Paused:
        # Keep the queue live for the boot unit. No new POST after SIGTERM.
        return 0
    except Exception as error:
        # Do not log request URLs (they contain the token), captions or chat IDs.
        message = "Рассылка остановлена. Проверьте сохранённое состояние и вложение."
        broadcast_manager.write_status(selected, "failed", message=message, finished_at=_now(),
                                       error="Автоматический повтор остановлен для защиты от дублей.")
        with broadcast_manager.log_path(selected).open("a", encoding="utf-8") as log:
            log.write(f"{_now()} {type(error).__name__}\n")
        return 1


def run(job_id: str | None, startup_delay: float = 0.0) -> int:
    from contextlib import ExitStack
    import fcntl

    root = broadcast_manager.broadcast_dir()
    if not root.is_dir():
        return 0
    # Wait for the launcher's final acknowledgement, but never block the web
    # form while another sender holds worker.lock over the network call.
    with ExitStack() as locks:
        with (root / "start.lock").open("a+") as gate:
            fcntl.flock(gate.fileno(), fcntl.LOCK_EX)
            if not locks.enter_context(broadcast_manager.worker_lock()):
                return 0
        return _run_locked(job_id, startup_delay)


def main() -> int:
    parser = argparse.ArgumentParser(description="Фоновая массовая рассылка Telegram")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--job-id")
    mode.add_argument("--resume", action="store_true")
    parser.add_argument("--startup-delay", type=float, default=0.0)
    args = parser.parse_args()
    previous = signal.signal(signal.SIGTERM, _stop)
    try:
        return run(args.job_id, args.startup_delay)
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    raise SystemExit(main())
