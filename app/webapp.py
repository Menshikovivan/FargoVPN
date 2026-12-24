#!/usr/bin/env python3
"""VPN Service Platform web control panel."""
from __future__ import annotations

import db as database_adapter

import collections
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx
import psutil
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DBAPIError
from starlette.middleware.sessions import SessionMiddleware
from starlette.concurrency import run_in_threadpool

import config
import whitelist_help
from services import billing, subscriptions, privacy, panel_payments
from services.audit_log import (
    AuditFilter, audit_action_label, audit_details_label, fmt_audit_timestamp,
    format_audit_details, read_audit_entries,
)
import auth_security
import cabinet_service
import webauthn_service
import referral_codes
import referral_rewards
import broadcast_manager
import subscription_refresh_manager
import diagnostics as platform_diagnostics
import identity_migration
import service_audit
import update_manager
import user_events
import message_journal
import push_service
from services import panel_notifications, panel_server_alerts, holiday_panel
import restore_manager
from security_policy import PANEL_CONTENT_SECURITY_POLICY
import registration_access
import expiry_snapshots
from user_identity import build_unique_identity_index, is_generated_identity_comment, match_local_identity, normalize_username
from detached_jobs import DetachedJobError, launch_detached
from time_utils import from_timestamp as panel_from_timestamp, local_date_from_timestamp, now_local, utc_sql_day_start_for_local, local_tz, configured_timezone_name
from time_utils import format_subscription_expiry
from backup import read_live_state, request_backup_now
from init_db import migrate as migrate_database
from services.media import (
    detect_media_type,
    download_telegram_file,
    download_telegram_media_to_path,
    media_kind,
    prepare_telegram_photo,
    safe_media_filename,
)
from services.user_list import filter_status, sorted_rows, traffic_fields
from services.payment_notifications import payer_notice
from services.xui_refresh import refresh_warning
from services.subscriptions import (
    adjust_subscription_days_sync as change_client_days_sync,
    approve_payment_sync,
    decline_payment_sync,
    release_stale_ocr_sync,
    ensure_subscription_sync,
    ManualRequestAlreadyProcessed,
    import_local_users_to_3xui_sync,
    repair_panel_client_identities_sync,
    reset_payment_processing_sync,
    finalize_payment_processing_sync,
    close_unapplied_payment_sync,
)
from services.xui_api import (
    bind_client_tg_id_sync,
    bytes_to_gb,
    delete_client_sync,
    fetch_and_sync,
    fetch_snapshot_sync,
    fetch_client_extra_sync,
    get_client_record_sync,
    update_client_sync,
    fetch_control_snapshot_sync,
    invalidate_snapshot_cache,
    set_client_status_sync,
    current_subscription_url_sync,
    inbound_selection_status_sync,
    list_client_hwids_sync,
    remove_client_hwid_sync,
    resolve_hwid_client_email_sync,
)



def public_prefix() -> str:
    value = str(getattr(config, "WEB_PUBLIC_PREFIX", "") or "").strip().strip("/")
    if not value:
        return ""
    parts = [part for part in value.split("/") if part]
    # Collapse an accidental exact duplication: /prefix/prefix -> /prefix.
    if len(parts) >= 2 and len(parts) % 2 == 0:
        mid = len(parts) // 2
        if "/".join(parts[:mid]) == "/".join(parts[mid:]):
            parts = parts[:mid]
    return "/" + "/".join(parts)


def public_path(path: str = "/") -> str:
    """Return exactly one public-prefix occurrence for an application path.

    The application owns its mounted URL namespace.  Reverse proxies must pass
    redirects/cookies through unchanged; this helper therefore canonicalises
    both already-prefixed and accidentally duplicated inputs.
    """
    prefix = public_prefix()
    raw = str(path or "/").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    if not prefix:
        return raw
    # Collapse any number of repeated leading public prefixes.
    while raw == prefix + prefix or raw.startswith(prefix + prefix + "/"):
        raw = raw[len(prefix):] or "/"
    # Also accept the historical '/prefix/prefix/...'-style input with a
    # query/fragment attached by stripping only the path portion.
    if raw == prefix:
        return prefix
    if raw.startswith(prefix + "/"):
        return raw
    return prefix + raw


def rewrite_public_markup(markup: str) -> str:
    if not public_prefix() or not markup:
        return markup
    fs_roots = ("/mnt/", "/root/", "/etc/", "/var/", "/opt/", "/run/", "/tmp/", "/home/", "/proc/", "/sys/", "/dev/")
    prefix = public_prefix()
    def fix(value: str) -> str:
        if not value.startswith("/") or value == prefix or value.startswith(prefix + "/") or value.startswith("//"):
            return value
        if any(value.startswith(item) for item in fs_roots):
            return value
        return public_path(value)
    import re as _re
    out = _re.sub(r'((?:href|src|action|formaction)\s*=\s*[\"\'])(/[^\"\']*)([\"\'])', lambda m: m.group(1) + fix(m.group(2)) + m.group(3), markup, flags=_re.I)
    out = _re.sub(r'((?:fetch|navigate|openWindow)\(\s*[\"\'])(/[^\"\']*)([\"\'])', lambda m: m.group(1) + fix(m.group(2)) + m.group(3), out, flags=_re.I)
    return out


class ReverseProxyAssetRewriteMiddleware:
    """Rewrite root-relative browser URLs for path-mounted reverse proxy mode."""
    def __init__(self, app):
        self.app = app
        self.prefix = public_prefix()

    async def __call__(self, scope, receive, send):
        if not self.prefix or scope.get("type") != "http":
            return await self.app(scope, receive, send)
        state = {"rewrite": False, "headers": [], "body": bytearray()}

        async def wrapped(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                ctype = b""
                for key, value in headers:
                    if key.lower() == b"content-type":
                        ctype = value.lower()
                        break
                state["rewrite"] = any(x in ctype for x in (b"text/html", b"javascript", b"manifest+json"))
                if state["rewrite"]:
                    headers = [(k,v) for k,v in headers if k.lower() != b"content-length" and k.lower() != b"content-encoding"]
                # Canonicalise root-relative redirects so they contain exactly one prefix.
                adjusted = []
                prefix_text = self.prefix
                for k, v in headers:
                    if k.lower() == b"location" and v.startswith(b"/") and not v.startswith(b"//"):
                        try:
                            location = v.decode("utf-8")
                        except UnicodeDecodeError:
                            location = ""
                        if location:
                            while location == prefix_text + prefix_text or location.startswith(prefix_text + prefix_text + "/"):
                                location = location[len(prefix_text):] or "/"
                            if location == prefix_text:
                                location = prefix_text + "/"
                            elif not location.startswith(prefix_text + "/"):
                                location = prefix_text + location
                            v = location.encode("utf-8")
                    adjusted.append((k, v))
                headers = adjusted
                state["headers"] = headers
                await send({**message, "headers": headers})
                return
            if message["type"] == "http.response.body" and state["rewrite"]:
                state["body"].extend(message.get("body", b""))
                if message.get("more_body"):
                    return
                raw = bytes(state["body"])
                prefix = self.prefix.encode("utf-8")
                # Rewrite only truly root-relative browser URLs. Do not touch URLs
                # that already contain the mounted public prefix, otherwise
                # /prefix/path becomes /prefix/prefix/path.
                prefix_text = prefix.decode("utf-8").lstrip("/")
                # Rewrite root-relative browser URLs while preserving real server paths
                # such as /mnt, /root, /etc and other filesystem locations. This must
                # cover inline JS fetch('/api/...') as well as href/src/action attrs.
                fs_roots = (b"mnt/", b"root/", b"etc/", b"var/", b"opt/", b"run/", b"tmp/", b"home/", b"proc/", b"sys/", b"dev/")
                pref = b"/" + prefix_text.encode("utf-8")

                def safe_url(value: bytes) -> bytes:
                    if value.startswith(b"//") or value == pref or value.startswith(pref + b"/"):
                        return value
                    if any(value.startswith(b"/" + item) for item in fs_roots):
                        return value
                    return prefix + value

                # Rewrite only contexts that unambiguously contain a browser URL.
                # Do not scan arbitrary JavaScript for /... sequences: regex literals,
                # arithmetic, and object syntax can legitimately contain them.
                raw = re.sub(
                    rb"((?:fetch|navigate|openWindow)\(\s*[\"'`])(/[^\"'`\s<>]*)([\"'`])",
                    lambda m: m.group(1) + safe_url(m.group(2)) + m.group(3),
                    raw,
                )
                raw = re.sub(
                    rb"((?:href|src|action|formaction)\s*=\s*[\"'])(/[^\"']*)([\"'])",
                    lambda m: m.group(1) + safe_url(m.group(2)) + m.group(3),
                    raw,
                    flags=re.I,
                )
                raw = re.sub(
                    rb"((?:location(?:\.href)?|window\.location)\s*(?:=|\.replace\()\s*[\"'])(/[^\"']*)([\"'])",
                    lambda m: m.group(1) + safe_url(m.group(2)) + m.group(3),
                    raw,
                    flags=re.I,
                )
                headers = list(state["headers"]) + [(b"content-length", str(len(raw)).encode("ascii"))]
                await send({"type":"http.response.body", "body":raw, "more_body":False})
                return
            await send(message)

        await self.app(scope, receive, wrapped)


class PublicPrefixStripMiddleware:
    """Accept requests both behind and without the external FargoVPN path prefix.

    Some reverse-proxy/L4 configurations strip the mounted prefix before proxying,
    while others preserve it.  Normalising the incoming ASGI path here prevents
    FastAPI from returning a misleading 404/detail-not-found for otherwise valid
    FargoVPN routes.
    """
    def __init__(self, app):
        self.app = app
        self.prefix = public_prefix()

    async def __call__(self, scope, receive, send):
        if not self.prefix or scope.get("type") != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path") or ""
        if path == self.prefix or path.startswith(self.prefix + "/"):
            # Canonicalize legacy URLs that contain the mounted prefix more than once.
            duplicate = self.prefix + self.prefix
            if path == duplicate or path.startswith(duplicate + "/"):
                # Canonicalise the browser URL before routing to the application.
                canonical_path = path
                while canonical_path == duplicate or canonical_path.startswith(duplicate + "/"):
                    canonical_path = canonical_path[len(self.prefix):] or "/"
                query = scope.get("query_string") or b""
                location = canonical_path + (("?" + query.decode("latin-1")) if query else "")
                headers = [(b"location", location.encode("utf-8")), (b"cache-control", b"no-store")]
                await send({"type":"http.response.start","status":308,"headers":headers})
                await send({"type":"http.response.body","body":b"","more_body":False})
                return
            scoped = dict(scope)
            # Strip the mounted prefix repeatedly so legacy links containing
            # /prefix/prefix/... still resolve to the same application route.
            new_path = path
            while new_path == self.prefix or new_path.startswith(self.prefix + "/"):
                new_path = new_path[len(self.prefix):] or "/"
            scoped["path"] = new_path
            raw_path = scoped.get("raw_path")
            if raw_path:
                raw_prefix = self.prefix.encode("utf-8")
                while raw_path == raw_prefix or raw_path.startswith(raw_prefix + b"/"):
                    raw_path = raw_path[len(raw_prefix):] or b"/"
                scoped["raw_path"] = raw_path
            await self.app(scoped, receive, send)
            return
        await self.app(scope, receive, send)


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(getattr(config, "__file__", APP_DIR / "config.py")).resolve()
PYTHON = APP_DIR / ".venv" / "bin" / "python"
if not PYTHON.is_file():
    PYTHON = Path(sys.executable)

@asynccontextmanager
async def _panel_lifespan(application: FastAPI):
    await run_in_threadpool(migrate_database)
    yield


app = FastAPI(title=f"{config.SERVICE_NAME} Control Panel", docs_url=None, redoc_url=None,
              lifespan=_panel_lifespan)

app.add_middleware(ReverseProxyAssetRewriteMiddleware)
app.add_middleware(PublicPrefixStripMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.WEB_SECRET_KEY,
    https_only=bool(getattr(config, "WEB_COOKIE_HTTPS_ONLY", False)),
    path=(public_prefix() or "/"),
    same_site="lax",
    max_age=max(900, int(getattr(config, "WEB_SESSION_MAX_AGE_SECONDS", 604_800))),
)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
NET_CACHE = {
    "ts": time.time(),
    "in": psutil.net_io_counters().bytes_recv,
    "out": psutil.net_io_counters().bytes_sent,
}
METRICS_LAST_WRITE = 0.0
CHAT_MEDIA_CACHE_DIR = Path(
    getattr(config, "CHAT_MEDIA_CACHE_DIR", "/var/cache/vpn-service/chat-media")
).expanduser()
CHAT_MEDIA_CACHE_LAST_PRUNE = 0.0
ONLINE_METRICS_CACHE = {"ts": 0.0, "count": 0, "error": "", "stale": True}
ONLINE_METRICS_TTL = 0.0
ONLINE_HISTORY = collections.deque(maxlen=180)
ONLINE_HISTORY_LOCK = threading.Lock()
LOGGER = logging.getLogger(__name__)
from log_security import install_log_redaction
install_log_redaction()


@app.middleware("http")
async def response_security_headers(request: Request, call_next):
    request_started = time.monotonic()
    if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        origin = request.headers.get("origin", "").strip()
        host = request.headers.get("host", "").strip().lower()
        try:
            origin_host = urlsplit(origin).netloc.lower() if origin else ""
        except ValueError:
            return PlainTextResponse("Некорректный Origin", status_code=403)
        if fetch_site == "cross-site" or (origin_host and host and origin_host != host):
            if request.url.path.startswith(("/api/", "/panel/api/")) or "application/json" in request.headers.get("accept", ""):
                return JSONResponse({"detail": "Межсайтовый запрос отклонён"}, status_code=403)
            return PlainTextResponse("Межсайтовый запрос отклонён", status_code=403)

    response = await call_next(request)
    # A fetch-followed GET would consume the one-time message before the browser
    # actually navigates. Let the panel perform that GET once, after Set-Cookie.
    if (request.method == "POST" and response.status_code == 303
            and request.headers.get("x-fargo-navigate") == "1"):
        destination = response.headers.get("location", "")
        if destination.startswith("/") and not destination.startswith(("//", "/\\")):
            response.status_code = 200
            response.headers["X-Fargo-Location"] = destination
            del response.headers["location"]
    duration_ms = int((time.monotonic() - request_started) * 1000)
    if duration_ms >= 1000:
        LOGGER.warning(
            "performance operation=http_request method=%s path=%s duration_ms=%s status=%s",
            request.method.upper(), request.url.path, duration_ms, response.status_code,
        )
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=300, must-revalidate"
    elif re.fullmatch(r"/api/users/\d+/events/\d+/media", request.url.path.removeprefix(public_prefix())):
        response.headers["Cache-Control"] = "private, no-store"
    else:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    response.headers["X-VPN-Platform-Version"] = update_manager.current_version()
    response.headers["X-FargoVPN-Responder"] = "application"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = (
        "no-referrer" if request.url.path.removeprefix(public_prefix()).startswith("/open-whitelist/")
        else "same-origin"
    )
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = PANEL_CONTENT_SECURITY_POLICY
    secure_request = request.url.scheme == "https"
    if secure_request:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


def _secure_text_compare(left: str, right: str) -> bool:
    """Constant-time text comparison that also supports Unicode strings."""
    try:
        return hmac.compare_digest(str(left).encode("utf-8"), str(right).encode("utf-8"))
    except (TypeError, UnicodeEncodeError):
        return False


def verify_password(password: str) -> bool:
    stored = str(config.WEB_PASSWORD_HASH)
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, iterations, salt, digest = stored.split("$", 3)
            value = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations)
            ).hex()
            return _secure_text_compare(value, digest)
        except (ValueError, TypeError):
            return False
    return _secure_text_compare(password, stored)


def request_ip(request: Request) -> str:
    return str(request.client.host if request.client else "unknown")[:128]


def auth_credentials_version() -> str:
    """Bind signed sessions to the currently configured panel credentials."""
    payload = json.dumps([str(config.WEB_USERNAME), str(config.WEB_PASSWORD_HASH)], ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def require_auth(request: Request, form_csrf_token: str = "") -> None:
    if not request.session.get("auth"):
        raise HTTPException(401)
    if not _secure_text_compare(str(request.session.get("auth_version") or ""), auth_credentials_version()):
        request.session.clear()
        raise HTTPException(401, "Учетные данные изменены. Войдите снова")
    login_at = int(request.session.get("login_at") or 0)
    max_age = max(900, int(getattr(config, "WEB_SESSION_MAX_AGE_SECONDS", 604_800)))
    if login_at > 0 and int(time.time()) - login_at > max_age:
        request.session.clear()
        raise HTTPException(401, "Сессия истекла")
    if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        expected = str(request.session.get("csrf_token") or "")
        supplied = str(request.headers.get("x-csrf-token") or form_csrf_token or "")
        if not expected or not supplied or not hmac.compare_digest(expected, supplied):
            raise HTTPException(403, "Недействительный CSRF-токен")


def session_csrf_token(request: Request) -> str:
    token = str(request.session.get("csrf_token") or "").strip()
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


def require_csrf(request: Request, token: str) -> None:
    expected = str(request.session.get("csrf_token") or "")
    if not expected or not token or not hmac.compare_digest(expected, str(token)):
        raise HTTPException(403, "Недействительный CSRF-токен")


@contextmanager
def database():
    connection = database_adapter.connect(config.DB_PATH, timeout=20)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=20000")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def audit(actor: str, action: str, details: str = "") -> None:
    try:
        with database() as connection:
            connection.execute(
                "INSERT INTO audit_log(actor,action,details) VALUES(?,?,?)",
                (actor, action, details[:4000]),
            )
    except Exception as exc:
        LOGGER.warning("Не удалось сохранить событие в журнал панели (%s)", type(exc).__name__)


def panel_timezone_name() -> str:
    return configured_timezone_name()


def fmt_event_timestamp(value: Any, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Format conversation timestamps without applying the timezone twice.

    Historical ``user_events`` rows were written with ``datetime.now()`` and
    are therefore already local, despite not carrying an offset.  Offset-aware
    rows are still converted to the configured panel timezone.  Keeping this
    logic separate from the UTC audit-log formatter preserves old histories
    and gives the dashboard and the messages page identical times.
    """
    raw = str(value or "").strip()
    if not raw:
        return "—"
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            try:
                parsed = parsed.astimezone(ZoneInfo(panel_timezone_name()))
            except ZoneInfoNotFoundError:
                parsed = parsed.astimezone(timezone(timedelta(hours=5)))
        return parsed.strftime(fmt)
    except (TypeError, ValueError, OverflowError):
        return raw


def set_flash(request: Request, message: str, kind: str = "good") -> None:
    request.session["flash"] = {"message": message[:1000], "kind": kind}


def pop_flash(request: Request) -> str:
    data = request.session.pop("flash", None)
    if not isinstance(data, dict) or not data.get("message"):
        return ""
    kind = str(data.get("kind") or "good")
    cls = {"bad": "toast bad-toast", "warn": "toast warn-toast"}.get(kind, "toast")
    return f'<div class="{cls}">{html.escape(str(data["message"]))}</div>'


def shell(args: list[str], timeout: int = 20) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return ((result.stdout or "") + (result.stderr or ""))[-40000:]
    except Exception as error:
        return str(error)


_SERVICE_STATE_CACHE: dict[str, tuple[float, str]] = {}
_SERVICE_STATE_LOCK = threading.Lock()

def service_state(unit: str) -> str:
    now = time.time()
    with _SERVICE_STATE_LOCK:
        cached = _SERVICE_STATE_CACHE.get(unit)
        if cached and now - cached[0] < 5.0:
            return cached[1]
    value = shell(["systemctl", "is-active", unit], timeout=4).strip() or "unknown"
    with _SERVICE_STATE_LOCK:
        _SERVICE_STATE_CACHE[unit] = (now, value)
    return value


def fmt_bytes(value: float | int) -> str:
    number = float(value or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ"):
        if abs(number) < 1024 or unit == "ПБ":
            return f"{number:.1f} {unit}"
        number /= 1024
    return "0 Б"


def fmt_date(milliseconds: int | None) -> str:
    if not milliseconds:
        return "Бессрочно"
    if milliseconds < 0:
        return "После первого подключения"
    try:
        return panel_from_timestamp(int(milliseconds) / 1000).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return "—"


def fmt_last_online(milliseconds: int | None, online: bool = False) -> str:
    if online:
        return "Сейчас онлайн"
    if not milliseconds:
        return "Нет данных"
    try:
        return panel_from_timestamp(int(milliseconds) / 1000).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return "—"


def remaining_days(expiry_ms: int, now_ms: int | None = None) -> float:
    if not expiry_ms:
        return math.inf
    now_ms = now_ms or int(time.time() * 1000)
    delta = (int(expiry_ms) - now_ms) / 86_400_000
    return math.ceil(delta) if delta >= 0 else math.floor(delta)


def remaining_label(expiry_ms: int, now_ms: int | None = None) -> str:
    if not expiry_ms:
        return "∞"
    if expiry_ms < 0:
        return "После первого подключения"
    now_ms = now_ms or int(time.time() * 1000)
    if int(expiry_ms) < now_ms:
        expired_date = local_date_from_timestamp(int(expiry_ms) / 1000)
        days_ago = max(0, (local_date_from_timestamp(now_ms / 1000) - expired_date).days)
        return "Истекла сегодня" if days_ago == 0 else f"Истекла {days_ago} дн. назад"
    days = remaining_days(expiry_ms, now_ms)
    if days == 0:
        return "Сегодня"
    return f"{int(days)} дн."


def user_subscription_label(user: dict[str, Any], now_ms: int | None = None) -> str:
    return billing.subscription_label(user, now_ms)


def status_badge(active: bool, text_on: str = "Активен", text_off: str = "Отключён") -> str:
    css = "good" if active else "bad"
    return f'<span class="badge {css}">{html.escape(text_on if active else text_off)}</span>'


def user_subscription_badge(label: str) -> str:
    css = billing.subscription_status_tone(label)
    return f'<span class="badge {css}">{html.escape(str(label or ""))}</span>'


def _user_subscription_summary(item: dict[str, Any], now_ms: int) -> str:
    """Keep billing status and the effective (possibly family) deadline together."""
    status = user_subscription_label(item, now_ms)
    badge = user_subscription_badge(status)
    if not billing.has_subscription(item):
        return badge
    raw = item.get("family_owner_expiry_time") if item.get("family_subscription") else item.get("expiry_time")
    try:
        expiry = int(raw) if item.get("expiry_known", True) else None
    except (TypeError, ValueError, OverflowError):
        expiry = None
    if expiry is None:
        if "срок не указан" in status.casefold():
            return badge
        if "бессроч" in status.casefold():
            return '<span class="badge warn">Срок не указан</span>'
        return badge + '<span>Срок не указан</span>'
    if expiry == 0:
        return badge if "бессроч" in status.casefold() else badge + '<span>Бессрочно</span>'
    if expiry < 0:
        days, remainder = divmod(-expiry, 86_400_000)
        duration = f"{days} дн." if not remainder else ""
        if "первого подключения" not in status.casefold():
            duration = (duration + " после первого подключения").strip().capitalize()
        return badge + (f"<span>{duration}</span>" if duration else "")
    date = fmt_date(expiry)
    if date == "—":
        return badge + '<span>Дата недоступна</span>'
    if expiry <= now_ms:
        relative = remaining_label(expiry, now_ms).removeprefix("Истекла ").capitalize()
        return badge + f'<b>{date}</b><span>{relative}</span>'
    return badge + f'<b>До {date}</b><span>{remaining_label(expiry, now_ms)}</span>'


def api_source_badge(stale: bool) -> str:
    return (
        '<span class="badge warn">Локальный кэш</span>'
        if stale
        else '<span class="badge good">3x-ui LIVE</span>'
    )


def _safe_journal_outgoing_sync(tg_id: int, **kwargs: Any) -> int | None:
    """Journal an outgoing Telegram event without changing the HTTP outcome.

    Message delivery is the primary side effect. Journal persistence is
    observability/diagnostics and must never turn a successfully delivered
    Telegram message into a 5xx response.
    """
    try:
        return message_journal.record_outgoing_sync(int(tg_id), **kwargs)
    except Exception as error:
        LOGGER.exception("Не удалось записать исходящее сообщение в журнал tg_id=%s: %s", tg_id, error)
        return None


def _journal_outgoing(
    tg_id: int,
    background_tasks: BackgroundTasks | None = None,
    **kwargs: Any,
) -> int | None:
    """Persist web-chat delivery outside the response when a task queue is available."""
    if background_tasks is not None:
        background_tasks.add_task(_safe_journal_outgoing_sync, int(tg_id), **kwargs)
        return None
    return _safe_journal_outgoing_sync(int(tg_id), **kwargs)


def _safe_message_log(
    actor: str, tg_id: int, username: str | None, message: str, success: bool, detail: str
) -> None:
    """Best-effort compatibility log for manual panel messages.

    This table is auxiliary. A failure here must not report HTTP 500 after
    Telegram has already accepted the message.
    """
    try:
        with database() as connection:
            connection.execute(
                "INSERT INTO message_log(actor,tg_id,username,message,success,detail) VALUES(?,?,?,?,?,?)",
                (actor, int(tg_id), username, message, bool(success), detail),
            )
    except Exception as error:
        LOGGER.exception("Сообщение пользователю tg_id=%s доставлено, но message_log не записан: %s", tg_id, error)


def _current_identity_fields(tg_id: int) -> dict[str, Any]:
    """Read current user identity fields; journal usernames are historical snapshots."""
    try:
        with database() as connection:
            row = connection.execute(
                "SELECT username,display_name,notes FROM users WHERE tg_id=?", (int(tg_id),)
            ).fetchone()
        if row:
            return {
                "display_username": cabinet_service.public_username(int(tg_id), row[0]),
                "display_name": str(row[1] or ""),
                "notes": str(row[2] or ""),
            }
    except Exception as error:
        LOGGER.debug("Не удалось получить текущую идентичность %s: %s", tg_id, error)
    return {"display_username": "", "display_name": "", "notes": ""}


def _safe_event_for_id(tg_id: int, event_id: int | None) -> dict[str, Any] | None:
    """Return one exact journal row for a just-completed UI send."""
    if not event_id:
        return None
    try:
        event = user_events.get_event(int(tg_id), int(event_id), db_path=config.DB_PATH)
        if event and str(event.get("direction") or "") == "out":
            event.update(_current_identity_fields(int(tg_id)))
            return event_for_web(event, int(tg_id))
    except Exception as error:
        LOGGER.warning("Не удалось подготовить исходящее событие для UI tg_id=%s event_id=%s: %s", tg_id, event_id, error)
    return None


def friendly_telegram_error(detail: str) -> str:
    """Turn common Telegram/network failures into operator-facing messages."""
    raw = str(detail or "").strip()
    lowered = raw.casefold()
    if "bot can't initiate conversation" in lowered or "user is deactivated" in lowered:
        return "Пользователь ещё не начал диалог с ботом, либо его Telegram-аккаунт деактивирован."
    if "bot was blocked by the user" in lowered or "user is blocked" in lowered:
        return "Пользователь заблокировал бота. Отправка невозможна, пока блокировка не снята."
    if "chat not found" in lowered:
        return "Telegram-чат не найден. Проверьте Telegram ID и наличие диалога с ботом."
    if "too many requests" in lowered or "retry after" in lowered:
        return "Telegram временно ограничил отправку. Повторите попытку немного позже."
    if isinstance(detail, str) and any(token in lowered for token in ("timed out", "timeout", "connecterror", "connection", "network is unreachable")):
        return "Не удалось связаться с Telegram. Проверьте сеть и повторите попытку."
    return raw or "Telegram не принял сообщение."


def telegram_send(
    tg_id: int,
    message: str,
    *,
    message_kind: str = "message",
    event_type: str = "panel_message",
    return_event: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> tuple[bool, str] | tuple[bool, str, dict[str, Any] | None]:
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage",
            data={"chat_id": int(tg_id), "text": message},
            timeout=20,
            trust_env=False,
        )
        try:
            data = response.json()
        except ValueError:
            data = {}
        ok = response.status_code == 200 and bool(data.get("ok"))
        detail = "Сообщение отправлено" if ok else str(data.get("description") or f"HTTP {response.status_code}")
        result = data.get("result") if isinstance(data, dict) else None
        message_id = int(result.get("message_id") or 0) if isinstance(result, dict) else 0
        event_id = _journal_outgoing(
            int(tg_id), event_type=event_type, text=message, actor="web",
            success=ok, message_kind=message_kind,
            delivery_status="delivered" if ok else "failed",
            delivery_error="" if ok else detail,
            telegram_message_id=message_id or None,
            background_tasks=background_tasks,
        )
        event = _safe_event_for_id(int(tg_id), event_id) if return_event and background_tasks is None else None
        return (ok, detail, event) if return_event else (ok, detail)
    except Exception as error:
        detail = str(error)
        event_id = _journal_outgoing(
            int(tg_id), event_type=event_type, text=message, actor="web",
            success=False, message_kind=message_kind, delivery_status="failed", delivery_error=detail,
            background_tasks=background_tasks,
        )
        event = _safe_event_for_id(int(tg_id), event_id) if return_event and background_tasks is None else None
        return (False, detail, event) if return_event else (False, detail)


def telegram_send_media(
    tg_id: int,
    upload: UploadFile,
    caption: str = "",
    *,
    return_event: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> tuple[bool, str, dict[str, Any], str, str] | tuple[bool, str, dict[str, Any], str, str, dict[str, Any] | None]:
    """Send one photo/video from the web chat and return journal metadata."""
    filename = safe_media_filename(str(upload.filename or "media"), str(upload.content_type or ""))
    file_object = upload.file
    try:
        original_position = file_object.tell()
    except Exception:
        original_position = 0
    try:
        file_object.seek(0, os.SEEK_END)
        size = int(file_object.tell())
        file_object.seek(0)
        head = file_object.read(128)
        file_object.seek(0)
    except Exception as error:
        return (False, f"Не удалось прочитать файл: {error}", {}, "admin_media", caption, None) if return_event else (False, f"Не удалось прочитать файл: {error}", {}, "admin_media", caption)

    max_bytes = max(1, int(getattr(config, "CHAT_MEDIA_MAX_MB", 100))) * 1024 * 1024
    if size <= 0:
        return (False, "Файл пуст", {}, "admin_media", caption, None) if return_event else (False, "Файл пуст", {}, "admin_media", caption)
    if size > max_bytes:
        return ((False, f"Файл больше разрешённого лимита {int(getattr(config, 'CHAT_MEDIA_MAX_MB', 100))} МБ", {}, "admin_media", caption, None)
                if return_event else
                (False, f"Файл больше разрешённого лимита {int(getattr(config, 'CHAT_MEDIA_MAX_MB', 100))} МБ", {}, "admin_media", caption))
    media_type = detect_media_type(head, filename, str(upload.content_type or ""))
    kind = media_kind(media_type)
    if kind not in {"photo", "video"} or not media_type:
        return (False, "Поддерживаются только фотографии и видео", {}, "admin_media", caption, None) if return_event else (False, "Поддерживаются только фотографии и видео", {}, "admin_media", caption)

    endpoint = "sendPhoto" if kind == "photo" else "sendVideo"
    field = "photo" if kind == "photo" else "video"
    event_type = "admin_photo" if kind == "photo" else "admin_video"
    label = "Фото" if kind == "photo" else "Видео"
    event_text = caption.strip() or f"[{label}]"
    def journal_media(ok: bool, detail: str, metadata: dict[str, Any] | None = None, message_id: int | None = None) -> int | None:
        return _journal_outgoing(
            int(tg_id), event_type=event_type, text=event_text, actor="web",
            success=ok, message_kind="service",
            delivery_status="delivered" if ok else "failed",
            delivery_error="" if ok else detail, metadata=metadata,
            telegram_message_id=message_id,
            background_tasks=background_tasks,
        )
    prepared_photo = None
    try:
        if kind == "photo":
            prepared_photo, filename, media_type = prepare_telegram_photo(file_object, filename)
        telegram_upload = prepared_photo if prepared_photo is not None else file_object
        response = httpx.post(
            f"https://api.telegram.org/bot{config.BOT_TOKEN}/{endpoint}",
            data={"chat_id": int(tg_id), "caption": caption[:1024]},
            files={field: (filename, telegram_upload, media_type)},
            timeout=httpx.Timeout(300.0, connect=30.0),
            trust_env=False,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code != 200 or not payload.get("ok"):
            detail = str(payload.get("description") or f"Telegram HTTP {response.status_code}")
            event_id = journal_media(False, detail)
            event = _safe_event_for_id(int(tg_id), event_id) if return_event and background_tasks is None else None
            return (False, detail, {}, event_type, event_text, event) if return_event else (False, detail, {}, event_type, event_text)
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        telegram_file: dict[str, Any] = {}
        photos = result.get("photo") if isinstance(result.get("photo"), list) else []
        if photos and isinstance(photos[-1], dict):
            telegram_file = photos[-1]
        else:
            candidate = result.get("video") or result.get("animation") or result.get("document")
            if isinstance(candidate, dict):
                telegram_file = candidate
        file_id = str(telegram_file.get("file_id") or "")
        if not file_id:
            detail = "Telegram не вернул file_id отправленного файла"
            event_id = journal_media(False, detail)
            event = _safe_event_for_id(int(tg_id), event_id) if return_event and background_tasks is None else None
            return (False, detail, {}, event_type, event_text, event) if return_event else (False, detail, {}, event_type, event_text)
        media = {
            "kind": kind,
            "file_id": file_id,
            "file_unique_id": str(telegram_file.get("file_unique_id") or ""),
            "mime_type": str(telegram_file.get("mime_type") or media_type),
            "file_name": str(telegram_file.get("file_name") or filename),
            "file_size": int(telegram_file.get("file_size") or size),
            "width": int(telegram_file.get("width") or 0),
            "height": int(telegram_file.get("height") or 0),
            "duration": int(telegram_file.get("duration") or 0),
        }
        media = {key: value for key, value in media.items() if value not in ("", 0, None)}
        message_id = int(result.get("message_id") or 0) or None
        metadata = {"media": media, "source": "web_panel"}
        event_id = journal_media(True, "Файл отправлен", metadata, message_id)
        event = _safe_event_for_id(int(tg_id), event_id) if return_event and background_tasks is None else None
        return (True, "Файл отправлен", metadata, event_type, event_text, event) if return_event else (True, "Файл отправлен", metadata, event_type, event_text)
    except Exception as error:
        event_id = journal_media(False, str(error))
        event = _safe_event_for_id(int(tg_id), event_id) if return_event and background_tasks is None else None
        return (False, str(error), {}, event_type, event_text, event) if return_event else (False, str(error), {}, event_type, event_text)
    finally:
        if prepared_photo is not None:
            prepared_photo.close()
        try:
            file_object.seek(original_position)
        except Exception:
            pass


def telegram_receipt_file(payment_id: int) -> tuple[bytes, str, str]:
    with database() as connection:
        row = connection.execute(
            "SELECT telegram_file_id FROM payments WHERE id=?", (int(payment_id),)
        ).fetchone()
    if not row or not row[0]:
        raise HTTPException(404, "Чек не найден")
    try:
        content, media_type, filename = download_telegram_file(
            config.BOT_TOKEN, str(row[0]), timeout=30.0
        )
    except Exception as error:
        raise HTTPException(502, str(error)) from error
    extension = Path(filename).suffix or ".jpg"
    return content, media_type, f"receipt_{int(payment_id)}{extension}"


def _local_users() -> list[dict[str, Any]]:
    """Return the canonical current user rows; history must not resurrect old handles."""
    with database() as connection:
        rows = connection.execute("SELECT u.* FROM users u").fetchall()
    return [dict(row) for row in rows]


def _panel_user_label(tg_id: int, username: Any, display_name: Any = "", comment: Any = "") -> str:
    """Resolve a user label under the shared username → operator-comment → ID policy."""
    resolved_username = cabinet_service.public_username(tg_id, username)
    return billing.telegram_identity_label(
        int(tg_id), resolved_username, str(display_name or ""), str(comment or "")
    )


def _panel_user_link(tg_id: Any, label: Any, css_class: str = "telegram-profile-link", username: Any = None) -> str:
    """Use the stable numeric identity for primary names inside the panel."""
    safe_label = html.escape(str(label or "Пользователь"))
    try:
        numeric_id = int(tg_id or 0)
    except (TypeError, ValueError, OverflowError):
        return safe_label
    if numeric_id == 0 or abs(numeric_id) > 9_007_199_254_740_991:
        return safe_label
    return f'<a class="{html.escape(css_class, quote=True)}" href="/users/id/{numeric_id}">{safe_label}</a>'


def _telegram_profile_link(
    tg_id: Any, label: Any, css_class: str = "telegram-profile-link", username: Any = None,
    *, verified_id: bool = False,
) -> str:
    """Render a secondary Telegram link from a validated handle.

    A verified incoming Telegram identity may use the positive numeric-ID
    fallback; primary panel names use _panel_user_link instead. Operator notes
    and display names are never treated as Telegram usernames.
    """
    try:
        numeric_id = int(tg_id or 0)
    except (TypeError, ValueError, OverflowError):
        numeric_id = 0
    safe_label = html.escape(str(label or "Пользователь"))
    handle = normalize_username(username, numeric_id)
    if numeric_id <= 0 or numeric_id > 9_007_199_254_740_991:
        return safe_label
    if not handle:
        if not verified_id:
            return safe_label
        return (f'<a class="{html.escape(css_class, quote=True)}" '
                f'href="tg://user?id={numeric_id}" aria-label="Открыть профиль Telegram">{safe_label}</a>')
    safe_handle = html.escape(handle, quote=True)
    return (
        f'<a class="{html.escape(css_class, quote=True)}" '
        f'href="https://t.me/{safe_handle}" target="_blank" rel="noopener noreferrer" '
        f'aria-label="Открыть переписку с @{safe_handle} в Telegram">'
        f'{safe_label}</a>'
    )


def _user_actions_html(
    tg_id: int, identity_conflict: bool, enabled: bool, *,
    defer_menu: bool = False, menu_template: bool = False,
) -> str:
    """Render actions only when a stable, positive Telegram identity is confirmed.

    3x-ui may contain clients not linked to Telegram. Giving these rows a
    /users/id/0 or /users/0/delete URL can look like a valid action and makes
    several unrelated clients point to the same nonexistent identity. Keep such
    rows non-destructive until an administrator explicitly resolves the link.
    """
    try:
        tg_id = int(tg_id or 0)
    except (TypeError, ValueError, OverflowError):
        tg_id = 0
    if identity_conflict or tg_id <= 0:
        label = "Проверить привязку" if identity_conflict else "Привязать Telegram"
        return (
            '<a class="button small secondary" href="/users/import-identities">'
            + label + '</a>'
        )
    base_button_label = "Открыть чат"
    message_button = (
        f'<a class="button small secondary" href="/users/id/{tg_id}" '
        f'data-chat-button data-base-label="{base_button_label}">{base_button_label}</a>'
    )
    if defer_menu:
        return message_button + f'<span hidden data-user-menu="{int(enabled)}"></span>'
    # Keep one source of markup for server-rendered and deferred menus.
    if menu_template:
        message_button = ""
    target = "__user__" if menu_template else str(tg_id)
    toggle_label = "Блокировать" if enabled else "Включить"
    return message_button + f"""<details class="row-more"><summary aria-label="Дополнительные действия">•••</summary><div class="row-more-menu"><form class="inline" method="post" action="/users/{target}/days"><input name="days" type="number" value="30" min="-3650" max="3650" step="1" aria-label="Изменение срока в днях" title="Изменить дни"><button class="small" title="Изменить дни">Срок</button></form><form method="post" action="/users/{target}/toggle"><button class="small secondary">{toggle_label}</button></form><form method="post" action="/users/{target}/delete" onsubmit="return confirm('Удалить пользователя из базы и 3x-ui?')"><button class="small danger">Удалить</button></form></div></details>"""


def _attach_user_metadata(users: list[dict[str, Any]], local: list[dict[str, Any]]) -> None:
    by_id = {int(row["tg_id"]): row for row in local if int(row.get("tg_id") or 0) > 0}
    for item in users:
        row = by_id.get(int(item.get("tg_id") or 0), {})
        referrer_id = int(row.get("referred_by_tg_id") or 0)
        referrer = by_id.get(referrer_id, {})
        item.update(
            referred_by_tg_id=referrer_id,
            referred_by_username=str(referrer.get("username") or ""),
            referred_by_notes=str(referrer.get("notes") or ""),
            telegram_available=row.get("telegram_available") is None or bool(row["telegram_available"]),
            telegram_unavailable_reason=str(row.get("telegram_unavailable_reason") or "")[:240],
        )


def live_users(force: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Merge live 3x-ui values with local Telegram metadata.

    The Users page must remain usable when the 3x-ui API is temporarily down.
    In that case we return the local database snapshot and mark it stale instead
    of leaking an upstream exception as HTTP 500.
    """
    try:
        snapshot = fetch_and_sync(force=force, db_path=config.DB_PATH)
        if not isinstance(snapshot, dict):
            snapshot = {"stale": True, "error": "Некорректный ответ 3x-ui"}
    except Exception as error:
        LOGGER.warning("3x-ui недоступна для страницы пользователей: %s", error)
        snapshot = {"stale": True, "error": str(error)}
    local = _local_users()
    by_email, ambiguous_emails = build_unique_identity_index(local, "email")
    by_uuid, ambiguous_uuids = build_unique_identity_index(local, "uuid")
    # Current users.username is authoritative. Historical event usernames are
    # intentionally not used as a fallback because Telegram handles can change.
    family_profiles = billing.family_profile_map(config.DB_PATH)
    now_ms = int(time.time() * 1000)

    source_clients: list[dict[str, Any]]
    if not snapshot.get("stale"):
        source_clients = [dict(item) for item in snapshot.get("clients", [])]
    else:
        source_clients = [
            {
                "email": row.get("email") or "",
                "uuid": row.get("uuid") or "",
                "sub_id": row.get("sub_id") or "",
                "expiry_time": row.get("expiry_time"),
                "enable": bool(row.get("enable")),
                "up": int(row.get("up") or 0),
                "down": int(row.get("down") or 0),
                "total": int(row.get("total") or 0),
                "last_online_ts": int(row.get("last_online_ts") or 0),
                "online": False,
                "tg_id": int(row.get("tg_id") or 0),
            }
            for row in local
            if row.get("email") or row.get("uuid")
        ]

    merged: list[dict[str, Any]] = []
    matched_local_ids: set[int] = set()
    for client in source_clients:
        email_key = str(client.get("email") or "").strip().lower()
        uuid_key = str(client.get("uuid") or "").strip().lower()
        matched_row, identity_conflict = match_local_identity(
            email_key, uuid_key, by_email, by_uuid, ambiguous_emails, ambiguous_uuids
        )
        row = matched_row or {}
        if identity_conflict:
            LOGGER.error(
                "Неоднозначная привязка клиента 3x-ui скрыта из пользовательских действий: email_key_present=%s uuid_present=%s",
                bool(email_key), bool(uuid_key),
            )
        if row.get("tg_id") is not None:
            try:
                matched_local_ids.add(int(row.get("tg_id") or 0))
            except (TypeError, ValueError):
                pass
        expiry = int(client.get("expiry_time") or 0)
        # Never trust a TG ID carried by a detached 3x-ui client unless that
        # client was matched to the same local user's email/UUID. This prevents
        # a click from opening another Telegram user's card on conflicting data.
        tg_id = int(row.get("tg_id") or 0)
        item = {
            "identity_conflict": bool(identity_conflict),
            **client,
            "registered_at": row.get("registered_at") or "",
            "registration_status": str(row.get("registration_status") or "active"),
            "custom_payment_price": row.get("custom_payment_price"),
            "tg_id": tg_id,
            "username": cabinet_service.public_username(tg_id, row.get("username")),
            "display_name": str(row.get("display_name") or ""),
            "comment": str(row.get("notes") or client.get("comment") or "")[:255],
            "expiry_known": client.get("expiry_time") not in (None, ""),
            "expiry_time": expiry,
            **traffic_fields(client),
            "last_online_ts": int(client.get("last_online_ts") or row.get("last_online_ts") or 0),
            "online": bool(client.get("online")),
            "enable": bool(client.get("enable")),
            "active": bool(client.get("enable")) and (expiry <= 0 or expiry > now_ms),
            "remaining_days": remaining_days(expiry, now_ms),
            "source_stale": bool(snapshot.get("stale")),
        }
        merged.append(item)

    # Telegram users are written to the local DB on first contact, before they
    # have purchased a subscription or received a 3x-ui client.  Include those
    # local-only shells in the Users page so admins can immediately open/read
    # the conversation and see the /start event.
    for row in local:
        try:
            local_tg_id = int(row.get("tg_id") or 0)
        except (TypeError, ValueError):
            local_tg_id = 0
        if local_tg_id <= 0 or local_tg_id in matched_local_ids:
            continue
        family = family_profiles.get(local_tg_id, {})
        family_has_subscription = bool(family.get("family_owner_has_subscription"))
        raw_expiry = family.get("family_owner_expiry_time") if family_has_subscription else row.get("expiry_time")
        try:
            expiry = int(raw_expiry)
            expiry_known = True
        except (ValueError, TypeError, OverflowError):
            expiry, expiry_known = 0, False
        enabled = bool(
            family.get("family_owner_enable")
            if family else row.get("enable", 1)
        )
        remaining = None if family_has_subscription and not expiry_known else remaining_days(expiry, now_ms)
        merged.append({
            "registered_at": row.get("registered_at") or "",
            "registration_status": str(row.get("registration_status") or "active"),
            "custom_payment_price": row.get("custom_payment_price"),
            "email": str(row.get("email") or ""),
            "uuid": str(row.get("uuid") or ""),
            "sub_id": str(row.get("sub_id") or ""),
            **family,
            "tg_id": local_tg_id,
            "username": cabinet_service.public_username(local_tg_id, row.get("username")),
            "identity_conflict": False,
            "display_name": str(row.get("display_name") or ""),
            "comment": str(row.get("notes") or "")[:255],
            "expiry_known": expiry_known,
            "expiry_time": expiry,
            "up": int(row.get("up") or 0),
            "down": int(row.get("down") or 0),
            "traffic_used": int(row.get("up") or 0) + int(row.get("down") or 0),
            "total": int(row.get("total") or 0),
            "quota_remaining": None,
            "last_online_ts": int(row.get("last_online_ts") or 0),
            "online": False,
            "enable": enabled,
            "active": bool(family_has_subscription and expiry_known if family else
                           str(row.get("email") or "").strip() or str(row.get("uuid") or "").strip() or str(row.get("sub_id") or "").strip())
            and enabled
            and (expiry <= 0 or expiry > now_ms),
            "remaining_days": remaining,
            "source_stale": bool(snapshot.get("stale")),
        })
    # All fields below come from the same local read as the identity match.
    # Do not join Telegram metadata to detached clients by remote tgId.
    _attach_user_metadata(merged, local)
    return merged, snapshot


def get_user(tg_id: int) -> dict[str, Any] | None:
    try:
        with database() as connection:
            row = connection.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    except DBAPIError as error:
        if database_adapter.postgres_sqlstate(error) != "42P01":
            raise
        row = None
    return dict(row) if row else None


_CABINET_BOT_USERNAME = ""
_CABINET_BOT_USERNAME_TS = 0.0


def _cabinet_bot_username() -> str:
    global _CABINET_BOT_USERNAME, _CABINET_BOT_USERNAME_TS
    configured = str(getattr(config, "BOT_USERNAME", "") or "").strip().lstrip("@").strip()
    if configured:
        _CABINET_BOT_USERNAME = configured
        return configured
    if _CABINET_BOT_USERNAME and time.time() - _CABINET_BOT_USERNAME_TS < 3600:
        return _CABINET_BOT_USERNAME
    try:
        response = httpx.get(
            f"https://api.telegram.org/bot{config.BOT_TOKEN}/getMe",
            timeout=5.0, verify=True, trust_env=False,
        )
        response.raise_for_status()
        username = str((response.json().get("result") or {}).get("username") or "").strip()
        if username:
            _CABINET_BOT_USERNAME = username
            _CABINET_BOT_USERNAME_TS = time.time()
            return username
    except Exception as error:
        LOGGER.warning("Не удалось получить username Telegram-бота: %s", error)
    return _CABINET_BOT_USERNAME


def _cabinet_url() -> str:
    if not bool(getattr(config, "CABINET_ENABLED", True)):
        return ""
    base = cabinet_service.public_web_base_url().rstrip("/")
    path = str(getattr(config, "CABINET_PATH", "/cabinet") or "/cabinet")
    if not path.startswith("/"):
        path = "/" + path
    return (base + path) if base else ""


def _cabinet_active_user(tg_id: int) -> dict[str, Any] | None:
    try:
        return cabinet_service.resolve_user_for_cabinet(int(tg_id), config.DB_PATH)
    except Exception as error:
        LOGGER.warning("Ошибка получения пользователя кабинета %s: %s", tg_id, error)
        return None

def _cabinet_token_user(token: str) -> dict[str, Any] | None:
    return cabinet_service.resolve_token(token, config.DB_PATH)

def _cabinet_session_user(request: Request, access: str = "") -> dict[str, Any] | None:
    if str(access or "").strip():
        user = _cabinet_token_user(access)
        if not user:
            return None
        request.session["cabinet_tg_id"] = int(user.get("tg_id") or 0)
        request.session["cabinet_login_at"] = int(time.time())
        return user
    try:
        tg_id = int(request.session.get("cabinet_tg_id") or 0)
        login_at = int(request.session.get("cabinet_login_at") or 0)
    except (TypeError, ValueError):
        return None
    if tg_id <= 0 or login_at <= 0:
        return None
    max_age = max(900, int(getattr(config, "CABINET_SESSION_MAX_AGE_SECONDS", 86400)))
    if int(time.time()) - login_at > max_age:
        request.session.pop("cabinet_tg_id", None); request.session.pop("cabinet_login_at", None)
        return None
    return cabinet_service.resolve_user_for_cabinet(tg_id, config.DB_PATH)

def _cabinet_personal_url(tg_id: int, sub_id: str = "") -> str:
    return cabinet_service.personal_url(tg_id, sub_id)



def _cabinet_markup(username: str, user: dict[str, Any], sub_url: str) -> str:
    raw_expiry = user.get("family_owner_expiry_time") if user.get("family_subscription") else user.get("expiry_time") or 0
    try:
        expiry = int(raw_expiry)
    except (ValueError, TypeError, OverflowError):
        expiry = None
    now_ms = int(time.time() * 1000)
    status_label = user_subscription_label(user, now_ms)
    has_vpn_subscription = billing.has_subscription(user)
    if not has_vpn_subscription:
        expiry_text, remaining = status_label, "—"
    elif expiry is None:
        expiry_text, remaining = "Срок не указан", "—"
    elif expiry < 0:
        expiry_text, remaining = fmt_date(expiry), "—"
    elif expiry == 0:
        expiry_text, remaining = "Бессрочно", "∞"
    else:
        expiry_text = panel_from_timestamp(expiry / 1000).strftime("%d.%m.%Y %H:%M")
        remaining = remaining_label(expiry, now_ms)
    up = int(user.get("up") or 0); down = int(user.get("down") or 0); total = int(user.get("total") or 0)
    used = up + down
    quota = "Без лимита" if total <= 0 else f"{bytes_to_gb(max(0, total-used))} GB осталось"
    online = bool(user.get("online"))
    status, status_cls = status_label, billing.subscription_status_tone(status_label)
    user_tg_id = int(user.get("tg_id") or 0)
    # Resolve from the canonical record only. The `username` function argument
    # is kept for call compatibility but may already be a formatted comment and
    # must never be reinterpreted as an @username.
    username_clean = html.escape(
        billing.telegram_identity_label(
            user_tg_id,
            str(user.get("username") or ""),
            str(user.get("display_name") or ""),
            str(user.get("notes") or user.get("comment") or ""),
        )
    )
    if user.get("family_subscription"):
        family_owner_tg_id = int(user.get("family_owner_tg_id") or 0)
        family_owner_username = cabinet_service.public_username(
            family_owner_tg_id, user.get("family_owner_username")
        )
        family_owner_name = billing.telegram_identity_label(
            family_owner_tg_id,
            family_owner_username,
            str(user.get("family_owner_display_name") or ""),
            str(user.get("family_owner_notes") or ""),
        )
        username_clean += (
            f"<br><small>Семейная подписка пользователя "
            f"{html.escape(family_owner_name)}</small>"
        )
    sub_escaped = html.escape(sub_url, quote=True)
    bot_username = html.escape(_cabinet_bot_username(), quote=True)
    invite_code = html.escape(referral_codes.ensure_referral_code(config.DB_PATH, int(user.get("tg_id") or 0)))
    cabinet_logout_url = html.escape(public_path("/api/cabinet/logout"), quote=True)
    cabinet_connection_url = html.escape(public_path("/cabinet/connection"), quote=True)
    cabinet_home_url = html.escape(public_path("/cabinet"), quote=True)
    return f"""<!doctype html><html lang="ru" data-version="{html.escape(update_manager.current_version(), quote=True)}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#10161a"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><link rel="manifest" href="{html.escape(public_path("/cabinet/manifest.webmanifest"), quote=True)}?v={html.escape(update_manager.current_version())}"><link rel="apple-touch-icon" sizes="180x180" href="{html.escape(public_path("/static/icons/apple-touch-icon-v524.png"), quote=True)}"><link rel="stylesheet" href="{html.escape(public_path('/static/panel.css'), quote=True)}?v={html.escape(update_manager.current_version())}"><link rel="stylesheet" href="{html.escape(public_path('/static/console-grid.css'), quote=True)}?v={html.escape(update_manager.current_version())}"><link rel="stylesheet" href="{html.escape(public_path('/static/console-mobile.css'), quote=True)}?v={html.escape(update_manager.current_version())}"><script src="https://telegram.org/js/telegram-web-app.js"></script><title>Личный кабинет · {html.escape(str(config.SERVICE_NAME))}</title></head><body class="cabinet-page"><div class="cabinet-shell"><header class="cabinet-head"><div><div class="cabinet-brand">{_brand_mark()}{html.escape(str(config.SERVICE_NAME))}</div><div class="cabinet-subtitle">Личный кабинет</div></div><button type="button" id="cabinet-logout" class="button secondary small">Выйти</button></header><div id="cabinet-logout-result" role="alert"></div><main class="cabinet-main"><section class="cabinet-welcome"><div><div class="cabinet-eyebrow">Здравствуйте</div><h1>{username_clean}</h1><p>Управляйте подпиской, копируйте ссылку подключения и код приглашения.</p></div><span class="badge {status_cls}">{status}</span></section><section class="cabinet-actions"><a class="button" href="https://t.me/{bot_username}?start=renew">Продлить подписку</a><a class="button secondary" href="{cabinet_connection_url}">Как подключиться</a></section><section class="cabinet-grid"><div class="card cabinet-card cabinet-primary"><div class="cabinet-card-title"><span>Моя подписка</span><span class="cabinet-online {'is-online' if online else ''}">{'● Онлайн' if online else '○ Не в сети'}</span></div><div class="cabinet-number">{remaining}</div><div class="muted">Осталось</div><div class="cabinet-facts"><div><span>До</span><b>{html.escape(expiry_text)}</b></div><div><span>Использовано</span><b>{bytes_to_gb(used)} GB</b></div><div><span>Лимит</span><b>{quota}</b></div></div></div><div class="card cabinet-card"><h2>Ссылка подписки</h2><p class="muted">Используйте её в совместимых VPN-клиентах.</p><div class="cabinet-copy"><input id="cabinet-sub-url" aria-label="Ссылка подписки" value="{sub_escaped}" readonly><button type="button" id="cabinet-copy" class="button">Копировать</button></div><div id="cabinet-copy-result" class="muted cabinet-result" role="status"></div></div><div class="card cabinet-card"><h2>Трафик</h2><div class="cabinet-traffic"><div><span>Отдано</span><b>{bytes_to_gb(up)} GB</b></div><div><span>Скачано</span><b>{bytes_to_gb(down)} GB</b></div><div><span>Всего</span><b>{bytes_to_gb(used)} GB</b></div></div></div><div class="card cabinet-card"><h2>Код приглашения</h2><p class="muted">Приглашённый пользователь должен зарегистрироваться по коду и хотя бы один раз успешно оплатить подписку. После первой подтверждённой оплаты вы получите +10 бесплатных дней.</p><div class="cabinet-copy"><input id="cabinet-invite-code" aria-label="Код приглашения" value="{invite_code}" readonly><button type="button" id="cabinet-copy-invite" class="button">Копировать</button></div><div id="cabinet-invite-result" class="muted cabinet-result" role="status"></div></div><div class="card cabinet-card"><h2>Telegram-бот</h2><p>Откройте меню бота, чтобы управлять подпиской.</p><a class="button secondary" href="https://t.me/{bot_username}">Открыть Telegram-бота</a></div></section><section class="card cabinet-support"><h2>Нужна помощь?</h2><p class="muted">Для обращения к администратору используйте Telegram-бота.</p><a class="button" href="https://t.me/{bot_username}?start=support">Открыть поддержку в Telegram</a></section></main></div><script>(function(){{const tg=window.Telegram&&window.Telegram.WebApp;try{{if(tg){{tg.ready();tg.expand();if(tg.disableVerticalSwipes)tg.disableVerticalSwipes();}}}}catch(_e){{}}function bindCopy(buttonId, inputId, resultId, successText) {{
  const input = document.getElementById(inputId);
  const result = document.getElementById(resultId);
  document.getElementById(buttonId).addEventListener('click', async () => {{
    if (!input.value) {{ result.textContent = 'Пока нечего копировать.'; return; }}
    try {{
      await navigator.clipboard.writeText(input.value);
    }} catch {{
      input.focus();
      input.select();
      let copied = false;
      try {{ copied = document.execCommand('copy'); }} catch {{}}
      if (!copied) {{
        result.textContent = 'Текст выделен. Выберите «Копировать» или нажмите Ctrl+C.';
        return;
      }}
    }}
    result.textContent = successText;
  }});
}}
bindCopy('cabinet-copy', 'cabinet-sub-url', 'cabinet-copy-result', 'Ссылка скопирована.');
bindCopy('cabinet-copy-invite', 'cabinet-invite-code', 'cabinet-invite-result', 'Код скопирован.');
const logout = document.getElementById('cabinet-logout');
logout.addEventListener('click', async () => {{
  logout.disabled = true;
  try {{
    const response = await fetch('{cabinet_logout_url}', {{method:'POST', credentials:'same-origin'}});
    if (!response.ok || !(await response.json()).ok) throw new Error();
    location.href = '{cabinet_home_url}';
  }} catch {{
    logout.disabled = false;
    document.getElementById('cabinet-logout-result').textContent = 'Не удалось подтвердить выход. Проверьте соединение и нажмите «Выйти» ещё раз.';
  }}
}});
}})();</script></body></html>"""


def event_for_web(event: dict[str, Any], tg_id: int) -> dict[str, Any]:
    """Remove Telegram secrets and prepare one safe browser event."""
    result = dict(event)
    display_username = cabinet_service.public_username(
        tg_id, result.get("display_username")
    )
    result["display_username"] = display_username
    result["display_label"] = _panel_user_label(
        tg_id, display_username, result.get("display_name"), result.get("notes")
    )
    legacy_text = str(result.get("text") or "").strip()
    legacy_match = re.fullmatch(
        r"Отправлено:\s*(?:ContentType\.)?([A-Za-z_]+)",
        legacy_text,
        flags=re.IGNORECASE,
    )
    if legacy_match:
        legacy_kind = legacy_match.group(1).lower()
        legacy_label = {
            "photo": "Фото",
            "video": "Видео",
            "animation": "Анимация",
            "video_note": "Видеосообщение",
            "document": "Документ",
            "voice": "Голосовое сообщение",
            "audio": "Аудио",
            "sticker": "Стикер",
        }.get(legacy_kind, legacy_kind.replace("_", " ").capitalize())
        result["text"] = (
            f"[{legacy_label}] Файл был получен старой версией и не содержит Telegram file_id; "
            "показать его повторно невозможно."
        )
        result["legacy_media_missing"] = True
    metadata = dict(result.get("metadata") or {})
    media = metadata.get("media")
    if isinstance(media, dict) and media.get("file_id") and media.get("kind") in {"photo", "video"}:
        public_media = {
            key: media.get(key)
            for key in ("kind", "mime_type", "file_name", "file_size", "width", "height", "duration")
            if media.get(key) not in (None, "", 0)
        }
        public_media["url"] = public_path(f"/api/users/{int(tg_id)}/events/{int(result.get('id') or 0)}/media")
        metadata["media"] = public_media
    else:
        metadata.pop("media", None)
    metadata.pop("telegram_file_id", None)
    result["metadata"] = metadata
    return result


def _event_media_html(event: dict[str, Any]) -> str:
    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    media = metadata.get("media") if isinstance(metadata, dict) else None
    if not isinstance(media, dict):
        return ""
    url = html.escape(str(media.get("url") or ""), quote=True)
    if not url:
        return ""
    kind = str(media.get("kind") or "")
    filename = html.escape(str(media.get("file_name") or ("Фотография" if kind == "photo" else "Видео")))
    if kind == "photo":
        return (
            f'<a class="chat-media-link" href="{url}" target="_blank" rel="noopener">'
            f'<img class="chat-media-image" src="{url}" alt="{filename}" loading="lazy"></a>'
        )
    if kind == "video":
        return (
            f'<video class="chat-media-video" controls preload="metadata" playsinline src="{url}">'
            'Ваш браузер не поддерживает воспроизведение видео.</video>'
        )
    return ""


def render_user_events(events: list[dict[str, Any]], tg_id: int) -> str:
    result: list[str] = []
    identity = _current_identity_fields(int(tg_id))
    for raw_event in events:
        event = event_for_web({**raw_event, **identity}, tg_id)
        direction = str(event.get("direction") or "system")
        if direction not in {"in", "out", "system"}:
            direction = "system"
        text = str(event.get("text") or event.get("event_type") or "Событие")
        actor = str(event.get("actor") or event.get("username") or "system")
        text_html = html.escape(text).replace("\n", "<br>")
        failed = " failed" if not bool(event.get("success", True)) else ""
        result.append(
            f'<div class="chat-message {direction}{failed}" data-event-id="{int(event.get("id") or 0)}">'
            f'{_event_media_html(event)}<div class="chat-message-text">{text_html}</div>'
            f'<small>{html.escape(str(event.get("created_at") or ""))} · {html.escape(actor)}</small></div>'
        )
    return "".join(result)


def _chat_media_cache_path(tg_id: int, event_id: int, file_id: str) -> Path:
    digest = hashlib.sha256(str(file_id).encode("utf-8")).hexdigest()[:20]
    return CHAT_MEDIA_CACHE_DIR / str(int(tg_id)) / f"{int(event_id)}-{digest}.media"


def _prune_chat_media_cache(protected: Path | None = None) -> None:
    global CHAT_MEDIA_CACHE_LAST_PRUNE
    now = time.time()
    if now - CHAT_MEDIA_CACHE_LAST_PRUNE < 3600:
        return
    CHAT_MEDIA_CACHE_LAST_PRUNE = now
    try:
        CHAT_MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        max_age = max(1, int(getattr(config, "CHAT_MEDIA_CACHE_DAYS", 30))) * 86400
        max_bytes = max(16, int(getattr(config, "CHAT_MEDIA_CACHE_MAX_MB", 512))) * 1024 * 1024
        files: list[tuple[float, int, Path]] = []
        total = 0
        for path in CHAT_MEDIA_CACHE_DIR.rglob("*.media"):
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                stat = path.stat()
                if now - stat.st_mtime > max_age and path != protected:
                    path.unlink(missing_ok=True)
                    continue
                files.append((stat.st_mtime, stat.st_size, path))
                total += stat.st_size
            except OSError:
                continue
        if total > max_bytes:
            for _mtime, size, path in sorted(files):
                if path == protected:
                    continue
                path.unlink(missing_ok=True)
                total -= size
                if total <= max_bytes:
                    break
    except OSError:
        pass


def cached_event_media(tg_id: int, event_id: int) -> tuple[Path, str, str]:
    event = user_events.get_event(tg_id, event_id, db_path=config.DB_PATH)
    if not event:
        raise HTTPException(404, "Событие не найдено")
    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    media = metadata.get("media") if isinstance(metadata, dict) else None
    if not isinstance(media, dict) or media.get("kind") not in {"photo", "video"}:
        raise HTTPException(404, "В событии нет поддерживаемого медиа")
    file_id = str(media.get("file_id") or "")
    if not file_id:
        raise HTTPException(404, "Telegram file_id отсутствует")
    cache_path = _chat_media_cache_path(tg_id, event_id, file_id)
    cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    media_type = str(media.get("mime_type") or "")
    filename = safe_media_filename(str(media.get("file_name") or "media"), media_type)
    if not cache_path.is_file() or cache_path.stat().st_size <= 0:
        try:
            cache_path, media_type, downloaded_name = download_telegram_media_to_path(
                config.BOT_TOKEN,
                file_id,
                cache_path,
                timeout=300.0,
                max_bytes=max(1, int(getattr(config, "CHAT_MEDIA_MAX_MB", 100))) * 1024 * 1024,
                allowed_kinds=(str(media.get("kind")),),
            )
            filename = safe_media_filename(downloaded_name or filename, media_type)
        except Exception as error:
            raise HTTPException(502, f"Не удалось получить медиа из Telegram: {error}") from error
    elif not media_type:
        with cache_path.open("rb") as handle:
            media_type = detect_media_type(handle.read(128), filename, "") or "application/octet-stream"
    _prune_chat_media_cache(cache_path)
    return cache_path, media_type or "application/octet-stream", filename


def payment_attention_count() -> int:
    """Payments that need an operator decision or reconciliation."""
    with database() as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM payments WHERE status IN ('pending','processing') OR status IS NULL"
        ).fetchone()
    return max(0, int(row[0] or 0)) if row else 0


def _brand_mark(class_name: str = "brand-image") -> str:
    source = public_path("/static/fargo-logo.png") + "?v=" + update_manager.current_version()
    return f'<img class="{html.escape(class_name, quote=True)}" src="{html.escape(source, quote=True)}" alt="FargoVPN" width="48" height="48" decoding="async">'


def navigation(active: str, *, unread_total: int | None = None) -> str:
    items = [
        ("dashboard", "/", "home", "Обзор"),
        ("users", "/users", "users", "Пользователи"),
        ("subscription-tools", "/subscription-tools", "refresh", "Ссылки подписок"),
        ("messages", "/messages", "message", "Сообщения"),
        ("xui", "__XUI_EXTERNAL__", "xui", "3x-ui"),
        ("broadcast", "/broadcast", "broadcast", "Рассылка"),
        ("payments", "/payments", "card", "Оплаты"),
        ("monitoring", "/monitoring", "activity", "Мониторинг"),
        ("backups", "/backups", "backup", "Бэкапы"),
        ("updates", "/updates", "upload", "Обновления"),
        ("logs", "/logs", "logs", "Журналы"),
        ("audit", "/audit", "audit", "Аудит"),
        ("reminders", "/reminders", "bell", "Напоминания"),
        ("settings", "/settings", "settings", "Настройки"),
        ("profile", "/profile", "settings", "Профиль и вход"),
        ("diagnostics", "/diagnostics", "check", "Диагностика"),
    ]

    nav_svgs = {
        "home": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m3 10 9-7 9 7"/><path d="M5 9.5V21h14V9.5"/><path d="M9 21v-6h6v6"/></svg>',
        "users": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M16 20v-1.5a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4V20"/><circle cx="9.5" cy="7" r="3.5"/><path d="M17 4.7a3.5 3.5 0 0 1 0 6.8"/><path d="M21 20v-1.5a4 4 0 0 0-3-3.9"/></svg>',
        "refresh": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 7v5h-5"/><path d="M4 17v-5h5"/><path d="M6.1 9a7 7 0 0 1 11.5-2.5L20 9M4 15l2.4 2.5A7 7 0 0 0 17.9 15"/></svg>',
        "message": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11.5a7.5 7.5 0 0 1-8 7.5 9.6 9.6 0 0 1-3.4-.6L4 20l1.6-3.6A7.4 7.4 0 0 1 4 11.5 7.5 7.5 0 0 1 12 4a7.5 7.5 0 0 1 8 7.5Z"/><path d="M8 11.5h.01M12 11.5h.01M16 11.5h.01"/></svg>',
        "xui": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 7.8 4.5v9L12 21l-7.8-4.5v-9L12 3Z"/><path d="m8 8 4-2 4 2-4 2-4-2ZM8 8v5l4 2 4-2V8"/></svg>',
        "broadcast": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 14.5a3 3 0 0 1 0-5l12-5.5v16L4 14.5Z"/><path d="M16 9.5a4.5 4.5 0 0 1 0 5M19 7a8 8 0 0 1 0 10"/><path d="M7 15 9 20"/></svg>',
        "card": '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 10h18M7 15h4"/></svg>',
        "activity": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12h4l2.2-7 4.2 14 2.2-7H21"/></svg>',
        "backup": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 7a8 8 0 1 1-1.8 8"/><path d="M6 3v5h5"/></svg>',
        "cloud": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 19h10a4 4 0 0 0 .6-8A6 6 0 0 0 6 9.8 4.7 4.7 0 0 0 7 19Z"/></svg>',
        "upload": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 16V4M8 8l4-4 4 4"/><path d="M5 14v5h14v-5"/></svg>',
        "logs": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 5h13M7 12h13M7 19h13"/><path d="M4 5h.01M4 12h.01M4 19h.01"/></svg>',
        "audit": '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5"/><path d="M12 7v5l3 2"/></svg>',
        "bell": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 9a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9ZM10 21h4"/></svg>',
        "settings": '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="m19.4 15 .1.1-1.7 2.9-.2-.1a2 2 0 0 0-3 1.7v.2h-3.4v-.2a2 2 0 0 0-3-1.7l-.2.1-1.7-2.9.1-.1a2 2 0 0 0 0-3l-.1-.1 1.7-2.9.2.1a2 2 0 0 0 3-1.7v-.2h3.4v.2a2 2 0 0 0 3 1.7l.2-.1 1.7 2.9-.1.1a2 2 0 0 0 0 3Z"/></svg>',
        "check": '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5"/><path d="m8.5 12 2.3 2.3 4.7-5"/></svg>',
    }
    links: dict[str, str] = {}
    if unread_total is None:
        try:
            unread_total = int(user_events.unread_messages_summary(db_path=config.DB_PATH, totals_only=True).get("total") or 0)
        except Exception:
            unread_total = 0
    try:
        payment_total = payment_attention_count()
    except Exception:
        payment_total = 0
    xui_panel_url = str(getattr(config, "XUI_PANEL_URL", "") or getattr(config, "BASE_URL", "") or "").strip().rstrip("/")
    for key, url, icon, label in items:
        if key == "xui":
            if not xui_panel_url:
                continue
            url = xui_panel_url
        if url.startswith('/'):
            url = public_path(url)
        unread_badge = (
            '<span class="nav-unread-badge" data-unread-total aria-label="Непрочитанные сообщения"'
            + ("" if unread_total else " hidden")
            + ">"
            + (str(unread_total) if unread_total else "")
            + "</span>"
        ) if key == "messages" else ""
        payment_badge = (
            '<span class="nav-unread-badge" data-payment-attention aria-label="Оплаты, требующие внимания"'
            + ("" if payment_total else " hidden")
            + ">"
            + (str(payment_total) if payment_total else "")
            + "</span>"
        ) if key == "payments" else ""
        current_page = ' aria-current="page"' if key == active else ""
        links[key] = (
            f'<a class="{("active" if key == active else "")}" href="{url}"{current_page}>'
            f'<i class="nav-icon">{nav_svgs.get(icon, nav_svgs["settings"])}</i><span class="nav-label">{label}</span>'
            f'{unread_badge}{payment_badge}</a>'
        )

    groups = (
        ("Работа", ("dashboard", "users", "subscription-tools", "messages", "broadcast", "payments")),
        ("Сервер", ("xui", "monitoring", "backups", "logs", "diagnostics")),
        ("Управление", ("updates", "audit", "reminders", "settings")),
    )
    nav_html = "".join(
        '<div class="nav-group"><div class="nav-group-label">' + label + '</div>'
        + "".join(links[key] for key in keys if key in links) + '</div>'
        for label, keys in groups
    )
    return (
        f'<aside id="panel-sidebar" aria-label="Основная навигация"><div class="brand"><div class="logo">{_brand_mark()}</div><div>'
        f'<strong>{html.escape(str(config.SERVICE_NAME))}</strong><small>Панель управления</small></div></div>'
        '<button type="button" class="mobile-nav-close" id="panel-sidebar-close" style="display:none" aria-label="Закрыть меню" aria-controls="panel-sidebar">×</button>'
        f'<nav>{nav_html}</nav><div class="aside-foot">{links.get("profile", "")}<a href="{html.escape(public_path("/logout"), quote=True)}">⇥ Выйти</a></div></aside>'
    )

def update_banner() -> str:
    try:
        info = update_manager.cached_update_info()
        if info.get("available"):
            version = html.escape(str(info.get("version") or ""))
            return (
                '<div class="update-banner" id="global-update-banner"><strong>Доступно обновление '
                f'{version}</strong><span>Новая версия готова к установке.</span>'
                f'<a class="button small" href="{html.escape(public_path("/updates"), quote=True)}">Обновить</a></div>'
            )
    except Exception as exc:
        LOGGER.warning("Не удалось проверить наличие обновления для панели (%s)", type(exc).__name__)
    return ""


def _panel_asset_version() -> str:
    """Bust browser caches without changing the product VERSION."""
    values = [str(update_manager.current_version())]
    for name in ("panel.js", "panel.css", "console-grid.css", "console-mobile.css", "fargo-logo.png", "cascade.css", "monitoring.js", "users.js", "push.js", "settings.js", "diagnostic.js"):
        path = APP_DIR / "static" / name
        try:
            stat = path.stat()
            values.append(f"{name}:{stat.st_mtime_ns}:{stat.st_size}")
        except OSError:
            values.append(f"{name}:missing")
    return hashlib.sha256("|".join(values).encode("utf-8")).hexdigest()[:16]


def page(request: Request, title: str, body: str, active: str = "", scripts: str = "", *, unread_total: int | None = None) -> str:
    banner = update_banner() if active else ""
    banner_slot = banner if banner else ('<div id="global-update-slot"></div>' if active else "")
    flash = pop_flash(request) if active else ""
    navigation_html = navigation(active, unread_total=unread_total) if active else ""
    body_class = "panel-page" if active else "login-page"
    mobile_controls = (
        '<div class="mobile-topbar"><button type="button" class="mobile-nav-toggle" id="mobile-nav-toggle" aria-label="Открыть меню" aria-expanded="false" aria-controls="panel-sidebar">'
        '<span></span><span></span><span></span></button><div class="mobile-topbar-title">'
        f'{_brand_mark("mobile-brand-image")}{html.escape(str(config.SERVICE_NAME))}</div><a class="mobile-topbar-action" href="{html.escape(public_path("/messages"), quote=True)}" aria-label="Сообщения">'
        '<span class="nav-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11.5a7.5 7.5 0 0 1-8 7.5 9.6 9.6 0 0 1-3.4-.6L4 20l1.6-3.6A7.4 7.4 0 0 1 4 11.5 7.5 7.5 0 0 1 12 4a7.5 7.5 0 0 1 8 7.5Z"/></svg></span></a></div>'
        '<div class="mobile-nav-backdrop" id="mobile-nav-backdrop"></div>'
    ) if active else ""
    asset_version = _panel_asset_version()
    sw_url = public_path('/service-worker.js') + '?v=' + asset_version
    sw_scope = public_path('/')
    csrf_meta = (
        f'<meta name="fargovpn-csrf-token" content="{html.escape(session_csrf_token(request), quote=True)}">'
        if active else ""
    )
    # Mobile navigation is handled by panel.js; no inline fallback is injected.
    mobile_nav_fallback = ""
    if active:
        scripts = mobile_nav_fallback + scripts
    if active:
        body = re.sub(r'<header(?![^>]*\bclass=)([^>]*)>', r'<header class="page-header"\1>', body, count=1)
    return f'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{html.escape(title)} · {html.escape(str(config.SERVICE_NAME))}</title>
<meta name="theme-color" content="#10161a">
{csrf_meta}
<meta name="fargovpn-app-version" content="{html.escape(update_manager.current_version(), quote=True)}">
<meta name="fargovpn-sw-url" content="{html.escape(sw_url, quote=True)}">
<meta name="fargovpn-sw-scope" content="{html.escape(sw_scope, quote=True)}"><meta name="fargovpn-canonical-path" content="{html.escape(public_path('/'), quote=True)}">
<link rel="manifest" href="{html.escape(public_path("/manifest.webmanifest"), quote=True)}?v={asset_version}">
<link rel="apple-touch-icon" sizes="180x180" href="{html.escape(public_path('/static/icons/apple-touch-icon-v524.png'), quote=True)}">
<link rel="icon" href="{html.escape(public_path('/static/icons/apple-touch-icon-v524.png'), quote=True)}" type="image/png">
<link rel="stylesheet" href="{html.escape(public_path('/static/panel.css'), quote=True)}?v={asset_version}">
<link rel="stylesheet" href="{html.escape(public_path('/static/console-grid.css'), quote=True)}?v={asset_version}">
<link rel="stylesheet" href="{html.escape(public_path('/static/console-mobile.css'), quote=True)}?v={asset_version}">
</head><body class="{body_class}">{navigation_html}{mobile_controls}<main>{banner_slot}{flash}{body}</main>
<script src="{html.escape(public_path('/static/panel.js'), quote=True)}?v={asset_version}" defer></script>{scripts}</body></html>'''


def _request_wants_json_response(request: Request) -> bool:
    """Recognize JSON/fetch clients even on HTML-oriented routes like message_user."""
    accept = str(request.headers.get("accept") or "").casefold()
    requested_with = str(request.headers.get("x-requested-with") or "").strip().casefold()
    return "application/json" in accept or requested_with == "xmlhttprequest"


@app.exception_handler(401)
async def unauthorized(request: Request, error: Exception):
    detail = str(getattr(error, "detail", "Требуется авторизация"))
    if request.url.path.startswith(("/api/", "/panel/api/")) or _request_wants_json_response(request):
        return JSONResponse({"ok": False, "data": None, "error": {"code": "unauthorized", "message": detail}, "detail": detail}, status_code=401)
    return RedirectResponse(public_path("/login"), 303)

@app.exception_handler(HTTPException)
async def api_http_exception(request: Request, error: HTTPException):
    if request.url.path.startswith(("/api/", "/panel/api/")):
        detail = str(error.detail or "Запрос отклонён")
        code = {400:"bad_request",401:"unauthorized",403:"forbidden",404:"not_found",409:"conflict",422:"validation_error",429:"rate_limited"}.get(int(error.status_code), "http_error")
        headers = dict(error.headers or {})
        return JSONResponse({"ok": False, "data": None, "error": {"code": code, "message": detail}, "detail": detail}, status_code=error.status_code, headers=headers)
    # Keep standard HTTP errors (403/404/422, etc.) as real HTTP responses for
    # browser routes. Re-raising from a custom handler bypasses FastAPI's default
    # handler and turns expected access denials into unhandled server errors.
    return await http_exception_handler(request, error)

@app.exception_handler(Exception)
async def unhandled_exception(request: Request, error: Exception):
    if request.url.path.startswith(("/api/", "/panel/api/")):
        LOGGER.exception("Unhandled API exception method=%s path=%s", request.method, request.url.path)
        return JSONResponse({"ok": False, "data": None, "error": {"code": "internal_error", "message": "Внутренняя ошибка панели. Подробности записаны в журнал."}, "detail": "Внутренняя ошибка панели. Подробности записаны в журнал."}, status_code=500)
    raise error


@app.get("/favicon.ico")
def favicon():
    icon = APP_DIR / "static" / "icons" / "icon-192.png"
    if not icon.is_file():
        raise HTTPException(404, "Favicon not found")
    return FileResponse(icon, media_type="image/png")


@app.get("/manifest.webmanifest")
def manifest_webmanifest():
    version = update_manager.current_version()
    prefix = public_path("/").rstrip("/") + "/"
    payload = {
        "name": str(config.SERVICE_NAME),
        "short_name": str(config.SERVICE_NAME)[:24],
        "description": "Панель управления VPN Service Platform",
        "start_url": prefix,
        "scope": prefix,
        "display": "standalone",
        "background_color": "#10161a",
        "theme_color": "#10161a",
        "lang": "ru",
        "id": prefix,
        "icons": [
            {"src": prefix + "static/icons/fargo-192-v524.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": prefix + "static/icons/fargo-512-v524.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": prefix + "static/icons/fargo-maskable-v524.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "version": str(version),
    }
    response = JSONResponse(payload)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


@app.get("/cabinet/manifest.webmanifest")
def cabinet_manifest():
    cabinet_root = public_path("/cabinet").rstrip("/")
    prefix = cabinet_root + "/"
    return JSONResponse({
        "name": str(config.SERVICE_NAME) + " · Личный кабинет",
        "short_name": "FargoVPN",
        "start_url": cabinet_root,
        "scope": prefix,
        "display": "standalone",
        "background_color": "#10161a",
        "theme_color": "#10161a",
        "lang": "ru",
        "id": prefix,
        "icons": [
            {"src": public_path("/static/icons/fargo-192-v524.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": public_path("/static/icons/fargo-512-v524.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": public_path("/static/icons/fargo-maskable-v524.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    })


@app.get("/service-worker.js")
def service_worker():
    version = update_manager.current_version()
    prefix = public_path("/").rstrip("/")
    script = (APP_DIR / "service-worker.js").read_text(encoding="utf-8")
    script = script.replace("__FARGOVPN_CACHE__", f"fargovpn-static-v{version}")
    script = script.replace("__FARGOVPN_BASE__", prefix + "/")
    script = script.replace("__FARGOVPN_VERSION__", str(version))
    response = Response(content=script, media_type="application/javascript")
    response.headers["Service-Worker-Allowed"] = prefix + "/"
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    action = html.escape(public_path("/login"), quote=True)
    target = json.dumps(public_path("/"))
    service = html.escape(str(config.SERVICE_NAME))
    body = """<div class="login-wrap"><div class="card login-card"><div class="login-brand"><div class="logo">__FARGOVPN_BRAND__</div><div><strong>%s</strong><span>Панель управления</span></div></div><h1>Вход в панель</h1><form id="login-form" method="post" action="%s"><div class="setting"><label for="login-user">Логин</label><input id="login-user" name="username" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" required></div><div class="setting"><label for="login-pass">Пароль</label><input id="login-pass" name="password" type="password" autocomplete="current-password" required></div><button id="login-submit" class="button" type="submit">Войти по паролю</button><button id="passkey-login" class="button secondary" type="button" data-target="%s" hidden>Войти по Face ID / Touch ID</button><p class="muted">Чтобы входить по Face ID или Touch ID, добавьте ключ доступа в профиле.</p><div id="login-status" class="login-status" aria-live="polite"></div></form></div></div><script>
(function(){
 // Keep password login as a real HTML form POST. iOS Safari and browser password
 // managers can then detect successful login and offer to save/autofill it.
 const f=document.getElementById('login-form');
 if(f){f.addEventListener('submit',function(){const b=document.getElementById('login-submit');if(b)b.disabled=true;});}
})();</script><script>
(function(){
 const btn=document.getElementById('passkey-login'), status=document.getElementById('login-status');
 if(!btn)return;
 const optionsUrl=%s,verifyUrl=%s;
 const secure=(window.isSecureContext===true)&&!!(navigator.credentials&&window.PublicKeyCredential);
 if(!secure)return;
 btn.hidden=false;
 function fromB64(s){const v=String(s||'').replace(/-/g,'+').replace(/_/g,'/');const b=atob(v+'='.repeat((4-v.length%%4)%%4));return Uint8Array.from(b,c=>c.charCodeAt(0));}
 function toB64(buf){let s='';for(const b of new Uint8Array(buf))s+=String.fromCharCode(b);return btoa(s).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');}
 function publicKeyOptions(o){o.challenge=fromB64(o.challenge);if(o.user&&o.user.id)o.user.id=fromB64(o.user.id);for(const k of ['allowCredentials','excludeCredentials'])for(const c of (o[k]||[]))c.id=fromB64(c.id);return o;}
 function credentialJSON(c){const r=c.response,out={id:c.id,rawId:toB64(c.rawId),type:c.type,clientExtensionResults:c.getClientExtensionResults?c.getClientExtensionResults():{},authenticatorAttachment:c.authenticatorAttachment||null,response:{}};for(const k of ['clientDataJSON','attestationObject','authenticatorData','signature','userHandle'])if(r[k])out.response[k]=toB64(r[k]);if(r.getTransports)out.response.transports=r.getTransports();return out;}
 async function authenticatePasskey(automatic=false){if(btn.disabled)return;btn.disabled=true;status.textContent='Ожидаю подтверждение биометрии…';status.className='login-status';try{const a=await fetch(optionsUrl,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Accept':'application/json','X-Requested-With':'XMLHttpRequest'}});const ad=await a.json();if(!a.ok||!ad.ok)throw new Error(ad.detail||'Passkey недоступен');const cred=await navigator.credentials.get({publicKey:publicKeyOptions(ad.options)});const r=await fetch(verifyUrl,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','Accept':'application/json','X-Requested-With':'XMLHttpRequest'},body:JSON.stringify({credential:credentialJSON(cred)})});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.detail||'Проверка passkey не пройдена');status.textContent='Вход выполнен';status.className='login-status ok';window.location.replace(d.redirect||btn.dataset.target||'/');}catch(e){status.textContent=automatic?'Для входа нажмите Face ID / Touch ID или используйте пароль.':'❌ '+(e.message||'Вход по passkey не выполнен');status.className=automatic?'login-status':'login-status bad';}finally{btn.disabled=false;}}
 btn.addEventListener('click',()=>authenticatePasskey(false));
 const standalone=window.matchMedia?.('(display-mode: standalone)').matches||navigator.standalone===true;
 if(standalone&&new URLSearchParams(location.search).get('auto_passkey')!=='0'){
   let attempted=false;
   const start=()=>{if(attempted||document.hidden)return;attempted=true;document.removeEventListener('visibilitychange',start);authenticatePasskey(true);};
   if(document.hidden)document.addEventListener('visibilitychange',start);else start();
 }
})();</script>""" % (service, action, target, json.dumps(public_path("/api/webauthn/authentication/options")), json.dumps(public_path("/api/webauthn/authentication/verify")))
    body = body.replace("__FARGOVPN_BRAND__", _brand_mark())
    return page(request, "Вход", body)


@app.post("/login")
def login_post(request: Request, username: str = Form(), password: str = Form()):
    ip_address = request_ip(request)
    clean_username = str(username or "").strip()[:200]

    def verify():
        # Keep the password check even if the supplied name does not match.
        valid_username = _secure_text_compare(clean_username, str(config.WEB_USERNAME))
        valid_password = verify_password(password)
        return valid_username and valid_password

    attempt = auth_security.login_attempt(ip_address, clean_username, verify, db_path=config.DB_PATH)
    wants_json = "application/json" in request.headers.get("accept", "").lower() or request.headers.get("x-requested-with") == "XMLHttpRequest"
    if not attempt.checked:
        state = attempt.state
        retry_after = max(1, state.retry_after)
        audit("security", "login_blocked", f"ip={ip_address}; retry={state.retry_after}")
        if wants_json:
            return JSONResponse({"ok": False, "detail": f"Слишком много неудачных попыток. Повторите через {retry_after} сек.", "retry_after": retry_after}, status_code=429, headers={"Retry-After": str(retry_after)})
        body = (
            '<div class="login-wrap"><div class="card login-card">'
            '<h2>Вход временно ограничен</h2><p>Слишком много неудачных попыток. '
            f'Повторите через {retry_after} сек.</p>'
            '<a class="button secondary" href="'+html.escape(public_path('/login'), quote=True)+'">Вернуться</a></div></div>'
        )
        return HTMLResponse(page(request, "Вход", body), 429, headers={"Retry-After": str(retry_after)})

    if attempt.authenticated:
        auth_security.prune(db_path=config.DB_PATH)
        if not str(config.WEB_PASSWORD_HASH).startswith("pbkdf2_sha256$"):
            save_config_values({"WEB_PASSWORD_HASH": _password_hash(password)})
        request.session.clear()
        request.session["auth"] = True
        request.session["auth_version"] = auth_credentials_version()
        request.session["user"] = clean_username
        request.session["login_at"] = int(time.time())
        audit(clean_username, "login_success", f"ip={ip_address}")
        has_passkey = False
        try:
            with database() as connection:
                has_passkey = bool(connection.execute(
                    "SELECT 1 FROM webauthn_credentials WHERE user_name=? LIMIT 1", (clean_username,)
                ).fetchone())
        except Exception as error:
            LOGGER.warning("Не удалось проверить зарегистрированные passkeys: %s", error)
        destination = public_path("/") if has_passkey else public_path("/profile?setup_passkey=1")
        if "application/json" in request.headers.get("accept", "").lower() or request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JSONResponse({"ok": True, "redirect": destination, "offer_passkey": not has_passkey})
        return RedirectResponse(destination, 303)

    failed = attempt.state
    audit("security", "login_failure", f"ip={ip_address}; blocked={not failed.allowed}")
    retry = max(1, failed.retry_after)
    detail = (
        f"Слишком много неудачных попыток. Повторите через {retry} сек."
        if not failed.allowed
        else "Неверный логин или пароль."
    )
    body = (
        '<div class="login-wrap"><div class="card login-card"><h2>Войти не удалось</h2>'
        f'<p>{html.escape(detail)}</p><a class="button secondary" href="/login">Повторить</a></div></div>'
    )
    status_code = 429 if not failed.allowed else 403
    headers = {"Retry-After": str(retry)} if status_code == 429 else None
    if wants_json:
        payload = {"ok": False, "detail": detail}
        if status_code == 429:
            payload["retry_after"] = retry
        return JSONResponse(payload, status_code=status_code, headers=headers)
    return HTMLResponse(page(request, "Вход", body), status_code, headers=headers)


@app.get("/logout")
def logout(request: Request):
    require_auth(request)
    token = html.escape(session_csrf_token(request), quote=True)
    body = (f'<div class="card"><h1>Выход из панели</h1>'
            f'<form method="post" action="{html.escape(public_path("/logout"), quote=True)}">'
            f'<input type="hidden" name="csrf_token" value="{token}">'
            '<button type="submit">Выйти</button></form></div>')
    return HTMLResponse(page(request, "Выход", body))


@app.post("/logout")
async def logout_post(request: Request):
    form = await request.form()
    require_auth(request, str(form.get("csrf_token") or ""))
    request.session.clear()
    return RedirectResponse(public_path("/login") + "?auto_passkey=0", 303)


def dashboard_backup_status() -> dict[str, Any]:
    """Return the latest local backup and Telegram delivery state."""
    result: dict[str, Any] = {
        "state": "bad",
        "label": "Нет резервной копии",
        "filename": "",
        "created_at": "",
        "telegram_ok": False,
        "pending": False,
    }
    try:
        backup_dir = Path(config.BACKUP_DIR)
        archives = [path for path in backup_dir.glob("vpn_service_full_backup_*.tar.gz") if path.is_file()]
        latest_local = max(archives, key=lambda item: item.stat().st_mtime) if archives else None
    except OSError:
        latest_local = None
    if not latest_local:
        return result

    filename = latest_local.name
    created_dt = panel_from_timestamp(latest_local.stat().st_mtime)
    result.update({
        "filename": filename,
        "created_at": created_dt.isoformat(timespec="seconds"),
        "label": f"Последний: {created_dt.strftime('%d.%m.%Y %H:%M')}",
    })
    try:
        with database() as connection:
            exists = bool(connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='backup_runs'"
            ).fetchone())
            if exists:
                columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(backup_runs)")}
                if {"filename", "telegram_ok", "error", "created_at"}.issubset(columns):
                    row = connection.execute(
                        "SELECT telegram_ok,error,created_at FROM backup_runs WHERE filename=? ORDER BY id DESC LIMIT 1",
                        (filename,),
                    ).fetchone()
                    if row:
                        result["telegram_ok"] = bool(row["telegram_ok"])
                        result["run_created_at"] = str(row["created_at"] or "")
                        result["error"] = str(row["error"] or "")
    except (OSError, DBAPIError) as error:
        LOGGER.warning("Не удалось прочитать статус доставки бэкапа: %s", error)

    try:
        state_path = Path(getattr(config, "BACKUP_STATE_PATH", "/var/lib/vpn-service/backup-state.json"))
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
        pending = [item for item in state.get("pending_deliveries", []) if isinstance(item, dict)] if isinstance(state, dict) else []
        result["pending"] = any(str(item.get("archive")) == str(latest_local) for item in pending)
    except (OSError, ValueError, TypeError):
        result["pending"] = False

    telegram_enabled = bool(getattr(config, "BACKUP_TELEGRAM", True))
    delivery_ok = (not telegram_enabled) or result["telegram_ok"]
    if result["pending"]:
        result["state"] = "warn"
        result["label"] = f"Ожидает доставки · {created_dt.strftime('%d.%m.%Y %H:%M')}"
    elif delivery_ok:
        result["state"] = "ok"
    else:
        result["state"] = "warn"
        result["label"] = f"Есть недоставленные · {created_dt.strftime('%d.%m.%Y %H:%M')}"
    return result


def dashboard_users_snapshot() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load dashboard data while keeping identity normalization separate from fallback state."""
    try:
        users, snapshot = live_users()
        if not isinstance(snapshot, dict):
            snapshot = {"stale": True, "error": "Некорректный ответ snapshot"}
    except Exception as error:
        LOGGER.exception("Не удалось получить live snapshot для обзора: %s", error)
        try:
            users = _local_users()
        except Exception:
            LOGGER.exception("Не удалось получить локальный список пользователей для обзора")
            users = []
        snapshot = {
            "stale": True,
            "error": str(error),
            "server_traffic_summary": {},
            "traffic_summary": {},
        }

    for item in users:
        try:
            identity_tg_id = int(item.get("tg_id") or 0)
        except (TypeError, ValueError):
            identity_tg_id = 0
        item["username"] = cabinet_service.public_username(
            identity_tg_id, item.get("username")
        )
        # live_users normally returns enriched rows. If its processing fails,
        # _local_users() is the safe fallback; normalize its shape instead of
        # indexing absent keys and turning the whole Overview into HTTP 500.
        expiry = int(item.get("expiry_time") or 0)
        enabled = bool(item.get("enable", True))
        item.setdefault("enable", enabled)
        item.setdefault("online", False)
        item.setdefault("traffic_used", int(item.get("up") or 0) + int(item.get("down") or 0))
        item.setdefault("quota_remaining", max(0, int(item.get("total") or 0) - int(item.get("up") or 0) - int(item.get("down") or 0)) if int(item.get("total") or 0) > 0 else None)
        item.setdefault("active", enabled and bool(str(item.get("email") or "").strip() or str(item.get("uuid") or "").strip() or str(item.get("sub_id") or "").strip()) and (expiry <= 0 or expiry > int(time.time() * 1000)))
        item.setdefault("last_online_ts", int(item.get("last_online_ts") or 0))
        item.setdefault("remaining_days", remaining_days(expiry, int(time.time() * 1000)))
    return users, snapshot


def _require_webauthn_context(request: Request) -> tuple[str, str]:
    try:
        return webauthn_service.webauthn_context(request)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


def _passkey_imports() -> dict[str, Any]:
    try:
        return webauthn_service.get_webauthn()
    except RuntimeError as error:
        raise HTTPException(503, str(error)) from error


def _passkey_session_login(request: Request, username: str, ip_address: str, login_version: str) -> None:
    request.session.clear()
    request.session["auth"] = True
    request.session["auth_version"] = login_version
    request.session["user"] = username
    request.session["login_at"] = int(time.time())
    request.session["csrf_token"] = secrets.token_urlsafe(32)
    audit(username, "passkey_login_success", f"ip={ip_address}")


@app.post("/api/webauthn/authentication/options")
def passkey_authentication_options(request: Request):
    _passkey_imports()
    ip_address = request_ip(request)
    ip_state = auth_security.check_login(ip_address, auth_security.GLOBAL_USERNAME_KEY, db_path=config.DB_PATH)
    if not ip_state.allowed:
        return JSONResponse({"ok": False, "detail": f"Слишком много попыток. Повторите через {ip_state.retry_after} сек."}, status_code=429, headers={"Retry-After": str(max(1, ip_state.retry_after))})
    rp_id, origin = _require_webauthn_context(request)
    options = webauthn_service.authentication_options(rp_id)
    request.session["webauthn_auth_challenge"] = str(options.get("challenge") or "")
    request.session["webauthn_auth_started_at"] = int(time.time())
    request.session["webauthn_auth_rp_id"] = rp_id
    request.session["webauthn_auth_origin"] = origin
    return {"ok": True, "options": options}


@app.post("/api/webauthn/authentication/verify")
async def passkey_authentication_verify(request: Request):
    _passkey_imports()
    ip_address = request_ip(request)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    credential = payload.get("credential") if isinstance(payload, dict) else None
    challenge = str(request.session.pop("webauthn_auth_challenge", "") or "")
    started = int(request.session.pop("webauthn_auth_started_at", 0) or 0)
    rp_id = str(request.session.pop("webauthn_auth_rp_id", "") or "")
    origin = str(request.session.pop("webauthn_auth_origin", "") or "")
    if not isinstance(credential, dict) or not challenge or not started or int(time.time()) - started > 300:
        return JSONResponse({"ok": False, "detail": "Запрос passkey истёк. Повторите вход."}, status_code=400)
    try:
        current_rp, current_origin = _require_webauthn_context(request)
        if (rp_id, origin) != (current_rp, current_origin):
            raise ValueError("Домен панели изменился во время проверки passkey")
        credential_id = str(credential.get("id") or credential.get("rawId") or "")
        login_version = auth_credentials_version()
        with database() as connection:
            row = connection.execute(
                "SELECT credential_id,user_name,public_key,sign_count FROM webauthn_credentials WHERE credential_id=?",
                (credential_id,),
            ).fetchone()
        if not row:
            raise ValueError("Это устройство не зарегистрировано в панели")
        username = str(row[1] or "")
        if not _secure_text_compare(username, str(config.WEB_USERNAME)):
            raise ValueError("Passkey не относится к текущей учётной записи панели")
        verification = webauthn_service.verify_authentication(
            credential, challenge, rp_id, origin, str(row[2] or ""), int(row[3] or 0)
        )
        with database() as connection:
            webauthn_service.confirm_authentication(
                connection, credential_id, username, str(row[2] or ""), int(verification.new_sign_count or 0)
            )
        auth_security.record_success(ip_address, username, reset_ip=True, db_path=config.DB_PATH)
        auth_security.prune(db_path=config.DB_PATH)
        _passkey_session_login(request, username, ip_address, login_version)
        return {"ok": True, "redirect": public_path("/")}
    except HTTPException:
        raise
    except Exception as error:
        failed = auth_security.record_failure(ip_address, auth_security.GLOBAL_USERNAME_KEY, db_path=config.DB_PATH)
        audit("security", "passkey_login_failure", f"ip={ip_address}; reason={type(error).__name__}")
        status = 429 if not failed.allowed else 401
        detail = f"Слишком много попыток. Повторите через {failed.retry_after} сек." if status == 429 else "Не удалось подтвердить passkey. Используйте пароль или повторите попытку."
        return JSONResponse({"ok": False, "detail": detail}, status_code=status, headers={"Retry-After": str(max(1, failed.retry_after))} if status == 429 else None)


@app.post("/api/webauthn/registration/options")
def passkey_registration_options(request: Request):
    require_auth(request)
    _passkey_imports()
    username = str(request.session.get("user") or "").strip()
    if not username:
        raise HTTPException(401)
    rp_id, origin = _require_webauthn_context(request)
    with database() as connection:
        rows = connection.execute(
            "SELECT credential_id FROM webauthn_credentials WHERE user_name=? ORDER BY created_at",
            (username,),
        ).fetchall()
    options = webauthn_service.registration_options(
        username, rp_id, str(getattr(config, "SERVICE_NAME", "FargoVPN")),
        [str(row[0]) for row in rows],
    )
    request.session["webauthn_register_challenge"] = str(options.get("challenge") or "")
    request.session["webauthn_register_started_at"] = int(time.time())
    request.session["webauthn_register_rp_id"] = rp_id
    request.session["webauthn_register_origin"] = origin
    return {"ok": True, "options": options}


@app.post("/api/webauthn/registration/verify")
async def passkey_registration_verify(request: Request):
    require_auth(request)
    _passkey_imports()
    username = str(request.session.get("user") or "").strip()
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    credential = payload.get("credential") if isinstance(payload, dict) else None
    label = str(payload.get("label") or "Passkey на этом устройстве").strip()[:80] if isinstance(payload, dict) else "Passkey на этом устройстве"
    challenge = str(request.session.pop("webauthn_register_challenge", "") or "")
    started = int(request.session.pop("webauthn_register_started_at", 0) or 0)
    rp_id = str(request.session.pop("webauthn_register_rp_id", "") or "")
    origin = str(request.session.pop("webauthn_register_origin", "") or "")
    if not isinstance(credential, dict) or not challenge or not started or int(time.time()) - started > 300:
        raise HTTPException(400, "Запрос регистрации passkey истёк. Повторите попытку.")
    current_rp, current_origin = _require_webauthn_context(request)
    if (rp_id, origin) != (current_rp, current_origin):
        raise HTTPException(400, "Домен панели изменился во время регистрации passkey")
    try:
        verified = webauthn_service.verify_registration(credential, challenge, rp_id, origin)
        credential_id = webauthn_service.encode_bytes(verified.credential_id)
        public_key = webauthn_service.encode_bytes(verified.credential_public_key)
        transports = webauthn_service.clean_transports((credential.get("response") or {}).get("transports"))
        with database() as connection:
            connection.execute("LOCK TABLE webauthn_credentials IN ROW EXCLUSIVE MODE")
            require_auth(request)
            connection.execute(
                "INSERT INTO webauthn_credentials(credential_id,user_name,public_key,sign_count,device_type,backed_up,transports,label) VALUES(?,?,?,?,?,?,?,?)",
                (credential_id, username, public_key, int(verified.sign_count or 0), str(getattr(verified, "credential_device_type", "") or ""), int(bool(getattr(verified, "credential_backed_up", False))), transports, label or "Passkey на этом устройстве"),
            )
    except HTTPException:
        raise
    except Exception as error:
        LOGGER.warning("Регистрация passkey отклонена (%s)", type(error).__name__)
        raise HTTPException(400, "Не удалось зарегистрировать passkey. Проверьте домен и повторите попытку.") from error
    audit(username, "passkey_registered", f"credential={credential_id[:12]}")
    return {"ok": True, "detail": "Вход по Face ID / Touch ID включён."}


@app.get("/api/webauthn/credentials")
def passkey_credentials(request: Request):
    require_auth(request)
    with database() as connection:
        rows = connection.execute(
            "SELECT credential_id,label,created_at,last_used_at,device_type,backed_up,transports FROM webauthn_credentials WHERE user_name=? ORDER BY created_at DESC",
            (str(request.session.get("user") or ""),),
        ).fetchall()
    keys = ("credential_id", "label", "created_at", "last_used_at", "device_type", "backed_up", "transports")
    return {"items": [dict(zip(keys, tuple(row))) for row in rows]}


@app.delete("/api/webauthn/credentials/{credential_id}")
def passkey_credential_delete(request: Request, credential_id: str):
    require_auth(request)
    username = str(request.session.get("user") or "")
    with database() as connection:
        result = connection.execute(
            "DELETE FROM webauthn_credentials WHERE credential_id=? AND user_name=?",
            (str(credential_id), username),
        )
    if int(getattr(result, "rowcount", 0) or 0) <= 0:
        raise HTTPException(404, "Устройство не найдено")
    audit(username, "passkey_removed", f"credential={str(credential_id)[:12]}")
    return {"ok": True}


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request):
    require_auth(request)
    username = str(request.session.get("user") or "")
    token = html.escape(session_csrf_token(request), quote=True)
    try:
        with database() as connection:
            rows = connection.execute(
                "SELECT credential_id,label,created_at,last_used_at,device_type,backed_up FROM webauthn_credentials WHERE user_name=? ORDER BY created_at DESC",
                (username,),
            ).fetchall()
    except Exception as error:
        LOGGER.warning("Не удалось загрузить passkeys профиля: %s", error)
        rows = []
    devices = []
    for row in rows:
        credential_id, label, created_at, last_used_at, device_type, backed_up = tuple(row)
        device_label = html.escape(str(label or "Passkey на этом устройстве"))
        created_text = html.escape(str(created_at or "Дата неизвестна"))
        used_text = html.escape(str(last_used_at or "Ещё не использовался"))
        devices.append(
            f'<div class="card passkey-device"><div><strong>{device_label}</strong><div class="muted">Добавлено: {created_text} · Последний вход: {used_text}</div></div>'
            f'<button class="secondary passkey-remove" type="button" data-credential="{html.escape(str(credential_id), quote=True)}">Удалить устройство</button></div>'
        )
    body = r'''<header><div><h1>Профиль и вход</h1><div class="subtitle">Управление устройствами для входа в панель FargoVPN</div></div></header>
<div class="grid"><div class="card full"><h2>Face ID / Touch ID</h2><p>После регистрации passkey можно входить в панель с помощью биометрии устройства. Пароль остаётся доступен как резервный способ. Для регистрации и входа нужен HTTPS и домен, заданный в WEB_DOMAIN.</p><div class="actions"><button type="button" id="passkey-register" data-csrf="__TOKEN__">Включить вход по Face ID / Touch ID</button></div><div id="passkey-profile-status" class="muted" aria-live="polite"></div></div><div class="card full"><h2>Зарегистрированные устройства</h2><div id="passkey-device-list">__DEVICES__</div></div><div class="card full"><h2>Сессия панели</h2><p>Срок сессии настраивается в разделе «Настройки». При изменении логина или пароля существующие сессии и passkey-входы проверяются повторно.</p><p class="muted">В целях безопасности здесь не отображаются секреты и данные публичных ключей.</p></div></div>
<script>
(function(){
 const base=__BASE__,csrf=document.getElementById('passkey-register')?.dataset.csrf||'',btn=document.getElementById('passkey-register'),status=document.getElementById('passkey-profile-status'),list=document.getElementById('passkey-device-list');
 function fromB64(s){const v=String(s||'').replace(/-/g,'+').replace(/_/g,'/');const b=atob(v+'='.repeat((4-v.length%4)%4));return Uint8Array.from(b,c=>c.charCodeAt(0));}
 function toB64(buf){let s='';for(const b of new Uint8Array(buf))s+=String.fromCharCode(b);return btoa(s).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');}
 function publicKeyOptions(o){o.challenge=fromB64(o.challenge);if(o.user&&o.user.id)o.user.id=fromB64(o.user.id);for(const k of ['allowCredentials','excludeCredentials'])for(const c of (o[k]||[]))c.id=fromB64(c.id);return o;}
 function credentialJSON(c){const r=c.response,out={id:c.id,rawId:toB64(c.rawId),type:c.type,clientExtensionResults:c.getClientExtensionResults?c.getClientExtensionResults():{},authenticatorAttachment:c.authenticatorAttachment||null,response:{}};for(const k of ['clientDataJSON','attestationObject','authenticatorData','signature','userHandle'])if(r[k])out.response[k]=toB64(r[k]);if(r.getTransports)out.response.transports=r.getTransports();return out;}
 async function beginRegistration(){if(!window.isSecureContext||!navigator.credentials||!window.PublicKeyCredential)throw new Error('Биометрия недоступна в этом браузере или соединение не HTTPS.');const o=await fetch(base+'api/webauthn/registration/options',{method:'POST',credentials:'same-origin',headers:{'X-CSRF-Token':csrf,'Accept':'application/json'},cache:'no-store'});const od=await o.json();if(!o.ok||!od.ok)throw new Error(od.detail||'Не удалось начать регистрацию');const cred=await navigator.credentials.create({publicKey:publicKeyOptions(od.options)});const label=prompt('Название устройства','iPhone / Face ID')||'Passkey на этом устройстве';const r=await fetch(base+'api/webauthn/registration/verify',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf,'Accept':'application/json'},body:JSON.stringify({credential:credentialJSON(cred),label}),cache:'no-store'});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.detail||'Не удалось сохранить passkey');status.textContent='✅ '+(d.detail||'Passkey зарегистрирован');location.reload();}
 btn?.addEventListener('click',async()=>{btn.disabled=true;status.textContent='Запускаю регистрацию passkey…';try{await beginRegistration();}catch(e){status.textContent='❌ '+(e.message||'Ошибка регистрации');}finally{btn.disabled=false;}});
 list?.querySelectorAll('.passkey-remove').forEach(b=>b.addEventListener('click',async()=>{if(!confirm('Удалить это устройство? Вход по нему больше не будет работать.'))return;b.disabled=true;try{const r=await fetch(base+'api/webauthn/credentials/'+encodeURIComponent(b.dataset.credential||''),{method:'DELETE',credentials:'same-origin',headers:{'X-CSRF-Token':csrf,'Accept':'application/json'},cache:'no-store'});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.detail||'Ошибка удаления');location.reload();}catch(e){status.textContent='❌ '+(e.message||'Ошибка удаления');b.disabled=false;}}));
 if(new URLSearchParams(location.search).get('setup_passkey')==='1'&&status)status.textContent='Пароль сохранён? Теперь можно отдельно включить вход по Face ID / Touch ID кнопкой выше.';
})();
</script>'''
    body = body.replace("__TOKEN__", token).replace("__DEVICES__", "".join(devices) if devices else '<div class="empty-state">Устройства для биометрического входа пока не зарегистрированы.</div>').replace("__BASE__", json.dumps(public_path("/") ))
    return page(request, "Профиль и вход", body, "profile")


def _dashboard_message_feed(connection) -> dict[str, Any]:
    """The latest six incoming/outgoing events and today's count, in panel local time."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_events'").fetchone():
        return {"today": 0, "items": []}
    today = connection.execute(
        "SELECT COUNT(*) FROM user_events WHERE direction IN ('in','out') AND created_at>=?",
        (utc_sql_day_start_for_local(now_local()),),
    ).fetchone()[0]
    with_users = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
    identity_columns = "users.username,users.display_name,users.notes" if with_users else "'' AS username,'' AS display_name,'' AS notes"
    join_users = "LEFT JOIN users ON users.tg_id=events.tg_id" if with_users else ""
    rows = connection.execute(
        f"""SELECT events.id,events.tg_id,events.text,events.created_at,{identity_columns}
            FROM user_events AS events {join_users}
            WHERE events.direction IN ('in','out') ORDER BY events.id DESC LIMIT 6"""
    ).fetchall()
    items = []
    for row in rows:
        tg_id = int(row["tg_id"])
        name = _panel_user_label(tg_id, row["username"], row["display_name"], row["notes"])
        parts = name.replace("@", " ").split()
        preview = " ".join(str(row["text"] or "").split()) or "Без текста"
        items.append({
            "id": int(row["id"]), "tg_id": tg_id,
            "name": name.lstrip("@"), "initials": "".join(part[:1] for part in parts[:2]).upper() or "?",
            "preview": preview if len(preview) <= 74 else preview[:73] + "…",
            "time": fmt_event_timestamp(row["created_at"], "%H:%M"),
        })
    return {"today": int(today or 0), "items": items}


def _dashboard_message_markup(item: dict[str, Any]) -> str:
    return (
        f'<a class="dash-message" data-event-id="{item["id"]}" href="/messages?tg_id={item["tg_id"]}">'
        f'<span class="avatar avatar-{item["tg_id"] % 5 + 1}">{html.escape(item["initials"])}</span>'
        f'<span class="dash-message-copy"><strong>{html.escape(item["name"])}</strong><small>{html.escape(item["preview"])}</small></span>'
        f'<span class="dash-message-time">{html.escape(item["time"])}</span></a>'
    )


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    require_auth(request)
    # The overview page must remain renderable even when 3x-ui or an optional
    # local table is temporarily unavailable. Monitoring data is refreshed
    # client-side after the first paint, so a transient backend failure must
    # never turn the whole dashboard into HTTP 500.
    users, snapshot = dashboard_users_snapshot()
    now_ms = int(time.time() * 1000)
    total = len(users)
    active = sum(1 for item in users if item["active"])
    online_now = sum(1 for item in users if item.get("online"))
    expiring = sum(
        1 for item in users
        if item["active"] and item["expiry_time"] > 0
        and now_ms < item["expiry_time"] <= now_ms + 7 * 86_400_000
    )
    cpu = psutil.cpu_percent()
    ram = psutil.virtual_memory().percent
    disk = psutil.disk_usage("/").percent
    bot_status = service_state("vpn-service-bot") == "active"
    web_status = service_state("vpn-service-web") == "active"
    try:
        xui_control = fetch_control_snapshot_sync()
    except Exception as error:
        LOGGER.warning("Не удалось загрузить телеметрию 3x-ui для главной: %s", type(error).__name__)
        xui_control = {"status": {}, "fail2ban": {}, "xray_metrics": {}, "observatory": {}, "nodes": [], "error": str(error)}
    xui_status = bool(xui_control.get("status")) and not xui_control.get("error")
    db_status = False
    backup_status = dashboard_backup_status()

    with database() as connection:
        connection.execute("SELECT 1").fetchone()
        db_status = True
        payment_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(payments)")}
        receipt_expr = "receipt_amount" if "receipt_amount" in payment_columns else "NULL"
        month_start = utc_sql_day_start_for_local(now_local().replace(day=1))
        totals = connection.execute(
            f"SELECT COALESCE(SUM(COALESCE({receipt_expr},amount)),0), COUNT(*) "
            "FROM payments WHERE status='approved' AND created_at>=?",
            (month_start,),
        ).fetchone()
        revenue = float(totals[0] or 0)
        payment_count = int(totals[1] or 0)
        message_feed = _dashboard_message_feed(connection)

    recent_audit = []
    try:
        with database() as connection:
            audit_exists = bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_log'").fetchone())
            if audit_exists:
                recent_audit = connection.execute(
                    "SELECT actor,action,details,created_at FROM audit_log ORDER BY id DESC LIMIT 5"
                ).fetchall()
    except DBAPIError as error:
        LOGGER.warning("Не удалось прочитать audit_log для обзора: %s", error)

    try:
        unread_snapshot = user_events.unread_messages_summary(db_path=config.DB_PATH, totals_only=True)
    except Exception as error:
        LOGGER.exception("Не удалось получить непрочитанные сообщения для обзора: %s", error)
        unread_snapshot = {"total": 0, "users": 0, "items": [], "last_event_id": 0}
    unread_total = int(unread_snapshot.get("total") or 0)
    version = str(update_manager.current_version())

    messages_today = message_feed["today"]
    messages_html = "".join(_dashboard_message_markup(item) for item in message_feed["items"])
    if not messages_html:
        messages_html = '<div class="empty-mini">Новых сообщений пока нет.</div>'

    activity_items: list[str] = []
    for row in recent_audit:
        detail = format_audit_details(row["details"]) or str(row["actor"] or "система")
        activity_items.append(
            f'<div><span class="activity-icon blue">•</span><span><b>{html.escape(audit_action_label(row["action"]))}</b><small>{html.escape(detail)}</small></span><time>{html.escape(fmt_audit_timestamp(row["created_at"])[11:16])}</time></div>'
        )
    activity_html = "".join(activity_items) or '<div class="empty-mini">Записей активности пока нет.</div>'

    source_notice = ""
    if snapshot.get("stale"):
        title = "Показаны сохранённые данные о клиентах." if xui_status else "3x-ui API временно недоступна."
        source_notice = f'<div class="notice"><strong>{title}</strong> Обновите страницу позднее.</div>'

    configured_xui_url = str(getattr(config, "XUI_PANEL_URL", "") or "").strip().rstrip("/")
    quick_xui = f'<a class="quick-action xui" href="{html.escape(configured_xui_url, quote=True)}" target="_blank" rel="noopener noreferrer"><span class="quick-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7l8-5 8 5v10l-8 5-8-5z M4 7l8 5 8-5m-8 5v10"/></svg></span><span><b>Открыть 3x-ui</b></span></a>' if configured_xui_url else ''
    quick_actions = (
        '<div class="quick-actions-grid">'
        '<a class="quick-action purple" href="/users/new"><span class="quick-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 20v-1a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v1M9 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8m10 3v6m-3-3h6"/></svg></span><span><b>Добавить пользователя</b></span></a>'
        '<a class="quick-action blue" href="/messages"><span class="quick-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 5h18v14H3z M3 6l9 7 9-7"/></svg></span><span><b>Отправить сообщение</b></span></a>'
        '<a class="quick-action green" href="/broadcast"><span class="quick-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10h4l11-6v16L7 14H3z M8 15l2 5H6l-1-5m16-6v6"/></svg></span><span><b>Создать рассылку</b></span></a>'
        '<a class="quick-action gold" href="/backups"><span class="quick-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6c0-4 16-4 16 0s-16 4-16 0v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0"/></svg></span><span><b>Резервная копия</b></span></a>'
        '<a class="quick-action magenta" href="/updates"><span class="quick-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 5v6h-6M4 19v-6h6M5 9a7 7 0 0 1 13-2l2 4m-16 2 2 4a7 7 0 0 0 13-2"/></svg></span><span><b>Проверить обновления</b></span></a>'
        f'{quick_xui}'
        '</div>'
    )

    nav_unread = f'<span class="header-counter" data-unread-total{"" if unread_total else " hidden"}>{unread_total or ""}</span>'
    body = f"""<header class="dash-header"><h1>Обзор</h1><div class="header-tools"><label class="global-search"><span>⌕</span><input type="search" placeholder="Поиск пользователей…" aria-label="Поиск пользователей" data-panel-search inputmode="search" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" aria-autocomplete="none" enterkeyhint="search" data-1p-ignore="true" data-lpignore="true" data-bwignore="true" data-form-type="other"></label><a class="header-icon" href="/settings" aria-label="Настройки">Настройки</a><a class="header-icon has-counter" href="/messages" aria-label="Сообщения">Сообщения{nav_unread}</a><a class="header-icon" href="/logout" aria-label="Выйти">Выйти</a></div></header>{source_notice}
<div class="dash-kpis">
<div class="dash-kpi purple"><div><span class="kpi-label">Всего пользователей</span><strong>{total:,}</strong><small>В сети: {online_now}</small></div></div>
<div class="dash-kpi blue"><div><span class="kpi-label">Активные подписки</span><strong>{active:,}</strong><small>Истекают за неделю: {expiring}</small></div></div>
<div class="dash-kpi green"><div><span class="kpi-label">Доход за месяц</span><strong>{revenue:,.0f} ₽</strong><small>Платежей: {payment_count}</small></div></div>
<div class="dash-kpi gold"><div><span class="kpi-label">Сообщения сегодня</span><strong data-dashboard-messages-today>{messages_today}</strong><small>Непрочитанных: <span data-dashboard-unread>{unread_total}</span></small></div></div>
</div>
<div class="panel-matrix">
<div class="card dash-card server-resources-main"><div class="dash-section-head"><div><h2>Ресурсы сервера</h2></div><a href="/monitoring">Мониторинг</a></div><div class="resources-grid"><div class="resource-box"><div class="resource-box-head"><span>CPU</span><b id="dash-cpu-main">{cpu:.0f}%</b></div><div class="resource-bar large"><span id="dash-cpu-main-bar" style="width:{cpu}%"></span></div></div><div class="resource-box"><div class="resource-box-head"><span>RAM</span><b id="dash-ram-main">{ram:.0f}%</b></div><div class="resource-bar large"><span id="dash-ram-main-bar" style="width:{ram}%"></span></div></div><div class="resource-box"><div class="resource-box-head"><span>Диск</span><b id="dash-disk-main">{disk:.0f}%</b></div><div class="resource-bar large"><span id="dash-disk-main-bar" style="width:{disk}%"></span></div></div><div class="resource-box network"><div class="resource-box-head"><span>Скорость сети</span></div><dl class="network-speeds"><div><dt>Приём</dt><dd id="dash-net-down-main">—</dd></div><div><dt>Передача</dt><dd id="dash-net-up-main">—</dd></div></dl></div></div><div class="server-resource-footer"><span>Автообновление</span><time id="dash-metrics-updated-main">Сейчас</time></div></div>
<div class="card dash-card system-card"><div class="dash-section-head"><div><h2>Состояние системы</h2></div><time id="system-status-updated">Сейчас</time></div><div class="system-list">
<div><span>Бот</span><span class="system-state {"ok" if bot_status else "bad"}" id="system-bot-state"><i></i>{"Работает" if bot_status else "Остановлен"}</span></div>
<div><span>Веб-панель</span><span class="system-state {"ok" if web_status else "bad"}" id="system-web-state"><i></i>{"Работает" if web_status else "Остановлена"}</span></div>
<div><span>3x-ui панель</span><span class="system-state {"ok" if xui_status else "bad"}" id="system-xui-state"><i></i>{"Работает" if xui_status else "Нет связи"}</span></div>
<div><span>Xray</span><span class="system-state {"ok" if str(xui_control.get("status",{}).get("xray_state")) in {"running","running (pid 0)"} else "neutral"}" id="system-xray-state"><i></i>{html.escape(str(xui_control.get("status",{}).get("xray_state") or "нет данных"))}</span></div>
<div><span>Соединения 3x-ui</span><span class="system-state neutral" id="system-tcp-state"><i></i>{int(xui_control.get("status",{}).get("tcp_count") or 0)}</span></div>
<div><span>База данных</span><span class="system-state {"ok" if db_status else "bad"}" id="system-db-state"><i></i>{"Работает" if db_status else "Ошибка"}</span></div>
<div><span>Резервные копии</span><span class="system-state {html.escape(str(backup_status["state"]))}" id="system-backup-state"><i></i>{html.escape(str(backup_status["label"]))}</span></div>
<div><span>Версия</span><span class="system-state neutral" id="system-version-state"><i></i>v{html.escape(version)}</span></div>
</div></div>
<div class="card dash-card quick-card"><div class="dash-section-head"><div><h2>Быстрые действия</h2></div></div>{quick_actions}</div>
<div class="card dash-card journal-card"><div class="dash-section-head"><h2>Сообщения и активность</h2></div><div class="record-part messages-card compact-messages-card"><div class="dash-section-head"><div><h3>Последние сообщения</h3></div><a href="/messages">Все сообщения</a></div><div class="dash-messages" data-dashboard-messages>{messages_html}</div></div><div class="record-part activity-card"><div class="dash-section-head"><div><h3>Недавняя активность</h3></div><a href="/audit">Вся активность</a></div><div class="activity-list">{activity_html}</div></div></div>
</div>
</div>"""
    script = """<script>
(function(){
function setText(id, value) {
  const node = document.getElementById(id);
  if (node) node.textContent = value;
}
function setPercent(name, value) {
  const percent = typeof value === 'number' && Number.isFinite(value) ? value : null;
  setText('dash-' + name + '-main', percent === null ? '—' : Math.round(percent) + '%');
  const bar = document.getElementById('dash-' + name + '-main-bar');
  if (bar) bar.style.width = (percent === null ? 0 : Math.min(100, Math.max(0, percent))) + '%';
}
async function dashboardTick(signal) {
  let stamp = 'Нет свежих данных';
  try {
    const response = await fetch('/api/metrics', {signal, cache:'no-store', credentials:'same-origin', headers:{Accept:'application/json'}});
    if (response.ok) {
      const data = await response.json();
      if (signal.aborted) return;
      for (const metric of ['cpu', 'ram', 'disk']) setPercent(metric, data[metric]);
      setText('dash-net-down-main', data.net_down ?? '—');
      setText('dash-net-up-main', data.net_up ?? '—');
      if ([data.cpu, data.ram, data.disk].some(Number.isFinite)) stamp = 'Обновлено ' + new Date().toLocaleTimeString();
    }
  } catch {
    // The last successful reading stays visible if the network is interrupted.
  }
  if (!signal.aborted || signal.reason?.name === 'TimeoutError') setText('dash-metrics-updated-main', stamp);
}
function setSystemState(id, state, label) {
  const node = document.getElementById(id);
  if (!node) return;
  node.className = 'system-state ' + state;
  node.replaceChildren(document.createElement('i'), document.createTextNode(String(label)));
}
function setService(id, value, stopped) {
  if (typeof value !== 'boolean') setSystemState(id, 'neutral', 'Нет данных');
  else setSystemState(id, value ? 'ok' : 'bad', value ? 'Работает' : stopped);
}
async function refreshSystemStatus(signal) {
  let stamp = 'Нет свежих данных';
  try {
    const response = await fetch('/api/system-status', {signal, cache:'no-store', credentials:'same-origin', headers:{Accept:'application/json'}});
    if (response.ok) {
      const data = await response.json();
      if (signal.aborted) return;
      setService('system-bot-state', data.bot, 'Остановлен');
      setService('system-web-state', data.web, 'Остановлена');
      setService('system-xui-state', data.xui, 'Нет связи');
      setService('system-db-state', data.database, 'Ошибка');
      const running = ['running', 'running (pid 0)'].includes(data.xray);
      setSystemState('system-xray-state', running ? 'ok' : 'neutral', running ? 'Работает' : data.xray || 'Нет данных');
      setSystemState('system-tcp-state', 'neutral', data.tcp_count ?? '—');
      setSystemState('system-backup-state', data.backup?.state || 'neutral', data.backup?.label || 'Нет данных');
      setSystemState('system-version-state', 'neutral', data.version ? 'v' + data.version : '—');
      if (typeof data.web === 'boolean') stamp = 'Обновлено ' + new Date().toLocaleTimeString();
    }
  } catch {
    // Keep existing service states with a stale-data timestamp.
  }
  if (!signal.aborted || signal.reason?.name === 'TimeoutError') setText('system-status-updated', stamp);
}
document.addEventListener('DOMContentLoaded', () => {
  window.panelPollVisible(dashboardTick, 3000);
  window.panelPollVisible(refreshSystemStatus, 10000);
}, {once:true});
const search=document.querySelector('[data-panel-search]');if(search){search.addEventListener('keydown',e=>{if(e.key==='Enter'&&search.value.trim())window.location.href='/users?q='+encodeURIComponent(search.value.trim())})}
})();
</script>"""
    return page(request, "Обзор", body, "dashboard", script, unread_total=unread_total)


@app.get("/api/panel/update-status")
def panel_update_status(request: Request):
    require_auth(request)
    info = update_manager.check_available_update()
    return {
        "available": bool(info.get("available")),
        "version": str(info.get("version") or ""),
        "installed_version": str(info.get("installed_version") or update_manager.current_version()),
        "error": str(info.get("error") or ""),
    }




def _database_health() -> bool:
    try:
        with database() as connection:
            return connection.execute("SELECT 1").fetchone() is not None
    except Exception:
        return False


@app.get("/api/system-status")
def system_status_api(request: Request):
    require_auth(request)
    backup = dashboard_backup_status()
    # Reuse cached control telemetry for connection health. Client list
    # freshness changes independently and must not trigger a polling sync.
    control = fetch_control_snapshot_sync()
    control_status = control.get("status") if isinstance(control.get("status"), dict) else {}
    fail2ban = control.get("fail2ban") if isinstance(control.get("fail2ban"), dict) else {}
    nodes = control.get("nodes") if isinstance(control.get("nodes"), list) else []
    return JSONResponse({
        "bot": service_state("vpn-service-bot") == "active",
        "web": service_state("vpn-service-web") == "active",
        "xui": bool(control_status) and not control.get("error"),
        "xray": str(control_status.get("xray_state") or "unknown"),
        "xray_version": str(control_status.get("xray_version") or ""),
        "tcp_count": int(control_status.get("tcp_count") or 0),
        "load1": float(control_status.get("load1") or 0),
        "fail2ban": fail2ban,
        "nodes": nodes,
        "database": _database_health(),
        "backup": {"state": backup["state"], "label": backup["label"]},
        "version": str(update_manager.current_version()),
        "sampled_at": datetime.now(timezone.utc).isoformat(),
    })


@app.get("/api/xui-telemetry")
def xui_telemetry_api(request: Request):
    """Expose only non-secret 3x-ui runtime telemetry to authenticated admins."""
    require_auth(request)
    data = fetch_control_snapshot_sync()
    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    return JSONResponse({
        "sampled_at": datetime.fromtimestamp(float(data.get("ts") or time.time()), tz=timezone.utc).isoformat(),
        "status": status,
        "fail2ban": data.get("fail2ban") or {},
        "xray_metrics": data.get("xray_metrics") or {},
        "observatory": data.get("observatory") or {},
        "nodes": data.get("nodes") or [],
        "error": str(data.get("error") or ""),
    }, headers={"Cache-Control":"no-store"})


@app.get("/api/metrics")
def metrics_api(request: Request):
    require_auth(request)
    global NET_CACHE
    counters = psutil.net_io_counters()
    now = time.time()
    elapsed = max(now - NET_CACHE["ts"], 0.1)
    down = max(0, (counters.bytes_recv - NET_CACHE["in"]) / elapsed)
    up = max(0, (counters.bytes_sent - NET_CACHE["out"]) / elapsed)
    NET_CACHE = {"ts": now, "in": counters.bytes_recv, "out": counters.bytes_sent}
    cpu = psutil.cpu_percent()
    ram = psutil.virtual_memory().percent
    disk = psutil.disk_usage("/").percent
    global METRICS_LAST_WRITE
    store_interval = max(10, int(getattr(config, "METRICS_STORE_INTERVAL_SECONDS", 60)))
    if now - METRICS_LAST_WRITE >= store_interval:
        try:
            with database() as connection:
                connection.execute(
                    "INSERT INTO metrics(cpu,ram,disk,net_in,net_out) VALUES(?,?,?,?,?)",
                    (cpu, ram, disk, int(down), int(up)),
                )
                connection.execute(
                    "DELETE FROM metrics WHERE id NOT IN (SELECT id FROM metrics ORDER BY id DESC LIMIT 5000)"
                )
            METRICS_LAST_WRITE = now
        except Exception:
            pass
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk_info = psutil.disk_usage("/")
    try:
        load = list(psutil.getloadavg() if hasattr(psutil, "getloadavg") else os.getloadavg())
    except (AttributeError, OSError):
        load = [0.0, 0.0, 0.0]
    return {
        "cpu": cpu,
        "ram": ram,
        "ram_used": vm.used,
        "ram_total": vm.total,
        "disk": disk,
        "disk_free": disk_info.free,
        "swap": swap.percent,
        "swap_used": swap.used,
        "swap_total": swap.total,
        "load1": load[0],
        "load5": load[1],
        "load15": load[2],
        "net_down": f"{fmt_bytes(down)}/с",
        "net_up": f"{fmt_bytes(up)}/с",
        "sampled_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/online-metrics")
def online_metrics_api(request: Request):
    """Return live 3x-ui online count plus a rolling short history for the dashboard graph."""
    require_auth(request)
    global ONLINE_METRICS_CACHE
    now = time.time()
    try:
        # Reuse the same authoritative 3x-ui snapshot used by Users/Overview.
        # Do not issue another onlines request every few seconds: that doubles
        # pressure on 3x-ui and can make small VPS instances unresponsive.
        snapshot = fetch_snapshot_sync(force=False)
        online = snapshot.get("online") if isinstance(snapshot, dict) else set()
        online_count = len(online) if isinstance(online, (set, list, tuple)) else 0
        online_count = max(0, int(online_count))
        stale = bool(snapshot.get("stale") or snapshot.get("error"))
        ONLINE_METRICS_CACHE = {
            "ts": now, "count": online_count, "stale": stale,
            "error": "Нет свежих данных 3x-ui" if stale else "",
        }
        stamp = datetime.now(timezone.utc)
        with ONLINE_HISTORY_LOCK:
            if not stale and (not ONLINE_HISTORY or now - float(ONLINE_HISTORY[-1]["ts"]) >= 1.0):
                ONLINE_HISTORY.append({"ts": now, "count": online_count, "time": stamp.astimezone().strftime("%H:%M:%S")})
            history = list(ONLINE_HISTORY)
    except Exception:
        ONLINE_METRICS_CACHE = {"ts": now, "count": ONLINE_METRICS_CACHE["count"], "error": "Нет свежих данных 3x-ui", "stale": True}
        with ONLINE_HISTORY_LOCK:
            history = list(ONLINE_HISTORY)
    return {
        "count": ONLINE_METRICS_CACHE["count"],
        "stale": ONLINE_METRICS_CACHE["stale"],
        "error": ONLINE_METRICS_CACHE["error"],
        "sampled_at": ONLINE_METRICS_CACHE["ts"],
        "history": history[-180:],
    }


def _telegram_bot_username() -> str:
    token = str(getattr(config, "BOT_TOKEN", "") or "").strip()
    if not token:
        return ""
    try:
        response = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=6.0, trust_env=False)
        payload = response.json()
        username = str((payload.get("result") or {}).get("username") or "").strip().lstrip("@")
        return username
    except Exception:
        return ""


def create_telegram_link_request(local_tg_id: int) -> dict[str, Any]:
    local_tg_id = int(local_tg_id)
    if local_tg_id >= 0:
        raise ValueError("Ссылка привязки доступна только для локального пользователя без Telegram")
    token = secrets.token_urlsafe(18).replace("-", "").replace("_", "")[:32]
    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=30)
    with database() as connection:
        connection.execute(
            "DELETE FROM telegram_link_requests WHERE expires_at < ?",
            (now.isoformat(timespec="seconds"),),
        )
        connection.execute(
            "INSERT INTO telegram_link_requests(token,local_tg_id,created_at,expires_at) VALUES(?,?,?,?)",
            (token, local_tg_id, now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")),
        )
    bot_username = _telegram_bot_username()
    if not bot_username:
        raise RuntimeError("Не удалось определить username Telegram-бота")
    return {"token": token, "expires_at": expires.isoformat(timespec="seconds"), "deep_link": f"https://t.me/{bot_username}?start=bind_{token}"}


def telegram_link_request_status(token: str) -> dict[str, Any]:
    with database() as connection:
        row = connection.execute(
            "SELECT token,local_tg_id,expires_at,consumed_at,resolved_tg_id FROM telegram_link_requests WHERE token=?",
            (str(token),),
        ).fetchone()
    if not row:
        return {"status": "missing"}
    if row[3] and int(row[4] or 0) > 0:
        return {"status": "resolved", "tg_id": int(row[4]), "local_tg_id": int(row[1])}
    if str(row[2]) < datetime.now(timezone.utc).isoformat(timespec="seconds"):
        return {"status": "expired", "local_tg_id": int(row[1])}
    return {"status": "pending", "local_tg_id": int(row[1]), "expires_at": str(row[2])}


def telegram_username_lookup(username: str) -> list[dict[str, Any]]:
    """Find a known Telegram identity by username across all local identity logs.

    Telegram's Bot API cannot resolve an arbitrary private user from @username alone,
    so this function deliberately searches only identities that this installation has
    already received from Telegram or stored in its own database.
    """
    clean = str(username or "").strip().lstrip("@").casefold()
    if not clean:
        return []

    with database() as connection:
        found: dict[int, dict[str, Any]] = {}

        def add_match(tg_id: Any, value_username: Any = "", email: Any = "", enable: Any = 1, source: str = "local") -> None:
            try:
                normalized_id = int(tg_id or 0)
            except (TypeError, ValueError):
                normalized_id = 0
            if normalized_id <= 0:
                return
            candidate = {
                "tg_id": normalized_id,
                "username": str(value_username or clean).strip().lstrip("@"),
                "email": str(email or ""),
                "enable": int(enable or 0),
                "source": source,
            }
            previous = found.get(normalized_id)
            if previous is None or (not previous.get("username") and candidate["username"]):
                found[normalized_id] = candidate

        tables = [
            str(row[0]) for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]

        for table in tables:
            try:
                quoted = '"' + table.replace('"', '""') + '"'
                columns = {
                    str(r[1]) for r in connection.execute(f"PRAGMA table_info({quoted})").fetchall()
                }
            except Exception:
                continue
            if "username" not in columns or "tg_id" not in columns:
                continue

            select_columns = ["tg_id", "username"]
            if "email" in columns:
                select_columns.append("email")
            if "enable" in columns:
                select_columns.append("enable")
            select_sql = ", ".join(select_columns)
            try:
                rows = connection.execute(
                    f"SELECT {select_sql} FROM {quoted} "
                    "WHERE tg_id>0 AND LOWER(REPLACE(COALESCE(username,''),'@',''))=? "
                    "ORDER BY tg_id DESC",
                    (clean,),
                ).fetchall()
            except Exception:
                continue
            for row in rows:
                add_match(
                    row["tg_id"],
                    row["username"],
                    row["email"] if "email" in columns else "",
                    row["enable"] if "enable" in columns else 1,
                    source=table,
                )

        # Some older event records stored the username only in actor=telegram:@name.
        for table in tables:
            try:
                quoted = '"' + table.replace('"', '""') + '"'
                columns = {str(r[1]) for r in connection.execute(f"PRAGMA table_info({quoted})").fetchall()}
            except Exception:
                continue
            if "tg_id" not in columns or "actor" not in columns:
                continue
            try:
                rows = connection.execute(
                    f"SELECT tg_id, actor FROM {quoted} WHERE tg_id>0 "
                    "AND LOWER(actor)=? ORDER BY tg_id DESC",
                    (f"telegram:@{clean}",),
                ).fetchall()
            except Exception:
                continue
            for row in rows:
                add_match(row["tg_id"], clean, source=table + ":actor")

        try:
            snapshot = fetch_snapshot_sync(False)
            for client in (snapshot.get("clients") or snapshot.get("all_clients") or []):
                try:
                    candidate_id = int(client.get("tg_id") or client.get("tgId") or 0)
                except Exception:
                    candidate_id = 0
                email_value = str(client.get("email") or "").strip().lstrip("@").casefold()
                if candidate_id > 0 and (email_value == clean or email_value.startswith(clean + "_")):
                    add_match(candidate_id, clean, enable=client.get("enable", 1), source="3x-ui")
        except Exception:
            pass
        return sorted(found.values(), key=lambda item: int(item["tg_id"]))


def update_topology_public(report: dict[str, Any], publisher: bool) -> dict[str, Any]:
    redacted = dict(report)
    if not publisher:
        redacted["github_repository"] = ""
        redacted["github_release_url"] = ""
    return redacted


@app.get("/api/telegram/lookup")
def telegram_lookup_api(request: Request, username: str = ""):
    require_auth(request)
    clean = str(username or "").strip().lstrip("@")[:100]
    if not clean:
        raise HTTPException(400, "Укажите Telegram @username")
    matches = telegram_username_lookup(clean)
    return {
        "username": clean,
        "matches": [{"tg_id": int(row.get("tg_id") or 0), "username": str(row.get("username") or ""), "email": str(row.get("email") or ""), "telegram_connected": int(row.get("tg_id") or 0) > 0, "enabled": bool(row.get("enable"))} for row in matches],
        "note": "Найденные ID берутся из локальной истории Telegram-взаимодействий. Telegram Bot API не позволяет надёжно получить ID произвольного личного пользователя только по @username.",
    }


@app.post("/api/telegram/link-request")
def telegram_link_request_api(request: Request, tg_id: int = Form(...)):
    require_auth(request)
    row = get_user(int(tg_id))
    if not row:
        raise HTTPException(404, "Пользователь не найден")
    try:
        return create_telegram_link_request(int(tg_id))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(502, str(error)) from error


@app.get("/api/telegram/link-request/{token}")
def telegram_link_request_status_api(request: Request, token: str):
    require_auth(request)
    return telegram_link_request_status(token)


def _expiry_snapshot_dir() -> Path:
    return Path(str(getattr(config, "BACKUP_DIR", "/var/backups/vpn-service"))) / "expiry-snapshots"


@app.get("/users/expiry-snapshots", response_class=HTMLResponse)
def expiry_snapshots_page(request: Request, source: str = "manual"):
    require_auth(request)
    if source not in {'manual', 'preupdate'}: raise HTTPException(400, "Неизвестный тип снимка")
    result = None
    error = ""
    try:
        result = expiry_snapshots.compare_latest(_expiry_snapshot_dir(), lambda: fetch_snapshot_sync(force=True), source=source)
    except Exception:
        error = "Не удалось получить достоверные данные 3x-ui или прочитать снимок. Проверьте подключение и журналы."
    report = ""
    if result and result.get("available"):
        counts = result.get("counts") or {}
        def amount(name): return int(counts.get(name, 0))
        report = f'<p>Дата снимка: {html.escape(result["created_utc"])} · Совпадают: {amount("same")} · Срок изменился: {amount("changed")} · Стали бессрочными: {amount("finite_to_zero")} · Отсутствуют: {amount("missing")} · Новые: {amount("new")} · Идентичность изменилась: {amount("identity_changed")}</p>'
        if result.get('current_empty'): report += '<p class="notice">Текущий список 3x-ui пуст. Проверьте панель перед любыми решениями.</p>'
        def fmt(value):
            if value < 0:
                return f"{fmt_date(value)} ({abs(value) / 86_400_000:g} дн.)"
            return fmt_date(value)

        lines = []
        for row in result.get("changes", []):
            lines.append(f'<tr><td>{html.escape(row["email"])}</td><td>{html.escape(fmt(row["before"]))}</td><td>{html.escape(fmt(row["after"]))}</td></tr>')
        if lines:
            report += '<div class="table-wrap"><table><thead><tr><th>Клиент</th><th>В снимке</th><th>Сейчас в 3x-ui</th></tr></thead><tbody>' + ''.join(lines) + '</tbody></table></div>'
    elif not error:
        report = '<p>Подтверждённых снимков пока нет.</p>'
    notice = f'<p class="notice">{html.escape(error)}</p>' if error else ''
    token = html.escape(session_csrf_token(request), quote=True)
    selected = 'автоматический перед обновлением FargoVPN (сроки не подтверждены вручную)' if source == 'preupdate' else 'подтверждённый вручную'
    body = f'''<header><div><h1>Сверка сроков подписок</h1><div class="subtitle">Снимок хранится локально и содержит идентификаторы клиентов и сроки.</div></div><a class="button secondary" href="/users">К пользователям</a></header>
    <div class="card"><p>Снимок не предотвращает изменения в 3x-ui и не восстанавливает подписки автоматически. Перед восстановлением нужно проверить новые платежи и изменения. Дополнительно храните полный бэкап.</p><div class="actions"><a class="button secondary" href="/users/expiry-snapshots?source=manual">Подтверждённый вручную</a><a class="button secondary" href="/users/expiry-snapshots?source=preupdate">Перед обновлением FargoVPN</a></div><p>Выбран: {selected}.</p>{notice}{report}</div>
    <div class="card"><h2>Создать снимок текущих сроков</h2><p>Создавайте его до обновления Itman75 только после проверки, что сроки в 3x-ui верны. Будут сделаны два чтения; если данные меняются, снимок не создаётся.</p><form method="post" action="/users/expiry-snapshots"><input type="hidden" name="csrf_token" value="{token}"><label><input type="checkbox" name="confirm" value="yes" required> Я проверил текущие сроки в 3x-ui</label><br><button type="submit">Создать защищённый снимок</button></form></div>'''
    return page(request, "Сверка сроков", body, active="users")


@app.post("/users/expiry-snapshots")
def expiry_snapshots_create(request: Request, csrf_token: str = Form(""), confirm: str = Form("")):
    require_auth(request, csrf_token)
    if confirm != 'yes': raise HTTPException(400, "Подтвердите проверку сроков")
    try:
        expiry_snapshots.create_snapshot(_expiry_snapshot_dir(), lambda: fetch_snapshot_sync(force=True))
    except expiry_snapshots.SnapshotLimitError:
        raise HTTPException(409, "Достигнут предел 128 снимков сроков. Сохраните нужные копии в надёжном месте и удалите ненужные вручную через сервер.") from None
    except Exception:
        raise HTTPException(409, "Снимок не создан: 3x-ui недоступна или данные изменились. Проверьте подключение и повторите.") from None
    return RedirectResponse('/users/expiry-snapshots', status_code=303)


@app.get("/users", response_class=HTMLResponse)
def users_page(
    request: Request,
    q: str = "",
    status: str = "all",
    sort: str = "remaining",
    order: str = "asc",
    registered_from: str = "",
    registered_to: str = "",
    page_number: int = 1,
):
    require_auth(request)
    try:
        users, snapshot = live_users()
    except Exception as error:
        LOGGER.exception("Критическая ошибка построения списка пользователей")
        users = []
        snapshot = {"stale": True, "error": str(error)}
        try:
            users = _local_users()
        except Exception:
            users = []
        _attach_user_metadata(users, users)
        now_ms = int(time.time() * 1000)
        for row in users:
            row.update(traffic_fields(row))
            row["remaining_days"] = remaining_days(int(row.get("expiry_time") or 0), now_ms)
    from services import panel_user_page

    # Small lists retain instant local filters. Large lists render a bounded page,
    # including native action menus that do not require JavaScript.
    server_page = len(users) > 200 and getattr(config, "PANEL_SERVER_USER_LIST", True)
    if server_page:
        users = sorted(users, key=lambda row: (int(row.get("tg_id") or 0), str(row.get("email") or "")),
                       reverse=order == "desc")
    sort = sort if sort in {"remaining", "last_online", "traffic", "quota", "name", "registration"} else "remaining"
    order = order if order in ("asc", "desc") else "asc"
    rows = sorted_rows(users, sort, order)

    now_ms = int(time.time() * 1000)
    try:
        unread_snapshot = user_events.unread_messages_summary(db_path=config.DB_PATH, totals_only=True)
    except Exception as error:
        LOGGER.warning("Не удалось получить непрочитанные сообщения для списка пользователей: %s", error)
        unread_snapshot = {}
    cards: list[str] = []
    def user_label(item):
        tg_id = int(item.get("tg_id") or 0)
        return (
            _panel_user_label(
                tg_id,
                str(item.get("username") or ""),
                str(item.get("display_name") or ""),
                str(item.get("comment") or item.get("notes") or ""),
            )
            if tg_id > 0
            else str(item.get("display_name") or item.get("username") or item.get("email") or "Без Telegram-привязки")
        )

    page_size = 50
    if server_page:
        if sort == "name":
            rows.sort(key=lambda row: str(user_label(row.item)).casefold(), reverse=order == "desc")
        rows, controls = panel_user_page.select_page(
            rows, q=q, status=status, sort=sort, order=order, registered_from=registered_from,
            registered_to=registered_to, page_number=page_number, page_size=page_size,
            now_ms=now_ms, label=user_label,
        )
    # Two templates plus the fallback link cost more than two ordinary menus.
    defer_menus = len(rows) > page_size + 2 and request.query_params.get("all_actions") != "1"
    for item, registered_day, quota_number, remaining_sort in rows:
        tg_id = int(item.get("tg_id") or 0)
        quota = "∞" if item.get("quota_remaining") is None else fmt_bytes(item["quota_remaining"])
        subscription_summary = _user_subscription_summary(item, now_ms)
        display_name = user_label(item)
        user_actions_html = _user_actions_html(
            tg_id,
            bool(item.get("identity_conflict")),
            bool(item.get("enable")),
            defer_menu=defer_menus and len(cards) >= page_size,
        )
        row_status = filter_status(item, billing.has_subscription(item), now_ms)
        referred_by_tg_id = int(item.get("referred_by_tg_id") or 0)
        referred_by_username = str(item.get("referred_by_username") or "").strip()
        referral_note = ""
        if referred_by_tg_id > 0:
            ref_label = _panel_user_label(referred_by_tg_id, referred_by_username, comment=item.get("referred_by_notes"))
            referral_note = " · пригласил: " + _panel_user_link(referred_by_tg_id, ref_label)
        search_blob = panel_user_page.search_text(item, display_name) if not server_page else ""
        quota_sort = "Infinity" if quota_number == math.inf else str(quota_number)
        telegram_available = bool(item.get("telegram_available", True))
        telegram_reason = str(item.get("telegram_unavailable_reason") or "").strip()
        telegram_badge = status_badge(telegram_available, "Telegram доступен", "Telegram недоступен")
        if not telegram_available and telegram_reason:
            telegram_badge += f'<span class="muted" title="{html.escape(telegram_reason, quote=True)}">{html.escape(telegram_reason[:90])}</span>'
        cards.append(
            f'''<article class="user-row" data-user-tg-id="{tg_id}" data-user-registered="{html.escape(registered_day, quote=True)}" data-user-search="{html.escape(search_blob, quote=True)}" data-user-status="{row_status}" data-user-online="{1 if item.get('online') else 0}" data-user-remaining="{remaining_sort}" data-user-last-online="{int(item.get('last_online_ts') or 0)}" data-user-traffic="{int(item.get('traffic_used') or 0)}" data-user-quota="{html.escape(quota_sort, quote=True)}" data-user-name="{html.escape(display_name.casefold(), quote=True)}">
<div class="user-main"><div class="avatar avatar-{(tg_id % 5) + 1}">{html.escape((display_name.strip('@ ')[:2] or '?').upper())}</div><div class="user-main-copy"><div class="user-name-line"><strong>{_panel_user_link(tg_id, display_name, username=item.get("username"))}</strong></div><div class="meta">TG: {tg_id if tg_id > 0 else "не привязан"} · {html.escape(str(item.get("email") or "—"))}{referral_note}</div></div></div>
<div class="user-subscription">{subscription_summary}</div>
<div class="user-status">{telegram_badge}<span class="muted">{"Активность: " if not item.get("online") else ""}{html.escape(fmt_last_online(item.get("last_online_ts"), item.get("online", False)))}</span></div>
<div class="user-stat"><small>Трафик</small><b>{fmt_bytes(item["traffic_used"])}</b><span>↑ {fmt_bytes(item["up"])} · ↓ {fmt_bytes(item["down"])}</span></div>
<div class="user-stat"><small>Лимит</small><b>{quota}</b><span>{"безлимит" if item["quota_remaining"] is None else "осталось"}</span></div>
<div class="user-actions">{user_actions_html}</div>
</article>'''
        )
    source_notice = ""
    if snapshot.get("stale"):
        source_notice = '<div class="notice">Показан локальный кэш. Не удалось получить свежие данные 3x-ui.</div>'
    menu_fallback = ""
    if defer_menus:
        query = urlencode({"sort": sort, "order": order, "all_actions": 1})
        menu_fallback = f'<a data-user-full-list href="?{html.escape(query)}">Показать все действия без JavaScript</a>'
        menu_fallback += "".join(
            f'<template id="user-menu-{int(enabled)}">{_user_actions_html(1, False, enabled, menu_template=True)}</template>'
            for enabled in (False, True)
        )
    if not server_page:
        controls = f'''<div class="toolbar"><div class="toolbar-filter" role="search" data-user-filter-form data-initial-status="{html.escape(status, quote=True)}" data-initial-sort="{html.escape(sort, quote=True)}" data-initial-order="{html.escape(order, quote=True)}" data-initial-query="{html.escape(q, quote=True)}" autocomplete="off"><label class="sr-only" for="user-filter-search">Поиск пользователя</label><input id="user-filter-search" value="{html.escape(q)}" placeholder="Имя, ID, @ник или email" type="search" inputmode="search" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" aria-autocomplete="none" enterkeyhint="search" data-1p-ignore="true" data-lpignore="true" data-bwignore="true" data-form-type="other" data-purpose="user-search" data-testid="user-search"><details class="user-tools user-filters" open><summary>Фильтры и сортировка</summary><div class="user-filter-options"><select name="status" aria-label="Статус подписки" data-filter-status><option value="all">Все</option><option value="active" {'selected' if status=='active' else ''}>Активные</option><option value="expired" {'selected' if status=='expired' else ''}>Истёкшие</option><option value="blocked" {'selected' if status=='blocked' else ''}>Заблокированные</option><option value="family" {'selected' if status=='family' else ''}>Семейные</option><option value="none" {'selected' if status=='none' else ''}>Без подписки</option><option value="unregistered" {'selected' if status=='unregistered' else ''}>Не зарегистрированные</option><option value="online" {'selected' if status=='online' else ''}>Сейчас онлайн</option></select><select name="sort" aria-label="Сортировать по" data-filter-sort><option value="remaining" {'selected' if sort=='remaining' else ''}>По остатку срока</option><option value="last_online" {'selected' if sort=='last_online' else ''}>По последнему онлайн</option><option value="traffic" {'selected' if sort=='traffic' else ''}>По объёму трафика</option><option value="quota" {'selected' if sort=='quota' else ''}>По остатку лимита</option><option value="name" {'selected' if sort=='name' else ''}>По имени</option><option value="registration" {'selected' if sort=='registration' else ''}>По дате регистрации</option></select><select name="order" aria-label="Порядок сортировки" data-filter-order><option value="asc" {'selected' if order=='asc' else ''}>По возрастанию</option><option value="desc" {'selected' if order=='desc' else ''}>По убыванию</option></select></div></details></div></div><div class="users-list-summary"><span id="users-visible-count" aria-live="polite">{len(cards)}</span> из <span id="users-total-count">{len(cards)}</span> пользователей</div><div class="actions" data-user-pagination data-page-size="{page_size}" data-initial-page="{max(1, page_number)}"><button type="button" class="secondary" data-page-prev>← Назад</button><span data-page-label aria-live="polite"></span><button type="button" class="secondary" data-page-next>Далее →</button></div>{menu_fallback}'''
    body = f'''<header><div><h1>Пользователи</h1><div class="subtitle">{api_source_badge(bool(snapshot.get("stale")))}</div></div><details class="user-tools" open><summary>Действия</summary><div class="actions"><a class="button secondary" href="/users/expiry-snapshots">Сверка сроков и снимки</a><a class="button secondary" href="/subscription-tools">↻ Ссылки подписок</a><a class="button secondary" href="/broadcast">✉ Массовая рассылка</a><a class="button secondary" href="/users/import-identities">Импорт привязок</a><form class="inline" method="post" action="/users/import-to-3xui" onsubmit="return confirm('Синхронизировать зарегистрированных Telegram-пользователей с текущим 3x-ui?')"><button class="secondary" type="submit">⬆ Загрузить в 3x-ui</button></form><a class="button" href="/users/new">＋ Создать пользователя</a></div></details></header>{source_notice}

{controls}<div class="user-list">{''.join(cards) or '<div class="card">Пользователи не найдены.</div>'}</div>'''
    scripts = "" if server_page else f'<script src="{html.escape(public_path("/static/users.js"), quote=True)}?v={_panel_asset_version()}" defer></script>'
    return page(request, "Пользователи", body, "users", scripts, unread_total=int(unread_snapshot.get("total") or 0))


@app.get("/subscription-tools", response_class=HTMLResponse)
def subscription_tools_page(request: Request):
    require_auth(request)
    csrf = html.escape(session_csrf_token(request), quote=True)
    body = f'''<header><div><h1>Ссылки подписок</h1><div class="subtitle">Отдельный центр массовой отправки актуальных ссылок из 3x-ui</div></div></header>
<div class="grid compact-grid"><section class="card half"><div class="section-title"><div><h2>Массовое обновление</h2><p class="muted">Каждому привязанному Telegram-пользователю будет отправлена его текущая ссылка.</p></div><span id="subscription-refresh-badge" class="badge">Ожидание</span></div>
<form id="subscription-refresh-form" method="post" action="/users/refresh-subscription-links"><input type="hidden" name="csrf_token" value="{csrf}"><button id="subscription-refresh-start" type="submit">↻ Запустить отправку</button></form><div id="subscription-refresh-status" class="notice" hidden></div></section>
<section id="subscription-refresh-panel" class="card half subscription-refresh-panel"><div class="section-title"><h2>Ход выполнения</h2><span class="muted">Фоновая задача</span></div><div class="subscription-refresh-progress"><div class="progress large"><span id="subscription-refresh-progress-bar" style="width:0%"></span></div><div class="progress-meta"><span id="subscription-refresh-progress-text">Задача ещё не запускалась</span><span id="subscription-refresh-progress-percent">0%</span></div></div><div class="subscription-refresh-stats"><span>Обработано <b id="subscription-refresh-processed">0</b></span><span>Отправлено <b id="subscription-refresh-delivered">0</b></span><span>Пропущено <b id="subscription-refresh-skipped">0</b></span><span>Ошибок <b id="subscription-refresh-failed">0</b></span></div><div class="subscription-refresh-current" id="subscription-refresh-current"></div></section>
<section class="card full subscription-refresh-log"><div class="section-title"><h2>Журнал выполнения</h2><span class="muted">Последние события</span></div><pre id="subscription-refresh-log-body" class="log-output">Ожидание запуска…</pre></section></div>'''
    return page(request, "Ссылки подписок", body, "subscription-tools")



@app.post("/diagnostics/auto-fix")
def diagnostics_auto_fix(request: Request):
    require_auth(request)
    actor = str(request.session.get("user", "web"))
    actions: list[str] = []
    errors: list[str] = []
    try:
        # Database migrations are idempotent and are safe to run on every fix pass.
        migrate_database()
        actions.append("проверена и актуализирована структура локальной БД")
    except Exception as error:
        errors.append(f"БД: {error}")
    try:
        audit_result = service_audit.fix()
        actions.extend([str(item) for item in audit_result.get("actions", [])])
        if audit_result.get("after", {}).get("healthy"):
            actions.append("службы/cron после проверки не содержат найденных дубликатов")
        else:
            errors.append("после исправления остались проблемы в аудите служб")
    except Exception as error:
        errors.append(f"службы: {error}")
    try:
        repair = repair_panel_client_identities_sync(config.DB_PATH)
        actions.append(f"3x-ui имена: исправлено {repair.get('updated',0)}, проверено {repair.get('checked',0)}")
        errors.extend([str(item) for item in (repair.get('errors') or [])][:5])
    except Exception as error:
        errors.append(f"3x-ui имена: {error}")
    try:
        invalidate_snapshot_cache()
        snapshot = fetch_and_sync(force=True, db_path=config.DB_PATH)
        if snapshot.get("stale"):
            errors.append(f"синхронизация 3x-ui: {snapshot.get('error')}")
        else:
            actions.append(f"получены актуальные данные 3x-ui: {len(snapshot.get('clients', []))} клиентов")
    except Exception as error:
        errors.append(f"синхронизация 3x-ui: {error}")
    audit(actor, "diagnostics_auto_fix", json.dumps({"actions": actions, "errors": errors}, ensure_ascii=False)[:8000])
    if errors:
        set_flash(request, "Проверка завершена с замечаниями: " + "; ".join(errors[:3]), "bad")
    else:
        set_flash(request, "Поиск и исправление завершены: " + "; ".join(actions[:3]), "good")
    return RedirectResponse(public_path("/diagnostics"), 303)


@app.post("/users/import-to-3xui")
def import_users_to_3xui(request: Request):
    require_auth(request)
    actor = str(request.session.get("user", "web"))
    try:
        repair = repair_panel_client_identities_sync(config.DB_PATH, for_import=True)
        result = import_local_users_to_3xui_sync(config.DB_PATH)
        errors = list(result.get("errors") or []) + list(repair.get("errors") or [])
        msg = (
            f"3x-ui: проверено {repair.get('checked',0)}, имена исправлено {repair.get('updated',0)}. "
            f"Пользователей обработано {result.get('total',0)}: создано {result.get('created',0)}, "
            f"восстановлено {result.get('reused',0)}, пропущено {result.get('skipped',0)}"
        )
        if errors:
            msg += f", ошибок {len(errors)}"
        set_flash(request, msg, "bad" if errors else "good")
        audit(actor, "import_users_to_3xui", json.dumps({"repair": repair, "import": result}, ensure_ascii=False)[:8000])
    except Exception as error:
        set_flash(request, f"Восстановление 3x-ui не выполнено: {error}", "bad")
    return RedirectResponse(public_path("/users"), 303)

@app.post("/users/refresh-subscription-links")
def refresh_subscription_links_start(request: Request, csrf_token: str = Form("")):
    require_auth(request)
    require_csrf(request, csrf_token)
    actor = str(request.session.get("user", "web"))
    wants_json = "application/json" in str(request.headers.get("accept") or "") or str(request.headers.get("x-requested-with") or "").lower() == "xmlhttprequest"
    try:
        status = subscription_refresh_manager.start(actor=actor)
        audit(actor, "subscription_urls_refresh_started", str(status.get("job_id") or ""))
        if wants_json:
            return JSONResponse({"ok": True, **status})
        set_flash(request, "Рассылка актуальных ссылок подписки запущена", "good")
    except Exception as exc:
        audit(actor, "subscription_urls_refresh_failed", str(exc))
        if wants_json:
            return JSONResponse({"ok": False, "state": "failed", "message": "Не удалось запустить обновление ссылок", "error": str(exc)[:1000]}, status_code=409 if "уже выполняется" in str(exc) else 500)
        set_flash(request, f"Не удалось запустить обновление ссылок: {exc}", "bad")
    return RedirectResponse(public_path("/users"), 303)


@app.get("/api/users/subscription-refresh/status")
def refresh_subscription_links_status(request: Request):
    require_auth(request)
    return subscription_refresh_manager.read_status()


@app.get("/users/import-identities", response_class=HTMLResponse)
def import_identities_page(request: Request, token: str = ""):
    require_auth(request)
    preview: list[identity_migration.IdentityMatch] = []
    metadata: dict[str, Any] = {}
    error = ""
    if token:
        try:
            metadata, preview = identity_migration.preview_staged(token, config.DB_PATH)
        except Exception as exc:
            error = str(exc)
    summary = identity_migration.preview_summary(preview) if preview else {}
    rows = "".join(
        f'''<tr><td>{item.source.tg_id}</td><td>@{html.escape(item.source.username or "—")}</td><td>{html.escape(item.source.email or "—")}</td><td>{item.target_tg_id if item.target_tg_id is not None else "—"}</td><td><span class="badge {"good" if item.status in {"ready", "already"} else ("bad" if item.status == "conflict" else "warn")}">{html.escape(item.status)}</span></td><td>{html.escape(item.reason)}<br><span class="muted">{html.escape(item.detail)}</span></td></tr>'''
        for item in preview
    )
    preview_block = ""
    if preview:
        preview_block = f'''<div class="card full"><div class="section-title"><h2>Предварительная проверка</h2><span class="badge good">{summary.get('ready', 0)} готовы</span></div>
<div class="grid"><div class="card metric"><div class="label">Найдено</div><div class="value">{summary.get('total', 0)}</div></div><div class="card metric"><div class="label">Готово</div><div class="value">{summary.get('ready', 0)}</div></div><div class="card metric"><div class="label">Уже актуально</div><div class="value">{summary.get('already', 0)}</div></div><div class="card metric"><div class="label">Конфликты / без пары</div><div class="value">{summary.get('conflict', 0) + summary.get('unmatched', 0)}</div></div></div>
<div class="table-wrap"><table><thead><tr><th>Старый TG ID</th><th>Ник</th><th>Email 3x-ui</th><th>Текущий TG ID</th><th>Статус</th><th>Основание</th></tr></thead><tbody>{rows}</tbody></table></div>
<form method="post" action="/users/import-identities/apply" style="margin-top:18px"><input type="hidden" name="token" value="{html.escape(token)}"><label class="check-row"><input type="checkbox" name="sync_panel" value="1" checked> Записать восстановленные tgId также в 3x-ui</label><label class="check-row"><input type="checkbox" name="overwrite_conflicts" value="1"> Разрешить замену уже положительных TG ID (только после просмотра конфликтов)</label><button data-confirm="Применить проверенные Telegram-привязки?">Применить восстановление</button></form></div>'''
    error_html = f'<div class="notice">{html.escape(error)}</div>' if error else ""
    body = f'''<header><div><h1>Восстановление Telegram-привязок</h1><div class="subtitle">Безопасное сопоставление по UUID и email — без догадок по числам в имени</div></div><a class="button secondary" href="/users">Назад к пользователям</a></header>{error_html}
<div class="grid"><div class="card full"><h2>Загрузить старую базу или архив</h2><p class="muted">Поддерживаются SQLite и tar.gz. Импорт сначала создаёт отчёт; изменения не применяются до отдельного подтверждения. Загруженная копия удаляется после применения.</p><form method="post" action="/users/import-identities" enctype="multipart/form-data"><div class="setting"><label for="import-source">Старая база/архив</label><input type="file" name="source" id="import-source" accept=".db,.sqlite,.sqlite3,.tar,.gz,.tgz,application/gzip" required></div><button>Проверить привязки</button></form></div>{preview_block}</div>'''
    return page(request, "Импорт Telegram-привязок", body, "users")


@app.post("/users/import-identities")
def import_identities_upload(request: Request, source: UploadFile = File(...)):
    require_auth(request)
    max_size = max(10, int(getattr(config, "IDENTITY_IMPORT_MAX_MB", 512))) * 1024 * 1024
    temp_path: Path | None = None
    try:
        suffix = "".join(Path(source.filename or "legacy.db").suffixes[-2:]) or ".db"
        with tempfile.NamedTemporaryFile(prefix="vpn_identity_upload_", suffix=suffix, delete=False) as handle:
            temp_path = Path(handle.name)
            total = 0
            while True:
                chunk = source.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_size:
                    raise identity_migration.IdentityImportError("Файл импорта превышает допустимый размер")
                handle.write(chunk)
        metadata = identity_migration.stage_import(temp_path, source.filename or "legacy.db")
        audit(str(request.session.get("user", "web")), "identity_import_preview", str(metadata.get("selected_rows")))
        return RedirectResponse(public_path(f"/users/import-identities?token={quote(str(metadata['token']))}"), 303)
    except Exception as exc:
        set_flash(request, f"Не удалось прочитать старую базу: {exc}", "bad")
        return RedirectResponse(public_path("/users/import-identities"), 303)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
        source.file.close()


@app.post("/users/import-identities/apply")
def import_identities_apply(
    request: Request,
    token: str = Form(),
    sync_panel: str | None = Form(None),
    overwrite_conflicts: str | None = Form(None),
):
    require_auth(request)
    try:
        result = identity_migration.apply_staged(
            token,
            db_path=config.DB_PATH,
            sync_panel=sync_panel == "1",
            overwrite_conflicts=overwrite_conflicts == "1",
        )
        audit(str(request.session.get("user", "web")), "identity_import_apply", json.dumps(result, ensure_ascii=False)[:3000])
        message = (
            f"Привязки обработаны: обновлено {result['updated']}, уже актуально {result['already']}, "
            f"конфликтов {result['conflicts']}, без совпадения {result['unmatched']}, в 3x-ui записано {result['panel_updated']}."
        )
        if result.get("panel_errors"):
            message += " Ошибки 3x-ui: " + "; ".join(result["panel_errors"][:3])
        set_flash(request, message, "bad" if result.get("panel_errors") else "good")
    except Exception as exc:
        set_flash(request, f"Импорт не применён: {exc}", "bad")
        return RedirectResponse(public_path(f"/users/import-identities?token={quote(token)}"), 303)
    return RedirectResponse(public_path("/users"), 303)


@app.get("/api/users/{tg_id}/xui-clients", response_class=JSONResponse)
def user_xui_clients_api(request: Request, tg_id: int, q: str = ""):
    require_auth(request)
    if not get_user(tg_id):
        raise HTTPException(404, "Пользователь не найден")
    needle = str(q or "").strip().lower()
    try:
        snapshot = fetch_snapshot_sync(force=True)
    except Exception:
        snapshot = None
    if isinstance(snapshot, dict) and (snapshot.get("stale") or snapshot.get("error")):
        warning = "Список 3x-ui устарел. Повторите поиск перед привязкой."
        return JSONResponse({
            "ok": False, "items": [], "stale": True, "detail": warning, "snapshot_error": warning,
        }, status_code=503)
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("clients"), list):
        return JSONResponse({
            "ok": False, "items": [], "detail": "Не удалось получить список клиентов 3x-ui. Повторите поиск позже.",
        }, status_code=502)
    clients = snapshot["clients"]
    with database() as connection:
        local_rows = connection.execute(
            "SELECT tg_id,email,uuid,username FROM users WHERE tg_id<>?", (int(tg_id),)
        ).fetchall()
    by_email = {str(row["email"] or "").strip().lower(): dict(row) for row in local_rows if str(row["email"] or "").strip()}
    by_uuid = {str(row["uuid"] or "").strip().lower(): dict(row) for row in local_rows if str(row["uuid"] or "").strip()}
    result = []
    for item in clients:
        if not isinstance(item, dict):
            continue
        email = str(item.get("email") or "").strip()
        uuid = str(item.get("uuid") or "").strip()
        name = str(item.get("comment") or item.get("name") or "").strip()
        panel_tg = int(item.get("tg_id") or 0)
        haystack = " ".join((email, uuid, name, str(panel_tg))).lower()
        if needle and needle not in haystack:
            continue
        owner = by_email.get(email.lower()) or by_uuid.get(uuid.lower())
        result.append({
            "email": email,
            "uuid": uuid,
            "name": name,
            "panel_tg_id": panel_tg,
            "local_owner_tg_id": int(owner["tg_id"]) if owner else None,
            "local_owner_username": str(owner["username"] or "") if owner else "",
            "occupied": bool(panel_tg or owner),
            "available": True,
            "expiry_time": int(item.get("expiry_time") or 0),
            "enable": bool(item.get("enable", True)),
            "sub_id": str(item.get("sub_id") or ""),
        })
        if len(result) >= 50:
            break
    return JSONResponse({
        "ok": True,
        "items": result,
        "stale": False,
        "snapshot_error": "",
    })


@app.post("/users/{tg_id}/bind-3xui")
def bind_3xui_user(
    request: Request,
    tg_id: int,
    new_tg_id: int = Form(...),
    email: str = Form(...),
    confirm: str = Form(""),
    username: str = Form(""),
):
    require_auth(request)
    if confirm != "1":
        raise HTTPException(400, "Требуется явное подтверждение привязки")
    try:
        result = identity_migration.assign_existing_panel_client(
            int(new_tg_id), email, username or None, db_path=config.DB_PATH,
        )
    except Exception:
        set_flash(request, "Не удалось подтвердить привязку клиента 3x-ui. Проверьте профиль перед повтором.", "bad")
        return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)
    actor = str(request.session.get("user", "web"))
    try:
        registration_access.authorize_admin_user_sync(
            int(new_tg_id), username or None, None, actor=actor
        )
    except Exception:
        set_flash(request, "Клиент привязан, но статус Telegram не удалось обновить. Проверьте карточку пользователя.", "warn")
    else:
        set_flash(request, "Существующий клиент 3x-ui привязан. Подписка, UUID и история сохранены.", "good")
    audit(actor, "bind_3xui_client", f"{tg_id}->{new_tg_id}:{email}")
    user_events.safe_record_event(
        int(new_tg_id),
        username=str(result.get("username") or username or ""),
        direction="system",
        event_type="identity_rebound",
        text=f"Существующий клиент 3x-ui {email} привязан к новому Telegram ID",
        actor="web",
        metadata={"old_tg_id": int(tg_id), "new_tg_id": int(new_tg_id), "email": email},
        db_path=config.DB_PATH,
    )
    return RedirectResponse(public_path(f"/users/id/{new_tg_id}"), 303)


def _hwid_profile_email(tg_id: int) -> str:
    row = get_user(tg_id)
    if not row:
        raise HTTPException(404, "Пользователь не найден")
    email, uuid = str(row.get("email") or "").strip(), str(row.get("uuid") or "").strip()
    if not email or not uuid:
        raise HTTPException(409, "Подписка 3x-ui ещё не привязана к профилю")
    try:
        return resolve_hwid_client_email_sync(email, uuid)
    except Exception:
        LOGGER.warning("HWID: не удалось проверить привязку профиля в 3x-ui")
        raise HTTPException(502, "Не удалось проверить привязку 3x-ui. Попробуйте позже.")


@app.get("/api/users/{tg_id}/hwids", response_class=JSONResponse)
def user_hwids_api(request: Request, tg_id: int):
    require_auth(request)
    email = _hwid_profile_email(tg_id)
    try:
        devices = list_client_hwids_sync(email)
    except Exception:
        LOGGER.warning("HWID: не удалось загрузить устройства из 3x-ui")
        raise HTTPException(502, "Не удалось загрузить устройства. Попробуйте позже.")
    return JSONResponse({"ok": True, "devices": devices}, headers={"Cache-Control": "no-store"})


@app.post("/api/users/{tg_id}/hwids/{device_id}/remove", response_class=JSONResponse)
def user_hwid_remove_api(request: Request, tg_id: int, device_id: int):
    require_auth(request)
    if device_id <= 0:
        raise HTTPException(400, "Некорректное устройство")
    email = _hwid_profile_email(tg_id)
    try:
        devices = list_client_hwids_sync(email)
        if not any(int(item.get("id") or 0) == device_id for item in devices):
            raise HTTPException(404, "Устройство не найдено в этом профиле")
        remove_client_hwid_sync(email, device_id)
    except HTTPException:
        raise
    except Exception:
        LOGGER.warning("HWID: не удалось удалить запись устройства из 3x-ui")
        raise HTTPException(502, "Не удалось удалить запись. Попробуйте позже.")
    audit(str(request.session.get("user", "web")), "hwid_device_removed", f"profile={tg_id}")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


def _show_holiday_plays():
    return holiday_panel.enabled(getattr(config, "BOT_NEW_YEAR_THEME", "auto"), now_local().date())


def _holiday_summary(tg_id):
    if not _show_holiday_plays():
        return ""
    try:
        with database() as conn:
            return holiday_panel.render(conn, public_path, int(tg_id), profile=True)
    except Exception as error:
        LOGGER.warning("Game history unavailable (%s)", type(error).__name__)
        return '<p class="muted">История игры временно недоступна.</p>'


@app.get("/logs/holiday", response_class=HTMLResponse)
def holiday_log(request: Request, player: int = 0, page_number: int = 1):
    require_auth(request)
    if not _show_holiday_plays():
        raise HTTPException(404)
    if not 0 <= player < 2**63 or not 1 <= page_number <= 1_000_000:
        raise HTTPException(400, "Проверьте параметры страницы")
    with database() as conn:
        stats = holiday_panel.render(conn, public_path, player or None, page_number)
    header = ('<header><h1>Новогодняя игра</h1>'
              '<a class="button secondary" href="/logs">К журналам</a></header>')
    return page(request, "Новогодняя игра", header + stats, "logs")


def _profile_connections(extra):
    from datetime import datetime
    import ipaddress
    rows = []
    for item in (extra.get("ips") or [])[-20:]:
        data = item if isinstance(item, dict) else {"ip": item}
        try:
            ip = str(ipaddress.ip_address(str(data.get("ip") or "").strip()))
        except ValueError:
            continue
        node = data.get("node")
        stamp = data.get("time")
        when = ""
        if isinstance(stamp, str):
            try:
                when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).strftime("%d.%m.%Y %H:%M:%S")
            except ValueError:
                pass
        label = f"<span>{when}</span>" if when else ""
        if isinstance(node, (int, str)) and str(node).strip():
            label += f"<small>Узел {html.escape(str(node)[:80])}</small>"
        rows.append((when, f"<li><code>{html.escape(ip)}</code>{label}</li>"))
    if rows and all(t for t, _ in rows):
        rows.sort(key=lambda pair: datetime.strptime(pair[0], "%d.%m.%Y %H:%M:%S"), reverse=True)
    def group(part):
        return '<ul class="profile-ip-list">' + "".join(row for _, row in part) + '</ul>'
    out = '<section id="client-traffic" class="card profile-connections"><h3>Последние подключения</h3>'
    out += group(rows[:3]) if rows else '<p class="muted">Нет данных об адресах подключений.</p>'
    if len(rows) > 3:
        out += f'<details><summary>Ещё {len(rows)-3}</summary>{group(rows[3:])}</details>'
    transfer = extra.get("traffic") or {}
    def amount(key):
        try:
            n = int(transfer.get(key))
            return n if n >= 0 else None
        except (ValueError, TypeError, OverflowError):
            return None
    up, down = amount("up"), amount("down")
    total = up + down if up is not None and down is not None else None
    out += '<h3>Трафик 3x-ui</h3><dl class="profile-transfer">'
    for title, size in (("↑ Отправлено", up), ("↓ Получено", down), ("Всего", total)):
        value = fmt_bytes(size) if size is not None else "—"
        out += f"<div><dt>{title}</dt><dd>{html.escape(value)}</dd></div>"
    out += "</dl>"
    if extra.get("error"):
        out += '<p class="muted">Часть данных 3x-ui временно недоступна.</p>'
    return out + "</section>"


def _car_meme_card(request, tg_id):
    from services import car_memes
    try:
        info = car_memes.status(tg_id)
    except (OSError, KeyError, TypeError, ValueError):
        return '<section class="card"><h2>Автомемы</h2><p>Хранилище недоступно. Отправка приостановлена.</p></section>'
    if not info:
        return ""
    state, command, caption = (("Включено", "off", "Отключить мемы") if info["enabled"]
                               else ("Выключено", "on", "Включить мемы"))
    hint = {
        "sent": "Последний мем отправлен.",
        "unknown": "Доставка не подтверждена. Повторять этот мем не будем.",
        "reserved": "Мем отмечен для отправки. Доставка пока не подтверждена.",
        "check": "Не удалось проверить адресата в Telegram.",
        "identity": "Данные адресата изменились. Отправка остановлена.",
        "empty": "Ищем новые мемы. Повторять старые не будем.",
    }.get(info["result"], "")
    due = max(0, int(info["due"]) - int(time.time()))
    if info["enabled"]:
        hint += (" Следующая отправка в течение минуты." if not due
                 else f" До следующей отправки около {(due+59)//60} мин.")
    else:
        hint += " После включения первый доступный мем уйдёт автоматически."
    action = html.escape(public_path(f"/users/id/{tg_id}/car-memes"), quote=True)
    token = html.escape(session_csrf_token(request), quote=True)
    return f"""<section class="card car-meme-card"><div class="section-title">
<h2>Автомемы</h2><span class="badge">{state}</span></div>
<p>VW Polo и Škoda Rapid · одно фото каждые 4 часа без звука.</p>
<p>В запасе <b>{info['count']} из {car_memes.CAPACITY}</b> · из интернета {info['ready']}</p>
<p class="muted">{hint}</p>
<form action="{action}" method="post">
<input type="hidden" name="csrf_token" value="{token}">
<button type="submit" name="mode" value="{command}">{caption}</button></form></section>"""


@app.post("/users/id/{tg_id}/car-memes")
def toggle_car_memes(request: Request, tg_id: int, mode: str = Form(), csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    from services import car_memes
    if mode not in ("on", "off"):
        raise HTTPException(400)
    if not car_memes.toggle(tg_id, car_memes._known(tg_id), mode == "on", int(time.time())):
        raise HTTPException(404)
    audit(str(request.session.get("user", "web")), "car_memes", mode)
    set_flash(request, "Автомемы включены" if mode == "on" else "Автомемы отключены", "ok")
    return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)


@app.get("/users/id/{tg_id}", response_class=HTMLResponse)
def user_detail_page(request: Request, tg_id: int):
    require_auth(request)
    row = get_user(tg_id)
    if not row:
        raise HTTPException(404)
    try:
        with database() as connection:
            referral_owner_row = connection.execute(
                "SELECT username,notes FROM users WHERE tg_id=?",
                (int(row.get("referred_by_tg_id") or 0),),
            ).fetchone() if int(row.get("referred_by_tg_id") or 0) > 0 else None
        row["referred_by_username"] = str(referral_owner_row[0] or "") if referral_owner_row else ""
        row["referred_by_notes"] = str(referral_owner_row[1] or "") if referral_owner_row else ""
    except Exception:
        row["referred_by_username"] = ""
        row["referred_by_notes"] = ""
    try:
        referral_stat = referral_rewards.referral_stats(int(tg_id), db_path=config.DB_PATH)
    except Exception as error:
        LOGGER.warning("Не удалось получить реферальную статистику TG ID %s: %s", tg_id, error)
        referral_stat = {"invited": 0, "paid": 0, "rewards": 0, "days": 0}
    profile_status = user_subscription_label(row)
    profile_price = billing.expected_payment_amount(int(tg_id), config.DB_PATH)
    profile_links = billing.linked_count(int(tg_id), config.DB_PATH)
    with database() as connection:
        linked_rows = connection.execute(
            """SELECT l.telegram_id,COALESCE(u.username,'') AS username,
                      COALESCE(u.display_name,'') AS display_name,COALESCE(u.notes,'') AS notes
                 FROM telegram_profile_links l
                 LEFT JOIN users u ON u.tg_id=l.telegram_id
                WHERE l.profile_tg_id=? AND l.telegram_id<>?
                ORDER BY l.telegram_id""",
            (int(tg_id), int(tg_id)),
        ).fetchall()
    linked_html = ''.join(
        f'<li>{_panel_user_link(int(x[0]), billing.telegram_identity_label(int(x[0]), str(x[1] or ""), str(x[2] or ""), str(x[3] or "")), "telegram-inline-link", username=x[1])} · TG {int(x[0])}</li>'
        for x in linked_rows
    ) or '<li>Дополнительных аккаунтов нет</li>'
    price_value = "" if row.get("custom_payment_price") is None else str(row["custom_payment_price"])
    family_link_html = f'<div class="card profile-family"><h2>Семейные аккаунты Telegram</h2><p>Каждый аккаунт должен самостоятельно открыть одноразовую ссылку и пройти проверку PIN. Аккаунт с собственной VPN подпиской привязать нельзя.</p><ul>{linked_html}</ul><form method="post" action="/users/id/{int(tg_id)}/family-link"><input type="hidden" name="csrf_token" value="{html.escape(session_csrf_token(request), quote=True)}"><button class="secondary" type="submit">Создать ссылку привязки на 30 минут</button></form></div>'
    billing_html = f'<div class="card profile-payment"><h2>Оплата и семейный тариф</h2><p>Статус: <b>{html.escape(profile_status)}</b> · Telegram аккаунтов: <b>{profile_links}</b> · сумма за период: <b>{profile_price} ₽</b></p><p>Индивидуальная сумма заменяет автоматический тариф. Пустое поле снова включает расчёт по числу аккаунтов.</p><form method="post" action="/users/id/{int(tg_id)}/payment-price"><div class="setting"><label for="custom-payment-price">Индивидуальная сумма, ₽</label><input id="custom-payment-price" name="amount" type="number" min="{0 if row.get("custom_payment_price") == 0 else 1}" max="100000000" step="1" value="{html.escape(price_value, quote=True)}" placeholder="Автоматически"></div><button>Сохранить сумму</button></form></div>' + family_link_html
    # Opening the conversation is the read action. Clear the compact counter
    # before rendering even if an imported/older database contains a stale
    # cursor. A message committed after this transaction is counted normally.
    try:
        user_events.mark_conversation_opened(tg_id, db_path=config.DB_PATH)
    except Exception as error:
        LOGGER.warning("Не удалось сбросить непрочитанные сообщения TG ID %s: %s", tg_id, error)
    events = user_events.recent_events(tg_id, limit=250, db_path=config.DB_PATH)
    event_html = render_user_events(events, tg_id)
    initial_last_id = int(events[-1]["id"]) if events else 0
    # A second exact acknowledgement covers a message that was committed after
    # the first reset but was included in the rendered snapshot. Anything newer
    # than the snapshot boundary remains unread.
    if initial_last_id > 0:
        try:
            user_events.mark_messages_read(
                tg_id,
                through_event_id=initial_last_id,
                db_path=config.DB_PATH,
            )
        except Exception as error:
            LOGGER.warning("Не удалось подтвердить видимую историю TG ID %s: %s", tg_id, error)
    disabled = tg_id <= 0
    identity_source = str(row.get("identity_source") or "не указано")
    xui_comment = str(row.get("notes") or "").strip()[:255]
    if str(row.get("email") or "").strip():
        try:
            record = get_client_record_sync(str(row.get("email") or ""))
            panel_client = record.get("client") if isinstance(record.get("client"), dict) else {}
            live_comment = str(panel_client.get("comment") or "").strip()[:255]
            if is_generated_identity_comment(live_comment, tg_id, row.get("email")):
                live_comment = ""
            if live_comment:
                if live_comment != str(row.get("remote_comment") or ""):
                    with database() as connection:
                        connection.execute("UPDATE users SET remote_comment=? WHERE tg_id=?", (live_comment, int(tg_id)))
                    row["remote_comment"] = live_comment
        except Exception as error:
            LOGGER.warning("Не удалось получить комментарий клиента 3x-ui TG ID %s: %s", tg_id, error)
    xui_extra = fetch_client_extra_sync(str(row.get("email") or "")) if str(row.get("email") or "").strip() else {"traffic": {}, "ips": [], "error": ""}
    xui_extra_html = _profile_connections(xui_extra)
    xui_bind_url = public_path(f"/users/{tg_id}/bind-3xui")
    xui_clients_url = public_path(f"/api/users/{tg_id}/xui-clients")
    try:
        with database() as connection:
            local_bind_users = [dict(r) for r in connection.execute(
                "SELECT tg_id,username,email FROM users WHERE tg_id>0 ORDER BY LOWER(COALESCE(username,'')), tg_id"
            ).fetchall()]
    except Exception:
        local_bind_users = []
    bind_user_options = ''.join(
        f'<option value="{int(item["tg_id"])}" {"selected" if int(item["tg_id"]) == tg_id else ""}>{html.escape(str(item.get("username") or "Без имени"))} · TG {int(item["tg_id"])}'
        f'{" · " + html.escape(str(item.get("email") or "")) if item.get("email") else ""}</option>'
        for item in local_bind_users
    )
    referral_html = (
        '<div class="card" style="margin-top:14px">'
        '<div class="section-title"><h2>Реферальная информация</h2><span class="badge good">+10 дней</span></div>'
        f'<div class="detail-inline-stats"><span>Приглашено: <b>{int(referral_stat.get("invited", 0))}</b></span>'
        f'<span>Оплатили: <b>{int(referral_stat.get("paid", 0))}</b></span>'
        f'<span>Бонусов выдано: <b>{int(referral_stat.get("rewards", 0))}</b></span>'
        f'<span>Дней начислено: <b>{int(referral_stat.get("days", 0))}</b></span></div>'
        '<p class="muted">Бонус начисляется только после первой подтверждённой оплаты приглашённого пользователя и один раз за каждого приглашённого.</p>'
        '</div>'
    )
    media_limit = max(1, int(getattr(config, "CHAT_MEDIA_MAX_MB", 100)))
    display_label = _panel_user_label(
        tg_id, row.get("username"), row.get("display_name"), xui_comment or row.get("notes")
    )
    display_label_html = _panel_user_link(tg_id, display_label, username=row.get("username"))
    hwid_url = public_path(f"/api/users/{int(tg_id)}/hwids")
    expiry_ms = int(row.get("expiry_time") or 0)
    expiry_caption = "Нет подписки"
    if billing.has_subscription(row) and profile_status != "Не зарегистрирован":
        expiry_caption = fmt_date(expiry_ms)
        if expiry_ms > 0:
            expiry_caption = ("Истекла " if expiry_ms <= time.time()*1000 else "До ") + expiry_caption
    body = f'''<header><div><h1>{display_label_html}</h1><div class="subtitle">Карточка, Telegram-привязка, переписка и журнал действий</div></div><a class="button secondary" href="/users">Назад</a></header>
<nav class="quick-profile" aria-label="Разделы карточки">
<a href="#client-chat">Чат</a><a href="#client-traffic">Трафик</a><a href="#client-devices">Устройства</a><a href="#client-data">Данные</a></nav>
<div class="profile-overview"><div class="profile-overview-subscription"><section class="card profile-subscription-card"><div class="section-title"><h2>Подписка</h2><span class="badge">{html.escape(profile_status)}</span></div><p class="profile-expiry">{html.escape(expiry_caption)}</p><form method="post" action="/users/{int(tg_id)}/days" class="profile-days-form"><input type="hidden" name="csrf_token" value="{html.escape(session_csrf_token(request), quote=True)}"><input type="hidden" name="return_to" value="detail"><label for="profile-days">Изменить срок в днях</label><div class="actions"><input id="profile-days" name="days" type="number" min="-3650" max="3650" step="1" value="30" required><button type="submit">Изменить срок</button></div><small class="muted">Отрицательное значение сокращает срок подписки.</small></form></section>{billing_html}</div>
<section id="client-devices" class="card profile-hwids" aria-labelledby="profile-hwids-title"><div class="section-title"><h2 id="profile-hwids-title">Устройства</h2><span id="profile-hwids-count" class="badge"></span></div><p class="muted">Зарегистрированные устройства по данным 3x-ui. Приложения не всегда передают модель устройства.</p><div id="profile-hwids-list" aria-live="polite">Загрузка…</div><p class="muted">Удаление записи в 3x-ui не отключает VPN. Устройство может появиться снова.</p></section>{xui_extra_html}</div>
{_holiday_summary(tg_id)}
{_car_meme_card(request, tg_id)}
<div class="chat-layout" id="client-chat"><div class="profile-left-column"><div class="card"><div class="section-title"><h2>Чат с пользователем</h2><span class="badge {'warn' if disabled else 'good'}">{'Нет TG ID' if disabled else 'Telegram подключён'}</span></div>
{('<div class="notice">Сначала восстановите или укажите положительный Telegram ID. Ник сам по себе не позволяет боту написать пользователю.</div>' if disabled else '')}
<p id="profile-chat-sync" class="muted" role="status" hidden></p><div id="chat-window" class="chat-window">{event_html or '<div class="empty-state">История пока пуста. Новые сообщения и действия появятся здесь.</div>'}</div>
<form id="chat-form" class="chat-compose" method="post" action="/users/{tg_id}/message" enctype="multipart/form-data"><div class="chat-compose-main"><textarea aria-label="Сообщение или подпись к фото или видео" name="message" maxlength="4096" {'disabled' if disabled else ''} placeholder="Сообщение или подпись к фото/видео"></textarea><label class="chat-attachment"><span>＋ Фото или видео</span><input name="media" type="file" accept="image/*,video/*" {'disabled' if disabled else ''}><small>До {media_limit} МБ; для медиа подпись — до 1024 символов.</small></label></div><button {'disabled' if disabled else ''}>Отправить</button></form></div>{referral_html}</div>
<div id="client-data" class="card profile-identity"><h2>Идентификация</h2><div class="setting"><p class="muted">Проверка Telegram по нику</p><div class="actions"><button type="button" class="secondary" id="telegram-lookup-button">🔎 Найти Telegram ID по @username</button>{('<button type="button" class="secondary" id="telegram-link-button">🔗 Запросить привязку через Telegram</button>' if tg_id <= 0 else '')}</div><div id="telegram-lookup-result" class="muted" style="margin-top:10px;white-space:pre-wrap"></div><div id="telegram-link-result" class="notice" style="display:none;margin-top:10px;word-break:break-all"></div></div><form method="post" action="/users/id/{tg_id}/identity"><div class="setting"><label for="identity-tg-id">Telegram ID</label><input name="new_tg_id" type="number" id="identity-tg-id" min="1" value="{tg_id if tg_id > 0 else ''}" required></div><div class="setting"><label for="identity-username">Telegram @username</label><input name="username" id="identity-username" value="{html.escape(str(row.get('username') or ''))}" maxlength="100"></div><label class="check-row"><input type="checkbox" name="overwrite_positive" value="1"> Подтверждаю замену существующего положительного ID</label><button>Сохранить и синхронизировать 3x-ui</button></form>
<div class="card" style="margin-bottom:14px"><div class="section-title"><h2>Комментарий пользователя</h2><span class="badge">Синхронизируется с 3x-ui</span></div><p class="muted">Введите имя или произвольный комментарий. Telegram ID, @username и привязка остаются отдельными и не изменяются.</p><form method="post" action="/users/id/{tg_id}/comment"><div class="setting"><label for="profile-comment">Комментарий</label><input name="comment" id="profile-comment" value="{html.escape(xui_comment, quote=True)}" maxlength="255" placeholder="Например, семейная подписка" autocomplete="off"></div><button>Сохранить комментарий</button></form></div><div class="profile-facts"><div class="setting"><label>Email 3x-ui</label><div class="code">{html.escape(str(row.get('email') or '—'))}</div></div><div class="setting"><label>UUID</label><div class="code">{html.escape(str(row.get('uuid') or '—'))}</div></div><div class="setting"><label>Источник привязки</label><div>{html.escape(identity_source)}</div></div><div class="setting"><label>Ключ регистрации</label><div class="code">{html.escape(str(row.get('referred_by_code') or '—'))}</div></div><div class="setting"><label>Зарегистрирован по приглашению</label><div>{_panel_user_link(row.get("referred_by_tg_id"), _panel_user_label(int(row.get("referred_by_tg_id") or 0), row.get("referred_by_username"), comment=row.get("referred_by_notes"))) if row.get("referred_by_tg_id") else "Нет данных"}</div></div><div class="setting"><label>Собственный ключ приглашения</label><div class="code">{html.escape(str(row.get('referral_code') or '—'))}</div></div><div class="setting"><label>Дата регистрации</label><div>{html.escape(str(row.get('registered_at') or '—'))}</div></div><div class="setting"><label>Последнее обновление</label><div>{html.escape(str(row.get('identity_updated_at') or '—'))}</div></div></div><div class="card" style="margin-top:14px"><div class="section-title"><h2>Назначить существующий клиент 3x-ui</h2><span class="badge warn">Администратор</span></div><p class="muted">Выберите локального пользователя FargoVPN и существующий клиент 3x-ui. Новый client не создаётся: UUID, subId, срок и текущая подписка выбранного client сохраняются. Если у обоих пользователей уже есть самостоятельные профили, назначение останавливается для проверки администратора; автоматического объединения нет.</p><div class="two"><div class="setting"><label for="bind-target-user">Пользователь FargoVPN</label><select id="bind-target-user">{bind_user_options or f'<option value="{tg_id}">{html.escape(str(row.get("username") or "Без имени"))} · TG {tg_id}</option>'}</select></div><div class="setting"><label for="bind-xui-search">Поиск клиента 3x-ui</label><input id="bind-xui-search" type="search" placeholder="Email, UUID, имя или TG ID" inputmode="search" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" aria-autocomplete="none" enterkeyhint="search" data-1p-ignore="true" data-lpignore="true" data-bwignore="true" data-form-type="other"></div></div><div class="actions"><button type="button" class="secondary" id="bind-xui-search-button">Найти клиентов</button></div><div id="bind-xui-result" class="xui-bind-results muted" style="margin-top:10px">Нажмите «Найти клиентов», чтобы получить актуальный список из 3x-ui.</div><form id="bind-xui-form" method="post" action="{html.escape(xui_bind_url, quote=True)}" style="display:none;margin-top:12px"><input type="hidden" name="email" id="bind-xui-email"><input type="hidden" name="new_tg_id" id="bind-xui-target"><input type="hidden" name="username" id="bind-xui-username" value="{html.escape(str(row.get('username') or ''), quote=True)}"><input type="hidden" name="confirm" value="1"><div class="notice" id="bind-xui-confirm-text"></div><button type="submit">Подтвердить назначение подписки</button></form></div></div></div>'''
    script = f'''<script>
(function(){{
const base={json.dumps(hwid_url)}, list=document.getElementById('profile-hwids-list'), count=document.getElementById('profile-hwids-count');
const token=document.querySelector('meta[name="fargovpn-csrf-token"]')?.content||'';
async function load(){{
  try{{const response=await fetch(base,{{credentials:'same-origin',cache:'no-store'}});const data=await response.json();if(!response.ok||!data.ok)throw new Error(data.detail||'Устройства недоступны');
  list.replaceChildren();count.textContent=String(data.devices.length);if(!data.devices.length){{list.textContent='Зарегистрированных устройств пока нет.';return;}}
  for(const device of data.devices){{const row=document.createElement('div');row.className='profile-hwid-row';const details=document.createElement('div');const title=document.createElement('strong');title.textContent=[device.deviceModel,device.deviceOs].filter(Boolean).join(' · ')||'Неизвестное устройство';const meta=document.createElement('div');meta.className='muted';let last='';if(Number(device.lastSeen)>0){{const d=new Date(Number(device.lastSeen));if(!Number.isNaN(d.valueOf()))last=d.toLocaleString('ru-RU');}}meta.textContent=[device.userAgent,last?'Обнаружено: '+last:''].filter(Boolean).join(' · ');details.append(title,meta);const button=document.createElement('button');button.type='button';button.className='secondary small';button.textContent='Удалить запись';button.addEventListener('click',async()=>{{if(!window.confirm('Удалить запись этого устройства? Устройство может появиться снова; VPN не обязательно отключится.'))return;button.disabled=true;try{{const result=await fetch(base+'/'+encodeURIComponent(String(device.id))+'/remove',{{method:'POST',credentials:'same-origin',headers:{{'X-CSRF-Token':token}}}});const resultData=await result.json();if(!result.ok||!resultData.ok)throw new Error(resultData.detail||'Не удалось удалить запись');await load();}}catch(e){{window.alert(e.message||'Ошибка удаления');button.disabled=false;}}}});row.append(details,button);list.appendChild(row);}}
  }}catch(e){{count.textContent='';list.textContent=e.message||'Устройства временно недоступны';}}
}}
load();
}})();
(function(){{
const b=document.getElementById('telegram-lookup-button'),r=document.getElementById('telegram-lookup-result');
if(b)b.addEventListener('click',async()=>{{const i=document.querySelector('input[name=\"username\"]'),u=String((i&&i.value)||'').trim().replace(/^@/,'');if(!u){{r.textContent='Укажите @username';return;}}b.disabled=true;r.textContent='Поиск…';try{{const x=await fetch('/api/telegram/lookup?username='+encodeURIComponent(u));const d=await x.json();if(!x.ok)throw new Error(d.detail||'Ошибка');r.textContent=d.matches&&d.matches.length?d.matches.map(z=>'@'+(z.username||u)+' — Telegram ID '+z.tg_id+(z.telegram_connected?' · подключён':' · без привязки')).join('\\n'):'Совпадений нет. Для произвольного @username Telegram Bot API не даёт универсального способа получить ID.';}}catch(e){{r.textContent=e.message||'Ошибка';}}finally{{b.disabled=false;}}}});

const linkButton=document.getElementById('telegram-link-button'),linkResult=document.getElementById('telegram-link-result');
if(linkButton)linkButton.addEventListener('click',async()=>{{linkButton.disabled=true;linkResult.style.display='block';linkResult.textContent='Создание одноразовой ссылки…';try{{const body=new URLSearchParams();body.set('tg_id',String({tg_id}));const response=await fetch('/api/telegram/link-request',{{method:'POST',headers:{{'Content-Type':'application/x-www-form-urlencoded'}},body,credentials:'same-origin'}});const data=await response.json();if(!response.ok)throw new Error(data.detail||'Ошибка');linkResult.innerHTML='Передайте пользователю ссылку: <a href="'+data.deep_link+'" target="_blank" rel="noopener">'+data.deep_link+'</a>';const token=data.token;const poll=async()=>{{try{{const r=await fetch('/api/telegram/link-request/'+encodeURIComponent(token),{{credentials:'same-origin',cache:'no-store'}});const status=await r.json();if(status.status==='resolved'){{linkResult.textContent='✅ Telegram ID получен: '+status.tg_id;setTimeout(()=>location.reload(),600);return;}}if(status.status==='expired'){{linkResult.textContent='Ссылка истекла. Создайте новую.';return;}}setTimeout(poll,2000);}}catch(_e){{setTimeout(poll,3000);}}}};poll();}}catch(error){{linkResult.textContent=error.message||'Ошибка';}}finally{{linkButton.disabled=false;}}}});

}})();
(function(){{
let afterId={initial_last_id};const chat=document.getElementById('chat-window');const form=document.getElementById('chat-form');
function appendEvent(item){{
  if(!Number.isSafeInteger(Number(item.id))||Number(item.tg_id??{tg_id})!=={tg_id})return;
  const atBottom=chat.scrollHeight-chat.scrollTop-chat.clientHeight<64;
  const empty=chat.querySelector('.empty-state');if(empty)empty.remove();
  if(item.id && chat.querySelector('[data-event-id="'+Number(item.id)+'"]')){{afterId=Math.max(afterId,Number(item.id||0));return;}}
  const box=document.createElement('div');box.className='chat-message '+(item.direction||'system')+(item.success===false?' failed':'');box.dataset.eventId=item.id;
  const media=item.metadata&&item.metadata.media;
  if(media&&media.url){{
    if(media.kind==='photo'){{const link=document.createElement('a');link.className='chat-media-link';link.href=media.url;link.target='_blank';link.rel='noopener';const image=document.createElement('img');image.className='chat-media-image';image.src=media.url;image.alt=media.file_name||'Фотография';image.loading='lazy';link.append(image);box.append(link);}}
    if(media.kind==='video'){{const video=document.createElement('video');video.className='chat-media-video';video.src=media.url;video.controls=true;video.preload='metadata';video.playsInline=true;box.append(video);}}
  }}
  const text=document.createElement('div');text.className='chat-message-text';text.textContent=item.text||item.event_type||'Событие';
  const meta=document.createElement('small');meta.textContent=(item.created_at||'')+' · '+(item.actor||item.username||'system');box.append(text,meta);
  const next=Array.from(chat.children).find(node=>Number(node.dataset.eventId)>Number(item.id));
  chat.insertBefore(box,next||null);afterId=Math.max(afterId,Number(item.id||0));if(atBottom)chat.scrollTop=chat.scrollHeight;
}}
let acknowledged=0,readBusy=false;
async function markVisibleRead(){{
  if(document.hidden||readBusy||!afterId||afterId<=acknowledged||chat.scrollHeight-chat.scrollTop-chat.clientHeight>=64)return;
  const cursor=afterId;readBusy=true;
  try{{const r=await fetch('/api/users/{tg_id}/read?through_event_id='+cursor,{{method:'POST',headers:{{Accept:'application/json'}},cache:'no-store',signal:AbortSignal.timeout(6000)}});if(r.ok&&(await r.json()).ok)acknowledged=cursor;}}catch(_e){{}}finally{{readBusy=false;}}
}}
chat.addEventListener('scroll',markVisibleRead,{{passive:true}});
async function poll(){{
  const notice=document.getElementById('profile-chat-sync');let delay=3000;
  try{{
    if(document.hidden)return;
    const r=await fetch('/api/users/{tg_id}/events?after_id='+afterId,{{cache:'no-store',signal:AbortSignal.timeout(6500)}});
    if(!r.ok)throw new Error('HTTP '+r.status);const data=await r.json();
    if(!Array.isArray(data.events))throw new Error('Ответ чата повреждён');
    data.events.forEach(appendEvent);if(data.events.length>=250)delay=100;
    notice.hidden=true;notice.textContent='';void markVisibleRead();
  }}catch(_error){{notice.hidden=false;notice.textContent='Чат временно не обновляется. Повторяем подключение…';}}finally{{setTimeout(poll,delay);}}
}}
if(form)form.addEventListener('submit',async(e)=>{{e.preventDefault();const button=form.querySelector('button');const text=form.querySelector('textarea');const file=form.querySelector('input[type=file]');if(!(text.value||'').trim()&&!(file.files&&file.files.length)){{alert('Введите сообщение или выберите фото/видео');return;}}button.disabled=true;const originalText=text.value,originalFile=file.files[0];try{{const r=await fetch(form.action,{{method:'POST',body:new FormData(form),headers:{{Accept:'application/json'}},signal:AbortSignal.timeout(30000)}});const type=String(r.headers.get('content-type')||'').toLowerCase();let d={{}};if(type.includes('application/json')){{d=await r.json();}}else{{const raw=await r.text();const readable=raw.replace(/<[^>]*>/g,' ').replace(/\\s+/g,' ').trim().slice(0,240);throw new Error((readable?readable+' · ':'')+'HTTP '+r.status);}}if(!r.ok||d.ok!==true)throw new Error(d.detail||d.error||'Сервер не подтвердил отправку. Проверьте историю перед повтором.');if(d.event)appendEvent(d.event);if(text.value===originalText&&file.files[0]===originalFile)form.reset();}}catch(err){{alert(err&&err.message?err.message:'Ошибка отправки');}}finally{{button.disabled=false;}}}});
document.addEventListener('visibilitychange',()=>{{if(!document.hidden)markVisibleRead();}});
chat.scrollTop=chat.scrollHeight;markVisibleRead();setTimeout(poll,1200);
const bindSearchButton=document.getElementById('bind-xui-search-button');
const bindSearch=document.getElementById('bind-xui-search');
const bindTargetUser=document.getElementById('bind-target-user');
const bindResult=document.getElementById('bind-xui-result');
const bindForm=document.getElementById('bind-xui-form');
const bindEmail=document.getElementById('bind-xui-email');
const bindTarget=document.getElementById('bind-xui-target');
const bindUsername=document.getElementById('bind-xui-username');
const bindConfirm=document.getElementById('bind-xui-confirm-text');
const bindEndpoint={json.dumps(xui_clients_url)};
function resetBindSelection(){{
  bindForm.style.display='none';
  bindEmail.value=bindTarget.value=bindUsername.value=bindConfirm.textContent='';
}}
bindTargetUser?.addEventListener('change',resetBindSelection);
function renderBindItems(items){{
  bindResult.textContent='';
  if(!items.length){{bindResult.textContent='Клиенты не найдены.';return;}}
  items.forEach(item=>{{
    const button=document.createElement('button');
    button.type='button'; button.className='button secondary xui-bind-item'; button.style.textAlign='left';
    const owner=item.local_owner_tg_id?('занят локально TG '+item.local_owner_tg_id): (item.panel_tg_id?('TG '+item.panel_tg_id):'свободен');
    const label=[item.name||item.email||'без имени',item.email,item.uuid?'UUID '+String(item.uuid).slice(0,12)+'…':'',owner].filter(Boolean).join(' · ');
    button.textContent=label;
    button.title=item.occupied?'Клиент уже занят — выбрать его означает передать эту подписку выбранному пользователю':'Свободный клиент';
    button.addEventListener('click',()=>{{
      const target=String(bindTargetUser.value||'').trim();
      if(!/^[0-9]+$/.test(target)||Number(target)<=0){{bindResult.textContent='Сначала выберите локального пользователя FargoVPN.';return;}}
      bindEmail.value=item.email; bindTarget.value=target;
      const option=bindTargetUser.options[bindTargetUser.selectedIndex];
      bindUsername.value=(option?.textContent||'').split(' · TG ')[0].trim();
      const transfer=item.occupied?' Этот клиент уже используется; текущая привязка будет перенесена.':' Клиент свободен.';
      bindConfirm.textContent='Пользователь TG '+target+' получит подписку '+(item.name||item.email||'из 3x-ui')+'.'+transfer+' UUID, subId и срок выбранного клиента сохранятся.';
      bindForm.style.display='block';
    }});
    bindResult.appendChild(button);
  }});
}}
if(bindSearchButton)bindSearchButton.addEventListener('click',async()=>{{
  resetBindSelection();
  const q=String(bindSearch.value||'').trim();bindSearchButton.disabled=true;bindResult.textContent='Получаю актуальный список 3x-ui…';
  try{{
    const response=await fetch(bindEndpoint+(q?'?q='+encodeURIComponent(q):''),{{cache:'no-store',credentials:'same-origin',headers:{{Accept:'application/json'}}}});
    const data=await response.json();
    if(data.stale){{bindResult.textContent='Список 3x-ui устарел. Повторите поиск перед привязкой.';return;}}
    if(!response.ok||!data.ok){{bindResult.textContent=data.detail||'Ошибка 3x-ui';return;}}
    renderBindItems(data.items||[]);
  }}catch{{bindResult.textContent='Не удалось получить список клиентов. Повторите поиск позже.';}}
  finally{{bindSearchButton.disabled=false;}}
}});
}})();</script>'''
    body += f'<section class="card" style="margin-top:14px"><h2>Удаление персональных данных</h2><p>Отдельное действие удаляет текущие локальные данные и отзывает доступ VPN. Обычное удаление сохраняет историю.</p><a class="button danger" href="/users/id/{int(tg_id)}/privacy">Просмотреть условия и подтвердить ID</a></section>'
    body = '<div class="client-profile-541">' + body + "</div>"
    return page(request, "Пользователь", body, "users", script)


@app.post("/users/id/{tg_id}/payment-price")
def user_payment_price_update(request: Request, tg_id: int, amount: str = Form("")):
    require_auth(request)
    try:
        clean = str(amount or "").strip()
        parsed = None if not clean else int(clean)
        if parsed is not None and not 0 <= parsed <= 100_000_000:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(400, "Введите сумму от 1 до 100 000 000 рублей или оставьте поле пустым")
    with database() as connection:
        if parsed == 0:
            existing = connection.execute("SELECT custom_payment_price FROM users WHERE tg_id=? FOR UPDATE", (int(tg_id),)).fetchone()
            if existing is None or existing[0] is None or existing[0] != 0:
                raise HTTPException(400, "Введите сумму от 1 до 100 000 000 рублей или оставьте поле пустым")
        connection.execute("UPDATE users SET custom_payment_price=? WHERE tg_id=?", (parsed, int(tg_id)))
    audit(str(request.session.get("user", "web")), "user_payment_price_update", f"{tg_id}: {parsed if parsed is not None else 'automatic'}")
    return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)


@app.post("/users/id/{tg_id}/family-link")
def user_family_link_request(request: Request, tg_id: int, csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    row = get_user(tg_id)
    if not row or str(row.get("registration_status") or "active") != "active":
        raise HTTPException(400, "Основной аккаунт должен пройти проверку PIN-кода")
    if int(tg_id) <= 0:
        raise HTTPException(400, "Ссылка доступна только для Telegram-пользователя с положительным ID")
    if billing.profile_owner(int(tg_id), config.DB_PATH) != int(tg_id):
        raise HTTPException(400, "Ссылку можно создать только для основного профиля")
    username = _telegram_bot_username()
    token_value = str(getattr(config, "BOT_TOKEN", "") or "").strip()
    if not username or not token_value:
        set_flash(request, "Не удалось создать ссылку: проверьте токен и username Telegram-бота в настройках.", "bad")
        return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)
    try:
        # Use the same owner-scoped transaction lock and four-account check
        # as bot-created invitations, so concurrent panel/bot requests agree.
        token = billing.create_profile_link_request_sync(int(tg_id), config.DB_PATH, 1800)
    except ValueError as error:
        set_flash(request, str(error), "bad")
        return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)
    deep_link = f"https://t.me/{username}?start=family_{token}"
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token_value}/sendMessage",
            json={
                "chat_id": int(tg_id),
                "text": (
                    "🔗 Ссылка для привязки дополнительного Telegram-аккаунта к вашему профилю FargoVPN.\n"
                    "Отправьте её этому человеку. Ссылка одноразовая и действует 30 минут:\n"
                    f"{deep_link}"
                ),
                "disable_web_page_preview": True,
            },
            timeout=10.0,
            trust_env=False,
        )
        payload = response.json()
        delivered = response.is_success and bool(payload.get("ok"))
        telegram_error = str(payload.get("description") or f"HTTP {response.status_code}")
    except Exception as error:
        delivered = False
        telegram_error = str(error)[:180] or error.__class__.__name__
    if delivered:
        set_flash(request, "Одноразовая ссылка привязки отправлена основному пользователю в Telegram. Срок действия — 30 минут.", "good")
        audit(str(request.session.get("user", "web")), "family_link_request_sent", str(tg_id))
    else:
        set_flash(request, f"Не удалось отправить ссылку в Telegram ({telegram_error}). Ссылка на 30 минут: {deep_link}", "bad")
        audit(str(request.session.get("user", "web")), "family_link_request_send_failed", str(tg_id))
    return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)


@app.post("/users/id/{tg_id}/comment")
def user_comment_update(request: Request, tg_id: int, comment: str = Form("")):
    require_auth(request)
    row = get_user(tg_id)
    if not row:
        raise HTTPException(404)
    clean_comment = re.sub(r"[\x00-\x1f\x7f]+", " ", str(comment or "")).strip()[:255]
    email = str(row.get("email") or "").strip()
    try:
        if email:
            record = get_client_record_sync(email)
            update_client_sync(email, {"comment": clean_comment}, record=record)
    except Exception as exc:
        set_flash(request, f"Не удалось сохранить комментарий в 3x-ui: {exc}", "bad")
        return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)
    local_warning = ""
    try:
        with database() as connection:
            connection.execute("UPDATE users SET notes=? WHERE tg_id=?", (clean_comment, int(tg_id)))
    except Exception as exc:
        local_warning = f" 3x-ui обновлён, но локальная заметка не синхронизирована: {exc}"
        LOGGER.exception("Комментарий пользователя tg_id=%s обновлён в 3x-ui, но users.notes не записан", tg_id)
    audit(str(request.session.get("user", "web")), "user_comment_update", f"{tg_id}: {clean_comment}")
    user_events.safe_record_event(
        int(tg_id),
        username=str(row.get("username") or ""),
        direction="system",
        event_type="user_comment_updated",
        text=(f"Комментарий обновлён: {clean_comment}" if clean_comment else "Комментарий пользователя очищен"),
        actor=str(request.session.get("user", "web")),
        db_path=config.DB_PATH,
    )
    set_flash(request, ("Комментарий сохранён и синхронизирован с 3x-ui" if email else "Комментарий сохранён") + local_warning, "warn" if local_warning else "good")
    return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)


@app.post("/users/id/{tg_id}/identity")
def user_identity_update(
    request: Request,
    tg_id: int,
    new_tg_id: int = Form(),
    username: str = Form(""),
    overwrite_positive: str | None = Form(None),
):
    require_auth(request)
    row = get_user(tg_id)
    if not row:
        raise HTTPException(404)
    try:
        result = identity_migration.rebind_local_identity(
            tg_id,
            new_tg_id,
            username,
            source=f"manual:{request.session.get('user', 'web')}",
            overwrite_positive=overwrite_positive == "1",
            db_path=config.DB_PATH,
        )
        panel_error = ""
        if result.get("email"):
            try:
                bind_client_tg_id_sync(str(result["email"]), int(result["tg_id"]))
            except Exception as exc:
                panel_error = str(exc)
        user_events.safe_record_event(
            int(result["tg_id"]), username=str(result.get("username") or ""), direction="system",
            event_type="identity_updated", text=f"Telegram ID обновлён: {tg_id} → {result['tg_id']}",
            actor=str(request.session.get("user", "web")), metadata={"panel_error": panel_error}, db_path=config.DB_PATH,
        )
        audit(str(request.session.get("user", "web")), "identity_manual_update", f"{tg_id}->{result['tg_id']}")
        set_flash(request, "Привязка сохранена" + (f"; 3x-ui: {panel_error}" if panel_error else " и записана в 3x-ui"), "bad" if panel_error else "good")
        return RedirectResponse(public_path(f"/users/id/{int(result['tg_id'])}"), 303)
    except Exception as exc:
        set_flash(request, f"Не удалось изменить привязку: {exc}", "bad")
        return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)


@app.post("/api/users/{tg_id}/read")
def user_messages_read_api(request: Request, tg_id: int, through_event_id: int | None = None):
    """Acknowledge the exact visible chat boundary without leaving the mounted path."""
    require_auth(request)
    if not get_user(tg_id):
        raise HTTPException(404)
    try:
        result = user_events.mark_messages_read(
            tg_id,
            through_event_id=through_event_id if through_event_id and through_event_id > 0 else None,
            db_path=config.DB_PATH,
        )
    except Exception as error:
        raise HTTPException(409, f"Не удалось обновить состояние прочтения: {error}") from error
    return {"ok": True, **result}


@app.get("/api/panel/messages/unread")
def panel_messages_unread_api(request: Request, overview: bool = False):
    """Return the canonical unread snapshot used by sidebar and messages UI."""
    require_auth(request)
    try:
        snapshot = user_events.unread_messages_summary(db_path=config.DB_PATH)
        if overview:
            with database() as connection:
                snapshot = {**snapshot, "overview": _dashboard_message_feed(connection)}
    except Exception as error:
        LOGGER.warning("Не удалось получить unread snapshot: %s", error)
        raise HTTPException(503, "Состояние сообщений временно недоступно") from error
    return snapshot


@app.get("/api/panel/payments/attention")
def panel_payments_attention_api(request: Request):
    require_auth(request)
    try:
        return {"total": payment_attention_count()}
    except Exception as error:
        LOGGER.warning("Не удалось получить счётчик оплат: %s", error)
        raise HTTPException(503, "Состояние оплат временно недоступно") from error


@app.get("/api/users/{tg_id}/events")
def user_events_api(request: Request, tg_id: int, after_id: int = 0, overlap: int = 25):
    require_auth(request)
    if not get_user(tg_id):
        raise HTTPException(404)
    events = user_events.recent_events(
        tg_id, limit=250, after_id=after_id, overlap=max(0, min(int(overlap or 0), 100)), db_path=config.DB_PATH
    )
    identity = _current_identity_fields(int(tg_id))
    return {"events": [event_for_web({**event, **identity}, tg_id) for event in events]}


@app.get("/api/panel/messages/feed")
def panel_messages_feed_api(
    request: Request,
    response: Response,
    after_id: int = 0,
    tg_id: int = 0,
):
    """Incremental Messages-page feed: journal delta + dialog deltas + unread state."""
    require_auth(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    after_id = max(0, int(after_id or 0))
    selected_tg_id = max(0, int(tg_id or 0))
    events = user_events.recent_all_events(after_id=after_id, limit=500, overlap=25, db_path=config.DB_PATH)
    changed_ids = {int(event.get("tg_id") or 0) for event in events if int(event.get("tg_id") or 0) > 0}
    changed_dialogs = user_events.conversation_users_for_ids(changed_ids, db_path=config.DB_PATH)
    # Return the same server-resolved identity label as the initial page and
    # event API; the browser must not maintain a second identity policy.
    for dialog in changed_dialogs:
        dialog_tg_id = int(dialog.get("tg_id") or 0)
        dialog["display_label"] = _panel_user_label(
            dialog_tg_id, dialog.get("username"), dialog.get("display_name"), dialog.get("notes")
        )
    try:
        unread = user_events.unread_messages_summary(db_path=config.DB_PATH)
    except Exception as error:
        LOGGER.warning("Не удалось обновить unread для live feed сообщений: %s", error)
        raise HTTPException(503, "Счётчики сообщений временно недоступны") from error
    next_after_id = int(events[-1].get("id") or after_id) if events else after_id
    selected_events = [
        event_for_web(event, selected_tg_id)
        for event in events
        if selected_tg_id > 0 and int(event.get("tg_id") or 0) == selected_tg_id
    ]
    return {
        "events": [event_for_web(event, int(event.get("tg_id") or 0)) for event in events],
        "selected_events": selected_events,
        "dialogs": changed_dialogs,
        "unread": unread,
        "next_after_id": next_after_id,
        "has_more": len(events) >= 500,
    }


@app.get("/api/panel/messages/chat-feed")
def panel_messages_chat_feed_api(
    request: Request,
    response: Response,
    tg_id: int,
    after_id: int = 0,
    overlap: int = 50,
):
    """Independent cursor for the selected chat, not coupled to global journal traffic."""
    require_auth(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    selected_tg_id = int(tg_id or 0)
    if selected_tg_id <= 0:
        raise HTTPException(400, "Нужен положительный Telegram ID")
    after_id = max(0, int(after_id or 0))
    events = user_events.recent_events(
        selected_tg_id, limit=500, after_id=after_id, overlap=max(0, min(int(overlap or 0), 100)), db_path=config.DB_PATH
    )
    identity = _current_identity_fields(selected_tg_id)
    serialized = [event_for_web({**event, **identity}, selected_tg_id) for event in events]
    next_after_id = max(
        [after_id, *(int(event.get("id") or 0) for event in events)]
    )
    return {
        "ok": True,
        "tg_id": selected_tg_id,
        "events": serialized,
        "next_after_id": next_after_id,
        "has_more": len(events) >= 500,
    }


APP_LOG_DEFAULT = "/var/log/vpn_bot.log"

def _app_log_path() -> Path:
    raw = str(getattr(config, "APP_LOG_PATH", APP_LOG_DEFAULT) or APP_LOG_DEFAULT).strip()
    path = Path(raw).resolve()
    allowed = Path(APP_LOG_DEFAULT).resolve()
    if path != allowed:
        raise HTTPException(500, "APP_LOG_PATH отклонён: разрешён только системный лог FargoVPN")
    return path

def _read_app_log_tail(limit: int = 200) -> list[str]:
    from log_reader import tail_lines
    return tail_lines(_app_log_path(), max(20, min(int(limit), 1000)))[0]

@app.get("/api/panel/app-log")
def app_log_api(request: Request, limit: int = 200):
    require_auth(request)
    from log_reader import tail_lines
    path = _app_log_path()
    safe_limit = max(20, min(int(limit), 1000))
    try:
        lines, truncated = tail_lines(path, safe_limit)
    except FileNotFoundError as error:
        raise HTTPException(404, "Файл /var/log/vpn_bot.log не найден") from error
    except PermissionError as error:
        raise HTTPException(403, "Нет прав на чтение /var/log/vpn_bot.log пользователем веб-службы") from error
    except OSError as error:
        LOGGER.exception("Ошибка чтения системного лога")
        raise HTTPException(503, f"Не удалось прочитать системный лог: errno={error.errno}") from error
    from log_security import redact
    return {"ok": True, "path": str(path), "lines": [redact(line) for line in lines], "limit": safe_limit, "truncated": truncated}

@app.get("/api/panel/push/preferences")
def panel_push_preferences(request: Request):
    require_auth(request)
    account = str(request.session.get("user") or "").strip()
    if not account:
        raise HTTPException(401, "Требуется вход в панель")
    return {"ok": True, "values": push_service.preferences(config.DB_PATH, account)}


@app.post("/api/panel/push/preferences")
async def save_panel_push_preferences(request: Request):
    require_auth(request)
    account = str(request.session.get("user") or "").strip()
    if not account:
        raise HTTPException(401, "Требуется вход в панель")
    try:
        values = push_service.prefs.validate(await request.json())
    except (ValueError, TypeError) as error:
        raise HTTPException(400, "Проверьте выбранные настройки уведомлений") from error
    saved = await run_in_threadpool(push_service.preferences, config.DB_PATH, account, values)
    return {"ok": True, "values": saved}


@app.get("/api/panel/push/config")
def panel_push_config(request: Request):
    require_auth(request)
    if not bool(getattr(config, "PUSH_ENABLED", True)):
        raise HTTPException(410, "Уведомления панели отключены")
    return {"ok": True, "public_key": push_service.public_key(), "scope": public_path("/")}

@app.get("/api/panel/push/logs")
def panel_push_logs(request: Request, limit: int = 80):
    require_auth(request)
    safe_limit = max(10, min(int(limit or 80), 200))
    try:
        entries = push_service.panel_logs(config.DB_PATH, safe_limit, str(request.session.get("user") or "").strip())
    except Exception as error:
        LOGGER.exception("Ошибка чтения журнала Push")
        raise HTTPException(503, f"Журнал Push недоступен: {type(error).__name__}. Проверьте подключение PostgreSQL и миграции; подробности в журнале веб-службы.") from error
    return {"ok": True, "logs": entries, "empty": not entries}

@app.get("/api/panel/push/status")
def panel_push_status(request: Request):
    require_auth(request)
    return push_service.panel_status(config.DB_PATH, str(request.session.get("user") or "").strip())

@app.post("/api/panel/push/subscribe")
async def panel_push_subscribe(request: Request):
    require_auth(request)
    if not bool(getattr(config, "PUSH_ENABLED", True)):
        raise HTTPException(410, "Уведомления панели отключены")
    username=str(request.session.get("user") or "").strip()
    if not username: raise HTTPException(401, "Сессия не содержит имени пользователя")
    try:
        data=await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Некорректный JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("subscription"), dict):
        raise HTTPException(400, "Некорректная PushSubscription")
    try:
        await run_in_threadpool(push_service.panel_subscribe, config.DB_PATH, username, data["subscription"], str(data.get("user_agent") or ""))
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"ok": True}

@app.post("/api/panel/push/unsubscribe")
async def panel_push_unsubscribe(request: Request):
    require_auth(request)
    username=str(request.session.get("user") or "").strip()
    try:
        data=await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Некорректный JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(400, "Некорректный JSON")
    await run_in_threadpool(push_service.panel_unsubscribe, config.DB_PATH, username, str(data.get("endpoint") or ""))
    return {"ok": True}

@app.post("/api/panel/push/test")
def panel_push_test(request: Request, background_tasks: BackgroundTasks):
    require_auth(request)
    if not bool(getattr(config, "PUSH_ENABLED", True)):
        raise HTTPException(410, "Уведомления панели отключены")
    username=str(request.session.get("user") or "").strip()
    if not bool(getattr(config, "PUSH_TEST_ENABLED", True)):
        raise HTTPException(403, "Тестовые уведомления отключены")
    subscriptions = push_service.active_subscription_count(config.DB_PATH, username)
    if subscriptions <= 0:
        raise HTTPException(400, "Нет активной Push-подписки. Сначала включите Push для этого браузера.")
    background_tasks.add_task(
        push_service.notify_panel,
        config.DB_PATH,
        username,
        "FargoVPN",
        "Тестовое уведомление панели. Push/PWA работает.",
        public_path("/"),
        "fargovpn-panel-test",
        "high",
    )
    push_service._log(config.DB_PATH, username, "test", f"Тестовая Push-доставка поставлена в очередь; subscriptions={subscriptions}", "INFO")
    return JSONResponse({"ok": True, "queued": True, "subscriptions": subscriptions, "sent": 0, "failed": 0, "removed": 0}, status_code=202)

@app.get("/cabinet", response_class=HTMLResponse)
def cabinet_page(request: Request, access: str = ""):
    """Canonical personal cabinet entry point.

    Telegram sends a signed one-time-style access token in the query string.
    A valid token creates a short-lived signed session cookie; subsequent
    cabinet pages use that session and do not require the token again.
    """
    user = _cabinet_session_user(request, access)
    if not user:
        raise HTTPException(404, "Личный кабинет не найден или ссылка недействительна")
    if str(access or "").strip():
        return RedirectResponse(url=public_path("/cabinet"), status_code=303, headers={"Cache-Control":"no-store, no-cache, must-revalidate","Pragma":"no-cache"})
    username = billing.telegram_identity_label(
        int(user.get("tg_id") or 0),
        str(user.get("username") or ""),
        str(user.get("display_name") or ""),
        str(user.get("notes") or user.get("comment") or ""),
    )
    sub_id = str(user.get("sub_id") or "").strip()
    sub_url = ""
    if sub_id:
        try:
            sub_url = current_subscription_url_sync(
                sub_id,
                fallback_base_url=str(getattr(config, "SUB_BASE_URL", "")),
            ) or ""
        except Exception as error:
            # The personal cabinet must remain available even when 3x-ui is
            # temporarily slow/unreachable. The locally stored identity/session
            # is sufficient to render the page; the live subscription URL can be
            # refreshed on the next successful request.
            LOGGER.warning("Ссылка подписки 3x-ui временно недоступна для кабинета tg_id=%s: %s", int(user.get("tg_id") or 0), error)
    # Prefer a live 3x-ui snapshot for the fields shown to the user. If the
    # panel is temporarily unavailable, _cabinet_markup safely falls back to
    # values already stored in the local DB.
    try:
        snapshot = fetch_snapshot_sync(False)
        email = str(user.get("email") or "").strip().lower()
        uuid_value = str(user.get("uuid") or "").strip().lower()
        panel_user = (snapshot.get("by_email") or {}).get(email) if email else None
        if not panel_user and uuid_value:
            panel_user = (snapshot.get("by_uuid") or {}).get(uuid_value)
        if panel_user:
            user = {
                **user,
                **dict(panel_user),
                "tg_id": user.get("tg_id"),
                "username": user.get("username"),
                "display_name": user.get("display_name"),
            }
    except Exception as error:
        LOGGER.warning("Лайв-данные 3x-ui для кабинета недоступны: %s", error)
    try:
        body = _cabinet_markup(username, user, sub_url)
    except Exception as error:
        LOGGER.exception("Ошибка рендера личного кабинета tg_id=%s: %s", int(user.get("tg_id") or 0), error)
        # Fall back to a minimal cabinet instead of exposing a generic 500 page.
        body = (
            '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Личный кабинет</title></head><body style="font-family:system-ui,sans-serif;padding:32px">'
            f'<h1>👤 Личный кабинет</h1><p>Здравствуйте, {html.escape(username or str(user.get("tg_id") or "Пользователь"))}.</p>'
            '<p>Данные кабинета временно обновляются. Попробуйте обновить страницу через несколько секунд.</p>'
            '</body></html>'
        )
    return HTMLResponse(body, headers={"Cache-Control":"no-store, no-cache, must-revalidate","Pragma":"no-cache","Vary":"Cookie"})


@app.post("/api/cabinet/logout")
def cabinet_logout(request: Request):
    request.session.pop("cabinet_tg_id", None)
    request.session.pop("cabinet_login_at", None)
    return JSONResponse({"ok": True})


def _inline_script_json(value: str) -> str:
    # Escape HTML delimiters before placing a JSON string inside a script element.
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


@app.get("/open-whitelist/{platform}/{app}", response_class=HTMLResponse)
def open_whitelist_app(request: Request, platform: str, app: str, backup: int = 0):
    """Launch a public collection chosen from administrator-owned settings only."""
    if platform not in {"android", "ios", "windows"} or app not in {"happ", "incy"}:
        raise HTTPException(404, "Неизвестное устройство или приложение")
    if (app == "incy" and platform != "ios") or backup not in {0, 1}:
        raise HTTPException(404, "Недоступный вариант подключения")
    sub_url = whitelist_help.subscription_url(config, platform, app, backup=bool(backup))
    if not sub_url:
        raise HTTPException(404, "Ссылка подборки пока не задана администратором")
    native_url = f"{app}://add/{sub_url}"
    native_json = _inline_script_json(native_url)
    native_html = html.escape(native_url, quote=True)
    subscription_html = html.escape(sub_url, quote=True)
    app_label = "Happ" if app == "happ" else "Incy"
    download_url = whitelist_help.link(config, "WHITELIST_HAPP_URL" if app == "happ" else "WHITELIST_INCY_URL")
    download = (f'<p><a class="secondary" href="{html.escape(download_url, quote=True)}" '
                f'rel="noopener noreferrer">Установить {app_label}</a></p>') if download_url else ""
    body = (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        '<meta name="referrer" content="no-referrer">'
        f'<title>Добавить подборку в {app_label}</title>'
        '<style>body{font-family:system-ui,sans-serif;background:#10161a;color:#fff;min-height:100vh;display:grid;place-items:center;box-sizing:border-box;margin:0;padding:20px}'
        '.box{width:100%;max-width:520px;box-sizing:border-box;background:#111a2d;border:1px solid #263656;border-radius:20px;padding:24px}'
        'a{display:inline-block;padding:12px 16px;border-radius:9px;background:#88c7ff;color:#081e35;font-weight:600;text-decoration:none}'
        '.secondary{background:#202d3d;color:#dbe8f6}textarea{box-sizing:border-box;width:100%;min-height:100px;margin-top:10px;padding:10px;border-radius:10px;overflow-wrap:anywhere;background:#10161a;color:#fff;border:1px solid #52607a}p{line-height:1.5}</style>'
        '</head><body><main class="box">'
        f'<h1>Добавить подборку в {app_label}</h1>'
        '<p>Передаём ссылку в приложение. Если браузер спросит разрешение на открытие, подтвердите его. Затем сохраните подписку в приложении.</p>'
        '<p>Это бесплатные сторонние подборки igareck/vpn-configs-for-russia. Серверы не принадлежат FargoVPN; доступность зависит от оператора и региона.</p>'
        f'<a href="{native_html}">Добавить в {app_label}</a>'
        '<p>Если приложение не открылось, установите его и нажмите кнопку ещё раз. Можно скопировать ссылку ниже и добавить подписку по ссылке вручную:</p>'
        f'<textarea readonly aria-label="Ссылка подписки" onclick="this.select()">{subscription_html}</textarea>'
        + download +
        f'<script>const u={native_json};setTimeout(()=>{{location.replace(u)}},120);</script>'
        '</main></body></html>'
    )
    return HTMLResponse(body, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Referrer-Policy": "no-referrer",
    })


@app.get("/open-app/{app}", response_class=HTMLResponse)
def open_native_app(request: Request, app: str, exp: int = 0, tg_id: int = 0, sig: str = ""):
    """HTTPS launcher used by Telegram buttons to open HAPP/INCY natively."""
    app = str(app or "").strip().lower()
    if app not in {"happ", "incy"} or not cabinet_service.verify_app_launch(tg_id, app, exp, sig):
        raise HTTPException(404, "Ссылка запуска недействительна или истекла")
    user = cabinet_service.get_user(int(tg_id), config.DB_PATH)
    if not user:
        raise HTTPException(404, "Пользователь не найден")
    sub_id = str(user.get("sub_id") or "").strip()
    if not sub_id:
        raise HTTPException(404, "Подписка пользователя не найдена")
    sub_url = current_subscription_url_sync(
        sub_id,
        fallback_base_url=str(getattr(config, "SUB_BASE_URL", "")),
    )
    if not sub_url:
        raise HTTPException(404, "Ссылка подписки временно недоступна")
    native_url = f"happ://add/{sub_url}" if app == "happ" else f"incy://add/{sub_url}"
    native_json = _inline_script_json(native_url)
    native_html = html.escape(native_url, quote=True)
    app_label = "HAPP" if app == "happ" else "INCY"
    icon = "⚡" if app == "happ" else "🟢"
    body = (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        f'<meta http-equiv="refresh" content="2;url={native_html}"><title>Открытие {app_label}</title>'
        '<style>body{font-family:system-ui,sans-serif;background:#10161a;color:#fff;min-height:100vh;display:grid;place-items:center;box-sizing:border-box;margin:0;padding:24px}'
        '.box{max-width:480px;text-align:center;background:#111a2d;border:1px solid #263656;border-radius:20px;padding:28px}'
        'a{display:inline-block;margin-top:16px;padding:12px 18px;border-radius:9px;background:#88c7ff;color:#081e35;font-weight:600;text-decoration:none}</style>'
        '</head><body><div class="box">'
        f'<div style="font-size:42px">{icon}</div><h1>Открываем {app_label}</h1>'
        '<p>Передаём вашу подписку в приложение автоматически…</p>'
        f'<a href="{native_html}">Открыть {app_label} вручную</a>'
        f'<script>const u={native_json};setTimeout(()=>{{location.replace(u)}},120);</script>'
        '</div></body></html>'
    )
    return HTMLResponse(
        body,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Referrer-Policy": "no-referrer"},
    )

@app.get("/cabinet/connection", response_class=HTMLResponse)
def cabinet_connection_page(request: Request, access: str = ""):
    """Show only client-app launch options; never expose 3x-ui inbounds here.

    Accept the same signed access token as /cabinet so every cabinet link is
    independently usable even before a session cookie has been established.
    """
    user = _cabinet_session_user(request, access)
    if not user:
        return RedirectResponse(
            url=public_path(str(getattr(config, "CABINET_PATH", "/cabinet") or "/cabinet")),
            status_code=303,
        )
    if str(access or "").strip():
        return RedirectResponse(url=public_path("/cabinet/connection"), status_code=303)
    sub_id = str(user.get("sub_id") or "").strip()
    sub_url = ""
    if sub_id:
        try:
            sub_url = current_subscription_url_sync(
                sub_id,
                fallback_base_url=str(getattr(config, "SUB_BASE_URL", "")),
            ) or ""
        except Exception as error:
            LOGGER.warning("Ссылка подписки 3x-ui временно недоступна на странице подключения tg_id=%s: %s", int(user.get("tg_id") or 0), error)
    path = html.escape(
        public_path(str(getattr(config, "CABINET_PATH", "/cabinet") or "/cabinet")),
        quote=True,
    )
    version = html.escape(update_manager.current_version())
    cabinet_css = html.escape(public_path("/static/panel.css"), quote=True)
    cabinet_mobile_css = html.escape(public_path("/static/console-mobile.css"), quote=True)
    cabinet_grid_css = html.escape(public_path("/static/console-grid.css"), quote=True)
    if not sub_url:
        return HTMLResponse(
            f"""<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\"><link rel=\"stylesheet\" href=\"{cabinet_css}?v={version}\"><link rel=\"stylesheet\" href=\"{cabinet_grid_css}?v={version}\"><link rel=\"stylesheet\" href=\"{cabinet_mobile_css}?v={version}\"><title>Подключение</title></head><body class=\"cabinet-page\"><div class=\"cabinet-shell\"><header class=\"cabinet-head\"><div><div class=\"cabinet-brand\">{_brand_mark()}{html.escape(str(config.SERVICE_NAME))}</div><div class=\"cabinet-subtitle\">Как подключиться</div></div><a class=\"button secondary small\" href=\"{path}\">← Кабинет</a></header><main class=\"cabinet-main\"><section class=\"card cabinet-card\"><h1>Подключение пока недоступно</h1><p class=\"muted\">Для вашей подписки сейчас не удалось получить ссылку подключения. Вернитесь в кабинет или обратитесь в поддержку.</p><a class=\"button\" href=\"{path}#support\">💬 Поддержка</a></section></main></div></body></html>""",
            status_code=503,
        )

    # Keep the real subscription URL out of visible page text. The deep-link
    # contains it only as the target of the app-launch button.
    happ_url = html.escape(f"happ://add/{sub_url}", quote=True)
    incy_url = html.escape(f"incy://add/{sub_url}", quote=True)
    return HTMLResponse(
        f"""<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\"><meta name=\"theme-color\" content=\"#10161a\"><link rel=\"stylesheet\" href=\"{cabinet_css}?v={version}\"><link rel=\"stylesheet\" href=\"{cabinet_grid_css}?v={version}\"><link rel=\"stylesheet\" href=\"{cabinet_mobile_css}?v={version}\"><title>Как подключиться</title></head><body class=\"cabinet-page\"><div class=\"cabinet-shell\"><header class=\"cabinet-head\"><div><div class=\"cabinet-brand\">{_brand_mark()}{html.escape(str(config.SERVICE_NAME))}</div><div class=\"cabinet-subtitle\">Как подключиться</div></div><a class=\"button secondary small\" href=\"{path}\">← Кабинет</a></header><main class=\"cabinet-main\"><section class=\"cabinet-welcome\"><div><div class=\"cabinet-eyebrow\">Быстрое подключение</div><h1>Выберите устройство</h1><p>Мы не показываем серверы, порты и настройки 3x-ui. Нажмите кнопку приложения — оно откроется и получит вашу подписку автоматически.</p></div><span class=\"badge good\">Подписка готова</span></section><section class=\"cabinet-platform-grid cabinet-app-grid\"><div class=\"card cabinet-card cabinet-app-card\" data-os=\"android\"><div class=\"cabinet-app-icon\"><svg viewBox=\"0 0 24 24\" aria-hidden=\"true\"><rect x=\"6\" y=\"2\" width=\"12\" height=\"20\" rx=\"3\"/><path d=\"M11 18h2\"/></svg></div><h2>Android</h2><p class=\"muted\">Рекомендуем HAPP. Также можно открыть подписку в INCY.</p><div class=\"cabinet-app-actions\"><a class=\"button app-deeplink recommended\" href=\"{happ_url}\" data-app=\"happ\">Открыть в HAPP</a><a class=\"button secondary app-deeplink\" href=\"{incy_url}\" data-app=\"incy\">Открыть в INCY</a></div></div><div class=\"card cabinet-card cabinet-app-card\" data-os=\"ios\"><div class=\"cabinet-app-icon\"><svg viewBox=\"0 0 24 24\" aria-hidden=\"true\"><rect x=\"4\" y=\"2\" width=\"16\" height=\"20\" rx=\"3\"/><path d=\"M10 5h4M10 19h4\"/></svg></div><h2>iPhone / iPad</h2><p class=\"muted\">Рекомендуем INCY. HAPP тоже поддерживает импорт подписки.</p><div class=\"cabinet-app-actions\"><a class=\"button app-deeplink recommended\" href=\"{incy_url}\" data-app=\"incy\">Открыть в INCY</a><a class=\"button secondary app-deeplink\" href=\"{happ_url}\" data-app=\"happ\">Открыть в HAPP</a></div></div><div class=\"card cabinet-card cabinet-app-card\" data-os=\"windows\"><div class=\"cabinet-app-icon\"><svg viewBox=\"0 0 24 24\" aria-hidden=\"true\"><rect x=\"2\" y=\"3\" width=\"20\" height=\"14\" rx=\"2\"/><path d=\"M12 17v4M8 21h8\"/></svg></div><h2>Windows</h2><p class=\"muted\">Откройте подписку прямо в установленном VPN-клиенте.</p><div class=\"cabinet-app-actions\"><a class=\"button app-deeplink recommended\" href=\"{happ_url}\" data-app=\"happ\">Открыть в HAPP</a><a class=\"button secondary app-deeplink\" href=\"{incy_url}\" data-app=\"incy\">Открыть в INCY</a></div></div></section><section class=\"card cabinet-card\"><h2>Не открылось?</h2><p class=\"muted\">Если приложение не запустилось, это обычно означает, что HAPP или INCY не установлено либо браузер заблокировал переход. В таком случае можно скопировать ссылку подписки.</p><button id=\"cabinet-copy-sub\" class=\"button secondary\" type=\"button\">📋 Скопировать ссылку подписки</button><div id=\"cabinet-copy-result\" class=\"muted cabinet-result\" aria-live=\"polite\"></div></section></main></div><script>(function(){{const ua=navigator.userAgent||'',cards=[...document.querySelectorAll('.cabinet-app-card')];const os=/iPhone|iPad|iPod/i.test(ua)?'ios':(/Android/i.test(ua)?'android':(/Windows/i.test(ua)?'windows':''));cards.forEach(card=>{{if(os&&card.dataset.os===os)card.classList.add('detected')}});const copy=document.getElementById('cabinet-copy-sub'),out=document.getElementById('cabinet-copy-result'),sub={_inline_script_json(sub_url)};copy?.addEventListener('click',async()=>{{try{{await navigator.clipboard.writeText(sub);out.textContent='✅ Ссылка скопирована'}}catch(e){{out.textContent='❌ Не удалось скопировать ссылку'}}}});document.querySelectorAll('.app-deeplink').forEach(link=>link.addEventListener('click',()=>{{setTimeout(()=>{{if(document.visibilityState==='visible')out.textContent='Если приложение не открылось, установите выбранный клиент или используйте кнопку копирования ниже.'}},1200)}}))}})();</script></body></html>"""
    )

@app.get("/messages", response_class=HTMLResponse)
def messages_page(
    request: Request,
    tg_id: int = 0,
    direction: str = "all",
    message_kind: str = "all",
    q: str = "",
    page_no: int = 1,
    per_page: int = 50,
):
    require_auth(request)
    direction = direction if direction in {"all", "in", "out", "system"} else "all"
    message_kind = message_kind if message_kind in {"all", "message", "service"} else "all"
    selected = int(tg_id or 0)
    page_no = max(1, int(page_no or 1))
    per_page = max(10, min(int(per_page or 50), 100))
    q = str(q or "").strip()[:160]
    participants = user_events.conversation_users(db_path=config.DB_PATH)
    # The plain /messages entry point should open a usable composer rather than
    # hiding it until the administrator clicks a dialog. conversation_users is
    # already ordered by newest journal event, so the first row is the latest chat.
    if selected <= 0 and participants:
        selected = int(participants[0].get("tg_id") or 0)
    total_events = user_events.count_events(
        tg_id=selected if selected > 0 else None,
        direction=direction,
        message_kind=message_kind,
        query_text=q,
        db_path=config.DB_PATH,
    )
    total_pages = max(1, (total_events + per_page - 1) // per_page)
    if page_no > total_pages:
        page_no = total_pages
    offset = (page_no - 1) * per_page
    events = user_events.all_events(
        limit=per_page,
        offset=offset,
        tg_id=selected if selected > 0 else None,
        direction=direction,
        message_kind=message_kind,
        query_text=q,
        db_path=config.DB_PATH,
    )
    selected_user = next(
        (x for x in participants if int(x["tg_id"]) == selected),
        None,
    )
    selected_name = (
        _panel_user_label(
            selected,
            selected_user.get("username"),
            selected_user.get("display_name"),
            selected_user.get("notes"),
        )
        if selected_user else (f"ID {selected}" if selected else "Все сообщения")
    )
    global_last_id = max((int(item.get("last_event_id") or 0) for item in participants), default=0)
    # Seed the selected chat's own cursor from that dialog, not the global journal.
    # This remains reliable even when unrelated/system events advance the global cursor.
    selected_chat_last_id = (
        int(selected_user.get("last_event_id") or 0)
        if selected_user
        else max((int(event.get("id") or 0) for event in events), default=0)
    )

    if selected > 0 and page_no == 1 and direction == "all" and message_kind == "all" and not q:
        try:
            latest_incoming = max((int(event["id"]) for event in events if event.get("direction") == "in"), default=0)
            if latest_incoming:
                user_events.mark_messages_read(
                    selected,
                    through_event_id=latest_incoming,
                    db_path=config.DB_PATH,
                )
        except Exception as error:
            LOGGER.warning("Не удалось подтвердить прочитанные сообщения %s: %s", selected, error)

    unread_snapshot = user_events.unread_messages_summary(db_path=config.DB_PATH)
    unread_map = {int(item["tg_id"]): item for item in (unread_snapshot.get("items") or [])}

    def messages_url(next_page: int = 1, **changes: Any) -> str:
        params = {
            "tg_id": selected,
            "direction": direction,
            "message_kind": message_kind,
            "q": q,
            "page_no": next_page,
            "per_page": per_page,
        }
        params.update(changes)
        return "/messages?" + urlencode(params)

    user_rows = []
    for item in participants:
        tid = int(item["tg_id"])
        active = "active" if tid == selected else ""
        unread_count = max(0, int((unread_map.get(tid) or {}).get("count") or 0))
        badge = f'<span class="message-unread-badge">{unread_count}</span>' if unread_count else ""
        user_label = _panel_user_label(
            tid, item.get("username"), item.get("display_name"), item.get("notes")
        )
        telegram_link = _telegram_profile_link(
            tid, "Telegram ↗", "message-user-telegram", username=item.get("username"),
            verified_id=int(item.get("incoming_events") or 0) > 0,
        )
        user_rows.append(
            '<div class="message-user-row %s%s" data-tg-id="%s" data-last-event-id="%s">'
            '<a class="message-user-open" href="%s"><span class="message-user-main"><strong>%s</strong><span>#%s</span></span></a>'
            '%s%s<small>%s входящих · %s исходящих</small></div>'
            % (
                active,
                " has-unread" if unread_count else "",
                tid,
                int(item.get("last_event_id") or 0),
                messages_url(1, tg_id=tid),
                html.escape(user_label),
                tid,
                telegram_link,
                badge,
                item["incoming_events"],
                item["outgoing_events"],
            )
        )

    event_rows = []
    for event in reversed(events):
        tid = int(event.get("tg_id") or 0)
        css = str(event.get("direction") or "system")
        kind_css = str(event.get("message_kind") or "message")
        label = {"in": "← Входящее", "out": "→ Исходящее", "system": "• Система"}.get(css, css)
        status = str(event.get("delivery_status") or "unknown")
        status_label = {
            "delivered": "доставлено",
            "failed": "ошибка доставки",
            "received": "получено",
            "unknown": "статус неизвестен",
        }.get(status, status)
        text = html.escape(str(event.get("text") or "").strip())
        user_label_text = _panel_user_label(
            tid, event.get("display_username"), event.get("display_name"), event.get("notes")
        )
        user_label = _panel_user_link(tid, user_label_text, "telegram-inline-link", username=event.get("display_username"))
        at = html.escape(fmt_event_timestamp(event.get("created_at")))
        error_note = html.escape(str(event.get("delivery_error") or ""))
        status_class = "failed" if status == "failed" else ""
        status_html = f'<span class="message-status {status_class}">{html.escape(status_label)}</span>'
        if error_note and status == "failed":
            status_html += f' <span class="muted">{error_note[:240]}</span>'
        failed_class = "failed" if status == "failed" else ""
        kind_label = "служебное" if kind_css == "service" else "сообщение"
        event_rows.append(
            f'<div class="chat-message {css} {kind_css} {failed_class}" data-event-id="{int(event.get("id") or 0)}"><div class="muted">{label} · {kind_label} · {user_label} · {at} · #{int(event.get("id") or 0)} · {status_html}</div>{_event_media_html(event_for_web(event, tid))}<div class="chat-message-text">{text}</div></div>'
        )

    direction_filters = []
    for key, label in (("all", "Все направления"), ("in", "Входящие"), ("out", "Исходящие"), ("system", "Система")):
        cls = "" if direction == key else "secondary"
        direction_filters.append(
            f'<a class="button small {cls}" href="{messages_url(1, direction=key)}">{label}</a>'
        )
    type_filters = []
    for key, label in (("all", "Все типы"), ("message", "Обычные"), ("service", "Служебные")):
        cls = "" if message_kind == key else "secondary"
        type_filters.append(
            f'<a class="button small {cls}" href="{messages_url(1, message_kind=key)}">{label}</a>'
        )
    pagination = []
    if page_no > 1:
        pagination.append(f'<a class="button secondary small" href="{messages_url(page_no - 1)}">← Новее</a>')
    if page_no < total_pages:
        pagination.append(f'<a class="button secondary small" href="{messages_url(page_no + 1)}">Старее →</a>')
    card_link = f'<a class="button secondary small" href="/users/id/{selected}">Карточка пользователя</a>' if selected else ""
    selected_telegram_link = (
        _telegram_profile_link(
            selected, "Открыть Telegram ↗", "button secondary small",
            username=(selected_user.get("username") if selected_user else None),
            verified_id=any(int(item.get("tg_id") or 0) == selected and int(item.get("incoming_events") or 0) > 0 for item in participants),
        )
        if selected > 0 else ""
    )
    range_start = 0 if total_events == 0 else offset + 1
    range_end = min(total_events, offset + len(events))
    media_limit = max(1, int(getattr(config, "CHAT_MEDIA_MAX_MB", 100)))
    compose = ""
    if selected > 0:
        compose = f'''<form id="messages-compose-form" data-no-navigation="1" data-ajax-form="1" class="chat-compose messages-compose" method="post" action="/users/{selected}/message" enctype="multipart/form-data"><div class="chat-compose-main"><textarea id="messages-compose-text" name="message" maxlength="4096" rows="3" placeholder="Напишите сообщение…"></textarea><label class="chat-attachment"><span>＋ Фото или видео</span><input name="media" type="file" accept="image/*,video/*"><small>До {media_limit} МБ; подпись к медиа — до 1024 символов.</small></label><div id="messages-compose-status" class="notice" role="status" aria-live="polite" hidden></div><button id="messages-compose-retry" class="button secondary small" type="button" hidden>Повторить отправку</button></div><button id="messages-compose-send" type="submit">Отправить</button></form>'''
    body = f'''<header class="page-header"><div><h1>Сообщения</h1><div class="subtitle">Входящие, исходящие и служебные события · {range_start}–{range_end} из {total_events}</div></div><div class="actions">{" ".join(direction_filters)} {" ".join(type_filters)} {card_link}</div></header>
<div class="card messages-toolbar"><form method="get" action="/messages" autocomplete="off"><input type="hidden" name="tg_id" value="{selected}"><input type="hidden" name="direction" value="{html.escape(direction)}"><input type="hidden" name="message_kind" value="{html.escape(message_kind)}"><label>Поиск <input type="search" name="q" value="{html.escape(q)}" placeholder="Текст, @username или Telegram ID" inputmode="search" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" aria-autocomplete="none" enterkeyhint="search" data-1p-ignore="true" data-lpignore="true" data-bwignore="true" data-form-type="other"></label><label>На странице <select name="per_page"><option value="25" {"selected" if per_page == 25 else ""}>25</option><option value="50" {"selected" if per_page == 50 else ""}>50</option><option value="100" {"selected" if per_page == 100 else ""}>100</option></select></label><button class="button small" type="submit">Искать</button></form></div>
<div class="messages-layout messages-layout-modern" data-message-live-feed="1"><section class="card messages-users"><div class="compact-panel-head"><div><strong>Диалоги</strong><span class="muted">Нажмите пользователя для открытия чата</span></div><span class="badge" data-message-dialog-count>{len(participants)}</span></div><p data-dialog-sync role="status" class="muted" hidden></p><label class="messages-search"><span>⌕</span><input id="messages-dialog-filter" type="search" inputmode="search" placeholder="Фильтр списка пользователей" aria-label="Поиск по диалогам" data-message-search autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" aria-autocomplete="none" enterkeyhint="search" data-1p-ignore="true" data-lpignore="true" data-bwignore="true" data-form-type="other" data-purpose="dialog-search"></label><div class="messages-users-list" data-message-list>{"".join(user_rows) or '<p class="muted">Сообщений ещё нет.</p>'}</div></section>
<section class="card messages-history"><div class="chat-head"><div><strong>{html.escape(selected_name)}</strong><span class="muted">{len(events)} событий на странице</span></div><div class="actions">{selected_telegram_link}{card_link}</div></div><p data-chat-sync role="status" class="muted" hidden></p><div class="chat-window" data-message-chat data-page="{page_no}" data-search="{html.escape(q, quote=True)}" data-selected-tg-id="{selected}" data-overlap-window="{per_page}">{"".join(event_rows) or '<div class="muted message-empty-state">Для выбранной выборки сообщений нет.</div>'}</div>{compose}<div class="messages-pagination"><a data-new-chat-events hidden href="{html.escape(messages_url(1), quote=True)}">Новые события · открыть первую страницу</a><span class="muted">Страница {page_no} из {total_pages}</span>{" ".join(pagination)}</div></section></div>'''
    messages_path_js = json.dumps(public_path("/messages"))
    messages_feed_path_js = json.dumps(public_path("/api/panel/messages/feed"))
    messages_chat_feed_path_js = json.dumps(public_path("/api/panel/messages/chat-feed"))
    messages_user_events_path_js = json.dumps(public_path(f"/api/users/{selected}/events")) if selected > 0 else "null"
    scripts = f'''<script>(function(){{
const list=document.querySelector('[data-message-list]');
const search=document.querySelector('[data-message-search]');
const chat=document.querySelector('[data-message-chat]');
const compose=document.getElementById('messages-compose-form');
const composeText=document.getElementById('messages-compose-text');
const composeSend=document.getElementById('messages-compose-send');
const composeStatus=document.getElementById('messages-compose-status');
const composeRetry=document.getElementById('messages-compose-retry');
const messagesPath=__MESSAGES_PATH__;
const userCardPath=__USER_CARD_PATH__;
let lastFailedPayload=null;
function syncNotice(selector, text=''){{
  const node=document.querySelector(selector);
  if(node&&node.textContent!==text){{node.textContent=text;node.hidden=!text;}}
}}
const currentPage=Number(chat?.dataset.page)||1;
const queryText=chat?.dataset.search||'';
const regexPunctuation='.^$*+?()[]{{}}|'+String.fromCharCode(92);
const queryTokens=Array.from(queryText.toLowerCase(), char => char==='%' ? '.*' : char==='_' ? '.' : regexPunctuation.includes(char) ? String.fromCharCode(92)+char : char);
const queryPattern=queryText?new RegExp(queryTokens.join(''),'su'):null;
const firstRendered=chat?.querySelector('[data-event-id]');
const historyFloor=chat?.querySelectorAll('[data-event-id]').length>=Number(chat?.dataset.overlapWindow||50)?Number(firstRendered?.dataset.eventId||0):0;
let readThrough=0,readBusy=false;
const selected=Number({selected})||0;
const activeDirection='{direction}';
const activeKind='{message_kind}';
let globalAfterId=Number({global_last_id})||0;
let selectedAfterId=Number({selected_chat_last_id})||0;
let stopped=false,dialogTimer=0,chatTimer=0,filterTimer=0,dialogBusy=false,chatBusy=false;
const DIALOG_POLL_MS=5000, CHAT_POLL_MS=1800, POLL_TIMEOUT_MS=6500;
const CHAT_OVERLAP=Math.max(1,Math.min(100,Number(chat?.dataset.overlapWindow)||50));
function applySearch(){{if(!list)return;const q=(search?.value||'').trim().toLocaleLowerCase();list.querySelectorAll('.message-user-row').forEach(row=>{{row.hidden=!!q&&!row.textContent.toLocaleLowerCase().includes(q);}});}}
function unreadMap(items){{return new Map((Array.isArray(items)?items:[]).map(item=>[Number(item.tg_id)||0,Math.max(0,Number(item.count)||0)]));}}
function updateUnread(snapshot){{const total=Math.max(0,Number(snapshot?.total)||0);document.querySelectorAll('[data-unread-total]').forEach(node=>{{node.textContent=total?String(total):'';node.hidden=!total;}});const map=unreadMap(snapshot?.items);window.__fargovpnUnreadMap=map;if(!list)return;list.querySelectorAll('.message-user-row').forEach(row=>{{const tid=Number(row.dataset.tgId)||0;const n=map.get(tid)||0;let badge=row.querySelector('.message-unread-badge');if(n){{if(!badge){{badge=document.createElement('span');badge.className='message-unread-badge';row.insertBefore(badge,row.querySelector('small'));}}badge.textContent=String(n);row.classList.add('has-unread');}}else{{badge?.remove();row.classList.remove('has-unread');}}}});}}
function upsertDialog(item){{if(!list||!item||!Number.isSafeInteger(Number(item.tg_id))||!(Number(item.tg_id)>0))return;const tid=Number(item.tg_id);let row=list.querySelector('.message-user-row[data-tg-id="'+tid+'"]');const active=tid===selected;const unread=(window.__fargovpnUnreadMap?.get(tid))||0;const username=String(item.username||'').trim().replace(/^@/,'');const realUsername=/^[A-Za-z0-9_]{{1,100}}$/.test(username)&&!/^[0-9]+$/.test(username)&&username.toLowerCase()!=='none'&&username.toLowerCase()!=='null'&&username.toLowerCase()!=='undefined'&&username.toLowerCase()!=='id'&&!/^id_?[0-9]+$/i.test(username);const comment=String(item.notes||item.comment||'').replace(/[\\x00-\\x1f\\x7f]/g,' ').trim();const label=String(item.display_label||'').trim()||(realUsername?'@'+username:(comment||('ID '+tid)));if(!row){{row=document.createElement('div');row.className='message-user-row'+(active?' active':'');row.dataset.tgId=String(tid);row.innerHTML='<a class="message-user-open" href="'+messagesPath+'?tg_id='+encodeURIComponent(tid)+'"><span class="message-user-main"><strong></strong><span>#'+tid+'</span></span></a><a class="message-user-telegram" title="Открыть этого пользователя в Telegram">Telegram ↗</a><small></small>';const empty=list.querySelector('.empty-state');if(empty)empty.remove();const emptyText=list.querySelector(':scope > .muted');if(emptyText)emptyText.remove();list.prepend(row);}}const eventId=Number(item.last_event_id)||0;
if(eventId>0&&eventId!==Number(row.dataset.lastEventId)){{row.dataset.lastEventId=String(eventId);const next=Array.from(list.querySelectorAll('.message-user-row')).find(other=>other!==row&&Number(other.dataset.lastEventId||0)<eventId);if(row.nextElementSibling!==(next||null))list.insertBefore(row,next||null);}}
const openLink=row.querySelector('.message-user-open');if(openLink){{const url=new URL(messagesPath,document.baseURI);url.search=new URLSearchParams(location.search).toString();url.searchParams.set('tg_id',String(tid));url.searchParams.set('page_no','1');openLink.href=url.href;}}const telegramLink=row.querySelector('.message-user-telegram');if(telegramLink){{if(realUsername){{telegramLink.href='https://t.me/'+encodeURIComponent(username);telegramLink.target='_blank';telegramLink.rel='noopener noreferrer';telegramLink.removeAttribute('aria-disabled');}}else if(Number(item.incoming_events)>0){{telegramLink.href='tg://user?id='+encodeURIComponent(tid);telegramLink.removeAttribute('target');telegramLink.removeAttribute('rel');telegramLink.removeAttribute('aria-disabled');telegramLink.title='Открыть профиль Telegram';}}else{{telegramLink.removeAttribute('href');telegramLink.removeAttribute('target');telegramLink.removeAttribute('rel');telegramLink.setAttribute('aria-disabled','true');telegramLink.title='Нет подтверждённой Telegram личности';}}}}const strong=row.querySelector('strong');if(strong)strong.textContent=label;const small=row.querySelector('small');if(small)small.textContent=String(item.incoming_events||0)+' входящих · '+String(item.outgoing_events||0)+' исходящих';row.title=String(item.last_event_at||'');if(unread){{let badge=row.querySelector('.message-unread-badge');if(!badge){{badge=document.createElement('span');badge.className='message-unread-badge';row.insertBefore(badge,row.querySelector('small'));}}badge.textContent=String(unread);row.classList.add('has-unread');}}const countNode=document.querySelector('[data-message-dialog-count]');if(countNode)countNode.textContent=String(list.querySelectorAll('.message-user-row').length);applySearch();}}
function eventNode(item){{if(!item||!item.id)return null;const id=Number(item.id);if(chat&&chat.querySelector('[data-event-id="'+id+'"]'))return null;const box=document.createElement('div');box.className='chat-message '+(item.direction||'system')+' '+(item.message_kind||'message')+(item.success===false?' failed':'');box.dataset.eventId=String(id);const muted=document.createElement('div');muted.className='muted';const direction={{in:'← Входящее',out:'→ Исходящее',system:'• Система'}}[item.direction]||item.direction||'• Система';const kind=item.message_kind==='service'?'служебное':'сообщение';const status={{delivered:'доставлено',failed:'ошибка доставки',received:'получено',unknown:'статус неизвестен'}}[item.delivery_status]||item.delivery_status||'статус неизвестен';muted.append(document.createTextNode(direction+' · '+kind+' · '));const whoId=Number(item.tg_id??selected);const whoLabel=String(item.display_label||item.display_username||('ID '+whoId));if(Number.isSafeInteger(whoId)&&whoId!==0){{const who=document.createElement('a');who.className='telegram-inline-link';who.href=userCardPath+encodeURIComponent(whoId);who.textContent=whoLabel;who.title='Открыть карточку пользователя';muted.appendChild(who);}}else muted.appendChild(document.createTextNode(whoLabel));muted.appendChild(document.createTextNode(' · '+String(item.created_at||'')+' · #'+id+' · '+status));const media=item.metadata&&item.metadata.media;if(media&&media.url&&media.kind==='photo'){{const link=document.createElement('a');link.className='chat-media-link';link.href=media.url;link.target='_blank';link.rel='noopener';const image=document.createElement('img');image.className='chat-media-image';image.src=media.url;image.alt=media.file_name||'Фотография';image.loading='lazy';link.appendChild(image);box.appendChild(link);}}else if(media&&media.url&&media.kind==='video'){{const video=document.createElement('video');video.className='chat-media-video';video.controls=true;video.preload='metadata';video.playsInline=true;video.src=media.url;box.appendChild(video);}}const text=document.createElement('div');text.className='chat-message-text';text.textContent=String(item.text||item.event_type||'Событие');box.append(muted,text);return box;}}
function appendSelected(items){{if(!chat)return;const atBottom=(chat.scrollHeight-chat.scrollTop-chat.clientHeight)<64;const chatTop=chat.getBoundingClientRect().top+chat.clientTop;const anchor=!atBottom?Array.from(chat.children).find(node=>node.getBoundingClientRect().bottom>chatTop):null;const anchorTop=anchor?anchor.getBoundingClientRect().top:0;for(const item of (items||[])){{if(Number(item.tg_id)!==selected||Number(item.id)<historyFloor)continue;if(currentPage!==1){{if(Number(item.id)>selectedAfterId)document.querySelector('[data-new-chat-events]')?.removeAttribute('hidden');continue;}}if(queryPattern&&![item.text,item.display_username,String(selected)].some(field=>queryPattern.test(String(field||'').toLowerCase())))continue;if(activeDirection!=='all'&&String(item.direction||'system')!==activeDirection)continue;if(activeKind!=='all'&&String(item.message_kind||'message')!==activeKind)continue;const node=eventNode(item);if(!node)continue;chat.querySelector('.message-empty-state')?.remove();const before=Array.from(chat.children).find(current=>Number(current.dataset.eventId||0)>Number(item.id));chat.insertBefore(node,before||null);if(atBottom)chat.scrollTop=chat.scrollHeight;else if(anchor&&anchor.isConnected)chat.scrollTop+=anchor.getBoundingClientRect().top-anchorTop;}}}}
function trimLatestPage(){{
  if(!chat||currentPage!==1||chat.scrollHeight-chat.scrollTop-chat.clientHeight>=64)return;
  const rows=chat.querySelectorAll('[data-event-id]');
  const limit=Number(chat.dataset.overlapWindow)||50;
  for(let i=0;i<rows.length-limit;i++)rows[i].remove();
}}
async function markChatRead(){{
  trimLatestPage();
  if(document.hidden||readBusy||!chat||!selected||currentPage!==1||queryText||activeDirection!=='all'||activeKind!=='all'||chat.scrollHeight-chat.scrollTop-chat.clientHeight>=64)return;
  const last=chat.querySelector('.chat-message.in:last-of-type')||Array.from(chat.querySelectorAll('.chat-message.in')).pop();
  const id=Number(last?.dataset.eventId)||0;if(id<=readThrough)return;
  const url=new URL(__MESSAGES_USER_EVENTS_PATH__,document.baseURI);url.pathname=url.pathname.replace(/events$/,'read');url.searchParams.set('through_event_id',String(id));readBusy=true;
  try{{const result=await fetch(url,{{method:'POST',credentials:'same-origin',headers:{{Accept:'application/json'}},signal:AbortSignal.timeout(6000)}});if(result.ok&&(await result.json()).ok)readThrough=id;}}catch(_error){{}}finally{{readBusy=false;}}
}}
chat?.addEventListener('scroll',markChatRead,{{passive:true}});
function setStatus(message,kind='bad'){{if(!composeStatus)return;composeStatus.hidden=!message;composeStatus.textContent=message||'';composeStatus.className='notice '+(kind==='good'?'good':'bad');if(composeRetry)composeRetry.hidden=!lastFailedPayload;}}
async function requestJson(url,timeoutMs=POLL_TIMEOUT_MS){{const controller=new AbortController();const timeoutId=window.setTimeout(()=>controller.abort(),timeoutMs);try{{const response=await fetch(url,{{credentials:'same-origin',cache:'no-store',headers:{{Accept:'application/json','X-Requested-With':'XMLHttpRequest'}},signal:controller.signal}});if(!response.ok)throw new Error('HTTP '+response.status);return await response.json();}}finally{{window.clearTimeout(timeoutId);}}}}
async function doSend(payload){{if(!compose)return;composeSend.disabled=true;if(composeRetry)composeRetry.hidden=true;setStatus('Отправка…','good');try{{let result;if(window.apiFetch){{result=await window.apiFetch(compose.action,{{method:'POST',body:payload,credentials:'same-origin',headers:{{Accept:'application/json'}},timeout:30000}});}}else{{const response=await fetch(compose.action,{{method:'POST',body:payload,credentials:'same-origin',headers:{{Accept:'application/json','X-Requested-With':'XMLHttpRequest'}}}});let data={{}};try{{data=await response.json();}}catch(_){{}}result={{response,data}};}}const response=result?.response;const data=result?.data||{{}};if(!response||!response.ok)throw new Error(data.detail||data.error||('HTTP '+(response?.status||0)));if(data.ok!==true)throw new Error(data.detail||data.error||'Сервер не подтвердил отправку. Проверьте историю перед повтором.');if(data.event){{appendSelected([data.event]);}}lastFailedPayload=null;setStatus('Сообщение отправлено','good');if(composeText?.value===String(payload.get('message')||'')&&compose.querySelector('input[type=file]')?.files?.[0]===(payload.get('media')?.name?payload.get('media'):undefined))compose.reset();composeText?.focus();clearTimeout(chatTimer);chatTimer=setTimeout(pollSelectedChat,50);return true;}}catch(error){{lastFailedPayload=payload;setStatus(error?.message||'Не удалось отправить сообщение');composeText?.focus();return false;}}finally{{composeSend.disabled=false;}}}}
function scheduleDialogPoll(delay=DIALOG_POLL_MS){{if(!stopped){{clearTimeout(dialogTimer);dialogTimer=setTimeout(pollDialogFeed,delay);}}}}
function scheduleChatPoll(delay=CHAT_POLL_MS){{if(!stopped&&selected>0&&chat){{clearTimeout(chatTimer);chatTimer=setTimeout(pollSelectedChat,delay);}}}}
async function pollDialogFeed(){{if(stopped)return;if(document.hidden){{scheduleDialogPoll(15000);return;}}if(dialogBusy){{scheduleDialogPoll(500);return;}}dialogBusy=true;let nextDelay=DIALOG_POLL_MS;try{{const url=new URL(__MESSAGES_FEED_PATH__,document.baseURI);url.searchParams.set('after_id',String(globalAfterId));url.searchParams.set('_poll_ts',String(Date.now()));const data=await requestJson(url.toString(),POLL_TIMEOUT_MS);if(!Array.isArray(data.dialogs)||!Array.isArray(data.unread?.items))throw new Error('Неверный формат списка диалогов');updateUnread(data.unread);for(const item of data.dialogs)upsertDialog(item);globalAfterId=Math.max(globalAfterId,Number(data.next_after_id)||globalAfterId);syncNotice('[data-dialog-sync]');if(data.has_more)nextDelay=50;}}catch(error){{syncNotice('[data-dialog-sync]','Список диалогов временно не обновляется. Повторяем подключение…');console.debug('[FargoVPN] messages dialog feed',error);}}finally{{dialogBusy=false;scheduleDialogPoll(nextDelay);}}}}
async function pollSelectedChat(){{if(stopped||!selected||!chat)return;if(document.hidden){{scheduleChatPoll(10000);return;}}if(chatBusy){{scheduleChatPoll(500);return;}}chatBusy=true;let nextDelay=CHAT_POLL_MS;try{{let data;const chatUrl=new URL(__MESSAGES_CHAT_FEED_PATH__,document.baseURI);chatUrl.searchParams.set('tg_id',String(selected));chatUrl.searchParams.set('after_id',String(selectedAfterId));chatUrl.searchParams.set('overlap',String(CHAT_OVERLAP));chatUrl.searchParams.set('_poll_ts',String(Date.now()));try{{data=await requestJson(chatUrl.toString(),4000);if(!Array.isArray(data.events))throw new Error('Неверный формат chat-feed');}}catch(primaryError){{console.debug('[FargoVPN] messages chat-feed; пробую совместимый events API',primaryError);const fallbackUrl=new URL(__MESSAGES_USER_EVENTS_PATH__,document.baseURI);fallbackUrl.searchParams.set('after_id',String(selectedAfterId));fallbackUrl.searchParams.set('overlap',String(CHAT_OVERLAP));fallbackUrl.searchParams.set('_poll_ts',String(Date.now()));const fallback=await requestJson(fallbackUrl.toString(),4000);if(!Array.isArray(fallback.events))throw new Error('Неверный формат user events API');const batchMax=fallback.events.reduce((value,item)=>Math.max(value,Number(item.id)||0),selectedAfterId);data={{events:fallback.events,next_after_id:batchMax,has_more:fallback.events.length>=250}};}}const chatEvents=data.events;appendSelected(chatEvents);syncNotice('[data-chat-sync]');void markChatRead();const batchMax=chatEvents.reduce((value,item)=>Math.max(value,Number(item.id)||0),selectedAfterId);selectedAfterId=Math.max(selectedAfterId,Number(data.next_after_id)||batchMax);if(data.has_more)nextDelay=50;}}catch(error){{syncNotice('[data-chat-sync]','Чат временно не обновляется. Повторяем подключение…');console.debug('[FargoVPN] messages selected chat feed',error);nextDelay=2500;}}finally{{chatBusy=false;scheduleChatPoll(nextDelay);}}}}
if(search)search.addEventListener('input',()=>{{clearTimeout(filterTimer);filterTimer=setTimeout(applySearch,80);}});
if(composeText)composeText.addEventListener('keydown',(event)=>{{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){{event.preventDefault();compose?.requestSubmit();}}}});
if(compose)compose.addEventListener('submit',async(event)=>{{event.preventDefault();if(composeSend?.disabled)return;const media=compose.querySelector('input[type=file]');if(!String(composeText?.value||'').trim()&&!(media?.files?.length)){{setStatus('Введите сообщение или выберите фото/видео');composeText?.focus();return;}}lastFailedPayload=new FormData(compose);await doSend(lastFailedPayload);}});
if(composeRetry)composeRetry.addEventListener('click',async()=>{{if(lastFailedPayload)await doSend(lastFailedPayload);}});
document.addEventListener('visibilitychange',()=>{{if(!document.hidden){{clearTimeout(dialogTimer);clearTimeout(chatTimer);pollDialogFeed();pollSelectedChat();}}}});
window.addEventListener('pagehide',()=>{{stopped=true;clearTimeout(dialogTimer);clearTimeout(chatTimer);}});
window.addEventListener('pageshow',event=>{{if(event.persisted){{stopped=false;pollDialogFeed();pollSelectedChat();}}}});
window.__fargovpnUnreadMap=new Map();if(chat)chat.scrollTop=chat.scrollHeight;applySearch();setTimeout(pollDialogFeed,1200);setTimeout(pollSelectedChat,650);
}})();</script>'''.replace('__MESSAGES_PATH__', messages_path_js).replace('__USER_CARD_PATH__', json.dumps(public_path('/users/id/'))).replace('__MESSAGES_FEED_PATH__', messages_feed_path_js).replace('__MESSAGES_CHAT_FEED_PATH__', messages_chat_feed_path_js).replace('__MESSAGES_USER_EVENTS_PATH__', messages_user_events_path_js)
    return page(request, "Сообщения", body, "messages", scripts, unread_total=int(unread_snapshot.get("total") or 0))


@app.get("/users/new", response_class=HTMLResponse)
def new_user_page(request: Request):
    require_auth(request)
    body = f'''<header><div><h1>Новый пользователь</h1><div class="subtitle">Создание доступа одновременно в 3x-ui и базе бота</div></div></header><div class="card" style="max-width:650px"><form method="post" ><input type="hidden" name="manual_request_id" value="{secrets.token_urlsafe(24)}"><div class="setting"><label for="new-tg-id">Telegram ID <span class="muted">(необязательно)</span></label><input id="new-tg-id" aria-describedby="new-tg-help" inputmode="numeric" name="tg_id" type="number" min="1" placeholder="Можно оставить пустым"><div id="new-tg-help" class="muted" style="margin-top:5px">Если Telegram ID пока неизвестен, пользователь создаётся без Telegram-привязки. Позже ID можно привязать в карточке.</div></div><div class="setting"><label for="new-username">Имя пользователя</label><input id="new-username" name="username" required maxlength="80" placeholder="Например: Иван"></div><div class="setting"><label for="new-days">Количество дней</label><input id="new-days" inputmode="numeric" name="days" type="number" value="30" min="1" max="3650" required></div><button type="submit">Создать доступ</button></form></div>'''
    return page(request, "Новый пользователь", body, "users")


@app.post("/users/new")
def create_user(request: Request, tg_id: str = Form(""), username: str = Form(), days: int = Form(30), manual_request_id: str = Form("")):
    require_auth(request)
    username = username.strip().replace("@", "")[:80]
    text_id = str(tg_id or "").strip()
    try:
        parsed = int(text_id) if text_id else 0
    except ValueError as exc:
        raise HTTPException(400, "Telegram ID должен быть числом или пустым") from exc
    if parsed < 0 or not username or not 1 <= days <= 3650:
        raise HTTPException(400, "Некорректные параметры")
    if parsed == 0 and not re.fullmatch(r"[a-zA-Z0-9_-]{32}", manual_request_id):
        raise HTTPException(400, "Заново откройте форму создания доступа и повторите отправку.")
    try:
        result = ensure_subscription_sync(
            parsed, username, days=days, db_path=config.DB_PATH,
            trust_username=(parsed <= 0),
            **({"manual_request_id": "web:" + manual_request_id} if not parsed else {}),
        )
        parsed = result.tg_id if not parsed else parsed
        email = result.email
    except ManualRequestAlreadyProcessed as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        raise HTTPException(502, "Не удалось подтвердить создание или продление в 3x-ui. Проверьте профиль перед повтором.") from error
    sync_warning = refresh_warning(
        lambda: fetch_and_sync(force=True, db_path=config.DB_PATH),
        email=email, enabled=True, expiry_time=result.expiry_time,
    )
    actor = str(request.session.get("user", "web"))
    auth_warning = ""
    if parsed > 0:
        try:
            registration_access.authorize_admin_user_sync(
                parsed, None if parsed > 0 else username, None, actor=actor
            )
        except Exception:
            auth_warning = " Telegram-привязка не зафиксирована автоматически. Проверьте её в карточке."
            LOGGER.warning("После изменения профиля не удалось зафиксировать Telegram-привязку")
    audit(actor, "create_user", email)
    user_events.safe_record_event(parsed, username=username, direction="system", event_type="subscription_created" if result.created else "subscription_extended", text=f"Доступ {'создан' if result.created else 'продлён'} на {days} дн.", actor=actor, metadata={"email": email, "days": days, "telegram_linked": parsed > 0}, db_path=config.DB_PATH)
    success = f"Пользователь {username} {'создан' if result.created else 'найден и продлён'}" + (" без Telegram-привязки" if parsed < 0 else "")
    set_flash(request, (sync_warning.strip() or success) + auth_warning, "warn" if (sync_warning or auth_warning) else "good")
    return RedirectResponse(public_path("/users"), 303)


@app.post("/users/{tg_id}/days")
def adjust_days(request: Request, tg_id: int, days: int = Form(), return_to: str = Form(""), csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    if days == 0 or not -3650 <= days <= 3650:
        raise HTTPException(400, "Укажите число дней от -3650 до 3650, кроме нуля")
    row = get_user(tg_id)
    if not row:
        raise HTTPException(404)
    try:
        result = change_client_days_sync(
            tg_id, days_delta=days, expected_user=row, db_path=config.DB_PATH,
        )
    except Exception as error:
        raise HTTPException(502, "Не удалось подтвердить изменение срока в 3x-ui. Проверьте профиль перед повтором.") from error
    local_warning = (" Локальная запись требует сверки. Не повторяйте действие."
                     if result.get("local_warning") else "")
    sync_warning = refresh_warning(
        lambda: fetch_and_sync(force=True, db_path=config.DB_PATH),
        email=str(row["email"]), enabled=bool(result.get("enable")), expiry_time=result.get("expiry_time"),
    )
    audit(str(request.session.get("user", "web")), "adjust_user_days", f"{tg_id}: {days:+d}")
    user_events.safe_record_event(
        tg_id,
        username=str(row.get("username") or ""),
        direction="system",
        event_type="subscription_days_changed",
        text=f"Срок изменён на {days:+d} дн.; новый срок {fmt_date(int(result.get('expiry_time') or 0))}",
        actor=str(request.session.get("user", "web")),
        metadata={"days_delta": days, "expiry_time": int(result.get("expiry_time") or 0)},
        db_path=config.DB_PATH,
    )
    verb = "Добавлено" if days > 0 else "Убавлено"
    warning_text = local_warning + sync_warning
    success = f"{verb} {abs(days)} дн. Новый срок: {fmt_date(int(result.get('expiry_time') or 0))}"
    set_flash(request, ("" if sync_warning else success) + warning_text, "warn" if warning_text else "good")
    return RedirectResponse(public_path(f"/users/id/{tg_id}" if return_to == "detail" else "/users"), 303)


@app.get("/users/{tg_id}/bind-telegram", response_class=HTMLResponse)
def bind_telegram_page(request: Request, tg_id: int):
    require_auth(request)
    if not get_user(tg_id):
        raise HTTPException(404)
    return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)


@app.post("/users/{tg_id}/bind-telegram")
def bind_telegram_user(
    request: Request,
    tg_id: int,
    new_tg_id: int = Form(),
    username: str = Form(""),
):
    require_auth(request)
    try:
        result = identity_migration.rebind_local_identity(
            tg_id,
            new_tg_id,
            username.strip().lstrip("@"),
            source=f"manual:{request.session.get('user', 'web')}",
            db_path=config.DB_PATH,
        )
    except Exception as error:
        set_flash(request, f"Не удалось изменить локальную Telegram-привязку: {error}", "bad")
        return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)
    warnings: list[str] = []
    if result.get("email"):
        try:
            bind_client_tg_id_sync(str(result["email"]), int(result["tg_id"]))
        except Exception as error:
            warnings.append(f"3x-ui не обновлена автоматически: {error}")
            LOGGER.exception("Локальная Telegram-привязка выполнена, но 3x-ui bind не завершён tg_id=%s", result.get("tg_id"))
    try:
        registration_access.authorize_admin_user_sync(
            int(result["tg_id"]),
            str(result.get("username") or username or ""),
            None,
            actor=f"manual:{request.session.get('user', 'web')}",
        )
    except Exception as error:
        warnings.append(f"авторизация Telegram не обновлена: {error}")
        LOGGER.exception("Локальная Telegram-привязка выполнена, но авторизация не обновлена tg_id=%s", result.get("tg_id"))
    audit(str(request.session.get("user", "web")), "bind_telegram_id", f"{tg_id} -> {new_tg_id}")
    user_events.safe_record_event(
        int(result["tg_id"]),
        username=str(result.get("username") or username),
        direction="system",
        event_type="identity_updated",
        text=f"Telegram ID привязан: {tg_id} → {result['tg_id']}",
        actor=str(request.session.get("user", "web")),
        db_path=config.DB_PATH,
    )
    suffix = ("; " + " | ".join(warnings)) if warnings else ""
    set_flash(request, f"Пользователь привязан к Telegram ID {result['tg_id']}" + suffix, "warn" if warnings else "good")
    return RedirectResponse(public_path(f"/users/id/{int(result['tg_id'])}"), 303)


@app.post("/users/{tg_id}/toggle")
def toggle_user(request: Request, tg_id: int):
    require_auth(request)
    row = get_user(tg_id)
    if not row:
        raise HTTPException(404)
    new_state = not bool(row["enable"])
    try:
        set_client_status_sync(str(row["email"]), new_state)
    except Exception as error:
        raise HTTPException(502, "Не удалось подтвердить изменение статуса в 3x-ui. Проверьте профиль перед повтором.") from error
    local_warning = ""
    try:
        with database() as connection:
            from services.xui_api import mark_panel_change
            mark_panel_change(connection)
            connection.execute("UPDATE users SET enable=? WHERE tg_id=?", (int(new_state), tg_id))
    except Exception:
        local_warning = "Не удалось сохранить статус локально. Сверьте профиль. Не повторяйте действие."
        LOGGER.warning("Не удалось сохранить локальный статус после изменения в 3x-ui")
    sync_warning = refresh_warning(
        lambda: fetch_and_sync(force=True, db_path=config.DB_PATH),
        email=str(row["email"]), enabled=new_state,
    )
    audit(str(request.session.get("user", "web")), "toggle_user", f"{tg_id}: {new_state}")
    user_events.safe_record_event(
        tg_id,
        username=str(row.get("username") or ""),
        direction="system",
        event_type="access_enabled" if new_state else "access_blocked",
        text="Доступ включён" if new_state else "Доступ заблокирован",
        actor=str(request.session.get("user", "web")),
        db_path=config.DB_PATH,
    )
    success = "Пользователь включён" if new_state else "Пользователь заблокирован"
    warning = sync_warning.strip() or local_warning
    set_flash(request, warning or success, "warn" if warning else "good")
    return RedirectResponse(public_path("/users"), 303)


def _privacy_family_guard(connection, tg_id: int) -> None:
    # Caller holds subscription identity lock, including session family lock 495.
    family = connection.execute("SELECT COUNT(*) FROM telegram_profile_links WHERE (profile_tg_id=? AND telegram_id<>?) OR (telegram_id=? AND profile_tg_id<>?)", (tg_id, tg_id, tg_id, tg_id)).fetchone()
    if family and int(family[0]):
        raise HTTPException(409, "Сначала явно отвяжите семейные аккаунты; их данные не удаляются автоматически")


def _privacy_remote_matches(row: dict, snapshot: dict) -> list:
    if not isinstance(snapshot, dict) or snapshot.get("error") or snapshot.get("stale") or not isinstance(snapshot.get("clients"), list):
        raise RuntimeError("Не получен свежий подтверждённый список клиентов 3x-ui")
    matches = []
    for client in snapshot["clients"]:
        if not isinstance(client, dict):
            raise RuntimeError("Некорректный список клиентов 3x-ui")
        if any(str(row.get(key) or "").strip() and str(row.get(key)).strip() == str(client.get(key) or "").strip() for key in ("uuid", "email", "sub_id")) or str(client.get("tg_id") or "") == str(row["tg_id"]):
            matches.append(client)
    return matches


def _erase_profile_confirmed(tg_id: int, confirmed_tg_id: int, actor: str) -> dict:
    if int(tg_id) == 0 or int(tg_id) != int(confirmed_tg_id) or not actor.strip():
        raise HTTPException(400, "Введите точный числовой ID пользователя")
    with subscriptions._subscription_identity_lock_sync(tg_id, config.DB_PATH):
        with database() as connection:
            _privacy_family_guard(connection, tg_id)
            row = get_user(tg_id)
            if not row:
                raise HTTPException(404, "Пользователь не найден")
            row = dict(row)
            # Never revoke another local profile through duplicated credentials.
            shared = connection.execute("SELECT COUNT(*) FROM users WHERE tg_id<>? AND ((COALESCE(email,'')<>'' AND email=?) OR (COALESCE(uuid,'')<>'' AND uuid=?) OR (COALESCE(sub_id,'')<>'' AND sub_id=?))", (tg_id, str(row.get("email") or ""), str(row.get("uuid") or ""), str(row.get("sub_id") or ""))).fetchone()
            if shared and int(shared[0]):
                raise HTTPException(409, "Идентификаторы VPN используются другим профилем; требуется ручная сверка")
            try:
                matches = _privacy_remote_matches(row, fetch_snapshot_sync(force=True))
                for email in sorted({str(item.get("email") or "").strip() for item in matches}):
                    if not email:
                        raise RuntimeError("У VPN клиента отсутствует email; требуется ручная сверка")
                    delete_client_sync(email, keep_traffic=False)
                if _privacy_remote_matches(row, fetch_snapshot_sync(force=True)):
                    raise RuntimeError("Клиент всё ещё присутствует в 3x-ui")
            except Exception as error:
                raise HTTPException(502, "Не удалось подтвердить отзыв VPN. Локальные данные сохранены; проверьте 3x-ui и повторите") from error
            try:
                from services import car_memes
                car_memes.forget(tg_id)
                return privacy.erase_user_data(tg_id, confirmed_tg_id=confirmed_tg_id, actor=actor,
                                               vpn_revoked=True, identity_snapshot=row, allow_current_credentials=True)
            except Exception as error:
                raise HTTPException(502, "VPN доступ уже отозван. Очистка локальных данных не завершена; повторите действие. Старые архивы и внешние копии сохраняются") from error


@app.get("/users/id/{tg_id}/privacy", response_class=HTMLResponse)
def privacy_erase_review(request: Request, tg_id: int):
    require_auth(request)
    if not get_user(tg_id):
        raise HTTPException(404)
    token = html.escape(session_csrf_token(request), quote=True)
    body = f'<header><h1>Удаление персональных данных</h1></header><section class="card"><p>Будет отозван VPN доступ и удалены текущая запись пользователя, платежи, реферальные записи, события, токены кабинета и кэш сообщений. Сначала отдельно отвяжите всех участников семьи.</p><p>Старые архивы, сообщения в Telegram, системные журналы и внешние копии сохраняются. Свободный текст аудита очищается по известным идентификаторам. Внешний отзыв VPN и локальная база не являются одной атомарной операцией: при ошибке требуется повторная сверка.</p><form method="post" action="/users/id/{int(tg_id)}/privacy"><input type="hidden" name="csrf_token" value="{token}"><label for="privacy-confirm-id">Для необратимой очистки введите ID {int(tg_id)}</label><input id="privacy-confirm-id" type="number" name="confirmed_tg_id" required><button class="danger">Отозвать VPN и удалить текущие данные</button></form><a href="/users/id/{int(tg_id)}">Отмена</a></section>'
    return page(request, "Удаление персональных данных", body, "users")


@app.post("/users/id/{tg_id}/privacy")
def privacy_erase_confirm(request: Request, tg_id: int, confirmed_tg_id: int = Form(...), csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    result = _erase_profile_confirmed(tg_id, confirmed_tg_id, str(request.session.get("user") or ""))
    set_flash(request, "Текущие локальные данные удалены. " + str(result.get("limits") or ""), "good")
    return RedirectResponse(public_path("/users"), 303)


@app.post("/users/{tg_id}/delete")
def delete_user(request: Request, tg_id: int):
    require_auth(request)
    with subscriptions._subscription_identity_lock_sync(tg_id, config.DB_PATH):
        with database() as family_connection:
            _privacy_family_guard(family_connection, tg_id)
            row = get_user(tg_id)
            if not row:
                raise HTTPException(404)
            try:
                delete_client_sync(str(row["email"]), keep_traffic=False)
            except Exception as error:
                raise HTTPException(502, "Не удалось подтвердить удаление. Сверьте профиль в 3x-ui.") from error
            local_warning = ""
            try:
                with database() as connection:
                    from services.xui_api import mark_panel_change
                    mark_panel_change(connection)
                    connection.execute("DELETE FROM users WHERE tg_id=?", (tg_id,))
            except Exception:
                local_warning = "Профиль удалён в 3x-ui. Не удалось подтвердить удаление из локальной базы. Сверьте запись перед повтором."
                LOGGER.warning("После удаления профиля в 3x-ui не удалось удалить локальную запись")
            audit(str(request.session.get("user", "web")), "delete_user", str(tg_id))
            user_events.safe_record_event(
                tg_id,
                username=str(row.get("username") or ""),
                direction="system",
                event_type="user_deleted",
                text=("Пользователь удалён из 3x-ui и локальной базы" if not local_warning else "Пользователь удалён из 3x-ui; локальная запись требует сверки"),
                actor=str(request.session.get("user", "web")),
                metadata={"email": str(row.get("email") or ""), "local_warning": local_warning},
                db_path=config.DB_PATH,
            )
            set_flash(request, local_warning or "Пользователь удалён", "warn" if local_warning else "good")
            return RedirectResponse(public_path("/users"), 303)

@app.get("/users/{tg_id}/message", response_class=HTMLResponse)
def message_user_page(request: Request, tg_id: int):
    require_auth(request)
    if not get_user(tg_id):
        raise HTTPException(404)
    return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)


@app.get("/api/users/{tg_id}/events/{event_id}/media")
def user_event_media(request: Request, tg_id: int, event_id: int):
    require_auth(request)
    path, media_type, filename = cached_event_media(tg_id, event_id)
    return FileResponse(path, media_type=media_type, filename=filename,
                        content_disposition_type="inline",
                        headers={"Cache-Control": "private, no-store"})


@app.post("/users/{tg_id}/message")
def message_user(
    request: Request,
    background_tasks: BackgroundTasks,
    tg_id: int,
    message: str = Form(""),
    media: UploadFile | None = File(None),
):
    require_auth(request)
    row = get_user(tg_id)
    if not row:
        raise HTTPException(404)
    message = message.strip()
    has_media = bool(media and str(media.filename or "").strip())
    if tg_id <= 0 or (not message and not has_media) or len(message) > 4096:
        raise HTTPException(400, "Введите сообщение или выберите фото/видео")
    if has_media and len(message) > 1024:
        raise HTTPException(400, "Подпись к фото или видео не должна превышать 1024 символа")

    if has_media and media is not None:
        ok, detail, _metadata, _event_type, event_text, event = telegram_send_media(
            tg_id, media, message, return_event=True, background_tasks=background_tasks
        )
    else:
        ok, detail, event = telegram_send(
            tg_id, message, event_type="admin_message", return_event=True,
            background_tasks=background_tasks,
        )
        event_text = message
    actor = str(request.session.get("user", "web"))
    # Telegram delivery is the primary side effect. Auxiliary persistence and
    # UI echo are deliberately best-effort so a DB/journal problem can never
    # turn an already delivered message into HTTP 500.
    background_tasks.add_task(
        _safe_message_log, actor, tg_id, row.get("username"), event_text, bool(ok), detail
    )
    try:
        if media is not None:
            media.file.close()
    except Exception:
        pass
    background_tasks.add_task(audit, actor, "message_user", f"{tg_id}: {detail}")
    wants_json = _request_wants_json_response(request)
    if not ok:
        friendly = friendly_telegram_error(detail)
        if wants_json:
            return JSONResponse(
                {"ok": False, "detail": friendly, "event": event},
                status_code=502,
            )
        set_flash(request, friendly, "bad")
        return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)
    if wants_json:
        return JSONResponse({"ok": True, "detail": detail, "event": event}, status_code=200)
    set_flash(request, "Сообщение отправлено пользователю")
    return RedirectResponse(public_path(f"/users/id/{tg_id}"), 303)

def _broadcast_panel_status(status: dict[str, Any]) -> dict[str, Any]:
    """Keep internal delivery data and administrator identities out of browser responses."""
    from log_security import redact

    def safe_detail(value: Any) -> str:
        # Older workers stored the Telegram ID before the error description.
        detail = re.sub(r"^\s*-?\d+:\s*", "", str(value or ""))
        detail = re.sub(r"(?i)\bTG ID:\s*\S+", "TG ID", detail)
        return redact(detail) if detail else ""

    fields = ("job_id", "revision", "kind", "total", "processed", "delivered", "failed",
              "progress", "uncertain", "resume_count", "started_at", "updated_at", "finished_at")
    public = {key: status[key] for key in fields if key in status}
    public.update(state=str(status.get("state") or "idle"), message=safe_detail(status.get("message")),
                  error=safe_detail(status.get("error")))
    failures = status.get("failure_examples")
    if isinstance(failures, list):
        public["failure_examples"] = [safe_detail(item) for item in failures[:10]]
    return public


@app.get("/broadcast", response_class=HTMLResponse)
def broadcast_page(request: Request):
    require_auth(request)
    current = broadcast_manager.read_status()
    busy = broadcast_manager.broadcast_busy(current)
    status = _broadcast_panel_status(current)
    state = str(status.get("state") or "idle")
    labels = {
        "idle": "Ожидание",
        "queued": "В очереди",
        "running": "Отправка",
        "completed": "Завершено",
        "failed": "Ошибка",
    }
    progress = max(0, min(100, int(status.get("progress") or 0)))
    uncertain = int(status.get("uncertain") or 0)
    resumed = int(status.get("resume_count") or 0) > 0
    state_class = "bad" if state == "failed" else ("warn" if busy or uncertain else "good")
    failure_html = "".join(f"<li>{html.escape(item)}</li>" for item in status.get("failure_examples", []))
    media_limit = max(1, int(getattr(config, "BROADCAST_MEDIA_MAX_MB", 45)))
    body = f'''<header><div><h1>Массовая рассылка</h1><div class="subtitle">Единый редактор: текст можно отправить отдельно или вместе с фотографией, видео либо файлом</div></div><a class="button secondary" href="/users">К пользователям</a></header>
<div class="grid"><div class="card half"><h2>Новое сообщение</h2><p class="muted">Поддерживаются: Текст, Фотография, Видео и Документ. Добавьте текст и при необходимости одно вложение: Telegram отправит их одним сообщением, а текст станет подписью к файлу.</p>
<form id="broadcast-form" data-broadcast-form data-broadcast-bound="1" method="post" action="/broadcast/start" enctype="multipart/form-data">
<div class="setting"><label id="broadcast-message-label">Текст сообщения</label><textarea id="broadcast-message" name="message" maxlength="4096" rows="7" placeholder="Введите текст сообщения"></textarea><div id="broadcast-limit" class="muted">До 4096 символов без вложения; до 1024 символов с вложением.</div></div>
<div class="setting broadcast-composer-file"><label for="broadcast-file">Фотография, видео или файл (необязательно)</label><input id="broadcast-file" type="file" name="media"><div id="broadcast-file-hint" class="muted">Можно прикрепить изображение, видео, PDF, архив или другой документ. Максимальный размер: {media_limit} МБ.</div></div>
<label class="check-row"><input type="checkbox" name="confirm" value="1" required> Подтверждаю отправку всем пользователям с положительным Telegram ID</label>
<button id="broadcast-start" {'disabled' if busy else ''}>Запустить рассылку</button>
<div id="broadcast-upload" class="file-progress"><div class="progress large"><span id="broadcast-upload-bar" style="width:0%"></span></div><div id="broadcast-upload-text" class="muted">Передача сообщения…</div></div>
</form></div>
<div class="card half"><div class="section-title"><h2>Текущий результат</h2><span id="broadcast-state" class="badge {state_class}">{html.escape(labels.get(state, state))}</span></div>
<div class="status-panel"><div class="progress large"><span id="broadcast-progress-bar" style="width:{progress}%"></span></div><div class="progress-meta"><span id="broadcast-message-status">{html.escape(str(status.get('message') or 'Рассылка ещё не запускалась'))}</span><strong id="broadcast-progress-value">{progress}%</strong></div>
<div class="broadcast-counters"><span>Всего: <strong id="broadcast-total">{int(status.get('total') or 0)}</strong></span><span>Обработано: <strong id="broadcast-processed">{int(status.get('processed') or 0)}</strong></span><span>Telegram принял: <strong id="broadcast-delivered">{int(status.get('delivered') or 0)}</strong></span><span>Ошибок: <strong id="broadcast-failed">{int(status.get('failed') or 0)}</strong></span>
<span id="broadcast-uncertain-tag" class="badge warn" style="{'display:none' if not uncertain else ''}">Без подтверждения: <strong id="broadcast-uncertain">{uncertain}</strong></span></div>
<p id="broadcast-resume" class="muted" {'' if resumed else 'hidden'}>После перерыва рассылка продолжилась автоматически. Уже обработанные получатели пропущены.</p>
<p id="broadcast-uncertain-note" class="muted" {'' if uncertain else 'hidden'}>Часть сообщений могла дойти без ответа Telegram. Чтобы избежать дублей, мы не отправляем их повторно.</p>
<p id="broadcast-stale" class="muted" role="status" hidden>Не удалось обновить статус. Повторим проверку автоматически.</p>
<div id="broadcast-error" class="notice" style="{'display:block' if status.get('error') else 'display:none'};margin-top:14px">{html.escape(status['error'])}</div>
<details class="broadcast-errors" id="broadcast-errors" {'' if failure_html else 'hidden'}><summary>Показать примеры ошибок</summary><ul id="broadcast-examples">{failure_html}</ul></details></div>
<p><a class="button secondary small" href="/api/broadcast/log">Открыть журнал рассылки</a></p></div></div>'''
    initial = json.dumps(status, ensure_ascii=False, default=str).replace("<", "\\u003c")
    script = r'''<script>
(function(){
const initial=__INITIAL__;const busyStates=new Set(['queued','running']);
const labels={idle:'Ожидание',queued:'В очереди',running:'Отправка',completed:'Завершено',failed:'Ошибка'};
const csrfMeta=document.querySelector('meta[name="fargovpn-csrf-token"]');const csrfToken=csrfMeta?String(csrfMeta.content||''):'';
const file=document.getElementById('broadcast-file');const message=document.getElementById('broadcast-message');const messageLabel=document.getElementById('broadcast-message-label');const limit=document.getElementById('broadcast-limit');const fileHint=document.getElementById('broadcast-file-hint');
function updateFields(){const attached=Boolean(file.files&&file.files.length);message.required=!attached;message.maxLength=attached?1024:4096;messageLabel.textContent=attached?'Текст сообщения / подпись к вложению':'Текст сообщения';limit.textContent=attached?'Текст и вложение будут отправлены одним сообщением. Подпись — до 1024 символов.':'До 4096 символов. Можно добавить фотографию, видео или файл.';if(attached){const selected=file.files[0];const type=String(selected.type||'');const kind=type.startsWith('image/')?'фотография':(type.startsWith('video/')?'видео':'файл');fileHint.textContent='Выбрано: '+selected.name+' ('+kind+'). Тип отправки будет определён автоматически.';}else{fileHint.textContent='Можно прикрепить изображение, видео, PDF, архив или другой документ.';}}
file.addEventListener('change',updateFields);updateFields();
const get=name=>document.getElementById('broadcast-'+name);
const form=get('form'), button=get('start'), uploadText=get('upload-text');
let latest={}, submitting=false, generation=0, refresh;
function render(data){
  if(latest.job_id && (!data.job_id || (data.job_id===latest.job_id && Number(data.revision||0)<Number(latest.revision||0))))return;
  latest=data;
  const state=data.state||'idle', busy=busyStates.has(state), uncertain=Number(data.uncertain||0)>0;
  const progress=Math.max(0,Math.min(100,Number(data.progress||0)));
  get('progress-bar').style.width=progress+'%';
  get('progress-value').textContent=Math.round(progress)+'%';
  get('message-status').textContent=data.message||'Рассылка ещё не запускалась';
  get('state').textContent=labels[state]||state;
  get('state').className='badge '+(state==='failed'?'bad':(busy||uncertain?'warn':'good'));
  get('error').textContent=data.error||'';
  get('error').style.display=data.error?'block':'none';
  const examples=data.failure_examples||[];
  get('errors').hidden=!examples.length;
  get('examples').replaceChildren(...examples.map(text=>{const li=document.createElement('li');li.textContent=text;return li;}));
  for(const name of ['total','processed','delivered','failed','uncertain'])get(name).textContent=Number(data[name]||0);
  get('uncertain-tag').style.display=uncertain?'':'none';
  get('uncertain-note').hidden=!uncertain;
  get('resume').hidden=!(Number(data.resume_count)>0);
  get('stale').hidden=true;
  button.disabled=submitting||busy;
}
render(initial);
async function poll(signal){
  if(submitting)return;
  const before=generation;
  try{
    const response=await fetch('/api/broadcast/status',{cache:'no-store',signal});
    if(!response.ok)throw new Error();
    const data=await response.json();
    if(!data?.state)throw new Error();
    if(before===generation&&!signal.aborted)render(data);
  }catch(_err){
    if(before===generation&&(!signal.aborted||signal.reason?.name==='TimeoutError')){
      get('stale').hidden=false;
      button.disabled=true;
    }
  }
}
document.addEventListener('DOMContentLoaded',()=>{
  refresh=window.panelPollVisible(poll,()=>busyStates.has(latest.state)?700:3000,600);
},{once:true});
form.addEventListener('submit',event=>{
  event.preventDefault();
  event.stopImmediatePropagation();
  if(submitting||button.disabled)return;
  const hasFile=Boolean(file.files&&file.files.length), textValue=(message.value||'').trim();
  if(!hasFile&&!textValue){alert('Введите текст сообщения или прикрепите файл');return;}
  if(hasFile&&textValue.length>1024){alert('При наличии вложения текст должен быть не длиннее 1024 символов');return;}
  if(!window.confirm('Запустить массовую рассылку всем пользователям?'))return;
  // A poll started before this POST can finish after the new job has been accepted.
  generation++;
  submitting=true;
  button.disabled=true;
  get('upload').classList.add('visible');
  const bar=get('upload-bar'), xhr=new XMLHttpRequest();
  bar.style.width='0%';
  uploadText.textContent='Передача данных на сервер…';
  xhr.open('POST',form.action);
  xhr.timeout=120000;
  xhr.setRequestHeader('Accept','application/json');
  if(csrfToken)xhr.setRequestHeader('X-CSRF-Token',csrfToken);
  xhr.upload.onprogress=e=>{
    if(!e.lengthComputable)return;
    const percent=Math.round(e.loaded/e.total*100);
    bar.style.width=percent+'%';
    uploadText.textContent='Загружено '+percent+'%';
  };
  xhr.onload=xhr.onerror=xhr.ontimeout=xhr.onabort=()=>{
    submitting=false;
    let data;
    try{data=JSON.parse(xhr.responseText);}catch(_err){}
    if(xhr.status>=200&&xhr.status<300&&data?.ok&&data.status?.job_id){
      bar.style.width='100%';
      uploadText.textContent='Сервер принял рассылку.';
      form.elements.confirm.checked=false;
      render(data.status);
    }else{
      uploadText.textContent=data?.detail||data?.error||'Запуск не подтверждён. Проверьте статус перед повторной отправкой.';
      // Keep submission disabled until a fresh GET confirms the current state.
    }
    refresh?.();
  };
  xhr.send(new FormData(form));
});
})();
</script>'''.replace('__INITIAL__', initial)
    return page(request, "Массовая рассылка", body, "broadcast", script)


@app.get("/api/broadcast/status")
def broadcast_status_api(request: Request):
    require_auth(request)
    return _broadcast_panel_status(broadcast_manager.read_status())


@app.get("/api/broadcast/log")
def broadcast_log_api(request: Request):
    require_auth(request)
    status = broadcast_manager.read_status()
    job_id = str(status.get("job_id") or "")
    path = broadcast_manager.log_path(job_id) if job_id else Path("")
    if not job_id or not path.is_file():
        return PlainTextResponse("Журнал рассылки пока пуст.")
    return FileResponse(path, media_type="text/plain; charset=utf-8", filename="vpn-service-broadcast.log")


@app.post("/broadcast/start")
def broadcast_start(
    request: Request,
    kind: str = Form("auto"),
    message: str = Form(""),
    confirm: str = Form(""),
    media: UploadFile | None = File(None),
):
    require_auth(request)
    if confirm != "1":
        raise HTTPException(400, "Необходимо подтвердить массовую рассылку")
    if broadcast_manager.broadcast_busy():
        return JSONResponse(
            {"ok": False, "detail": "Другая массовая рассылка уже выполняется"},
            status_code=409,
        )
    max_size = max(1, int(getattr(config, "BROADCAST_MEDIA_MAX_MB", 45))) * 1024 * 1024
    temp_path: Path | None = None
    try:
        if media is not None and str(media.filename or "").strip():
            suffix = "".join(Path(media.filename or "broadcast.bin").suffixes[-2:])[:20] or ".bin"
            with tempfile.NamedTemporaryFile(prefix="vpn_broadcast_", suffix=suffix, delete=False) as handle:
                temp_path = Path(handle.name)
                total = 0
                while True:
                    chunk = media.file.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_size:
                        raise broadcast_manager.BroadcastError(
                            f"Файл рассылки превышает допустимый размер {max_size // (1024 * 1024)} МБ"
                        )
                    handle.write(chunk)
        actor = str(request.session.get("user", "web"))
        result = broadcast_manager.start_broadcast(
            actor=actor,
            message=message,
            kind="auto" if temp_path is not None else "text",
            source=temp_path,
            original_name=str(media.filename or "") if media is not None else "",
            content_type=str(media.content_type or "") if media is not None else "",
        )
        audit(actor, "web_broadcast_started", result["job_id"])
        return JSONResponse({"ok": True, "job_id": result["job_id"], "status": _broadcast_panel_status(result["status"])}, status_code=202)
    except broadcast_manager.BroadcastError as error:
        return JSONResponse({"ok": False, "detail": str(error)}, status_code=409)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
        if media is not None:
            media.file.close()


@app.get("/payments", response_class=HTMLResponse)
def payments(request: Request, view: str = "queue", page_number: str = "1"):
    from services import panel_payments

    require_auth(request)
    view, page_number = panel_payments.location(view, page_number)
    history = view == "history"
    page_size = 50
    with database() as connection:
        rows = billing.list_payment_page(connection, history=history, page_number=page_number, page_size=page_size)
        if not rows and page_number > 1:
            page_number = panel_payments.previous_page(connection, history, page_size)
            if request.headers.get("X-Fargo-Fragment") != "payments":
                return RedirectResponse(public_path("/payments") + panel_payments.suffix(view, page_number), 303)
            rows = billing.list_payment_page(connection, history=history, page_number=page_number, page_size=page_size)
    back_query = html.escape(panel_payments.suffix(view, page_number), quote=True)
    csrf = html.escape(session_csrf_token(request), quote=True)
    payment_csrf = f'<input type="hidden" name="csrf_token" value="{csrf}">'
    table_rows: list[str] = []
    for row in rows[:page_size]:
        actions = f'<a class="button small secondary" href="/payments/{row["id"]}/receipt{back_query}" target="_blank">Чек</a>'
        if row["status"] in ("pending", None):
            if row["ocr_status"] == "checking":
                try:
                    submitted = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                    if submitted.tzinfo is None:
                        submitted = submitted.replace(tzinfo=timezone.utc)
                    stale = datetime.now(timezone.utc) - submitted >= timedelta(minutes=15)
                except (TypeError, ValueError):
                    stale = False
                if stale:
                    actions += (
                        f'<form class="inline" method="post" action="/payments/{row["id"]}/release-ocr{back_query}">'
                        f'{payment_csrf}<button class="small secondary">Проверить вручную</button></form>'
                    )
            elif row["ocr_status"] == "duplicate":
                actions += '<small>Повторная выдача недоступна</small>'
            elif (row["ocr_status"] or "not_checked") not in {"not_checked", "passed", "manual", "error"}:
                actions += '<small>Неизвестный статус проверки</small>'
            elif int(row["quote_needs_review"] or 0):
                actions += (
                    f' <form class="inline" method="post" action="/payments/{row["id"]}/approve-original{back_query}">'
                    f'{payment_csrf}<button class="small">Сверить исходный профиль</button></form>'
                )
            else:
                actions += f' <form class="inline" method="post" action="/payments/{row["id"]}/approve{back_query}">{payment_csrf}<button class="small">Подтвердить</button></form>'
            actions += f' <form class="inline" method="post" action="/payments/{row["id"]}/decline{back_query}">{payment_csrf}<button class="small danger">Отклонить</button></form>'
        elif row["status"] == "processing":
            if row["activation_plan"]:
                actions += f' <form class="inline" method="post" action="/payments/{row["id"]}/finalize-processing{back_query}">{payment_csrf}<button class="small">Сверить и завершить без продления</button></form>'
            elif int(row["activation_claim_v2"] or 0):
                actions += f' <form class="inline" method="post" action="/payments/{row["id"]}/reset-processing{back_query}">{payment_csrf}<button class="small secondary">Вернуть в очередь</button></form>'
            else:
                zone = html.escape(configured_timezone_name())
                actions += (
                    f' <form class="inline" method="post" action="/payments/{row["id"]}/finalize-processing{back_query}">{payment_csrf}'
                    f'<label>Подтверждённый срок ({zone}) <input name="observed_expiry" type="datetime-local" step="1" required></label>'
                    '<label><input type="checkbox" name="confirm_legacy" value="1" required> Срок уже выдан по этой оплате</label>'
                    '<button class="small">Завершить без продления</button></form>'
                )
            if row["activation_plan"] or not int(row["activation_claim_v2"] or 0):
                actions += (
                    '<details class="payment-manual"><summary>Урегулировать вручную</summary>'
                    f'<form class="inline" method="post" action="/payments/{row["id"]}/close-unapplied{back_query}">{payment_csrf}'
                    '<label><input type="checkbox" name="confirm_closed" value="1" required> Платёж урегулирован вручную</label>'
                    '<button class="small danger">Закрыть без продления</button></form></details>'
                )
        if row["status"] == "declined":
            badge = '<span class="badge bad">Отклонён</span>'
        elif row["status"] == "approved":
            badge = '<span class="badge good">Подтверждён</span>'
        elif row["status"] == "processing":
            badge = '<span class="badge warn">Обрабатывается</span>'
        else:
            badge = '<span class="badge warn">Ожидает</span>'
        if int(row["auto_approved"] or 0):
            badge += '<br><span class="badge good" style="margin-top:5px">Автоматически</span>'
        ocr_status = str(row["ocr_status"] or "not_checked")
        ocr_badges = {
            "checking": '<span class="badge warn">Идёт проверка</span>',
            "passed": '<span class="badge good">Все совпало</span>',
            "duplicate": '<span class="badge bad">Дубликат</span>',
            "error": '<span class="badge bad">Ошибка OCR</span>',
            "manual": '<span class="badge warn">Нужна проверка</span>',
            "not_checked": '<span class="badge warn">Не проверен</span>',
        }
        ocr_badge = ocr_badges.get(ocr_status, '<span class="badge warn">Нужна проверка</span>')
        recognized = []
        if row["receipt_receiver"]:
            recognized.append(f'имя: {html.escape(str(row["receipt_receiver"]))}')
        if row["receipt_phone"]:
            recognized.append(f'номер: {html.escape(str(row["receipt_phone"]))}')
        if row["receipt_date"]:
            recognized.append(f'дата: {html.escape(str(row["receipt_date"]))}')
        ocr_note = '<br><small>' + '<br>'.join(recognized) + '</small>' if recognized else ''
        error_note = ""
        if row["last_error"]:
            error_note = f'<br><small style="color:var(--red)">{html.escape(str(row["last_error"]))}</small>'
        price, observed = panel_payments.amounts(row)
        amount_text = (
            f'<span class="payment-amount"><small>По тарифу</small> <strong>{html.escape(price)}</strong></span>'
            f'<span class="payment-amount"><small>На чеке</small> <strong>{html.escape(observed)}</strong></span>'
        )
        payment_user_label = billing.telegram_identity_label(
            int(row["tg_id"] or 0), str(row["current_username"] or ""),
            str(row["current_display_name"] or ""), str(row["user_notes"] or "")
        )
        payment_user_link = _panel_user_link(
            int(row["tg_id"] or 0), payment_user_label, "telegram-inline-link",
            username=row["current_username"],
        )
        payer_id = int(row["payer_tg_id"] or row["tg_id"] or 0)
        if payer_id and payer_id != int(row["tg_id"] or 0):
            payment_user_link += f'<br><small>Плательщик: {_panel_user_link(payer_id, str(payer_id))}</small>'
        profile_id = (f'<br><small>ID {row["tg_id"]}</small>'
                      if payment_user_label.strip() != f'ID {row["tg_id"]}' else "")
        table_rows.append(
            f'<tr class="payment-row" data-payment-id="{int(row["id"])}"><td data-label="ID">#{row["id"]}</td><td data-label="Пользователь">{payment_user_link}{profile_id}</td><td data-label="Суммы">{amount_text}</td><td data-label="Получен">{html.escape(row["created_at"] or "")}</td><td data-label="OCR">{ocr_badge}{ocr_note}</td><td data-label="Статус">{badge}{error_note}</td><td data-label="Действия"><div class="payment-actions">{actions}</div></td></tr>'
        )
    def page_link(number: int, title: str) -> str:
        return f'<a class="button secondary" href="{public_path("/payments")}?view={view}&amp;page_number={number}">{title}</a>'

    previous = page_link(page_number - 1, "← Назад") if page_number > 1 else ""
    following = page_link(page_number + 1, "Далее →") if len(rows) > page_size else ""
    pagination = f'{previous}<span>Страница {page_number}</span>{following}' if previous or following else ""
    empty = "В архиве пока нет платежей." if history else "Заявок на этой странице нет."
    content = f'''<div id="payment-results" data-page-number="{page_number}" data-view="{view}"><div class="card table-wrap payments-table"><table><thead><tr><th>ID</th><th>Пользователь</th><th>Суммы</th><th>Получен</th><th>OCR</th><th>Статус</th><th>Действия</th></tr></thead><tbody>{''.join(table_rows) or f'<tr><td colspan="7"><div class="empty-state">{empty}</div></td></tr>'}</tbody></table></div><div class="actions" data-payment-pages>{pagination}</div></div>'''
    if request.headers.get("X-Fargo-Fragment") == "payments":
        return HTMLResponse(content, headers={"Cache-Control": "no-store", "Vary": "X-Fargo-Fragment"})
    tabs = []
    for key, title in (("queue", "Требуют решения"), ("history", "Архив")):
        current = ' aria-current="page" class="button"' if key == view else ' class="button secondary"'
        tabs.append(f'<a{current} href="{public_path("/payments")}?view={key}">{title}</a>')
    freshness = (
        '<div class="actions" data-payment-refresh hidden><span>Последнее обновление '
        '<time data-payment-time></time></span><span class="notice" role="alert" data-payment-stale hidden></span>'
        '<button type="button" class="secondary small" data-payment-retry>Обновить очередь</button></div>'
    )
    body = '<header><h1>Платежи</h1></header><nav class="tabs" aria-label="Разделы платежей">' + ''.join(tabs) + '</nav>' + freshness + content
    return page(request, "Платежи", body, "payments")


@app.get("/payments/{payment_id}/receipt", response_class=HTMLResponse)
def receipt(request: Request, payment_id: int):
    require_auth(request)
    with database() as connection:
        row = connection.execute(
            """SELECT payments.*,
                      COALESCE(users.username,'') AS current_username,
                      COALESCE(users.display_name,'') AS current_display_name,
                      COALESCE(users.notes,'') AS user_notes
                 FROM payments LEFT JOIN users ON users.tg_id=payments.tg_id
                WHERE payments.id=?""", (payment_id,)
        ).fetchone()
    if not row:
        raise HTTPException(404)
    if not row["telegram_file_id"]:
        raise HTTPException(404)
    price, observed = panel_payments.amounts(row)
    back = html.escape(_payment_url(request), quote=True)
    status = {"checking": "Идёт проверка", "passed": "Все совпало", "duplicate": "Дубликат",
              "manual": "Нужна проверка", "error": "Ошибка OCR"}.get(row["ocr_status"], "Не проверен")
    try:
        details = json.loads(str(row["ocr_details"] or "{}"))
    except (ValueError, TypeError):
        details = {}
    filters = details.get("filters") or {}
    checks = [
        ("Имя получателя", bool(details.get("name_match")), bool(filters.get("name", True))),
        ("Номер получателя", bool(details.get("phone_match")), bool(filters.get("phone", True))),
        ("Сумма не ниже порога", bool(details.get("amount_match")), bool(filters.get("amount", True))),
        ("Свежая дата", bool(details.get("date_match")), bool(filters.get("date", True))),
    ]
    basis = details.get("missing_status_basis")
    if basis in ("name", "phone", "masked"):
        proof = {"phone": "Совпадает полный телефон", "name": "Совпадает имя",
                 "masked": "Совпадают инициалы и видимые цифры телефона"}[basis]
        checks[:3] = [(f"{proof} получателя", True, True),
                      ("Сумма не ниже тарифа", True, True)]
        if row["ocr_status"] == "passed":
            status = "Мягкая проверка"
    elif "status_match" in details and filters.get("status", True):
        checks.append(("Успешный статус перевода", bool(details["status_match"]), True))
    checks_html = "".join(
        f'<div class="check-row"><span class="badge {"good" if (not enabled or ok) else "bad"}">{"○" if not enabled else ("✓" if ok else "✗")}</span><span>{html.escape(label)}{" (фильтр выключен)" if not enabled else ""}</span></div>'
        for label, ok, enabled in checks
    )
    duplicate = details.get("duplicate_payment_id")
    if basis in ("name", "phone"):
        checks_html += '<p class="muted">Статуса банка нет. Бот проверил сумму и получателя по мягкому правилу.</p>'
    duplicate_html = f'<div class="notice">Этот чек уже использовался или совпал с платежом #{int(duplicate)}.</div>' if duplicate else ""
    reasons = details.get("reasons") or []
    reasons_html = "" if not reasons else '<p class="muted">Причины ручной проверки: ' + html.escape("; ".join(map(str, reasons))) + '</p>'
    ocr_text = html.escape(str(row["ocr_text"] or "Текст не распознан"))
    payment_user_label = billing.telegram_identity_label(
        int(row["tg_id"] or 0), str(row["current_username"] or ""),
        str(row["current_display_name"] or ""), str(row["user_notes"] or "")
    )
    payment_user_link = _panel_user_link(
        int(row["tg_id"] or 0), payment_user_label, "telegram-inline-link",
        username=row["current_username"],
    )
    body = f'''<header><div><h1>Чек #{payment_id}</h1><div class="subtitle">{payment_user_link} · Telegram ID {row["tg_id"]} · {html.escape(str(row["created_at"] or ""))}</div></div><a class="button secondary" href="{back}">Назад</a></header>{duplicate_html}<div class="grid"><div class="card wide" style="text-align:center"><img src="/payments/{payment_id}/receipt/image" alt="Чек #{payment_id}" style="display:block;max-width:100%;max-height:78vh;margin:auto;border-radius:10px;object-fit:contain" loading="eager"></div><div class="card side"><h2>Результат OCR</h2><p>Статус: <span class="code">{status}</span></p><p>По тарифу <strong>{html.escape(price)}</strong><br>На чеке <strong>{html.escape(observed)}</strong><br>Дата: <strong>{html.escape(str(row["receipt_date"] or "—"))}</strong><br>Имя: <strong>{html.escape(str(row["receipt_receiver"] or "—"))}</strong><br>Номер: <strong>{html.escape(str(row["receipt_phone"] or "—"))}</strong></p>{checks_html}{reasons_html}</div><div class="card full"><h2>Распознанный текст</h2><pre>{ocr_text}</pre></div></div>'''
    return page(request, f"Чек #{payment_id}", body, "payments")


@app.get("/payments/{payment_id}/receipt/image")
def receipt_image(request: Request, payment_id: int):
    require_auth(request)
    content, media_type, filename = telegram_receipt_file(payment_id)
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Content-Length": str(len(content)),
        },
    )


@app.post("/payments/{payment_id}/release-ocr")
def release_payment_ocr(request: Request, payment_id: int, csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    if release_stale_ocr_sync(payment_id, db_path=config.DB_PATH):
        audit(str(request.session.get("user", "web")), "release_payment_ocr", str(payment_id))
        set_flash(request, "Чек передан на ручную проверку. Сверьте поступление перед подтверждением.")
    else:
        set_flash(request, "Статус изменился или с начала проверки прошло меньше 15 минут.", "bad")
    return RedirectResponse(_payment_url(request), 303)


def _notify_payment_payer(payer_id: int | None, owner_id: int, payment_id: int, approved: bool) -> None:
    push_service.schedule_event("payment-approved" if approved else "payment-declined")
    notice = payer_notice(payer_id, owner_id, payment_id, approved)
    if notice is None:
        return
    recipient, text = notice
    telegram_send(recipient, text, message_kind="service", event_type="payment_notification" if approved else "payment_declined_notification")


def approve_payment_logic(payment_id: int, *, accept_original_quote: bool = False) -> tuple[bool, str]:
    result = approve_payment_sync(
        payment_id, "web", days=int(getattr(config, "SUBSCRIPTION_DAYS", 30)),
        db_path=config.DB_PATH, accept_original_quote=accept_original_quote,
    )
    if not result.success:
        return False, result.message
    if result.already_processed:
        referral = result.referral or {}
        if referral.get("status") == referral_rewards.GRANTED and not referral.get("already_processed"):
            referrer_id = int(referral.get("referrer_tg_id") or 0)
            if referrer_id > 0:
                telegram_send(
                    referrer_id,
                    f"🎉 Новый реферал!\n\nПриглашённый пользователь впервые успешно оплатил подписку.\nВам начислено +{referral_rewards.REWARD_DAYS} бесплатных дней.",
                )
        return True, "Платёж уже был подтверждён; повторное продление не выполнено" + (". Требуется ручная сверка реферального бонуса; повторно не начислять" if referral.get("status") == referral_rewards.RECONCILE else "")
    subscription = result.subscription
    if not subscription:
        return False, "Не получены данные активированной подписки"
    action = "активирована" if subscription.created else "продлена"
    notification = (
        f"🎉 Ваша подписка {config.SERVICE_NAME} успешно {action} "
        f"до {format_subscription_expiry(subscription.expiry_time)}!"
    )
    sent, detail = telegram_send(subscription.tg_id, notification, message_kind="service", event_type="payment_notification")
    _notify_payment_payer(getattr(result, "payer_tg_id", None), subscription.tg_id, payment_id, True)
    referral = result.referral or {}
    referral_notice = (" Требуется ручная сверка реферального бонуса; повторно не начислять." if referral.get("status") == referral_rewards.RECONCILE else "")
    if referral.get("status") == referral_rewards.GRANTED and not referral.get("already_processed"):
        referrer_id = int(referral.get("referrer_tg_id") or 0)
        if referrer_id > 0:
            ok_ref, detail_ref = telegram_send(
                referrer_id,
                f"🎉 Новый реферал!\n\nПриглашённый пользователь впервые успешно оплатил подписку.\nВам начислено +{referral_rewards.REWARD_DAYS} бесплатных дней.",
            )
            if not ok_ref:
                referral_notice = f" Реферальный бонус начислен, но уведомление не доставлено: {detail_ref}"
    if not sent:
        return True, f"Подписка {action}, но Telegram-уведомление не доставлено: {detail}.{referral_notice}"
    return True, f"Подписка {action}.{referral_notice}"


def _payment_url(request: Request, path="/payments", **params):
    query = request.query_params
    return public_path(path) + panel_payments.suffix(query.get("view"), query.get("page_number"), **params)


def _payment_snapshot(payment_id: int):
    with database() as connection:
        return connection.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()


def _payment_days(row):
    return int(row["purchased_days"] or getattr(config, "SUBSCRIPTION_DAYS", 30))


@app.get("/payments/{payment_id}/review", response_class=HTMLResponse)
def review_payment(request: Request, payment_id: int, decision: str):
    require_auth(request)
    row = _payment_snapshot(payment_id)
    if not panel_payments.reviewable(row, decision):
        set_flash(request, "Статус заявки изменился. Откройте её заново.", "bad")
        return RedirectResponse(_payment_url(request), 303)
    csrf = html.escape(session_csrf_token(request), quote=True)
    days = _payment_days(row)
    price, observed = panel_payments.amounts(row)
    owner = int(row["tg_id"])
    payer = int(row["payer_tg_id"] or owner)
    token = panel_payments.review_token(config.WEB_SECRET_KEY, request.session, row, decision, days)
    original = decision == "approve-original"
    decline = decision == "decline"
    title = "Отклонить заявку" if decline else ("Выдать исходному профилю" if original else "Подтвердить оплату")
    field = "confirm_original" if original else "confirmed"
    check = ("Я проверил поступление и причину отказа" if decline else
             "Поступление в банке и исходный профиль сверены" if original else "Поступление в банке сверено")
    note = html.escape(str(row["last_error"] or ""))
    notice = f'<p class="notice">{note}</p>' if note else ""
    action = html.escape(_payment_url(request, f"/payments/{payment_id}/{decision}"), quote=True)
    receipt_link = html.escape(_payment_url(request, f"/payments/{payment_id}/receipt"), quote=True)
    back = html.escape(_payment_url(request), quote=True)
    body = f"""<header><h1>Заявка #{payment_id}</h1></header>
    <section class="card payment-review"><h2>{title}</h2>
    <p>Профиль <strong>{owner}</strong> · Плательщик <strong>{payer}</strong></p>
    <p>По тарифу <strong>{html.escape(price)}</strong><br>На чеке <strong>{html.escape(observed)}</strong>
    <br>Срок подписки <strong>{days} дн.</strong></p>{notice}
    <p><a href="{receipt_link}" target="_blank" rel="noopener">Открыть чек в новой вкладке</a></p>
    <form method="post" action="{action}">
    <input type="hidden" name="csrf_token" value="{csrf}">
    <input type="hidden" name="review_token" value="{token}">
    <label class="check-row"><input type="checkbox" name="{field}" value="1" required> {check}</label>
    <div class="actions"><a class="button secondary" href="{back}">Отмена</a>
    <button class="{'danger' if decline else 'button'}">{title}</button></div></form></section>"""
    return page(request, f"Заявка #{payment_id}", body, "payments")


def _payment_gate(request, payment_id, decision, review_token, confirmed, csrf_token):
    require_auth(request, csrf_token)
    if not review_token:
        # This also handles first submissions from clients with the old queue open.
        return RedirectResponse(_payment_url(request, f"/payments/{payment_id}/review", decision=decision), 303)
    row = _payment_snapshot(payment_id)
    if (confirmed != "1" or not panel_payments.reviewable(row, decision) or
            not panel_payments.matches_review(review_token, config.WEB_SECRET_KEY, request.session,
                                              row, decision, _payment_days(row))):
        set_flash(request, "Действие не выполнено. Сверьте актуальную заявку и подтвердите решение.", "bad")
        return RedirectResponse(_payment_url(request), 303)
    # The service still checks the pending flag and claims the row under lock.
    return None


@app.post("/payments/{payment_id}/approve")
def approve_payment(request: Request, payment_id: int, confirmed: str = Form(""),
                    review_token: str = Form(""), csrf_token: str = Form("")):
    redirect = _payment_gate(request, payment_id, "approve", review_token, confirmed, csrf_token)
    if redirect is not None:
        return redirect
    ok, message = approve_payment_logic(payment_id)
    if not ok:
        set_flash(request, message, "bad")
    else:
        audit(str(request.session.get("user", "web")), "approve_payment", str(payment_id))
        set_flash(request, message)
    return RedirectResponse(_payment_url(request), 303)


@app.post("/payments/{payment_id}/approve-original")
def approve_original_payment_quote(
    request: Request, payment_id: int, confirm_original: str = Form(""), csrf_token: str = Form(""),
    review_token: str = Form(""),
):
    redirect = _payment_gate(request, payment_id, "approve-original", review_token, confirm_original, csrf_token)
    if redirect is not None:
        return redirect
    ok, message = approve_payment_logic(payment_id, accept_original_quote=True)
    if ok:
        audit(str(request.session.get("user", "web")), "approve_original_payment_quote", str(payment_id))
    set_flash(request, message, "good" if ok else "bad")
    return RedirectResponse(_payment_url(request), 303)


@app.post("/payments/{payment_id}/finalize-processing")
def finalize_payment_processing(
    request: Request, payment_id: int, observed_expiry: str = Form(""),
    confirm_legacy: str = Form(""), csrf_token: str = Form(""),
):
    require_auth(request, csrf_token)
    actor = str(request.session.get("user", "web"))
    try:
        legacy_expiry = None
        if observed_expiry:
            confirmed = datetime.fromisoformat(observed_expiry)
            if confirm_legacy != "1" or confirmed.tzinfo is not None:
                raise ValueError("Подтвердите, что срок уже выдан по этой оплате")
            legacy_expiry = int(confirmed.replace(tzinfo=local_tz()).timestamp() * 1000)
        result = finalize_payment_processing_sync(
            payment_id, actor, db_path=config.DB_PATH, verified_legacy_expiry=legacy_expiry,
        )
    except Exception as error:
        set_flash(request, str(error), "bad")
    else:
        if not result.already_processed and result.subscription:
            subscription = result.subscription
            telegram_send(
                subscription.tg_id, f"✅ Платёж подтверждён. Подписка действует до {format_subscription_expiry(subscription.expiry_time)}.",
                message_kind="service", event_type="payment_notification",
            )
            _notify_payment_payer(getattr(result, "payer_tg_id", None), subscription.tg_id, payment_id, True)
            audit(actor, "finalize_payment_processing", str(payment_id))
        set_flash(request, result.message)
    return RedirectResponse(_payment_url(request), 303)


@app.post("/payments/{payment_id}/close-unapplied")
def close_unapplied_payment(
    request: Request, payment_id: int, confirm_closed: str = Form(""), csrf_token: str = Form(""),
):
    require_auth(request, csrf_token)
    actor = str(request.session.get("user", "web"))
    try:
        if confirm_closed != "1":
            raise ValueError("Подтвердите, что вопрос по платежу решён вручную")
        close_unapplied_payment_sync(payment_id, actor, db_path=config.DB_PATH)
    except Exception as error:
        set_flash(request, str(error), "bad")
    else:
        audit(actor, "close_unapplied_payment", str(payment_id))
        set_flash(request, "Платёж закрыт после ручной сверки")
    return RedirectResponse(_payment_url(request), 303)


@app.post("/payments/{payment_id}/decline")
def decline_payment(request: Request, payment_id: int, confirmed: str = Form(""),
                    review_token: str = Form(""), csrf_token: str = Form("")):
    redirect = _payment_gate(request, payment_id, "decline", review_token, confirmed, csrf_token)
    if redirect is not None:
        return redirect
    try:
        payment = decline_payment_sync(payment_id, "web", db_path=config.DB_PATH)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except Exception as error:
        set_flash(request, str(error), "bad")
        return RedirectResponse(_payment_url(request), 303)
    if payment.get("already_processed"):
        set_flash(request, "Этот чек уже отклонён.")
        return RedirectResponse(_payment_url(request), 303)
    _notify_payment_payer(payment.get("payer_tg_id"), payment["tg_id"], payment_id, False)
    telegram_send(int(payment["tg_id"]), "❌ Платёж не подтверждён. Проверьте чек или обратитесь к администратору.", message_kind="service", event_type="payment_declined_notification")
    audit(str(request.session.get("user", "web")), "decline_payment", str(payment_id))
    set_flash(request, "Платёж отклонён")
    return RedirectResponse(_payment_url(request), 303)


@app.post("/payments/{payment_id}/reset-processing")
def reset_payment_processing(request: Request, payment_id: int, csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    actor = str(request.session.get("user", "web"))
    try:
        reset_payment_processing_sync(payment_id, actor, db_path=config.DB_PATH)
    except Exception as error:
        set_flash(request, str(error), "bad")
    else:
        audit(actor, "reset_payment_processing", str(payment_id))
        set_flash(request, "Платёж возвращён в очередь после ручной сверки")
    return RedirectResponse(_payment_url(request), 303)


def _exit_performance(speed=None, *, hours=24):
    """Keep the saved speed and disk report available during a collector outage."""
    try:
        from services import node_performance
        return node_performance.report(speed, hours=hours)
    except Exception as exc:
        LOGGER.warning("Could not read exit load history (%s)", type(exc).__name__)
        return {"nodes": [], "recommendation": None, "note": "История нагрузки временно недоступна."}


@app.get("/api/monitoring/history")
def monitoring_history(request: Request, hours: int = 24):
    require_auth(request)
    if hours not in (24, 168, 720):
        raise HTTPException(400, "Выберите сутки, неделю или 30 дней")
    from services import monitor_history
    data = monitor_history.history(hours=hours)
    if hours != 24:
        data["node_performance"] = _exit_performance(hours=hours)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.get("/api/monitoring/routing")
def monitoring_routing(request: Request):
    require_auth(request)
    from services import routing_status
    return JSONResponse(routing_status.snapshot(), headers={"Cache-Control": "no-store"})


@app.get("/api/monitoring/cascades")
def monitoring_cascades(request: Request):
    require_auth(request)
    from services import cascade_monitor, speed_report
    speed = speed_report.latest()
    return JSONResponse({**cascade_monitor.snapshot(), "speed": speed,
                         "node_performance": _exit_performance(speed)},
                        headers={"Cache-Control": "no-store"})


@app.get("/monitoring", response_class=HTMLResponse)
def monitoring(request: Request):
    require_auth(request)
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    boot = panel_from_timestamp(psutil.boot_time())
    load = psutil.getloadavg() if hasattr(psutil, "getloadavg") else os.getloadavg()
    net = psutil.net_io_counters()
    control = fetch_control_snapshot_sync()
    control_status = control.get("status") if isinstance(control.get("status"), dict) else {}
    fail2ban = control.get("fail2ban") if isinstance(control.get("fail2ban"), dict) else {}
    nodes = control.get("nodes") if isinstance(control.get("nodes"), list) else []
    node_rows: list[str] = []
    for node in nodes[:12]:
        status = str(node.get("status") or "unknown").lower()
        css = "good" if status in {"online", "running", "ok", "active"} else ("bad" if status in {"offline", "error", "failed", "disabled"} else "warn")
        node_rows.append(f'<tr><td>{html.escape(str(node.get("name") or "Без имени"))}</td><td>{html.escape(str(node.get("address") or "—"))}</td><td><span class="badge {css}">{html.escape(status)}</span></td><td>{html.escape(str(node.get("version") or "—"))}</td><td>{html.escape(fmt_bytes(node.get("net_down") or 0))}/с ↓</td><td>{html.escape(fmt_bytes(node.get("net_up") or 0))}/с ↑</td><td>{int(node.get("latency_ms") or 0)} мс</td></tr>')
    xui_state = str(control_status.get("xray_state") or "Нет данных")
    xui_state_class = "good" if xui_state.startswith("running") else "warn"
    xui_up_speed = fmt_bytes(control_status.get("net_up_speed") or 0) + "/с"
    xui_down_speed = fmt_bytes(control_status.get("net_down_speed") or 0) + "/с"
    xui_card = f'<div class="card full compact-xui-card"><div class="section-title"><h2>3x-ui</h2><span id="mon-xui-state" class="badge {xui_state_class}">{html.escape(xui_state)}</span></div><div class="numbers"><div><small>Xray</small><strong id="mon-xui-version">{html.escape(str(control_status.get("xray_version") or "—"))}</strong></div><div><small>TCP-соединения</small><strong id="mon-xui-tcp">{int(control_status.get("tcp_count") or 0)}</strong></div><div><small>Скорость ↓ / ↑</small><strong id="mon-xui-speed">{html.escape(xui_down_speed)} / {html.escape(xui_up_speed)}</strong></div><div><small>Fail2ban</small><strong id="mon-xui-fail2ban">{html.escape(str(fail2ban.get("status") or fail2ban.get("state") or "—"))}</strong></div></div><p id="mon-xui-error" class="muted">{html.escape(str(control.get("error") or ""))}</p></div>'
    online_nodes = sum(1 for x in nodes if str(x.get("status") or "").lower() in {"online", "running", "ok", "active"})
    nodes_card = f'<details id="mon-xui-nodes-card" class="card full table-wrap compact-xui-card" {"hidden" if not nodes else ""}><summary>Адреса и версии узлов 3x-ui · <span id="mon-xui-nodes-count" class="badge good">{online_nodes}/{len(nodes)} онлайн</span></summary><table><thead><tr><th>Узел</th><th>Адрес</th><th>Статус</th><th>Версия</th><th>↓</th><th>↑</th><th>Ping</th></tr></thead><tbody id="mon-xui-nodes">{"".join(node_rows)}</tbody></table></details>'
    processes: list[str] = []
    candidates = sorted(
        psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]),
        key=lambda process: process.info.get("memory_percent") or 0,
        reverse=True,
    )[:12]
    for process in candidates:
        processes.append(
            f'<tr><td>{process.info["pid"]}</td><td>{html.escape(process.info["name"] or "")}</td><td>{process.info.get("cpu_percent",0):.1f}%</td><td>{process.info.get("memory_percent",0):.1f}%</td></tr>'
        )
    body = f'''<header><div><h1>Мониторинг сервера</h1><div class="subtitle">CPU, RAM, Swap, диск и сеть · обновление страницы каждые 10 секунд, кэш 3x-ui — 30 секунд</div></div></header><div class="grid monitoring-grid"><div class="card metric"><div class="label">CPU</div><div id="mon-cpu" class="value">{psutil.cpu_percent():.0f}%</div><div id="mon-load" class="hint">Load: {load[0]:.2f} / {load[1]:.2f} / {load[2]:.2f}</div></div><div class="card metric"><div class="label">RAM</div><div id="mon-ram" class="value">{vm.percent:.0f}%</div><div id="mon-ram-hint" class="hint">{fmt_bytes(vm.used)} из {fmt_bytes(vm.total)}</div></div><div class="card metric"><div class="label">Swap</div><div id="mon-swap" class="value">{swap.percent:.0f}%</div><div id="mon-swap-hint" class="hint">{fmt_bytes(swap.used)} из {fmt_bytes(swap.total)}</div></div><div class="card metric"><div class="label">Диск</div><div id="mon-disk" class="value">{disk.percent:.0f}%</div><div id="mon-disk-hint" class="hint">Свободно {fmt_bytes(disk.free)}</div></div><div class="card metric"><div class="label">Пользователи онлайн</div><div id="mon-online" class="value">—</div><div class="hint">Непосредственно из 3x-ui</div></div><div class="card side"><h2>Сетевые счётчики</h2><p style="font-size:25px">↓ <span id="mon-bytes-in">{fmt_bytes(net.bytes_recv)}</span></p><p style="font-size:25px">↑ <span id="mon-bytes-out">{fmt_bytes(net.bytes_sent)}</span></p><p class="subtitle">Uptime с <span id="mon-boot">{boot.strftime('%d.%m.%Y %H:%M')}</span></p></div><section class="card full" id="mon-cascades" aria-labelledby="cascade-title">
  <div class="cascade-head">
    <h2 id="cascade-title">Каскады</h2>
    <span class="badge" id="cascade-status" role="status">Получаем данные…</span>
  </div>
  <p class="muted cascade-subtitle">TCP от этого сервера до выходных узлов</p>
  <ul id="cascade-routes" aria-label="Выходные узлы" hidden></ul>
  <p id="cascade-empty" class="muted">Ожидаем первый замер.</p>
  <p class="muted" id="cascade-stamp" hidden></p>
  <section class="cascade-speed" aria-labelledby="cascade-speed-title">
    <div class="cascade-head">
      <h3 id="cascade-speed-title">Скорость между серверами</h3>
      <span class="badge" id="cascade-speed-status" role="status">Получаем отчёт…</span>
    </div>
    <p class="muted" id="cascade-speed-message">Ожидаем отчёт о часовом замере.</p>
    <table id="cascade-speed-table" aria-label="Скорость по направлениям, Мбит/с" hidden>
      <thead><tr><th scope="col">Выход</th><th scope="col">Из Москвы</th><th scope="col">В Москву</th></tr></thead>
      <tbody id="cascade-speed-rows"></tbody>
    </table>
    <p class="muted" id="cascade-speed-stamp" hidden></p>
  </section>
  <section id="routing-status" aria-labelledby="routing-title">
    <div class="cascade-head">
      <h3 id="routing-title">Маршрутизация</h3>
      <span class="badge" id="routing-badge" role="status">Сверяем версии…</span>
    </div>
    <dl id="routing-versions">
      <div><dt>На сервере</dt><dd id="routing-local">—</dd></div>
      <div><dt>На GitHub</dt><dd id="routing-published">—</dd></div>
      <div><dt>Последний запуск</dt><dd id="routing-last">—</dd></div>
      <div><dt>Следующий запуск</dt><dd id="routing-next">—</dd></div>
    </dl>
    <p class="muted" id="routing-note"></p>
  </section>
  <details class="cascade-help">
    <summary>Как читать показатели</summary>
    <dl>
      <dt>Соединения</dt>
      <dd>Сколько TCP-соединений открыто сейчас. Для подсчёта повторов подходят только соединения, которые присутствуют в обоих замерах.</dd>
      <dt>Задержка RTT</dt>
      <dd>Время от отправки данных с этого сервера до получения подтверждения от выхода. Для расчёта медианы берём соединения, по которым передавались данные между замерами. Путь от устройства пользователя до сервера сюда не входит.</dd>
      <dt>Повторы TCP</dt>
      <dd>Сколько повторных передач зарегистрировал этот сервер в сторону выхода за указанный интервал. Рядом показано число отправленных сегментов по тем же соединениям. Для обратного направления нужен замер на выходном узле.</dd>
      <dt>Прочерк</dt>
      <dd>Данных для расчёта пока нет. Ноль означает, что показатель измерен и равен нулю.</dd>
      <dt>Скорость между серверами</dt>
      <dd>Раз в час служба передаёт по 8 МиБ в каждом направлении между Москвой и выходным узлом через отдельное SSH-подключение. Результат в Мбит/с относится только к этому участку. Скорость устройства пользователя зависит и от других участков сети. Открытие страницы не запускает замер.</dd>
    </dl>
  </details>
</section>
<div class="card half chart-card mon-live"><div class="section-title"><h2>CPU · сервер и 3x-ui</h2><span class="badge good">10 сек</span></div><div id="monitor-chart" class="chart"></div><p class="muted live-key"><span id="mon-cpu-server">Сервер —</span> <span id="mon-cpu-xui">3x-ui —</span></p></div>
<div class="card half chart-card mon-live"><h2>Скорость 3x-ui <small class="chart-direction">↓ загрузка / ↑ отдача</small></h2><div id="monitor-speed-chart" class="chart"></div><p id="mon-speed-scale" class="muted">Ожидание метрик 3x-ui</p></div>
<details class="card full table-wrap mon-processes"><summary>Процессы по памяти</summary><p class="subtitle">Снимок при открытии страницы</p><table><thead><tr><th>PID</th><th>Процесс</th><th>CPU</th><th>RAM</th></tr></thead><tbody>{''.join(processes)}</tbody></table></details>{xui_card}{nodes_card}</div>'''
    script = f'<link rel="stylesheet" href="{html.escape(public_path("/static/cascade.css"), quote=True)}?v={_panel_asset_version()}"><script src="{html.escape(public_path("/static/monitoring.js"), quote=True)}?v={html.escape(update_manager.current_version(), quote=True)}" defer></script>'
    return page(request, "Мониторинг", body, "monitoring", script)

def safe_backup(name: str) -> Path:
    root = Path(config.BACKUP_DIR).resolve()
    path = (root / Path(name).name).resolve()
    if root not in path.parents or not path.is_file() or not path.name.endswith(".tar.gz"):
        raise HTTPException(404)
    return path


@app.get("/backups", response_class=HTMLResponse)
def backups(request: Request):
    require_auth(request)
    folder = Path(config.BACKUP_DIR).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        state_path = Path(getattr(config, "BACKUP_STATE_PATH", "/var/lib/vpn-service/backup-state.json"))
        backup_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
    except Exception:
        backup_state = {}
    pending = backup_state.get("pending_deliveries", []) if isinstance(backup_state, dict) else []
    pending_count = len(pending) if isinstance(pending, list) else 0
    restore_state = restore_manager.read_restore_state()
    restore_status = str(restore_state.get("status") or "idle")
    restore_active = restore_status in {"queued", "validating", "running", "rolling_back"}
    restore_tone = "warn" if restore_active or restore_status in {"failed", "interrupted"} else "good"
    csrf = html.escape(session_csrf_token(request), quote=True)
    archives = sorted(folder.glob("*.tar.gz"), key=lambda item: item.stat().st_mtime, reverse=True)[:100]
    archive_options = "".join(
        f'<option value="{html.escape(file.name, quote=True)}">{html.escape(file.name)} · {fmt_bytes(file.stat().st_size)} · {panel_from_timestamp(file.stat().st_mtime).strftime("%d.%m.%Y %H:%M")}</option>'
        for file in archives
    )
    rows = "".join(
        f'<tr><td>{html.escape(file.name)}</td><td>{fmt_bytes(file.stat().st_size)}</td><td>{panel_from_timestamp(file.stat().st_mtime).strftime("%d.%m.%Y %H:%M")}</td><td><a class="button small secondary" href="/backups/{quote(file.name)}/download">Скачать</a> <form class="inline" method="post" action="/backups/{quote(file.name)}/delete"><input type="hidden" name="csrf_token" value="{csrf}"><button class="small danger">Удалить</button></form></td></tr>'
        for file in archives
    )
    with database() as connection:
        runs = connection.execute("SELECT created_at,filename,telegram_ok,telegram_detail,error FROM backup_runs ORDER BY id DESC LIMIT 10").fetchall()
    run_rows = "".join(
        f'<tr><td>{html.escape(row["created_at"] or "")}</td><td>{html.escape(row["filename"] or "—")}</td><td>{status_badge(bool(row["telegram_ok"]), "Отправлен", "Ошибка")}</td><td>{html.escape(row["error"] or row["telegram_detail"] or "")}</td></tr>'
        for row in runs
    )
    if restore_active:
        active_notice = f'<div class="notice">Восстановление выполняется: <strong>{html.escape(str(restore_state.get("message") or restore_status))}</strong> · {int(restore_state.get("progress") or 0)}%. Страница обновится автоматически.</div>'
    elif restore_state:
        extra_error = f' · ошибка: {html.escape(str(restore_state.get("error")))}' if restore_state.get("error") else ""
        active_notice = f'<div class="notice">Последнее восстановление: <strong>{html.escape(str(restore_state.get("message") or restore_status))}</strong>{extra_error}</div>'
    else:
        active_notice = ""
    disabled = " disabled" if restore_active or not archives else ""
    body = f'''<header><div><h1>Резервные копии и восстановление</h1><div class="subtitle">Полный архив FargoVPN + базы FargoVPN/3x-ui + настройки + Xray + systemd. Внешний Nginx/L4 не входит.</div></div><form method="post" action="/backups/create"><input type="hidden" name="csrf_token" value="{csrf}"><button>＋ Создать и отправить сейчас</button></form></header>
{active_notice}
<div class="card" style="margin-bottom:15px"><div class="section-title"><h2>Восстановление</h2><span class="badge {restore_tone}">{html.escape(restore_status)}</span></div><p>Перед восстановлением автоматически создаётся страховочный полный бэкап. В случае ошибки выполняется откат изменённых данных и безопасных настроек. Установленные программы, systemd, ключи и настройки запуска сервисов сохраняются.</p><form method="post" action="/backups/restore" onsubmit="return confirmRestore(this)"><input type="hidden" name="csrf_token" value="{csrf}"><label>Архив<br><select name="archive" required{disabled}>{archive_options or '<option value="">Сначала создайте резервную копию</option>'}</select></label><div style="margin-top:12px"><label><input type="radio" name="mode" value="users-only" checked{disabled}> Пользователи, подписки и семейные связи — users, payments, referral_rewards, telegram_profile_links. Журналы и Push не импортируются; действующие ссылки кабинета и приглашения отзываются; сессии и passkeys не импортируются.</label><br><label><input type="radio" name="mode" value="full"{disabled}> Все данные — FargoVPN PostgreSQL, данные 3x-ui и безопасные настройки сервиса. Программы, systemd, ключи и настройки запуска сервисов сохраняются.</label></div><div style="margin-top:12px"><button class="danger" type="submit"{disabled}>Восстановить выбранный архив</button></div></form></div>
<div class="notice">Плановый таймер и ручная кнопка используют одну службу vpn-service-backup. В очереди повторной доставки Telegram: <strong>{pending_count}</strong>.</div>
<div class="card table-wrap"><table><thead><tr><th>Архив</th><th>Размер</th><th>Дата</th><th>Действия</th></tr></thead><tbody>{rows or '<tr><td colspan="4">Бэкапов пока нет.</td></tr>'}</tbody></table></div><div class="card table-wrap" style="margin-top:15px"><div class="section-title"><h2>Последние доставки</h2></div><table><thead><tr><th>Дата</th><th>Файл</th><th>Telegram</th><th>Подробности</th></tr></thead><tbody>{run_rows or '<tr><td colspan="4">Запусков пока нет.</td></tr>'}</tbody></table></div>'''
    body += r'''<script>function confirmRestore(form){const mode=form.querySelector('input[name="mode"]:checked')?.value||'full';const archive=form.querySelector('select[name="archive"]')?.value||'';if(!archive)return false;const text=mode==='full'?'ПОЛНОЕ ВОССТАНОВЛЕНИЕ\n\nБудут восстановлены данные FargoVPN и 3x-ui и безопасные настройки сервиса в текущую схему. Установленные программы, systemd, .env, ключи, настройки запуска Xray/3x-ui и внешний Nginx/L4 сохраняются. Несовместимая схема будет отклонена.':'ВОССТАНОВЛЕНИЕ ПОЛЬЗОВАТЕЛЕЙ\n\nБудут заменены users, payments, referral_rewards и telegram_profile_links. Аудит и Push не импортируются. Действующие ссылки кабинета и приглашения отзываются; архивные сессии, passkeys и приглашения не импортируются.';return window.confirm(text+'\n\nАрхив: '+archive+'\n\nПеред началом будет создан страховочный полный бэкап текущего состояния. Продолжить?');}setTimeout(()=>window.location.reload(),15000);</script>'''
    return page(request, "Бэкапы", body, "backups")


@app.post("/backups/restore")
def restore_backup(request: Request, archive: str = Form(""), mode: str = Form("users-only"), csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    require_csrf(request, csrf_token)
    mode = str(mode or "").strip().lower()
    actor = str(request.session.get("user", "web"))
    if mode not in {"users-only", "full"}:
        raise HTTPException(400, "Недопустимый режим восстановления")
    path = safe_backup(archive)
    if path.is_symlink():
        raise HTTPException(400, "Символические ссылки на архивы запрещены")
    current = restore_manager.read_restore_state()
    if str(current.get("status") or "") in {"queued", "validating", "running", "rolling_back"}:
        set_flash(request, "Другое восстановление уже выполняется", "bad")
        return RedirectResponse(public_path("/backups"), 303)
    try:
        restore_manager.ensure_maintenance_idle()
    except restore_manager.MaintenanceBusyError as exc:
        set_flash(request, str(exc), "bad")
        return RedirectResponse(public_path("/backups"), 303)
    try:
        manifest = restore_manager.validate_archive_file(path, require_xui=(mode == "full"))
    except Exception as exc:
        audit(actor, "restore_rejected", f"{path.name}: {exc}")
        set_flash(request, f"Архив не прошёл проверку: {exc}", "bad")
        return RedirectResponse(public_path("/backups"), 303)
    job_id = secrets.token_hex(8)
    restore_manager.write_restore_state(job_id=job_id, status="queued", phase="queue", progress=1, message="Восстановление поставлено в очередь", mode=mode, archive=str(path), extra={"actor": actor, "manifest_version": str(manifest.get("version") or "")})
    try:
        launch_detached(
            f"vpn-service-restore-{job_id}",
            [sys.executable, str(Path(__file__).resolve().parent / "restore_worker.py"), "--archive", str(path), "--mode", mode, "--job-id", job_id, "--actor", actor],
            description=f"FargoVPN restore {job_id}",
            working_directory=Path(__file__).resolve().parent,
        )
    except (DetachedJobError, OSError, RuntimeError) as exc:
        restore_manager.write_restore_state(job_id=job_id, status="failed", phase="queue", progress=100, message="Не удалось запустить restore-worker", mode=mode, archive=str(path), error=str(exc))
        audit(actor, "restore_start_failed", f"{path.name}: {exc}")
        set_flash(request, f"Не удалось запустить восстановление: {exc}", "bad")
        return RedirectResponse(public_path("/backups"), 303)
    audit(actor, "restore_started", json.dumps({"job_id": job_id, "mode": mode, "archive": path.name}, ensure_ascii=False))
    set_flash(request, f"Восстановление {mode} запущено в отдельной службе. Результат будет показан на странице бэкапов.")
    return RedirectResponse(public_path("/backups"), 303)


@app.get("/api/restore/status")
def restore_status(request: Request):
    require_auth(request)
    return JSONResponse(restore_manager.read_restore_state())

@app.post("/backups/create")
def create_backup(request: Request, csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    try:
        detail = request_backup_now()
        set_flash(request, f"{detail}. Результат появится в таблице доставок автоматически")
    except Exception as error:
        set_flash(request, f"Ошибка запуска бэкапа: {error}", "bad")
    audit(str(request.session.get("user", "web")), "backup_create")
    return RedirectResponse(public_path("/backups"), 303)


@app.get("/backups/{name}/download")
def backup_download(request: Request, name: str):
    require_auth(request)
    return FileResponse(safe_backup(name), filename=Path(name).name)


@app.post("/backups/{name}/delete")
def backup_delete(request: Request, name: str, csrf_token: str = Form("")):
    require_auth(request, csrf_token)
    path = safe_backup(name)
    active = restore_manager.read_restore_state()
    active_paths = {str(active.get("archive") or ""), str(active.get("safety_archive") or "")}
    if str(path) in active_paths and str(active.get("status") or "") in {"queued", "validating", "running", "rolling_back"}:
        set_flash(request, "Нельзя удалить архив, который участвует в текущем восстановлении", "bad")
        return RedirectResponse(public_path("/backups"), 303)
    path.unlink()
    audit(str(request.session.get("user", "web")), "backup_delete", name)
    set_flash(request, "Архив удалён")
    return RedirectResponse(public_path("/backups"), 303)



def _service_unit(service: str) -> str:
    return {
        "bot": "vpn-service-bot",
        "web": "vpn-service-web",
        "backup": "vpn-service-backup",
        "reminders": "vpn-service-reminders",
    }.get(service, "vpn-service-bot")


def _log_source(service: str) -> tuple[str, str | None]:
    base = Path("/var/lib/vpn-service/updates")
    return {
        "app": ("file", "/var/log/vpn_bot.log"),
        "update": ("file", str(base / "update.log")),
        "github-publish": ("file", str(base / "publish" / "publish.log")),
        "github-launcher": ("file", str(base / "publish" / "launcher.log")),
        "push": ("push", None),
        "bot": ("journal", None),
        "web": ("journal", None),
        "backup": ("journal", None),
        "reminders": ("journal", None),
    }.get(service, ("journal", None))


def _read_service_log_result(service: str, lines: int, level: str = "", query: str = "") -> dict[str, Any]:
    safe_lines = max(50, min(int(lines), 2000))
    kind, path = _log_source(service)
    status = "ok"
    detail = ""
    text = ""
    source = path or _service_unit(service)
    if kind == "file":
        from log_reader import tail_lines
        target = Path(path or "")
        try:
            raw, truncated = tail_lines(target, safe_lines)
            text = "".join(raw)
            status = "empty" if not text else "ok"
            detail = "Файл пуст." if not text else "Файл прочитан."
        except FileNotFoundError:
            status = "not_found"
            detail = f"Файл не найден: {target}"
            text = detail
            truncated = False
        except PermissionError:
            status = "permission"
            detail = f"Нет прав на чтение: {target}"
            text = detail
            truncated = False
        except OSError as exc:
            status = "error"
            detail = f"Не удалось прочитать файл: errno={exc.errno}"
            text = detail
            truncated = False
    elif kind == "push":
        try:
            rows = push_service.panel_logs(config.DB_PATH, safe_lines, "")
            text = "\n".join(f"{item.get('created_at','')} [PUSH] {item.get('event','')} {item.get('message','')}" for item in rows)
            status = "empty" if not text else "ok"
            detail = "Push-журнал пуст." if not text else f"Получено записей: {len(rows)}."
        except Exception as exc:
            status = "error"
            detail = f"Журнал Push недоступен: {type(exc).__name__}: {exc}"
            text = detail
            truncated = False
    else:
        try:
            result = subprocess.run(
                ["journalctl", "-u", _service_unit(service), "-n", str(safe_lines), "--no-pager", "-o", "cat"],
                capture_output=True, text=True, timeout=8, check=False,
            )
            text = ((result.stdout or "") + (result.stderr or ""))[-40000:]
            if result.returncode != 0:
                status = "error"
                detail = f"journalctl завершился с кодом {result.returncode}."
                text = text or detail
            elif not text.strip():
                status = "empty"
                detail = f"Журнал systemd { _service_unit(service) } пуст."
            else:
                status = "ok"
                detail = f"Прочитан systemd-журнал {_service_unit(service)}."
            truncated = False
        except FileNotFoundError:
            status = "error"
            detail = "Команда journalctl не найдена."
            text = detail
            truncated = False
        except Exception as exc:
            status = "error"
            detail = f"Журнал systemd недоступен: {type(exc).__name__}: {exc}"
            text = detail
            truncated = False
    if level:
        text = "\n".join(line for line in text.splitlines() if level.lower() in line.lower())
    if query:
        needle = query.lower()
        text = "\n".join(line for line in text.splitlines() if needle in line.lower())
    if not text:
        status = "empty"
        detail = "После применения фильтров подходящих строк нет."
        text = "Журнал пуст после применения фильтров.\n" + detail
    from log_security import redact
    text = redact(str(text))
    detail = redact(str(detail))
    return {"status": status, "detail": detail, "source": source, "kind": kind, "text": text, "truncated": bool(locals().get("truncated", False))}


def _read_service_logs(service: str, lines: int, level: str = "", query: str = "") -> str:
    return str(_read_service_log_result(service, lines, level, query).get("text") or "")


@app.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, actor: str = "", action: str = "", q: str = "", limit: int = 200):
    require_auth(request)
    filters = AuditFilter.from_request(actor, action, q, limit)
    with database() as connection:
        rows = read_audit_entries(connection, filters)
        actions = [row[0] for row in connection.execute("SELECT DISTINCT action FROM audit_log WHERE action IS NOT NULL AND action<>'' ORDER BY action LIMIT 200").fetchall()]
    actor, action, q, safe_limit = filters
    rows_html = []
    for row in rows:
        details = audit_details_label(row[4], row[3])
        rows_html.append(
            f'<tr><td>{html.escape(fmt_audit_timestamp(row[1]))}</td>'
            f'<td><span class="badge good">{html.escape(str(row[2] or "system"))}</span></td>'
            f'<td><span class="audit-action-label">{html.escape(audit_action_label(row[3]))}</span></td>'
            f'<td class="audit-details">{html.escape(details)}</td></tr>'
        )
    options = ''.join(f'<option value="{html.escape(str(item), quote=True)}" {"selected" if action == str(item) else ""}>{html.escape(audit_action_label(item))}</option>' for item in actions)
    body = f'''<header><div><h1>Журнал аудита</h1><div class="subtitle">Кто, когда и что изменил или отправил. Время показано по часовому поясу панели: {html.escape(panel_timezone_name())}. Новые записи сверху.</div></div><a class="button secondary" href="/audit">Сбросить фильтры</a></header>
<form class="audit-filters" method="get"><input aria-label="Администратор" name="actor" value="{html.escape(actor, quote=True)}" placeholder="Администратор / actor"><select name="action" aria-label="Действие"><option value="">Все действия</option>{options}</select><input type="search" aria-label="Поиск по деталям" name="q" value="{html.escape(q, quote=True)}" placeholder="Поиск по деталям" inputmode="search" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" aria-autocomplete="none" enterkeyhint="search" data-1p-ignore="true" data-lpignore="true" data-bwignore="true" data-form-type="other"><input name="limit" type="number" aria-label="Количество записей" value="{safe_limit}" min="25" max="1000"><button>Фильтровать</button></form>
<div class="card table-wrap audit-table-wrap"><table><thead><tr><th>Дата</th><th>Кто</th><th>Действие</th><th>Детали</th></tr></thead><tbody>{''.join(rows_html) or '<tr><td colspan="4">Записей не найдено.</td></tr>'}</tbody></table></div>'''
    return page(request, "Аудит", body, "audit")


@app.get("/api/audit", response_class=JSONResponse)
def audit_api(request: Request, actor: str = "", action: str = "", q: str = "", limit: int = 200):
    require_auth(request)
    filters = AuditFilter.from_request(actor, action, q, limit)
    with database() as connection:
        rows = read_audit_entries(connection, filters)
    return {"items": [{**dict(row), "created_at": fmt_audit_timestamp(row[1]), "action_label": audit_action_label(row[3]), "details_label": audit_details_label(row[4], row[3])} for row in rows]}


@app.get("/reminders", response_class=HTMLResponse)
def reminders_page(request: Request):
    require_auth(request)
    configured = sorted({int(x) for x in getattr(config, "REMINDER_DAYS", [7, 3, 1, 0]) if int(x) >= 0}, reverse=True)
    with database() as connection:
        rows = connection.execute(
            "SELECT action, details, created_at FROM audit_log WHERE action='reminder_sent' ORDER BY id DESC LIMIT 300"
        ).fetchall()
        identity_rows = connection.execute(
            "SELECT tg_id,username,notes FROM users WHERE tg_id>0"
        ).fetchall()
    identity_by_id = {
        int(item[0]): {"tg_id": int(item[0]), "username": item[1], "notes": item[2]}
        for item in identity_rows
    }
    total = len(rows)
    by_bucket: dict[int, int] = {}
    recent_html = []
    for row in rows:
        days = None; tg_id = 0
        try:
            payload = json.loads(str(row[1] or "{}"))
            days = int(payload.get("days")) if payload.get("days") is not None else None
            tg_id = int(payload.get("tg_id") or 0)
        except Exception:
            pass
        if days is not None: by_bucket[days] = by_bucket.get(days, 0) + 1
        # Resolve labels from the current user row in one batch, not from a stale
        # nickname snapshot stored in the historical audit payload.
        identity = identity_by_id.get(tg_id, {"tg_id": tg_id, "username": "", "notes": ""})
        who = billing.get_display_name(identity, tg_id)
        recent_html.append(f'<tr><td>{html.escape(str(row[2] or ""))}</td><td>{html.escape(who)}</td><td>{html.escape("сегодня" if days == 0 else (f"за {days} дн." if days is not None else "—"))}</td></tr>')
    bucket_html = ''.join(f'<span class="badge good">{("сегодня" if day == 0 else f"за {day} дн.")}: {by_bucket.get(day, 0)}</span>' for day in configured)
    body = f'''<header><div><h1>Напоминания</h1><div class="subtitle">Автоматические уведомления о скором окончании подписки.</div></div><span class="badge good">Настроено: {", ".join(map(str, configured)) or "нет"}</span></header>
<div class="grid"><div class="card half"><h2>Текущая схема</h2><p class="muted">Напоминания отправляются один раз на каждый календарный день из списка. В уведомлении есть цена текущего тарифа и кнопки «Продлить подписку» и «Моя подписка».</p><div class="actions">{bucket_html or '<span class="badge warn">Дни не настроены</span>'}</div></div><div class="card half"><h2>Отправлено за последние записи</h2><div class="metric-inline"><strong>{total}</strong><span>зафиксированных напоминаний</span></div><div class="muted">Для каждого отправленного напоминания сохраняется запись в журнале аудита.</div></div><div class="card full table-wrap"><h2>Последние отправки</h2><table><thead><tr><th>Дата</th><th>Пользователь</th><th>Этап</th></tr></thead><tbody>{''.join(recent_html) or '<tr><td colspan="3">Отправок пока нет.</td></tr>'}</tbody></table></div></div>'''
    return page(request, "Напоминания", body, "reminders")


@app.get("/api/backup/live", response_class=JSONResponse)
def backup_live_api(request: Request):
    require_auth(request)
    data = read_live_state()
    if not data:
        data = {"status": "idle", "phase": "—", "progress": 0, "archive": "", "events": []}
    data["running"] = str(data.get("status") or "") in {"running", "created", "delivering", "retry"}
    return data


def _client_error_coordinate(value: Any) -> int:
    text = str(value or "0")
    if len(text) > 8 or not text.isascii() or not text.isdecimal():
        return 0
    return min(int(text), 10_000_000)


@app.post("/api/panel/client-errors", response_class=JSONResponse)
async def client_errors_api(request: Request):
    require_auth(request)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    kind = str(payload.get("kind") or "unknown")[:64]
    message = str(payload.get("message") or "")[:3000]
    source = str(payload.get("source") or "")[:500]
    line = _client_error_coordinate(payload.get("line"))
    column = _client_error_coordinate(payload.get("column"))
    LOGGER.error("browser-js-error kind=%s message=%s source=%s line=%s column=%s", kind, message, source, line, column)
    return {"ok": True, "data": {"recorded": True}, "recorded": True}

@app.get("/api/logs", response_class=JSONResponse)
def logs_api(request: Request, service: str = "app", lines: int = 300, level: str = "", q: str = ""):
    require_auth(request)
    service = service if service in {"app", "bot", "web", "backup", "reminders", "update", "github-publish", "github-launcher", "push", "backup-live"} else "app"
    safe_lines = max(50, min(int(lines), 2000))
    if service == "backup-live":
        return {"ok": True, "service": service, "lines": safe_lines, "live": read_live_state()}
    result = _read_service_log_result(service, safe_lines, level, q)
    return {"ok": True, "service": service, "lines": safe_lines, "level": str(level or "")[:40], "q": str(q or "")[:200], **result}


@app.get("/api/logs/download")
def logs_download(request: Request, service: str = "app", lines: int = 1000, level: str = "", q: str = ""):
    require_auth(request)
    service = service if service in {"app", "bot", "web", "backup", "reminders", "update", "github-publish", "github-launcher", "push"} else "app"
    safe_lines = max(50, min(int(lines), 2000))
    text = _read_service_logs(service, safe_lines, level, q)
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(text, media_type="text/plain; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="fargovpn-{service}.log"'})


@app.get("/logs", response_class=HTMLResponse)
def logs(request: Request, service: str = "app", lines: int = 300, level: str = "", q: str = ""):
    require_auth(request)
    service = service if service in {"app", "bot", "web", "backup", "reminders", "update", "github-publish", "github-launcher", "push", "backup-live"} else "app"
    lines = max(50, min(lines, 2000))
    initial_live = read_live_state() if service == "backup-live" else {}
    def selected(key: str) -> str:
        return "selected" if service == key else ""
    state = str(initial_live.get("status") or "idle")
    phase = html.escape(str(initial_live.get("phase") or "—"))
    progress = max(0, min(100, int(initial_live.get("progress") or 0)))
    archive_name = Path(str(initial_live.get("archive") or "")).name if initial_live.get("archive") else "—"
    event_html=[]
    events = initial_live.get("events") if isinstance(initial_live.get("events"), list) else []
    for item in events[-60:]:
        if isinstance(item, dict):
            event_html.append('<div class="backup-live-event"><span>'+html.escape(str(item.get("at") or ""))+'</span><b>'+html.escape(str(item.get("phase") or ""))+'</b><span>'+html.escape(str(item.get("message") or ""))+'</span></div>')
    body = f'''<header><div><h1>Журналы</h1><div class="subtitle">Последние сообщения systemd · для бэкапов доступен отдельный лёгкий live-процесс</div></div></header>
{'<p><a class="button secondary" href="/logs/holiday">Новогодняя игра · история ходов</a></p>' if _show_holiday_plays() else ''}
<div class="toolbar"><div class="logs-toolbar"><label class="logs-filter"><span>Журнал</span><select id="logs-service" name="service"><option value="app" {selected('app')}>/var/log/vpn_bot.log</option><option value="bot" {selected('bot')}>Telegram-бот · systemd</option><option value="web" {selected('web')}>Веб-панель · systemd</option><option value="update" {selected('update')}>Обновление · live</option><option value="github-publish" {selected('github-publish')}>Загрузка на GitHub</option><option value="github-launcher" {selected('github-launcher')}>GitHub launcher</option><option value="push" {selected('push')}>Push / Service Worker</option><option value="backup" {selected('backup')}>Бэкапы</option><option value="backup-live" {selected('backup-live')}>Процесс бэкапа · live</option><option value="reminders" {selected('reminders')}>Напоминания</option></select></label><label class="logs-filter"><span>Строк</span><select id="logs-lines"><option value="100" {"selected" if lines==100 else ""}>100</option><option value="500" {"selected" if lines==500 else ""}>500</option><option value="1000" {"selected" if lines==1000 else ""}>1000</option><option value="2000" {"selected" if lines>=2000 else ""}>2000</option></select></label><label class="logs-filter"><span>Уровень</span><select id="logs-level"><option value="" {"selected" if not level else ""}>Все</option><option value="ERROR">ERROR</option><option value="WARNING">WARNING</option><option value="INFO">INFO</option><option value="DEBUG">DEBUG</option></select></label><label class="logs-filter"><span>Фильтр</span><input id="logs-query" value="{html.escape(str(q or ""), quote=True)}" placeholder="текст / job-id"></label><button id="logs-refresh" type="button" class="secondary">Обновить</button><label class="logs-check"><input id="logs-auto" type="checkbox"> авто 2 сек</label><span id="logs-loading" class="muted" aria-live="polite"></span><button id="logs-retry" type="button" class="button secondary small" hidden>Повторить</button><a id="logs-download" class="button secondary small" href="{html.escape(public_path('/api/logs/download?service=app&lines=300'), quote=True)}" download>Скачать</a></div></div>
<div id="backup-live-panel" class="card" style="display:{'block' if service == 'backup-live' else 'none'}"><div class="section-title"><h2>Процесс текущего/последнего бэкапа</h2><span id="backup-live-status" class="badge">{html.escape(state)}</span></div><div class="muted" id="backup-live-archive">Архив: {html.escape(archive_name)}</div><div class="muted" id="backup-live-phase" style="margin-top:6px">Этап: {phase}</div><div class="progress large" style="margin-top:12px"><span id="backup-live-progress-bar" style="width:{progress}%"></span></div><div class="progress-meta"><span id="backup-live-progress-text">{progress}%</span><span>опрос 1 сек. только при открытом live-разделе</span></div><div id="backup-live-events" class="backup-live-events">{''.join(event_html) or '<div class="muted">Событий пока нет.</div>'}</div></div>
<pre id="logs-output" class="auto-scroll-bottom" style="display:{'none' if service == 'backup-live' else 'block'}">{'Нажмите «Обновить» или дождитесь автоматической загрузки…' if service != 'backup-live' else ''}</pre>'''
    script = f'<script src="{html.escape(public_path("/static/logs.js"), quote=True)}?v={_panel_asset_version()}" defer></script>'
    return page(request, "Журналы", body, "logs", script)


def replace_assignment(text: str, name: str, value: Any) -> str:
    line = f"{name} = {value!r}"
    pattern = rf"(?m)^{re.escape(name)}\s*=.*$"
    return re.sub(pattern, lambda _: line, text) if re.search(pattern, text) else text.rstrip() + "\n" + line + "\n"


def save_config_values(values: dict[str, Any]) -> None:
    from config_store import config_write_lock
    with config_write_lock(CONFIG_PATH):
        _save_config_values_locked(values)


def _save_config_values_locked(values: dict[str, Any]) -> None:
    """Atomically update config.py; TLS certificate settings are owned by the external HTTPS reverse proxy."""
    values = dict(values)
    values["WEB_REVERSE_PROXY"] = True
    values["WEB_HOST"] = "127.0.0.1"
    values["WEB_SOCKET_PATH"] = "/run/vpn-service/fargovpn.sock"
    values["WEB_COOKIE_HTTPS_ONLY"] = True
    values["WEB_TRUST_PROXY_HEADERS"] = True
    text = CONFIG_PATH.read_text(encoding="utf-8")
    backup = CONFIG_PATH.with_name(f"config.py.before_web_{int(time.time())}")
    shutil.copy2(CONFIG_PATH, backup)
    try:
        os.chmod(backup, 0o600)
        old_backups = sorted(
            CONFIG_PATH.parent.glob("config.py.before_web_*"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for stale_backup in old_backups[5:]:
            stale_backup.unlink(missing_ok=True)
    except OSError as error:
        LOGGER.warning("Не удалось обслужить резервные копии config.py: %s", error)
    # Remove obsolete app-side TLS settings when an old installation is edited.
    for key, value in values.items():
        text = replace_assignment(text, key, value)
    compile(text, str(CONFIG_PATH), "exec")
    temporary = CONFIG_PATH.with_suffix(".py.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.chmod(temporary, 0o600)
        # Verify the actual serialized values, including tokens, before replacing
        # the live config. Never include secret values in error messages.
        import ast
        assignments = {}
        for node in ast.parse(temporary.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in values:
                        assignments[target.id] = ast.literal_eval(node.value)
        if any(assignments.get(key) != value for key, value in values.items()):
            raise RuntimeError("Проверка записанных параметров config.py не пройдена")
        temporary.replace(CONFIG_PATH)
    finally:
        temporary.unlink(missing_ok=True)
    for key, value in values.items():
        setattr(config, key, value)
    invalidate_snapshot_cache()
    update_manager.invalidate_update_cache()


def schedule_restart(units: list[str], delay: int = 2) -> None:
    safe_units = [unit for unit in units if re.fullmatch(r"[A-Za-z0-9_.@*-]+", unit)]
    if not safe_units:
        return
    # systemd must own the delayed job: a child of vpn-service-web is killed
    # when that service restarts. Restart the web panel last.
    safe_units.sort(key=lambda unit: unit.removesuffix(".service") == "vpn-service-web")
    result = subprocess.run(
        ["systemd-run", f"--unit=fargovpn-settings-{secrets.token_hex(6)}",
         f"--on-active={max(1, delay)}s", "--collect", "--property=Type=oneshot",
         "/usr/bin/systemctl", "restart", *safe_units],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if result.returncode:
        raise RuntimeError("Не удалось запланировать перезапуск служб: " + (result.stderr or result.stdout).strip()[:300])


def _config_text(name: str, default: Any = "") -> str:
    return html.escape(str(getattr(config, name, default) or ""), quote=True)


BOT_COMMUNITY_URL_DEFAULT = "https://t.me/fargovpn"


def _validate_bot_community_url(value: Any) -> str:
    """Accept a public Telegram username link, or blank to hide the bot button."""
    supplied = str(value or "")
    raw = supplied.strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        path = parsed.path
        username = path.strip("/")
        public_username = (
            path in (f"/{username}", f"/{username}/")
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username) is not None
        )
        private_invite = re.fullmatch(r"/\+[A-Za-z0-9_-]{8,128}", path) is not None
        joinchat_invite = re.fullmatch(r"/joinchat/[A-Za-z0-9_-]{8,128}", path) is not None
        valid = (
            len(raw) <= 255
            and all(char.isprintable() for char in supplied)
            and not any(char.isspace() for char in raw)
            and parsed.scheme.lower() == "https"
            and parsed.netloc.lower() == "t.me"
            and parsed.username is None
            and parsed.password is None
            and parsed.port is None
            and (public_username or private_invite or joinchat_invite)
        )
    except (ValueError, TypeError):
        valid = False
        username = ""
    if not valid:
        raise HTTPException(400, "Укажите ссылку сообщества https://t.me/имя или ссылку-приглашение, либо оставьте поле пустым")
    canonical_path = f"/{username}" if public_username else parsed.path
    return f"https://t.me{canonical_path}" + (f"?{parsed.query}" if parsed.query else "") + (f"#{parsed.fragment}" if parsed.fragment else "")


def _bot_community_url_from_form(form) -> str:
    # Missing fields occur in older settings forms; preserve the configured value.
    raw = form["bot_community_url"] if "bot_community_url" in form else getattr(config, "BOT_COMMUNITY_URL", BOT_COMMUNITY_URL_DEFAULT)
    return _validate_bot_community_url(raw)


def _bot_new_year_field() -> str:
    from services import holiday_limit
    maximum = holiday_limit.read()
    limits = "".join(f'<option value="{i}"{" selected" if maximum == i else ""}>{i}</option>'
                     for i in range(1, 10))
    mode = str(getattr(config, "BOT_NEW_YEAR_THEME", "auto")).strip().lower()
    choices = (("auto", "По календарю"), ("on", "Всегда"), ("off", "Выключено"))
    options = "".join(
        f'<option value="{key}"{" selected" if mode == key else ""}>{text}</option>'
        for key, text in choices
    )
    greeting = "С наступающим Новым годом!" if now_local().month == 12 else "С Новым годом!"
    return (
        '<div class="setting bot-season"><label for="setting-bot_new_year_theme">Новогодняя тема Telegram</label>'
        f'<select name="bot_new_year_theme" id="setting-bot_new_year_theme" aria-describedby="season-help">{options}</select>'
        '<div class="muted" id="season-help">По календарю — с 15 декабря по 10 января включительно, по времени сервиса. '
        'Оформление появится при следующем открытии меню пользователем или администратором. '
        'Вместе с темой включается игра «Угадай число». Играть могут участники с действующей подпиской. '
        'За совпадение добавляется 1 день. В семье выигрыши складываются. При бессрочной подписке доступна VIP-игра без начисления дней.</div>'
        f'<details class="bot-season-example"{" hidden" if mode == "off" else ""}>'
        '<summary>Пример праздничного меню</summary>'
        '<div class="bot-season-grid">'
        '<div><div class="bot-season-bubble"><strong>🎄 <span data-season-service>'
        f'{_config_text("SERVICE_NAME", "FargoVPN")}</span></strong><br>{greeting}'
        '<div aria-hidden="true">🔵 ─ ✧ ─ 🟢 ─ ✧ ─ 🔵</div></div>'
        '<div class="bot-season-keys"><span>🎄 Моя подписка</span><span>🔄 Продлить</span></div><div class="bot-season-keys"><span>🎁 Угадай число · +1 день</span></div></div>'
        '<div><div class="bot-season-bubble"><strong>🎄 Админ-панель · <span data-season-service>'
        f'{_config_text("SERVICE_NAME", "FargoVPN")}</span></strong>'
        '<div aria-hidden="true">🔵 ─ ✧ ─ 🟢 ─ ✧ ─ 🔵</div></div>'
        '<div class="bot-season-keys"><span>❄️ Сводка</span><span>👥 Пользователи</span></div></div>'
        '</div><div class="muted">Показаны первые кнопки меню. Цвета зависят от приложения Telegram.</div>'
        '</details></div>'
        '<div class="setting"><label for="setting-holiday-limit">Попыток в день на игрока</label>'
        f'<select id="setting-holiday-limit" name="holiday_attempts" aria-describedby="attempts-info">{limits}</select>'
        '<div class="muted" id="attempts-info">Новый день начинается в полночь по времени сервиса. Уже сделанные ходы учитываются. Если увеличить лимит с 1 до 3, после первого хода останется ещё два.</div></div>'
        '<div class="setting"><input type="hidden" name="holiday_win_telegram_present" value="1">'
        '<div class="check-row"><label for="holiday-win-telegram">'
        '<input type="checkbox" name="holiday_win_telegram" value="1" id="holiday-win-telegram" '
        f'{_config_checked("HOLIDAY_WIN_TELEGRAM_ENABLED", True)} aria-describedby="holiday-win-help"> '
        'Сообщать администраторам о выигрышах в Telegram</label></div>'
        '<div class="muted" id="holiday-win-help">Бот напишет после начисления дня. Если число угадал VIP-игрок, '
        'придёт сообщение с пометкой «без начисления». Push настраивается отдельно во вкладке «Уведомления».</div></div>'
    )


def _bot_community_url_field() -> str:
    value = _config_text("BOT_COMMUNITY_URL", BOT_COMMUNITY_URL_DEFAULT)
    return (
        '<div class="setting"><label for="setting-bot_community_url">Ссылка Telegram-сообщества</label>'
        f'<input id="setting-bot_community_url" type="url" inputmode="url" name="bot_community_url" '
        f'value="{value}" maxlength="255" placeholder="https://t.me/fargovpn">'
        '<div class="muted">HTTPS-ссылка на группу или сообщество Telegram: публичная ссылка https://t.me/имя, '
        'https://t.me/+приглашение или https://t.me/joinchat/приглашение. Пустое поле скрывает кнопку в меню бота.</div></div>'
    )


def _config_checked(name: str, default: bool = False) -> str:
    return "checked" if bool(getattr(config, name, default)) else ""


def _whitelist_settings_fields() -> str:
    fields = []
    for key, name, label, default in whitelist_help.FIELDS:
        fields.append(
            f'<div class="setting"><label for="setting-{html.escape(name, quote=True)}">'
            f'{html.escape(label)}</label><input id="setting-{html.escape(name, quote=True)}" '
            f'type="url" inputmode="url" name="{html.escape(name, quote=True)}" '
            f'value="{_config_text(key, default)}" maxlength="1000"></div>'
        )
    return "\n".join(fields)


def _whitelist_form_values(form) -> dict[str, str]:
    values = {}
    for key, name, label, default in whitelist_help.FIELDS:
        # Old forms and settings integrations omit these fields. Do not erase
        # their saved URLs; an explicitly submitted empty field hides a link.
        raw = form[name] if name in form else getattr(config, key, default)
        try:
            values[key] = whitelist_help.safe_url(raw)
        except ValueError as error:
            raise HTTPException(400, f"{label}: {error}") from error
    return values


def _password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    iterations = 260_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest}"


def _http_url(
    value: str,
    label: str,
    *,
    allow_empty: bool = False,
    trailing_slash: bool = False,
) -> str:
    clean = str(value or "").strip()
    if not clean and allow_empty:
        return ""
    parts = urlsplit(clean)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise HTTPException(400, f"{label}: нужен полный URL с http:// или https://")
    if parts.username or parts.password:
        raise HTTPException(400, f"{label}: логин и пароль нельзя хранить внутри URL")
    if len(clean) > 1000:
        raise HTTPException(400, f"{label}: URL слишком длинный")
    return clean.rstrip("/") + "/" if trailing_slash else clean.rstrip("/")


def _form_int(form: Any, name: str, default: int, minimum: int, maximum: int, label: str) -> int:
    try:
        value = int(str(form.get(name, default)).strip())
    except (TypeError, ValueError) as error:
        raise HTTPException(400, f"{label}: требуется целое число") from error
    if not minimum <= value <= maximum:
        raise HTTPException(400, f"{label}: допустимо от {minimum} до {maximum}")
    return value


def _form_float(form: Any, name: str, default: float, minimum: float, maximum: float, label: str) -> float:
    try:
        value = float(str(form.get(name, default)).strip().replace(",", "."))
    except (TypeError, ValueError) as error:
        raise HTTPException(400, f"{label}: требуется число") from error
    if not minimum <= value <= maximum:
        raise HTTPException(400, f"{label}: значение вне допустимого диапазона")
    return value


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    require_auth(request)
    reminder_value = ",".join(map(str, getattr(config, "REMINDER_DAYS", [7, 3, 1, 0])))
    admin_value = ",".join(map(str, getattr(config, "ADMIN_IDS", [])))
    publisher = update_publisher_for_request(request)
    github_setup = can_configure_github(request)
    publisher_username = str(request.session.get("user") or "").strip() if publisher else ""
    role_label = "GitHub Publisher" if publisher else ("GitHub Setup" if github_setup else "GitHub Client")
    role_class = "good" if publisher else "warn"
    subscription_days = int(getattr(config, "SUBSCRIPTION_DAYS", 30))
    xui_ready = bool((str(getattr(config, "MASTER_API_TOKEN", "") or "").strip() or (getattr(config, "XUI_USERNAME", "") and getattr(config, "XUI_PASSWORD", ""))) and str(getattr(config, "BASE_URL", "") or "").strip())
    inbound_status = inbound_selection_status_sync(force=False) if xui_ready else {"ok": False, "items": [], "selected": [], "missing": [], "error": "Сначала сохраните URL и токен либо логин/пароль 3x-ui."}
    inbound_items = inbound_status.get("items", []) if isinstance(inbound_status, dict) else []
    inbound_selected = {int(value) for value in (inbound_status.get("selected", []) if isinstance(inbound_status, dict) else []) if str(value).isdigit()}
    inbound_missing = [int(value) for value in (inbound_status.get("missing", []) if isinstance(inbound_status, dict) else []) if str(value).isdigit()]
    inbound_cards = "".join(
        f'<label class="check-row"><input type="checkbox" name="xui_inbound_ids" value="{int(item["id"])}" {"checked" if int(item["id"]) in inbound_selected else ""}> <span>{html.escape(str(item.get("remark") or ("Inbound " + str(item["id"]))))}</span> <span class="muted">ID {int(item["id"])} · {html.escape(str(item.get("protocol") or "unknown"))}{(" · порт " + str(int(item.get("port") or 0))) if int(item.get("port") or 0) else ""}</span></label>'
        for item in inbound_items if isinstance(item, dict) and int(item.get("id") or 0) > 0
    )
    inbound_error = str(inbound_status.get("error") or "") if isinstance(inbound_status, dict) else ""
    inbound_notice = (f'<div class="notice">Не удалось получить список inbound. Сохранённая конфигурация новых клиентов остаётся без изменений. Причина: {html.escape(inbound_error[:500])}</div>' if inbound_error else '')
    bot_status = service_state("vpn-service-bot.service") if str(getattr(config, "BOT_TOKEN", "") or "").strip() else ""
    bot_notice = (f'<div class="notice bad">Токен сохранён, но бот сейчас не работает: {html.escape(str(bot_status)[:160])}. Проверьте журнал vpn-service-bot.service и /var/log/vpn_bot.log.</div>' if bot_status and not str(bot_status).startswith("active") else '')
    missing_notice = (f'<div class="notice">Сохранённые inbound, которых сейчас нет или они отключены: {html.escape(", ".join(map(str, inbound_missing)))}. При наличии доступных выбранных inbound новые клиенты будут созданы только в них.</div>' if inbound_missing else '')
    publisher_settings = f'''
    <div class="card half">
      <h2>GitHub Releases</h2>
      <div class="notice"><b>Текущая роль:</b> {html.escape(role_label)}.<br>Все панели получают обновления из последнего GitHub Release. Публикация доступна назначенной главной панели (<span class="code">{html.escape(publisher_username or 'не назначена')}</span>).</div>
      <div class="setting"><label for="setting-github_api_token">GitHub Personal Access Token</label><input id="setting-github_api_token" type="password" name="github_api_token" placeholder="{'Токен уже сохранён; пусто — не менять' if getattr(config, 'GITHUB_API_TOKEN', '') else 'Введите токен с Contents: write'}" autocomplete="new-password"><div class="muted">Токен не показывается обратно. Для публикации нужен доступ к Contents → Read and write.</div></div>
      <div class="setting"><label for="setting-github_repository_owner">Владелец репозитория</label><input id="setting-github_repository_owner" name="github_repository_owner" value="{html.escape(str(getattr(config, 'GITHUB_REPOSITORY_OWNER', '')))}" required></div>
      <div class="setting"><label for="setting-github_repository_name">Репозиторий</label><input id="setting-github_repository_name" name="github_repository_name" value="{html.escape(str(getattr(config, 'GITHUB_REPOSITORY_NAME', 'FargoVPN')))}" required></div>
      <div class="setting"><label for="setting-github_target_branch">Ветка для tag target</label><input id="setting-github_target_branch" name="github_target_branch" value="{html.escape(str(getattr(config, 'GITHUB_TARGET_BRANCH', 'main')))}" required></div>
    </div>
    <div class="card half">
      <h2>Настройки публикации</h2>
      <div class="setting"><label for="setting-github_release_tag_prefix">Префикс тега</label><input id="setting-github_release_tag_prefix" name="github_release_tag_prefix" value="{html.escape(str(getattr(config, 'GITHUB_RELEASE_TAG_PREFIX', 'v')))}" required></div>
      <div class="setting"><label for="setting-github_release_name_template">Имя релиза</label><input id="setting-github_release_name_template" name="github_release_name_template" value="{html.escape(str(getattr(config, 'GITHUB_RELEASE_NAME_TEMPLATE', 'FargoVPN {version}')))}" required></div>
      <div class="setting"><label for="setting-github_release_asset_name">Имя asset-архива</label><input id="setting-github_release_asset_name" name="github_release_asset_name" value="{html.escape(str(getattr(config, 'GITHUB_RELEASE_ASSET_NAME', 'VPN_Service_Platform_{version}_FULL.tar.gz')))}" required><div class="muted">Поддерживается переменная <span class="code">{{version}}</span>.</div></div>
      <label class="check-row"><input type="checkbox" name="github_release_make_latest" value="1" {_config_checked('GITHUB_RELEASE_MAKE_LATEST', True)}> Делать релиз Latest</label>
      <label class="check-row"><input type="checkbox" name="github_release_draft" value="1" {_config_checked('GITHUB_RELEASE_DRAFT', False)}> Создавать Draft</label>
      <label class="check-row"><input type="checkbox" name="github_release_prerelease" value="1" {_config_checked('GITHUB_RELEASE_PRERELEASE', False)}> Отмечать как Pre-release</label>
      <div class="setting"><label for="setting-update_check_interval">Интервал проверки, секунд</label><input id="setting-update_check_interval" type="number" name="update_check_interval" value="{int(getattr(config, 'UPDATE_CHECK_INTERVAL', 60))}" min="15" max="86400"></div>
      <div class="setting"><label for="setting-update_max_archive_mb">Максимальный архив, МБ</label><input id="setting-update_max_archive_mb" type="number" name="update_max_archive_mb" value="{int(getattr(config, 'UPDATE_MAX_ARCHIVE_MB', 1024))}" min="64" max="4096"></div>
      <div class="setting"><label for="setting-update_stale_job_seconds">Считать задачу зависшей через, сек.</label><input id="setting-update_stale_job_seconds" type="number" name="update_stale_job_seconds" value="{int(getattr(config, 'UPDATE_STALE_JOB_SECONDS', 7200))}" min="900" max="86400"></div>
      <div class="setting"><label for="setting-publish_stale_job_seconds">Считать публикацию GitHub зависшей через, сек.</label><input id="setting-publish_stale_job_seconds" type="number" name="publish_stale_job_seconds" value="{int(getattr(config, 'PUBLISH_STALE_JOB_SECONDS', 1800))}" min="300" max="86400"></div>
    </div>
    ''' if (publisher or github_setup) else ""
    installed_version = html.escape(update_manager.current_version())
    updates_settings_block = f'''
  <section class="setting-section" role="tabpanel" aria-labelledby="settings-tab-updates" id="updates" data-tab-section="updates">
  <div class="grid">
    <div class="card full">
      <h2>Обновления FargoVPN</h2>
      <p>Установлена версия {installed_version}.</p>
      <p class="muted">В центре обновлений можно проверить новую версию, установить её и посмотреть журнал.</p>
      <a class="button secondary" href="{html.escape(public_path("/updates"), quote=True)}">Открыть центр обновлений</a>
    </div>
    {publisher_settings}
  </div>
  </section>
    '''

    panel_push_script = f'<script src="{html.escape(public_path("/static/push.js"), quote=True)}?v={_panel_asset_version()}" defer></script>'

    xui_panel_href = html.escape(
        str(getattr(config, "XUI_PANEL_URL", "") or getattr(config, "BASE_URL", "")).rstrip("/"),
        quote=True,
    )
    bot_panel_href = html.escape(
        str(getattr(config, "BOT_PANEL_URL", "") or "").rstrip("/"),
        quote=True,
    )
    xui_panel_link = (
        f'<a class="button secondary" href="{xui_panel_href}" target="_blank" rel="noopener noreferrer">◈ Открыть 3x-ui</a>'
        if str(getattr(config, "XUI_PANEL_URL", "") or getattr(config, "BASE_URL", "")).strip()
        else ""
    )
    bot_panel_link = (
        f'<a class="button secondary" href="{bot_panel_href}" target="_blank" rel="noopener noreferrer">V Открыть FargoVPN</a>'
        if str(getattr(config, "BOT_PANEL_URL", "") or "").strip()
        else ""
    )

    body = f'''
<header>
  <h1>Настройки</h1>
  <span class="badge {role_class}">{html.escape(role_label)}</span>
</header>
<form id="push-detached" hidden></form><form id="settings-form" data-xui-action="{html.escape(public_path('/settings/xui'), quote=True)}" data-settings-action="{html.escape(public_path('/settings'), quote=True)}" method="post" action="{html.escape(public_path("/settings"), quote=True)}" autocomplete="off" novalidate>
  <input type="hidden" name="csrf_token" value="{html.escape(session_csrf_token(request), quote=True)}">
  <input type="hidden" name="settings_tab" value="bot">
  <nav class="tabs" role="tablist" data-tabs aria-label="Разделы настроек">
    <a role="tab" id="settings-tab-bot" aria-controls="bot" tabindex="-1" data-tab="bot" href="{html.escape(public_path('/settings'), quote=True)}#bot">Бот и сервис</a>
    <a role="tab" id="settings-tab-payment" aria-controls="payment" tabindex="-1" data-tab="payment" href="{html.escape(public_path('/settings'), quote=True)}#payment">Оплата и чеки</a>
    <a role="tab" id="settings-tab-xui" aria-controls="xui" tabindex="-1" data-tab="xui" href="{html.escape(public_path('/settings'), quote=True)}#xui">3x-ui</a>
    <a role="tab" id="settings-tab-security" aria-controls="security" tabindex="-1" data-tab="security" href="{html.escape(public_path('/settings'), quote=True)}#security">Панель и защита</a>
    <a role="tab" id="settings-tab-updates" aria-controls="updates" tabindex="-1" data-tab="updates" href="{html.escape(public_path('/settings'), quote=True)}#updates">Обновления</a>
    <a role="tab" id="settings-tab-notifications" aria-controls="notifications" tabindex="-1" data-tab="notifications" href="{html.escape(public_path('/settings'), quote=True)}#notifications">Уведомления</a>
    <a role="tab" id="settings-tab-data" aria-controls="data" tabindex="-1" data-tab="data" href="{html.escape(public_path('/settings'), quote=True)}#data">Бэкапы и данные</a>
  </nav>

  <section class="setting-section active" role="tabpanel" aria-labelledby="settings-tab-bot" id="bot" data-tab-section="bot">
    <div class="grid">
      <div class="card half">
        <h2>Основные параметры</h2>
        {bot_notice}
        <div class="setting"><label for="setting-service_name">Название сервиса</label><input id="setting-service_name" name="service_name" value="{_config_text('SERVICE_NAME')}" maxlength="100" required></div>
        <div class="setting"><label for="setting-bot_token">Telegram Bot Token</label><input id="setting-bot_token" type="password" name="bot_token" placeholder="Пусто — оставить текущий" autocomplete="new-password"><div class="muted">{'Токен сохранён. ' if str(getattr(config, 'BOT_TOKEN', '') or '').strip() else 'Токен ещё не задан. '}Значение не выводится в браузер; пустое поле оставляет сохранённый токен.</div></div>
        <div class="setting"><label for="setting-admin_ids">Telegram ID администраторов</label><input id="setting-admin_ids" name="admin_ids" value="{html.escape(admin_value)}" placeholder="123456789, 987654321"><div class="muted">Положительные ID через запятую, пробел или точку с запятой.</div></div>
        <div class="setting"><label for="setting-subscription_days">Срок одной покупки, дней</label><input id="setting-subscription_days" type="number" name="subscription_days" value="{subscription_days}" min="1" max="3650" required></div>
      </div>
      <div class="card half">
        <h2>Оформление и тексты бота</h2>
        {_bot_new_year_field()}
        <div class="setting"><label for="setting-bot_welcome_text">Приветствие / текст главного меню</label><textarea id="setting-bot_welcome_text" name="bot_welcome_text" maxlength="3500" placeholder="Пусто — стандартный текст. Можно использовать {{service}}.">{_config_text('BOT_WELCOME_TEXT')}</textarea></div>
        <div class="setting"><label for="setting-bot_support_prompt">Подсказка перед обращением в поддержку</label><textarea id="setting-bot_support_prompt" name="bot_support_prompt" maxlength="1500" placeholder="Пусто — стандартная подсказка.">{_config_text('BOT_SUPPORT_PROMPT')}</textarea></div>
        {_bot_community_url_field()}
        <div class="setting"><label for="setting-faq_incy_url">Ссылка на Incy</label><input id="setting-faq_incy_url" type="text" inputmode="url" name="faq_incy_url" value="{_config_text('FAQ_INCY_URL', 'https://apps.apple.com/ru/app/incy/id6756943388')}"></div>
        <div class="setting"><label for="setting-web_timezone">Часовой пояс панели</label><input id="setting-web_timezone" name="web_timezone" value="{_config_text('WEB_TIMEZONE', 'Asia/Almaty')}" maxlength="100" required><div class="muted">Используется для дат/времени в веб-панели, журнале, подписках и статистике. Например: Asia/Almaty.</div></div>
        <div class="setting"><label for="setting-web_domain">Домен веб-панели</label><input id="setting-web_domain" name="web_domain" value="{_config_text('WEB_DOMAIN')}" placeholder="panel.example.com или example.com"><div class="muted">Имя должно входить в SAN сертификата. При пустом поле панель пытается определить hostname из URL/конфигурации текущего reverse-proxy.</div></div>
        <div class="two">
          <div class="setting"><label for="setting-bot_identity_refresh_seconds">Обновлять Telegram-привязку, сек.</label><input id="setting-bot_identity_refresh_seconds" type="number" name="bot_identity_refresh_seconds" value="{int(getattr(config, 'BOT_IDENTITY_REFRESH_SECONDS', 600))}" min="60" max="86400"></div>
          <div class="setting"><label for="setting-bot_sync_interval_seconds">Синхронизация с 3x-ui, сек.</label><input id="setting-bot_sync_interval_seconds" type="number" name="bot_sync_interval_seconds" value="{int(getattr(config, 'BOT_SYNC_INTERVAL_SECONDS', 3600))}" min="300" max="86400"></div>
        </div>
      </div>
      <div class="card full">
        <h2>Белые списки — ссылки в боте</h2>
        <p>Бесплатные сторонние подборки igareck/vpn-configs-for-russia. Серверы не принадлежат FargoVPN; доступность зависит от оператора и региона.</p>
        <div class="muted">Основные ссылки для Happ — RAW-файлы в формате Happ JSON. Для Incy задаётся отдельная универсальная TXT-подписка. Запасная ссылка — универсальная TXT-подписка. Пустое поле скрывает соответствующую ссылку. После сохранения бот перезапускается и использует новые адреса. Свежие списки загружает само приложение при обновлении подписки.</div>
        <div class="two">{_whitelist_settings_fields()}</div>
      </div>
      <div class="card full">
        <div class="section-title"><h2>Массовая рассылка из веб-панели</h2><a class="button secondary small" href="/broadcast">Открыть рассылку</a></div>
        <div class="two">
          <div class="setting"><label for="setting-broadcast_media_max_mb">Максимальный файл, МБ</label><input id="setting-broadcast_media_max_mb" type="number" name="broadcast_media_max_mb" value="{int(getattr(config, 'BROADCAST_MEDIA_MAX_MB', 45))}" min="1" max="49"><div class="muted">Фото, видео или документ загружается в Telegram один раз, затем используется полученный file_id.</div></div>
          <div class="setting"><label for="setting-broadcast_send_delay_seconds">Пауза между получателями, сек.</label><input id="setting-broadcast_send_delay_seconds" type="number" step="0.01" name="broadcast_send_delay_seconds" value="{float(getattr(config, 'BROADCAST_SEND_DELAY_SECONDS', 0.04)):g}" min="0.02" max="5"><div class="muted">Небольшая пауза снижает риск ограничений Telegram при большой базе.</div></div>
          <div class="setting"><label for="setting-broadcast_stale_seconds">Считать рассылку зависшей через, сек.</label><input id="setting-broadcast_stale_seconds" type="number" name="broadcast_stale_seconds" value="{int(getattr(config, 'BROADCAST_STALE_SECONDS', 7200))}" min="300" max="86400"></div>
        </div>
      </div>
    </div>
  </section>

  <section class="setting-section" role="tabpanel" aria-labelledby="settings-tab-payment" id="payment" data-tab-section="payment">
    <div class="grid">
      <div class="card half">
        <h2>Реквизиты оплаты</h2>
        <div class="setting"><label for="setting-price">Цена за {subscription_days} дней, ₽</label><input id="setting-price" name="price" type="number" value="{int(getattr(config, 'PAYMENT_PRICE', 150))}" min="0" max="10000000"></div>
        <div class="setting"><label for="setting-phone">Телефон / реквизиты</label><input id="setting-phone" name="phone" value="{_config_text('PAYMENT_PHONE')}" maxlength="500"></div>
        <div class="setting"><label for="setting-bank">Банк</label><input id="setting-bank" name="bank" value="{_config_text('PAYMENT_BANK')}" maxlength="200"></div>
        <div class="setting"><label for="setting-receiver">Получатель</label><input id="setting-receiver" name="receiver" value="{_config_text('PAYMENT_RECEIVER')}" maxlength="200"></div>
        <div class="notice">Бот выдаёт ровно выбранный срок подписки. Переплата не увеличивает срок автоматически.</div>
      </div>
      <div class="card half">
        <h2>OCR и автопроверка</h2>
        <div class="check-row"><label><input type="checkbox" name="receipt_ocr_enabled" value="1" {_config_checked('RECEIPT_OCR_ENABLED', True)}> Локально распознавать чеки</label></div>
        <div class="check-row"><label><input type="checkbox" name="receipt_auto_approve" value="1" {_config_checked('RECEIPT_AUTO_APPROVE', True)}> Автоматически подтверждать при успешных фильтрах</label></div>
        <div class="check-row"><label><input type="checkbox" name="receipt_allow_masked_phone" value="1" {_config_checked('RECEIPT_ALLOW_MASKED_PHONE', True)}> Разрешать частично скрытый телефон</label></div>
        <div class="two">
          <div class="setting"><label for="setting-receipt_min_amount">Минимальная сумма, ₽</label><input id="setting-receipt_min_amount" name="receipt_min_amount" type="number" step="0.01" value="{float(getattr(config, 'RECEIPT_MIN_AMOUNT', 150)):g}" min="0" max="10000000"></div>
          <div class="setting"><label for="setting-receipt_max_age_hours">Максимальный возраст, часов</label><input id="setting-receipt_max_age_hours" name="receipt_max_age_hours" type="number" value="{int(getattr(config, 'RECEIPT_MAX_AGE_HOURS', 24))}" min="1" max="168"></div>
        </div>
        <div class="setting"><label for="setting-receipt_aliases">Дополнительные варианты имени</label><textarea id="setting-receipt_aliases" name="receipt_aliases" maxlength="2000" placeholder="Иван И.; И. Иванов">{_config_text('RECEIPT_RECEIVER_ALIASES')}</textarea></div>
      </div>
      <div class="card full">
        <h2>Фильтры и движок OCR</h2>
        <div class="two">
          <div>
            <div class="check-row"><label><input type="checkbox" name="receipt_filter_name" value="1" {_config_checked('RECEIPT_FILTER_NAME', True)}> Проверять имя получателя</label></div>
            <div class="check-row"><label><input type="checkbox" name="receipt_filter_phone" value="1" {_config_checked('RECEIPT_FILTER_PHONE', False)}> Проверять телефон</label></div>
            <div class="check-row"><label><input type="checkbox" name="receipt_filter_amount" value="1" {_config_checked('RECEIPT_FILTER_AMOUNT', True)}> Проверять сумму</label></div>
            <div class="check-row"><label><input type="checkbox" name="receipt_filter_date" value="1" {_config_checked('RECEIPT_FILTER_DATE', False)}> Проверять дату</label></div>
            <div class="check-row"><label><input type="checkbox" name="receipt_filter_status" value="1" {_config_checked('RECEIPT_FILTER_STATUS', True)}> Проверять статус перевода</label></div>
            <input type="hidden" name="receipt_missing_status_present" value="1">
            <div class="check-row"><label><input type="checkbox" name="receipt_allow_missing_status" value="1" {_config_checked('RECEIPT_ALLOW_MISSING_STATUS', True)} aria-describedby="receipt-missing-help"> Мягкая проверка чеков без статуса</label></div>
            <p class="muted" id="receipt-missing-help">Для всех клиентов. Без статуса нужны сумма в рублях не ниже цены тарифа и имя или полный телефон получателя. Если разрешены скрытые телефоны, для двухколоночных квитанций в RUR подойдут совпавшие инициалы и семь видимых цифр номера при свежей дате (не более суток). Эта проверка менее надёжна. По снимку нельзя подтвердить поступление денег. Для строгой проверки оставьте фильтр статуса включённым и отключите мягкий режим.</p>
            <div class="check-row"><label><input type="checkbox" name="receipt_filter_duplicate" value="1" {_config_checked('RECEIPT_FILTER_DUPLICATE', True)}> Блокировать дубликаты</label></div>
          </div>
          <div>
            <div class="setting"><label for="setting-receipt_timezone">Часовой пояс чеков</label><input id="setting-receipt_timezone" name="receipt_timezone" value="{_config_text('RECEIPT_TIMEZONE', 'Asia/Almaty')}" maxlength="100" required></div>
            <div class="setting"><label for="setting-receipt_ocr_languages">Языки Tesseract</label><input id="setting-receipt_ocr_languages" name="receipt_ocr_languages" value="{_config_text('RECEIPT_OCR_LANGUAGES', 'rus+eng')}" maxlength="80" required></div>
            <div class="setting"><label for="setting-receipt_ocr_timeout">Тайм-аут одного прохода, сек.</label><input id="setting-receipt_ocr_timeout" name="receipt_ocr_timeout" type="number" value="{int(getattr(config, 'RECEIPT_OCR_TIMEOUT', 20))}" min="5" max="120"></div>
          </div>
        </div>
      </div>
    </div>
  </section>

  <section class="setting-section" role="tabpanel" aria-labelledby="settings-tab-xui" id="xui" data-tab-section="xui">
    <div class="grid">
      <div class="card half xui-connection-card">
        <div class="section-title"><div><h2>Подключение к 3x-ui</h2><div class="muted">Единый адрес панели: браузерный переход и API используют одну настройку.</div></div></div>
        <div class="setting"><label for="setting-xui_panel_url">URL панели 3x-ui</label><input id="setting-xui_panel_url" type="text" inputmode="url" name="xui_panel_url" value="{_config_text('XUI_PANEL_URL', getattr(config, 'BASE_URL', ''))}" placeholder="https://example.com:2053/panel/"><div class="muted">API-токен в ссылку не попадает.</div></div>
        <div class="setting"><label for="setting-readonly-1">Публичный URL FargoVPN</label><input id="setting-readonly-1" type="url" value="{html.escape(cabinet_service.public_web_base_url() or "")}" readonly><div class="muted">Адрес формируется автоматически: HTTPS 443 + уникальный путь. Он используется кнопками «Кабинет» и «Сообщения»; отдельный порт не настраивается.</div></div>
        <div class="setting"><label for="setting-sub_url">Базовый URL подписок</label><input id="setting-sub_url" type="text" inputmode="url" name="sub_url" value="{_config_text('SUB_BASE_URL')}"></div>
        <div class="setting"><label for="setting-api_token">API-токен 3x-ui</label><input id="setting-api_token" type="password" name="api_token" placeholder="Пусто — оставить текущий" autocomplete="new-password"><div class="muted">{'Токен сохранён. ' if str(getattr(config, 'MASTER_API_TOKEN', '') or '').strip() else 'Токен ещё не задан. '}Значение не выводится в браузер; пустое поле оставляет сохранённый токен.</div></div>
        <div class="setting"><label for="setting-xui_username">Логин 3x-ui (cookie-сессия, если токен не поддерживается)</label><input id="setting-xui_username" name="xui_username" value="{_config_text('XUI_USERNAME')}" autocomplete="off"></div>
        <div class="setting"><label for="setting-xui_password">Пароль 3x-ui</label><input id="setting-xui_password" type="password" name="xui_password" placeholder="Пусто — оставить текущий" autocomplete="new-password"></div>
        <div class="check-row"><label><input type="checkbox" name="xui_verify_tls" value="1" {_config_checked('XUI_VERIFY_TLS', True)}> Проверять TLS-сертификат 3x-ui</label></div>
        <button type="submit" formaction="{html.escape(public_path('/settings/xui'), quote=True)}">Сохранить подключение 3x-ui</button>
        <div class="integration-actions">{xui_panel_link}{bot_panel_link}</div>
      </div>
      <div class="card full">
        <div class="section-title"><div><h2>Инбаунды для новых клиентов</h2><div class="muted">Настройка применяется только при создании нового клиента/подписки. Существующие клиенты не перебиндиваются.</div></div></div>
        {inbound_notice}{missing_notice}
        <div class="setting"><input type="hidden" name="xui_inbound_selection_present" value="1"><input type="hidden" name="xui_inbound_form_loaded" value="{'1' if bool(inbound_status.get('ok')) else '0'}"><input type="hidden" name="xui_inbound_count" value="{len(inbound_items)}"><div class="muted" style="margin-bottom:8px">По умолчанию выбраны все включённые inbound 3x-ui. Отметьте нужные строки и сохраните настройки. Должен остаться хотя бы один выбранный inbound.</div>{inbound_cards or '<div class="notice">Активные inbound сейчас не обнаружены.</div>'}</div>
      </div>
      <div class="card half">
        <h2>Синхронизация и уведомления</h2>
        <div class="setting"><label for="setting-cache_seconds">Кэш снимка 3x-ui, секунд</label><input id="setting-cache_seconds" name="cache_seconds" type="number" value="{int(getattr(config, 'XUI_CACHE_SECONDS', 15))}" min="1" max="300"></div>
        <div class="setting"><label for="setting-reminder_days">Дни напоминаний</label><input id="setting-reminder_days" name="reminder_days" value="{html.escape(reminder_value)}" required><div class="muted">Например: 7, 3, 1, 0.</div></div>
        <div class="notice">Общий трафик берётся из счётчиков inbound. Сумма по пользователям используется только для детализации и не складывает дубли одного клиента.</div>
      </div>
    </div>
  </section>

  <section class="setting-section" role="tabpanel" aria-labelledby="settings-tab-security" id="security" data-tab-section="security">
    <div class="grid">
      <div class="card full">
        <h2>HTTPS / 443 и защита панели</h2>
        <div class="notice">TLS завершается внешним HTTPS reverse proxy на порту 443. FargoVPN не открывает отдельный публичный TCP-порт и не терминирует TLS самостоятельно. Публичный адрес панели использует отдельный уникальный путь на этом же HTTPS 443. Сертификат выбранного домена остаётся под управлением внешнего reverse proxy и системного Let's Encrypt.</div>
        <div class="two">
          <div class="setting"><label for="setting-readonly-2">Домен HTTPS</label><input id="setting-readonly-2" value="{_config_text('WEB_DOMAIN') or _config_text('WEB_TLS_SERVER_NAME')}" readonly></div>
          <div class="setting"><label for="setting-readonly-3">Публичный путь FargoVPN</label><input id="setting-readonly-3" value="{html.escape(str(getattr(config, 'WEB_PUBLIC_PREFIX', '') or ''))}" readonly></div>
        </div>
        <div class="notice">Отдельная выдача/выбор TLS-сертификата для FargoVPN отключены, чтобы не конфликтовать с внешней TLS-конфигурацией сервера. Для проверки существующего сертификата используйте диагностику сервера.</div>
        <div class="card" style="margin-top:16px">
          <h3>Параметры защиты веб-панели</h3>
          <div class="two">
            <div class="setting"><label for="setting-web_username">Логин панели</label><input id="setting-web_username" name="web_username" value="{_config_text('WEB_USERNAME', 'admin')}" maxlength="100" required></div>
            <div class="setting"><label for="setting-web_password">Новый пароль</label><input id="setting-web_password" type="password" name="web_password" placeholder="Пусто — оставить текущий" autocomplete="new-password"></div>
            <div class="setting"><label for="setting-web_password_confirm">Подтверждение пароля</label><input id="setting-web_password_confirm" type="password" name="web_password_confirm" placeholder="Только при смене пароля" autocomplete="new-password"></div>
            <div class="setting">
              <input type="hidden" name="revoke_passkeys_present" value="1">
              <label class="check-row"><input type="checkbox" name="revoke_passkeys" value="1" checked> Отозвать все ключи</label>
              <div class="muted">Только при смене пароля. Для входа по Face ID или Touch ID потребуется заново добавить устройство.</div>
            </div>
            <div class="setting"><label for="setting-web_session_max_age_seconds">Срок сессии, сек.</label><input id="setting-web_session_max_age_seconds" type="number" name="web_session_max_age_seconds" value="{int(getattr(config, 'WEB_SESSION_MAX_AGE_SECONDS', 604800))}" min="900" max="604800"></div>
            <div class="setting"><label for="setting-web_login_max_attempts">Максимум ошибок входа</label><input id="setting-web_login_max_attempts" type="number" name="web_login_max_attempts" value="{int(getattr(config, 'WEB_LOGIN_MAX_ATTEMPTS', 5))}" min="2" max="20"></div>
            <div class="setting"><label for="setting-web_login_window_seconds">Окно ошибок, сек.</label><input id="setting-web_login_window_seconds" type="number" name="web_login_window_seconds" value="{int(getattr(config, 'WEB_LOGIN_WINDOW_SECONDS', 900))}" min="30" max="86400"></div>
            <div class="setting"><label for="setting-web_login_block_seconds">Первая блокировка, сек.</label><input id="setting-web_login_block_seconds" type="number" name="web_login_block_seconds" value="{int(getattr(config, 'WEB_LOGIN_BLOCK_SECONDS', 900))}" min="30" max="86400"></div>
            <div class="setting"><label for="setting-web_login_max_block_seconds">Максимальная блокировка, сек.</label><input id="setting-web_login_max_block_seconds" type="number" name="web_login_max_block_seconds" value="{int(getattr(config, 'WEB_LOGIN_MAX_BLOCK_SECONDS', 86400))}" min="30" max="604800"></div>
            <div class="setting"><label for="setting-web_login_security_retention_days">Хранить журнал входов, дней</label><input id="setting-web_login_security_retention_days" type="number" name="web_login_security_retention_days" value="{int(getattr(config, 'WEB_LOGIN_SECURITY_RETENTION_DAYS', 30))}" min="1" max="365"></div>
          </div>
          <div class="check-row"><label><input type="checkbox" checked disabled> Только HTTPS-cookie</label><div class="muted">Фиксировано: панель работает за HTTPS reverse proxy.</div></div>
          <div class="check-row"><label><input type="checkbox" checked disabled> Доверять X-Forwarded-* от reverse proxy</label><div class="muted">Фиксировано для внешнего HTTPS reverse proxy.</div></div>
        </div>
      </div>
    </div>
  </section>
  {updates_settings_block}
  <section class="setting-section" role="tabpanel" aria-labelledby="settings-tab-notifications" id="notifications" data-tab-section="notifications">
    <div class="grid">
      {panel_server_alerts.form(config)}
      <div class="card full">
        <h2>Браузерные и PWA уведомления</h2>
        <div class="notice">Подключите этот браузер по HTTPS. На iPhone сначала добавьте панель на экран «Домой» и откройте её с иконки. Тест придёт на все подключённые устройства вашей учётной записи.</div>
        <div class="two">
          <div class="setting"><label>Состояние</label><div id="panel-push-status" class="badge">Не проверено</div><div id="panel-push-help" class="muted" style="margin-top:8px">Нажмите «Проверить», чтобы получить фактическое состояние.</div></div>
          <div class="setting"><label for="setting-readonly-4">Публичный адрес Service Worker</label><input id="setting-readonly-4" value="{html.escape(str(request.base_url).rstrip('/') + public_path('/service-worker.js'), quote=True)}" readonly><a href="{html.escape(public_path('/service-worker.js'), quote=True)}" target="_blank" rel="noopener">Открыть Service Worker</a></div>
        </div>
        <div class="actions push-actions" style="display:flex;flex-wrap:wrap;gap:8px"><button type="button" id="panel-push-enable">Включить</button><button type="button" class="secondary" id="panel-push-test">Тест</button><button type="button" class="secondary" id="panel-push-disable">Выключить</button><button type="button" class="secondary" id="panel-push-check">Проверить</button><button type="button" class="secondary" id="panel-push-log-refresh">Обновить журнал</button></div>
        {panel_notifications.form()}
        <div class="setting" style="margin-top:16px"><label>Журнал Push / Service Worker</label><pre id="panel-push-log" class="log-output" data-auto-scroll-bottom style="max-height:360px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere">Загрузка…</pre><div class="muted">Здесь фиксируются ответы backend и основные этапы регистрации браузерной подписки. Секреты и приватный VAPID-ключ в журнал не записываются.</div></div>
        <div class="setting" style="margin-top:16px"><label>Лог приложения</label><div class="muted">Файл: <span class="code">{html.escape(str(getattr(config, "APP_LOG_PATH", "/var/log/vpn_bot.log")))}</span></div><div class="actions" style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap"><button type="button" class="secondary" id="app-log-refresh">Обновить</button><select id="app-log-limit"><option value="100">Последние 100 строк</option><option value="500" selected>Последние 500 строк</option><option value="1000">Последние 1000 строк</option></select></div><pre id="app-log-output" class="log-output" style="max-height:420px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere">Загрузка…</pre></div>
      </div>
    </div>
  </section>
  <section class="setting-section" role="tabpanel" aria-labelledby="settings-tab-data" id="data" data-tab-section="data">
    <div class="grid">
      <div class="card half">
        <h2>Бэкапы</h2>
        <div class="two">
          <div class="setting"><label for="setting-backup_keep_days">Хранить локально, дней</label><input id="setting-backup_keep_days" type="number" name="backup_keep_days" value="{int(getattr(config, 'BACKUP_KEEP_DAYS', 14))}" min="1" max="365"></div>
          <div class="setting"><label for="setting-backup_interval_days">Интервал бэкапа, дней</label><input id="setting-backup_interval_days" type="number" name="backup_interval_days" value="{int(getattr(config, 'BACKUP_INTERVAL_DAYS', 3))}" min="1" max="30"><div class="muted">Служба проверяет необходимость ежедневно, но новый архив создаётся только по этому интервалу.</div></div>
          <div class="setting"><label for="setting-backup_retry_interval_seconds">Повтор неудачной доставки, сек.</label><input id="setting-backup_retry_interval_seconds" type="number" name="backup_retry_interval_seconds" value="{int(getattr(config, 'BACKUP_RETRY_INTERVAL_SECONDS', 900))}" min="60" max="86400"></div>
          <div class="setting"><label for="setting-backup_pending_keep_days">Хранить очередь доставки, дней</label><input id="setting-backup_pending_keep_days" type="number" name="backup_pending_keep_days" value="{int(getattr(config, 'BACKUP_PENDING_KEEP_DAYS', 30))}" min="1" max="365"></div>
          <div class="setting"><label for="setting-backup_telegram_part_mb">Часть Telegram, МБ</label><input id="setting-backup_telegram_part_mb" type="number" name="backup_telegram_part_mb" value="{int(getattr(config, 'BACKUP_TELEGRAM_PART_MB', 45))}" min="5" max="49"></div>
        </div>
        <div class="check-row"><label><input type="checkbox" name="backup_telegram" value="1" {_config_checked('BACKUP_TELEGRAM', True)}> Отправлять резервные копии в Telegram</label></div>
        <div class="check-row"><label><input type="checkbox" name="backup_include_venv" value="1" {_config_checked('BACKUP_INCLUDE_VENV', False)}> Включать Python-окружение</label></div>
      </div>
      <div class="card half">
        <h2>Нагрузка и хранение истории</h2>
        <div class="setting"><label for="setting-user_event_keep_days">Хранить чат и действия, дней</label><input id="setting-user_event_keep_days" type="number" name="user_event_keep_days" value="{int(getattr(config, 'USER_EVENT_KEEP_DAYS', 365))}" min="1" max="3650"></div>
        <div class="setting"><label for="setting-user_event_max_rows">Максимум записей истории</label><input id="setting-user_event_max_rows" type="number" name="user_event_max_rows" value="{int(getattr(config, 'USER_EVENT_MAX_ROWS', 250000))}" min="1000" max="5000000"></div>
        <div class="setting"><label for="setting-metrics_store_interval_seconds">Интервал записи метрик, сек.</label><input id="setting-metrics_store_interval_seconds" type="number" name="metrics_store_interval_seconds" value="{int(getattr(config, 'METRICS_STORE_INTERVAL_SECONDS', 60))}" min="15" max="3600"></div>
        <div class="setting"><label for="setting-identity_import_max_mb">Максимум архива импорта ID, МБ</label><input id="setting-identity_import_max_mb" type="number" name="identity_import_max_mb" value="{int(getattr(config, 'IDENTITY_IMPORT_MAX_MB', 512))}" min="10" max="2048"></div>
        <div class="two">
          <div class="setting"><label for="setting-chat_media_max_mb">Максимальный файл в чате, МБ</label><input id="setting-chat_media_max_mb" type="number" name="chat_media_max_mb" value="{int(getattr(config, 'CHAT_MEDIA_MAX_MB', 100))}" min="1" max="2000"></div>
          <div class="setting"><label for="setting-chat_media_cache_days">Хранить кэш медиа, дней</label><input id="setting-chat_media_cache_days" type="number" name="chat_media_cache_days" value="{int(getattr(config, 'CHAT_MEDIA_CACHE_DAYS', 30))}" min="1" max="3650"></div>
          <div class="setting"><label for="setting-chat_media_cache_max_mb">Максимальный кэш медиа, МБ</label><input id="setting-chat_media_cache_max_mb" type="number" name="chat_media_cache_max_mb" value="{int(getattr(config, 'CHAT_MEDIA_CACHE_MAX_MB', 512))}" min="16" max="10240"></div>
        </div>
        <div class="muted">История очищается без тяжёлого VACUUM. Фото и видео кэшируются отдельно и удаляются по возрасту и общему размеру.</div>
      </div>
    </div>
  </section>

  <div class="card full settings-actions" id="settings-save" tabindex="-1">
    <div><strong>После сохранения бот и панель перезапустятся.</strong><div class="muted">Подключение восстановится через несколько секунд.</div></div>
    <button type="submit">Сохранить настройки</button>
  </div>
</form>
<script src="{html.escape(public_path("/static/settings.js"), quote=True)}?v={_panel_asset_version()}" defer></script>
'''
    return page(request, "Настройки", body, "settings", scripts=panel_push_script)




@app.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    require_auth(request, str(form.get("csrf_token") or ""))
    requested_tab = str(form.get("settings_tab") or "bot")
    tab = requested_tab if requested_tab in {"bot", "payment", "xui", "security", "updates", "notifications", "data"} else "bot"
    destination = public_path("/settings") + "?tab=" + tab
    try:
        return await run_in_threadpool(_save_settings, request, form)
    except HTTPException as error:
        # Never expose FastAPI's raw JSON validation document to the human-facing settings form.
        set_flash(request, f"Не удалось сохранить настройки: {error.detail}", "bad")
        return RedirectResponse(destination, 303)
    except Exception as error:
        set_flash(request, f"Не удалось сохранить настройки: {error}", "bad")
        return RedirectResponse(destination, 303)


@app.post("/settings/xui")
async def save_xui_settings(request: Request):
    """Save connection credentials without unrelated settings blocking the form."""
    form = await request.form()
    require_auth(request, str(form.get("csrf_token") or ""))
    destination = public_path("/settings") + "?tab=xui"
    try:
        raw = str(form.get("xui_panel_url") or "").strip()
        if not raw:
            raise HTTPException(400, "Укажите URL панели 3x-ui")
        panel_url = _http_url(raw, "URL панели 3x-ui")
        parts = urlsplit(panel_url)
        path = parts.path.rstrip("/")
        if path.lower().endswith("/panel"):
            panel_url_base = parts._replace(path=path[:-len("/panel")]).geturl()
        else:
            panel_url_base = panel_url
        base_url = _http_url(panel_url_base, "URL API 3x-ui", trailing_slash=True)
        token = str(form.get("api_token") or "").strip()
        if not token and not str(getattr(config, "MASTER_API_TOKEN", "") or "").strip() and not ((str(form.get("xui_username") or "").strip() or getattr(config, "XUI_USERNAME", "")) and (str(form.get("xui_password") or "") or getattr(config, "XUI_PASSWORD", ""))):
            raise HTTPException(400, "Укажите API-токен 3x-ui")
        if len(token) > 2000:
            raise HTTPException(400, "API-токен 3x-ui слишком длинный")
        values = {
            "XUI_PANEL_URL": panel_url,
            "BASE_URL": base_url,
            "MASTER_API_URL": base_url,
            "XUI_VERIFY_TLS": str(form.get("xui_verify_tls") or "") == "1",
            # These fields live in the same 3x-ui settings form and must be
            # persisted by its dedicated formaction as well.
            "XUI_CACHE_SECONDS": _form_int(
                form, "cache_seconds", 15, 1, 300, "Кэш 3x-ui"
            ),
        }
        raw_reminder_days = str(form.get("reminder_days") or "").strip()
        try:
            reminder_days = sorted(
                {int(value) for value in re.split(r"[,;\s]+", raw_reminder_days) if value},
                reverse=True,
            )
        except ValueError as error:
            raise HTTPException(400, "Дни напоминаний должны быть целыми числами") from error
        if not reminder_days or any(day < 0 or day > 365 for day in reminder_days):
            raise HTTPException(400, "Некорректный список дней напоминаний")
        values["REMINDER_DAYS"] = reminder_days
        if token:
            values["MASTER_API_TOKEN"] = token
        if str(form.get("xui_username") or "").strip():
            values["XUI_USERNAME"] = str(form.get("xui_username")).strip()[:200]
        if str(form.get("xui_password") or ""):
            values["XUI_PASSWORD"] = str(form.get("xui_password"))[:2000]
        sub_raw = str(form.get("sub_url") or "").strip()
        values["SUB_BASE_URL"] = _http_url(sub_raw, "URL подписок", allow_empty=True, trailing_slash=True)
        if str(form.get("xui_inbound_form_loaded") or "") == "1" and str(form.get("xui_inbound_count") or "0").isdigit() and int(form.get("xui_inbound_count")) > 0:
            inbound_ids = [int(value) for value in form.getlist("xui_inbound_ids") if str(value).isdigit() and int(value) > 0]
            if not inbound_ids:
                raise HTTPException(400, "Выберите хотя бы один inbound 3x-ui")
            values["XUI_MANAGED_INBOUND_IDS"] = sorted(set(inbound_ids))
        await run_in_threadpool(save_config_values, values)
        audit(str(request.session.get("user") or "web"), "settings_xui_update", ",".join(sorted(values)))
        try:
            schedule_restart(["vpn-service-bot.service", "vpn-service-web.service"], delay=2)
            set_flash(request, "Подключение 3x-ui записано в config.py; службы перезапускаются.")
        except Exception as error:
            set_flash(request, f"Подключение записано, но службы не перезапущены: {error}", "bad")
    except HTTPException as error:
        set_flash(request, f"Не удалось сохранить 3x-ui: {error.detail}", "bad")
    except Exception as error:
        LOGGER.exception("Не удалось сохранить подключение 3x-ui")
        set_flash(request, f"Не удалось сохранить 3x-ui: {error}", "bad")
    return RedirectResponse(destination, 303)


def _save_settings(request: Request, form):

    def text_value(name: str, default: str = "") -> str:
        return str(form.get(name, default) or "").strip()

    def checked(name: str) -> bool:
        return text_value(name) == "1"

    whitelist_values = _whitelist_form_values(form)

    service_name = text_value("service_name")
    if not service_name or len(service_name) > 100:
        raise HTTPException(400, "Название сервиса должно содержать от 1 до 100 символов")

    raw_admin_ids = text_value("admin_ids")
    try:
        admin_ids = sorted({int(value) for value in re.split(r"[,;\s]+", raw_admin_ids) if value})
    except ValueError as error:
        raise HTTPException(400, "Telegram ID администраторов должны быть целыми числами") from error
    if any(value <= 0 for value in admin_ids):
        raise HTTPException(400, "Telegram ID администраторов должны быть положительными")

    web_username = text_value("web_username")
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,64}", web_username):
        raise HTTPException(400, "Логин панели: 3–64 символа, латиница, цифры и . _ @ -")
    web_password = text_value("web_password")
    if web_password:
        if len(web_password) < 10 or len(web_password) > 200:
            raise HTTPException(400, "Новый пароль должен содержать от 10 до 200 символов")
        if web_password != text_value("web_password_confirm"):
            raise HTTPException(400, "Повтор нового пароля не совпадает")

    try:
        reminder_days = sorted(
            {int(value) for value in re.split(r"[,;\s]+", text_value("reminder_days")) if value},
            reverse=True,
        )
    except ValueError as error:
        raise HTTPException(400, "Дни напоминаний должны быть целыми числами") from error
    if not reminder_days or any(day < 0 or day > 365 for day in reminder_days):
        raise HTTPException(400, "Некорректный список дней напоминаний")

    web_timezone = text_value("web_timezone", "Asia/Almaty")
    try:
        ZoneInfo(web_timezone)
    except ZoneInfoNotFoundError as error:
        raise HTTPException(400, "Неизвестный часовой пояс панели") from error

    receipt_timezone = text_value("receipt_timezone", web_timezone)
    try:
        ZoneInfo(receipt_timezone)
    except ZoneInfoNotFoundError as error:
        raise HTTPException(400, "Неизвестный часовой пояс чеков") from error
    web_domain = text_value("web_domain", str(getattr(config, "WEB_DOMAIN", "")))
    tls_server_name = str(getattr(config, "WEB_TLS_SERVER_NAME", "") or "").strip()
    if web_domain:
        if not re.fullmatch(r"(?:\*\.)?[A-Za-z0-9.-]+", web_domain) or len(web_domain) > 253:
            raise HTTPException(400, "Некорректное имя домена веб-панели")
    # TLS is terminated by the external HTTPS reverse proxy on port 443. Legacy form fields are ignored; TLS is terminated by the external HTTPS reverse proxy.
    receipt_languages = text_value("receipt_ocr_languages", "rus+eng")
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", receipt_languages) or len(receipt_languages) > 80:
        raise HTTPException(400, "Некорректный список языков OCR")

    xui_raw = text_value("xui_panel_url")
    xui_panel_url = _http_url(xui_raw, "URL панели 3x-ui") if xui_raw else ""
    api_base_url = xui_panel_url
    if urlsplit(api_base_url).path.rstrip("/").lower().endswith("/panel"):
        parts = urlsplit(api_base_url)
        api_base_url = parts._replace(path=parts.path.rstrip("/")[:-len("/panel")]).geturl()
    base_url = _http_url(api_base_url, "URL API 3x-ui", trailing_slash=True) if api_base_url else ""
    bot_panel_url = ""
    public_domain = str(web_domain or tls_server_name or getattr(config, "WEB_DOMAIN", "") or "").strip()
    public_prefix_value = str(getattr(config, "WEB_PUBLIC_PREFIX", "") or "").strip()
    if public_domain and re.fullmatch(r"/[A-Za-z0-9_-]{8,96}", public_prefix_value):
        bot_panel_url = f"https://{public_domain}{public_prefix_value.rstrip('/')}/"
    sub_raw = text_value("sub_url")
    sub_url = _http_url(sub_raw, "URL подписок", allow_empty=True, trailing_slash=True)
    faq_incy_url = _http_url(text_value("faq_incy_url"), "Ссылка Incy", allow_empty=True)
    current_is_publisher = update_publisher_for_request(request)
    github_configurable = current_is_publisher or (not update_manager.github_token() and "github_repository_owner" in form)
    if not current_is_publisher and update_manager.is_publisher_username(web_username):
        raise HTTPException(403, "Логин главного издателя доступен только главной панели")
    is_publisher = current_is_publisher
    if github_configurable:
        github_owner = text_value("github_repository_owner")
        github_repo = text_value("github_repository_name", "FargoVPN") or "FargoVPN"
        github_branch = text_value("github_target_branch", "main")
        github_tag_prefix = text_value("github_release_tag_prefix", "v")
        github_name_template = text_value("github_release_name_template", "FargoVPN {version}")
        github_asset_template = text_value("github_release_asset_name", "VPN_Service_Platform_{version}_FULL.tar.gz")
    else:
        github_owner = str(getattr(config, "GITHUB_REPOSITORY_OWNER", ""))
        github_repo = str(getattr(config, "GITHUB_REPOSITORY_NAME", "FargoVPN"))
        github_branch = str(getattr(config, "GITHUB_TARGET_BRANCH", "main"))
        github_tag_prefix = str(getattr(config, "GITHUB_RELEASE_TAG_PREFIX", "v"))
        github_name_template = str(getattr(config, "GITHUB_RELEASE_NAME_TEMPLATE", "FargoVPN {version}"))
        github_asset_template = str(getattr(config, "GITHUB_RELEASE_ASSET_NAME", "VPN_Service_Platform_{version}_FULL.tar.gz"))
    if github_owner and not re.fullmatch(r"[A-Za-z0-9-]{1,39}", github_owner):
        raise HTTPException(400, "Владелец GitHub-репозитория указан некорректно")
    if github_repo and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", github_repo):
        raise HTTPException(400, "Имя GitHub-репозитория указано некорректно")
    if not re.fullmatch(r"[A-Za-z0-9_.\-/]{1,255}", github_branch):
        raise HTTPException(400, "Ветка GitHub указана некорректно")
    if not re.fullmatch(r"[A-Za-z0-9._+\- ]{1,64}", github_tag_prefix):
        raise HTTPException(400, "Префикс GitHub tag содержит недопустимые символы")
    if len(github_name_template) > 200 or "{version}" not in github_name_template:
        raise HTTPException(400, "Имя GitHub release должно содержать {version}")
    if len(github_asset_template) > 255 or not github_asset_template.endswith(".tar.gz") or "{version}" not in github_asset_template:
        raise HTTPException(400, "Имя GitHub asset должно содержать {version} и заканчиваться .tar.gz")

    welcome_text = text_value("bot_welcome_text")
    support_prompt = text_value("bot_support_prompt")
    bot_community_url = _bot_community_url_from_form(form)
    new_year_settings = {}
    if checked("holiday_win_telegram_present"):
        new_year_settings["HOLIDAY_WIN_TELEGRAM_ENABLED"] = checked("holiday_win_telegram")
    if "holiday_attempts" in form:
        attempts = text_value("holiday_attempts")
        if attempts not in tuple("123456789"):
            raise HTTPException(400, "Число попыток должно быть целым от 1 до 9")
        new_year_settings["BOT_HOLIDAY_ATTEMPTS"] = int(attempts)
    if "bot_new_year_theme" in form:
        mode = text_value("bot_new_year_theme")
        if mode not in {"auto", "on", "off"}:
            raise HTTPException(400, "Выберите режим новогодней темы Telegram")
        new_year_settings["BOT_NEW_YEAR_THEME"] = mode
    aliases = text_value("receipt_aliases")
    if len(welcome_text) > 3500 or len(support_prompt) > 1500 or len(aliases) > 2000:
        raise HTTPException(400, "Один из текстовых параметров превышает допустимую длину")

    login_block = _form_int(form, "web_login_block_seconds", 900, 30, 86_400, "Первая блокировка")
    login_max_block = _form_int(form, "web_login_max_block_seconds", 86_400, 30, 604_800, "Максимальная блокировка")
    if login_max_block < login_block:
        raise HTTPException(400, "Максимальная блокировка не может быть короче первой")

    raw_inbound_ids = form.getlist("xui_inbound_ids") if hasattr(form, "getlist") else []
    inbound_form_loaded = text_value("xui_inbound_form_loaded") == "1"
    inbound_selection_present = text_value("xui_inbound_selection_present") == "1" and inbound_form_loaded
    inbound_ids: list[int] = []
    for raw_value in raw_inbound_ids:
        try:
            inbound_id = int(str(raw_value).strip())
        except (TypeError, ValueError) as error:
            raise HTTPException(400, "ID inbound 3x-ui должен быть целым числом") from error
        if inbound_id <= 0:
            raise HTTPException(400, "ID inbound 3x-ui должен быть положительным")
        inbound_ids.append(inbound_id)
    inbound_ids = sorted(set(inbound_ids))
    current_inbound_config = sorted({_id for _id in (getattr(config, "XUI_MANAGED_INBOUND_IDS", []) or []) if isinstance(_id, int) and _id > 0})
    if inbound_selection_present and not inbound_ids and str(form.get("xui_inbound_count") or "0") not in {"0", ""}:
        raise HTTPException(400, "Нужно выбрать хотя бы один inbound 3x-ui")

    values: dict[str, Any] = {
        **whitelist_values,
        **panel_server_alerts.form_values(form, admin_ids),
        "SERVICE_NAME": service_name,
        "ADMIN_IDS": admin_ids,
        "SUBSCRIPTION_DAYS": _form_int(form, "subscription_days", 30, 1, 3650, "Срок подписки"),
        **new_year_settings,
        "BOT_WELCOME_TEXT": welcome_text,
        "BOT_SUPPORT_PROMPT": support_prompt,
        "BOT_COMMUNITY_URL": bot_community_url,
        "FAQ_INCY_URL": faq_incy_url,
        "BOT_IDENTITY_REFRESH_SECONDS": _form_int(form, "bot_identity_refresh_seconds", 600, 60, 86_400, "Обновление Telegram-привязки"),
        "BOT_SYNC_INTERVAL_SECONDS": _form_int(form, "bot_sync_interval_seconds", 3600, 300, 86_400, "Синхронизация бота"),
        "BROADCAST_MEDIA_MAX_MB": _form_int(form, "broadcast_media_max_mb", 45, 1, 49, "Размер файла рассылки"),
        "BROADCAST_SEND_DELAY_SECONDS": _form_float(form, "broadcast_send_delay_seconds", 0.04, 0.02, 5.0, "Пауза рассылки"),
        "BROADCAST_STALE_SECONDS": _form_int(form, "broadcast_stale_seconds", 7200, 300, 86_400, "Тайм-аут рассылки"),
        "PAYMENT_PRICE": _form_int(form, "price", 150, 0, 10_000_000, "Цена"),
        "PAYMENT_PHONE": text_value("phone")[:500],
        "PAYMENT_BANK": text_value("bank")[:200],
        "PAYMENT_RECEIVER": text_value("receiver")[:200],
        "RECEIPT_OCR_ENABLED": checked("receipt_ocr_enabled"),
        "RECEIPT_AUTO_APPROVE": checked("receipt_auto_approve"),
        "RECEIPT_ALLOW_MASKED_PHONE": checked("receipt_allow_masked_phone"),
        "RECEIPT_FILTER_NAME": checked("receipt_filter_name"),
        "RECEIPT_FILTER_PHONE": checked("receipt_filter_phone"),
        "RECEIPT_FILTER_AMOUNT": checked("receipt_filter_amount"),
        "RECEIPT_FILTER_DATE": checked("receipt_filter_date"),
        "RECEIPT_FILTER_STATUS": checked("receipt_filter_status"),
        **({"RECEIPT_ALLOW_MISSING_STATUS": checked("receipt_allow_missing_status")}
           if checked("receipt_missing_status_present") else {}),
        "RECEIPT_FILTER_DUPLICATE": checked("receipt_filter_duplicate"),
        "RECEIPT_RECEIVER_ALIASES": aliases,
        "RECEIPT_MIN_AMOUNT": _form_float(form, "receipt_min_amount", 150.0, 0, 10_000_000, "Минимальная сумма"),
        "RECEIPT_MAX_AGE_HOURS": _form_int(form, "receipt_max_age_hours", 24, 1, 168, "Возраст чека"),
        "WEB_TIMEZONE": web_timezone,
        "RECEIPT_TIMEZONE": receipt_timezone,
        "RECEIPT_OCR_LANGUAGES": receipt_languages,
        "RECEIPT_OCR_TIMEOUT": _form_int(form, "receipt_ocr_timeout", 20, 5, 120, "Тайм-аут OCR"),
        "BASE_URL": base_url,
        "MASTER_API_URL": base_url,
        "WEB_DOMAIN": web_domain,
        "XUI_PANEL_URL": xui_panel_url,
        "BOT_PANEL_URL": bot_panel_url,
        "PUBLIC_PANEL_URL": bot_panel_url,
        "WEB_REVERSE_PROXY": True,
        "WEB_HOST": "127.0.0.1",
        "WEB_SOCKET_PATH": "/run/vpn-service/fargovpn.sock",
        "WEB_COOKIE_HTTPS_ONLY": True,
        "WEB_TRUST_PROXY_HEADERS": True,
        "SUB_BASE_URL": sub_url,
        "XUI_CACHE_SECONDS": _form_int(form, "cache_seconds", 15, 1, 300, "Кэш 3x-ui"),
        "XUI_VERIFY_TLS": checked("xui_verify_tls"),
        "XUI_MANAGED_INBOUND_IDS": inbound_ids if inbound_selection_present else current_inbound_config,
        "REMINDER_DAYS": reminder_days,
        "WEB_USERNAME": web_username,
        "WEB_SESSION_MAX_AGE_SECONDS": _form_int(form, "web_session_max_age_seconds", 604_800, 900, 604_800, "Срок сессии"),
        "WEB_LOGIN_MAX_ATTEMPTS": _form_int(form, "web_login_max_attempts", 5, 2, 20, "Ошибки входа"),
        "WEB_LOGIN_WINDOW_SECONDS": _form_int(form, "web_login_window_seconds", 900, 30, 86_400, "Окно ошибок"),
        "WEB_LOGIN_BLOCK_SECONDS": login_block,
        "WEB_LOGIN_MAX_BLOCK_SECONDS": login_max_block,
        "WEB_LOGIN_SECURITY_RETENTION_DAYS": _form_int(form, "web_login_security_retention_days", 30, 1, 365, "Хранение попыток входа"),
        "UPDATE_PUBLISHER_USERNAME": str(getattr(config, "UPDATE_PUBLISHER_USERNAME", "") or web_username),
        "UPDATE_IS_PUBLISHER": is_publisher,
        "GITHUB_REPOSITORY_OWNER": github_owner,
        "GITHUB_REPOSITORY_NAME": github_repo,
        "GITHUB_TARGET_BRANCH": github_branch,
        "GITHUB_RELEASE_TAG_PREFIX": github_tag_prefix,
        "GITHUB_RELEASE_NAME_TEMPLATE": github_name_template,
        "GITHUB_RELEASE_ASSET_NAME": github_asset_template,
        "GITHUB_RELEASE_MAKE_LATEST": checked("github_release_make_latest") if github_configurable else bool(getattr(config, "GITHUB_RELEASE_MAKE_LATEST", True)),
        "GITHUB_RELEASE_DRAFT": checked("github_release_draft") if github_configurable else bool(getattr(config, "GITHUB_RELEASE_DRAFT", False)),
        "GITHUB_RELEASE_PRERELEASE": checked("github_release_prerelease") if github_configurable else bool(getattr(config, "GITHUB_RELEASE_PRERELEASE", False)),
        "UPDATE_CHECK_INTERVAL": _form_int(form, "update_check_interval", 60, 15, 86_400, "Интервал обновлений") if github_configurable else int(getattr(config, "UPDATE_CHECK_INTERVAL", 60)),
        "UPDATE_VERIFY_TLS": True,
        "UPDATE_MAX_ARCHIVE_MB": _form_int(form, "update_max_archive_mb", 1024, 64, 4096, "Размер архива обновления") if github_configurable else int(getattr(config, "UPDATE_MAX_ARCHIVE_MB", 1024)),
        "UPDATE_STALE_JOB_SECONDS": _form_int(form, "update_stale_job_seconds", 7200, 900, 86_400, "Тайм-аут зависшей задачи") if github_configurable else int(getattr(config, "UPDATE_STALE_JOB_SECONDS", 7200)),
        "PUBLISH_STALE_JOB_SECONDS": _form_int(form, "publish_stale_job_seconds", 1800, 300, 86_400, "Тайм-аут зависшей публикации GitHub") if github_configurable else int(getattr(config, "PUBLISH_STALE_JOB_SECONDS", 1800)),
        "BACKUP_KEEP_DAYS": _form_int(form, "backup_keep_days", 14, 1, 365, "Хранение бэкапов"),
        "BACKUP_INTERVAL_DAYS": _form_int(form, "backup_interval_days", 3, 1, 30, "Интервал бэкапов"),
        "BACKUP_RETRY_INTERVAL_SECONDS": _form_int(form, "backup_retry_interval_seconds", 900, 60, 86_400, "Повтор доставки бэкапа"),
        "BACKUP_PENDING_KEEP_DAYS": _form_int(form, "backup_pending_keep_days", 30, 1, 365, "Хранение очереди бэкапов"),
        "BACKUP_TELEGRAM": checked("backup_telegram"),
        "BACKUP_TELEGRAM_PART_MB": _form_int(form, "backup_telegram_part_mb", 45, 5, 49, "Размер части Telegram"),
        "BACKUP_INCLUDE_VENV": checked("backup_include_venv"),
        "USER_EVENT_KEEP_DAYS": _form_int(form, "user_event_keep_days", 365, 1, 3650, "Хранение истории"),
        "USER_EVENT_MAX_ROWS": _form_int(form, "user_event_max_rows", 250_000, 1000, 5_000_000, "Лимит истории"),
        "METRICS_STORE_INTERVAL_SECONDS": _form_int(form, "metrics_store_interval_seconds", 60, 15, 3600, "Интервал метрик"),
        "IDENTITY_IMPORT_MAX_MB": _form_int(form, "identity_import_max_mb", 512, 10, 2048, "Размер импорта"),
        "CHAT_MEDIA_MAX_MB": _form_int(form, "chat_media_max_mb", 100, 1, 2000, "Размер медиа в чате"),
        "CHAT_MEDIA_CACHE_DAYS": _form_int(form, "chat_media_cache_days", 30, 1, 3650, "Хранение кэша медиа"),
        "CHAT_MEDIA_CACHE_MAX_MB": _form_int(form, "chat_media_cache_max_mb", 512, 16, 10240, "Размер кэша медиа"),
    }
    if web_password:
        values["WEB_PASSWORD_HASH"] = _password_hash(web_password)
    bot_token = text_value("bot_token")
    if bot_token:
        if len(bot_token) > 300:
            raise HTTPException(400, "Telegram-токен слишком длинный")
        values["BOT_TOKEN"] = bot_token
    api_token = text_value("api_token")
    if api_token:
        if len(api_token) > 2000:
            raise HTTPException(400, "API-токен 3x-ui слишком длинный")
        values["MASTER_API_TOKEN"] = api_token
    github_token = text_value("github_api_token") if github_configurable else ""
    if github_token:
        if len(github_token) < 20 or len(github_token) > 500:
            raise HTTPException(400, "GitHub token имеет недопустимую длину")
        values["GITHUB_API_TOKEN"] = github_token

    if web_password:
        webauthn_service.save_with_passkey_revocation(form, lambda: save_config_values(values), database)
    else:
        save_config_values(values)
    for _key, _value in values.items():
        setattr(config, _key, _value)
    request.session["user"] = web_username
    request.session["auth_version"] = auth_credentials_version()
    auth_security.prune(db_path=config.DB_PATH)
    try:
        user_events.prune_events(
            keep_days=int(values["USER_EVENT_KEEP_DAYS"]),
            max_rows=int(values["USER_EVENT_MAX_ROWS"]),
            db_path=config.DB_PATH,
        )
    except Exception as error:
        # Database cleanup must never turn a successful settings save into a
        # failed-looking request. The cleanup can be retried later.
        LOGGER.warning("Не удалось выполнить обслуживание user_events после сохранения настроек: %s", error)
    audit(web_username, "settings_update", ",".join(sorted(values)))
    role_text = "главной" if is_publisher else "ведомой"
    # The backup/reminder .service units are one-shot jobs: restarting them
    # launches full backups and reminders on every settings save.
    try:
        schedule_restart(["vpn-service-bot.service", "vpn-service-web.service"], delay=2)
    except Exception as error:
        LOGGER.exception("Настройки записаны, но перезапуск служб не запланирован")
        set_flash(request, f"Настройки записаны в config.py, но перезапуск не запланирован: {error}", "bad")
    else:
        set_flash(request, f"Настройки записаны в config.py. Панель работает в роли {role_text}; бот и веб-панель перезапускаются.")
    selected_tab = text_value("settings_tab", "bot")
    selected_tab = selected_tab if selected_tab in {"bot", "payment", "xui", "security", "updates", "notifications", "data"} else "bot"
    return RedirectResponse(public_path("/settings") + "?tab=" + selected_tab, 303)


@app.post("/api/tls/auto", response_class=JSONResponse)
def tls_auto_legacy(request: Request):
    require_auth(request)
    raise HTTPException(410, "TLS FargoVPN больше не настраивается приложением. Используется внешний HTTPS reverse proxy на 443.")


@app.post("/api/tls/apply", response_class=JSONResponse)
def tls_apply_legacy(request: Request):
    require_auth(request)
    raise HTTPException(410, "TLS FargoVPN больше не настраивается приложением. Используется внешний HTTPS reverse proxy на 443.")


@app.post("/api/tls/issue", response_class=JSONResponse)
async def tls_issue_legacy(request: Request):
    require_auth(request)
    raise HTTPException(410, "TLS FargoVPN больше не выпускается приложением. Сертификат обслуживается внешним reverse proxy / Let's Encrypt.")

@app.get("/api/updates/publish-status")
def updates_publish_status_api(request: Request, job_id: str = ""):
    require_auth(request)
    status = update_manager.read_publish_status()
    requested = str(job_id or "").strip()
    if requested and str(status.get("job_id") or "") != requested:
        return JSONResponse({"ok": False, "detail": "Задача публикации не найдена", "state": status.get("state", "idle")}, status_code=404)
    return {"ok": True, **status, "busy": update_manager.publish_job_busy(status), "output": update_manager.publish_log_tail(160)}


@app.get("/api/updates/publish-history")
def updates_publish_history_api(request: Request, limit: int = 20):
    require_auth(request)
    if not can_publish_update(request):
        raise HTTPException(403, "История публикаций доступна только из основной панели")
    return {"ok": True, "items": update_manager.publish_history(max(1, min(int(limit), 50)))}


@app.get("/api/updates/publish-log")
def updates_publish_log_api(request: Request, lines: int = 1000):
    require_auth(request)
    if not can_publish_update(request):
        raise HTTPException(403, "Журнал публикации доступен только из основной панели")
    from log_reader import tail_lines
    chunks=[]
    for path in (update_manager.publish_log_path(), update_manager.update_dir() / "publish" / "launcher.log"):
        try:
            text=''.join(tail_lines(path, max(50,min(int(lines),2000)), 2*1024*1024)[0]).strip()
            if text: chunks.append(f"--- {path.name} ---\n{text}")
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            chunks.append(f"--- {path.name} ---\nНет прав на чтение: {exc}")
        except OSError as exc:
            chunks.append(f"--- {path.name} ---\nЖурнал недоступен: errno={exc.errno}")
    return PlainTextResponse('\n\n'.join(chunks) or "Журнал публикации пока пуст.", media_type="text/plain; charset=utf-8")


@app.post("/api/updates/publish-cancel")
def updates_publish_cancel(request: Request, job_id: str = ""):
    require_auth(request)
    if not can_publish_update(request):
        raise HTTPException(403, "Отмена публикации доступна только из основной панели")
    job_id = str(job_id or request.query_params.get("job_id") or "").strip()
    status = update_manager.read_publish_status()
    if not job_id or str(status.get("job_id") or "") != job_id or not update_manager.publish_job_busy(status):
        return JSONResponse({"ok": False, "detail": "Публикация уже завершена или не найдена"}, status_code=409)
    update_manager.request_publish_cancel(job_id)
    update_manager.append_publish_log(job_id, "Отправлен запрос на отмену публикации")
    return JSONResponse({"ok": True, "job_id": job_id}, status_code=202)

@app.get("/api/updates/status")
def updates_status_api(request: Request):
    require_auth(request)
    status = update_manager.read_status()
    return {
        **status,
        "state": str(status.get("state") or "idle"),
        "progress": int(status.get("progress") or 0),
        "busy": update_manager.update_job_busy(status),
        "installed_version": update_manager.current_version(),
        "output": _update_output_tail(),
    }


def _update_output_tail() -> str:
    from log_reader import tail_lines
    from log_security import redact
    paths = [update_manager.update_launcher_log_path(), update_manager.update_log_path()]
    chunks=[]
    for path in paths:
        try:
            text=''.join(tail_lines(path, 100, 131072)[0]).strip()
            if text:
                chunks.append(f"--- {path.name} ---\n{text}")
        except FileNotFoundError:
            continue
        except OSError as error:
            chunks.append(f"--- {path.name} ---\nЖурнал недоступен: errno={error.errno}")
    return redact('\n\n'.join(chunks) or "Вывод установщика пока отсутствует")


@app.get("/api/updates/availability")
def updates_availability_api(request: Request):
    require_auth(request)
    try:
        info = update_manager.check_available_update(force=False)
    except Exception as error:
        info = {"available": False, "error": str(error), "installed_version": update_manager.current_version()}
    return {
        "available": bool(info.get("available")),
        "version": str(info.get("version") or ""),
        "installed_version": str(info.get("installed_version") or update_manager.current_version()),
        "error": str(info.get("error") or ""),
        "source": str(info.get("source") or ""),
    }


@app.get("/api/updates/log")
def updates_log_api(request: Request):
    require_auth(request)
    if not can_publish_update(request):
        raise HTTPException(403, "Журнал установки доступен только из основной панели")
    path = update_manager.update_log_path()
    if not path.is_file():
        return PlainTextResponse("Журнал установки пока пуст.")
    return FileResponse(path, media_type="text/plain; charset=utf-8", filename="vpn-service-update.log")


# Совместимость: старые клиенты /panel автоматически направляются на новые API-алиасы.
def update_publisher_for_request(request: Request) -> bool:
    """Return whether this authenticated panel may manage GitHub publication."""
    username = str(request.session.get("user") or "").strip()
    return update_manager.is_publisher_username(username)


def can_configure_github(request: Request) -> bool:
    """Restrict GitHub settings to the protected publisher identity."""
    username = str(request.session.get("user") or "").strip()
    return update_manager.is_publisher_username(username)


def can_publish_update(request: Request) -> bool:
    return update_publisher_for_request(request) and update_manager.publisher_enabled()


@app.get("/updates", response_class=HTMLResponse)
def updates_page(request: Request):
    require_auth(request)
    info = update_manager.cached_update_info()
    status = update_manager.read_status()
    publisher = can_publish_update(request)
    published_update = update_manager.latest_local_update() if publisher else None
    published_install_ready = bool(
        published_update
        and update_manager.is_newer(str(published_update.get("version") or ""), update_manager.current_version())
    )
    busy = update_manager.update_job_busy(status)
    state_names = {
        "idle": "Ожидание",
        "queued": "В очереди",
        "checking": "Проверка версии",
        "downloading": "Скачивание",
        "verifying": "Проверка архива",
        "extracting": "Распаковка",
        "scheduled": "Запланировано",
        "installing": "Установка",
        "migrating": "Обновление базы",
        "restarting": "Перезапуск служб",
        "health-check": "Проверка запуска",
        "completed": "Завершено",
        "failed": "Ошибка",
    }
    state_code = str(status.get("state") or "idle")
    state_text = state_names.get(state_code, state_code)
    state_badge_class = "bad" if state_code == "failed" else ("warn" if busy else "good")
    source_code = str(info.get("source") or "")
    source_text = "GitHub Releases" if source_code == "github" else (source_code or "—")
    configured_owner = update_manager.github_update_owner()
    configured_repo = f"{configured_owner}/{update_manager.github_repo()}" if configured_owner else "не настроен"
    metadata_url = str(info.get("github_release_url") or "").strip()
    source_details = f'<p>Репозиторий: <span class="code">{html.escape(configured_repo)}</span></p>'
    if metadata_url:
        source_details += f'<p>Последний release: <a href="{html.escape(metadata_url, quote=True)}" target="_blank" rel="noopener">открыть GitHub</a></p>'
    state_badge = ('<span class="badge good">Доступно</span>' if info.get("available") else
                   '<span class="badge">Актуально</span>' if info.get("version") and not info.get("error")
                   else '<span class="badge">Нет данных</span>')
    installed_notes = update_manager.installed_changelog()
    installed_changelog_text = str(installed_notes.get("text") or "").strip()
    installed_changelog_version = str(installed_notes.get("version") or update_manager.current_version())
    installed_changelog_block = (
        f'<div class="card full changelog-card"><div class="section-title"><h2>Последняя установленная версия — {html.escape(installed_changelog_version)}</h2><span class="badge good">CHANGELOG</span></div><pre class="changelog">{html.escape(installed_changelog_text)}</pre></div>'
        if installed_changelog_text else ''
    )
    changelog_text = str(info.get("changelog") or "").strip()
    changelog_block = (
        f'<div class="card full changelog-card"><div class="section-title"><h2>Описание последнего GitHub Release — {html.escape(str(info.get("version") or "текущая версия"))}</h2><span class="badge good">GITHUB</span></div><pre class="changelog">{html.escape(changelog_text)}</pre></div>'
        if changelog_text else ''
    )
    history_items = update_manager.changelog_history(8, exclude_version=installed_changelog_version)
    history_block = ""
    if history_items:
        history_cards = []
        for item in history_items:
            history_cards.append(
                f'<details class="changelog-history-item"><summary><strong>FargoVPN {html.escape(item["version"])}</strong></summary><pre class="changelog">{html.escape(item["text"])}</pre></details>'
            )
        history_block = f'<div class="card full changelog-card"><div class="section-title"><h2>История изменений предыдущих версий</h2><span class="badge">LOCAL CHANGELOG</span></div><div class="changelog-history">{"".join(history_cards)}</div></div>'
    if published_install_ready:
        published_version = html.escape(str(published_update.get("version") or ""))
        published_name = html.escape(str(published_update.get("filename") or "архив"))
        apply_form = (
            f'<div class="notice good">В GitHub опубликована версия <strong>{published_version}</strong>. Архив сохранён на панели и ещё не установлен: <span class="code">{published_name}</span>.</div>'
            f'<form id="apply-update-form" data-no-navigation="1" data-ajax-form="1" method="post" action="{html.escape(public_path("/updates/apply"), quote=True)}">'
            f'<button id="apply-update-button" data-confirm="Установить опубликованную версию {published_version} и автоматически перезапустить службы?" {"disabled" if busy else ""}>'
            f'Установить опубликованную версию {published_version}</button></form>'
        )
    elif info.get("available"):
        apply_form = (
            f'<form id="apply-update-form" method="post" action="{html.escape(public_path("/updates/apply"), quote=True)}">'
            f'<button id="apply-update-button" data-confirm="Установить обновление и автоматически перезапустить службы?" {"disabled" if busy else ""}>'
            'Установить обновление</button></form>'
        )
    else:
        apply_form = f'<form id="check-updates-form" data-no-navigation="1" data-ajax-form="1" method="post" action="{html.escape(public_path("/updates/check"), quote=True)}"><button id="check-updates-button" class="secondary" type="submit">Проверить сейчас</button><div id="check-updates-status" class="muted" aria-live="polite"></div></form>'
    manual_block = ""
    if publisher:
        token_fingerprint = hashlib.sha256(str(getattr(config, "GITHUB_API_TOKEN", "")).encode()).hexdigest()[:12] if str(getattr(config, "GITHUB_API_TOKEN", "")).strip() else "не настроен"
        publisher_block = f'''<div class="card half"><h2>Публикация обновления в GitHub</h2>
<p>Загруженный архив проходит проверку, публикуется как GitHub Release и синхронизирует публичную ветку <span class="code">main</span>. Установка теперь выполняется отдельно.</p>
<p>Токен: <span class="code">{token_fingerprint}</span> · Репозиторий: <span class="code">{html.escape(configured_repo)}</span></p>
<div class="notice">Кнопка публикации <strong>не запускает установку</strong>. После успешной публикации архив остаётся на панели, а установка выполняется отдельной кнопкой выше.</div>
<form id="publish-update-form" data-no-navigation="1" data-ajax-form="1" method="post" action="{html.escape(public_path("/updates/publish"), quote=True)}" enctype="multipart/form-data">
<div class="setting"><label for="publish-archive">Полный архив релиза .tar.gz</label><input id="publish-archive" type="file" name="archive" accept=".tar.gz,application/gzip" required></div>
<button id="publish-button" type="submit">Загрузить обновление в GitHub</button><button id="publish-cancel-button" type="button" class="danger" disabled>Отменить публикацию</button>
<div id="upload-progress" class="file-progress"><div class="progress large"><span id="upload-progress-bar" style="width:0%"></span></div><div id="upload-progress-text" class="muted">Загрузка…</div></div>
<div id="github-publish-progress" class="file-progress"><div class="progress large"><span id="github-publish-progress-bar" style="width:0%"></span></div><div class="progress-meta"><span id="github-publish-progress-text">Ожидание публикации GitHub…</span><strong id="github-publish-progress-value">0%</strong></div><details style="margin-top:10px"><summary>Живой журнал GitHub publisher</summary><pre id="github-publish-live-log" class="changelog" style="max-height:280px">Ожидание данных…</pre></details><p class="muted" style="margin-top:8px"><a href="{html.escape(public_path("/api/updates/publish-log"), quote=True)}" target="_blank" rel="noopener">Открыть полный журнал publisher</a></p></div>
</form><form id="github-test-form" data-no-navigation="1" data-ajax-form="1" method="post" action="{html.escape(public_path("/updates/github/test"), quote=True)}" style="margin-top:12px"><button id="github-test-button" type="submit" class="secondary">Проверить авторизацию GitHub</button><span id="github-test-status" class="muted" role="status" aria-live="polite" style="display:block;margin-top:8px"></span></form>
<a class="button secondary" href="{html.escape(public_path("/settings"), quote=True)}#updates" style="margin-top:10px">Настройки GitHub</a></div>'''
    if publisher:
        history = update_manager.publish_history(10)
        history_rows=[]
        for item in history:
            st=str(item.get("state") or "")
            badge="good" if st=="completed" else ("bad" if st=="failed" else "warn")
            label={"completed":"Успешно","failed":"Ошибка","cancelled":"Отменено"}.get(st,st or "—")
            history_rows.append(f'<tr><td>{html.escape(str(item.get("created_at") or item.get("updated_at") or "—"))}</td><td>{html.escape(str(item.get("version") or "—"))}</td><td><span class="badge {badge}">{html.escape(label)}</span></td><td>{html.escape(str(item.get("message") or item.get("error") or "—"))}</td></tr>')
        publish_history_block=f'<div class="card full"><div class="section-title"><h2>История публикаций GitHub</h2><span class="badge">последние 10</span></div><div class="table-wrap"><table><thead><tr><th>Дата</th><th>Версия</th><th>Статус</th><th>Результат</th></tr></thead><tbody>{"".join(history_rows) or "<tr><td colspan=4>Публикаций пока нет.</td></tr>"}</tbody></table></div></div>'
    else:
        publish_history_block = ""
        publisher_block = '<div class="card half"><h2>Центр обновлений</h2><p class="muted">Для этой учётной записи доступны только проверка и установка обновлений.</p></div>'
        manual_block = ""
    error = f'<div class="notice">{html.escape(str(info.get("error")))}</div>' if info.get("error") else ""
    progress_value = max(0, min(100, int(status.get("progress") or 0)))
    status_message = str(status.get("message") or status.get("detail") or "Установка ещё не запускалась")
    status_error = str(status.get("error") or "")
    progress_html = f"""<div class="card full update-progress-card"><div class="section-title"><h2>Ход установки</h2><span id="update-state" class="badge {state_badge_class}">{html.escape(state_text)}</span></div>
<div class="status-panel"><div class="progress large"><span id="update-progress-bar" style="width:{progress_value}%"></span></div><div class="progress-meta"><span id="update-message">{html.escape(status_message)}</span><strong id="update-progress-value">{progress_value}%</strong></div><div class="progress-meta"><span id="update-phase">Этап: {html.escape(str(status.get("phase") or "ожидание"))}</span><span id="update-elapsed">Идёт 0:00</span></div><div id="update-error" class="notice" style="{'display:block' if status_error else 'display:none'};margin-top:14px">{html.escape(status_error)}</div><p class="muted" id="update-connection-note">При установке службы перезапускаются автоматически; статус задачи сохраняется локально.</p></div>
<p>{('<a href="' + html.escape(public_path("/api/updates/log"), quote=True) + '" class="button secondary small" target="_blank">Открыть журнал установки</a>') if publisher else ''}</p></div>"""
    body = f"""<header><div><h1>Обновления</h1><div class="subtitle">GitHub Releases как единый источник обновлений FargoVPN</div></div></header>{error}{progress_html}<details class="card"><summary>Живой вывод установщика</summary><pre id="update-live-output">Ожидание данных</pre></details>
<div class="grid"><div class="card half"><div class="section-title"><h2>Текущая установка</h2>{state_badge}</div>
<p>Установлено: <strong id="update-current-version">{html.escape(update_manager.current_version())}</strong></p>
<p>Последний релиз: <strong>{html.escape(str(info.get('version') or '—'))}</strong></p>
<p>Источник: <span class="code">{html.escape(source_text)}</span></p>{source_details}{apply_form}</div>{publisher_block}{publish_history_block}{installed_changelog_block}{changelog_block}{history_block}{manual_block}</div>"""
    initial = json.dumps(status, ensure_ascii=False, default=str).replace("<", "\\u003c")
    script = r'''<script>
(function(){
const initial=__INITIAL__;
const basePath=__BASE_PATH__;
const purl=(p)=>{const raw=String(p||'/');if(raw===basePath||raw.startsWith(basePath+'/'))return raw;return basePath+(raw.startsWith('/')?raw:'/'+raw);};
const pageVersion=__PAGE_VERSION__;const isPublisher=__PUBLISHER__;const updateDoneQuery=new URLSearchParams(location.search).get('update_done')==='1';
const busyStates=new Set(['queued','checking','downloading','verifying','extracting','scheduled','installing','migrating','restarting','health-check']);
const csrfMeta=document.querySelector('meta[name="fargovpn-csrf-token"]');const csrfToken=csrfMeta?String(csrfMeta.content||''):'';
const stateLabels={idle:'Ожидание',queued:'В очереди',checking:'Проверка версии',downloading:'Скачивание',verifying:'Проверка архива',extracting:'Распаковка',scheduled:'Запланировано',installing:'Установка',migrating:'Обновление базы',restarting:'Перезапуск служб','health-check':'Проверка запуска',completed:'Завершено',failed:'Ошибка'};

let rememberedUpdateJob='';try{rememberedUpdateJob=sessionStorage.getItem('fargovpn_update_job')||'';}catch(_){}let lastStatus=initial||{};let lastState=String(lastStatus.state||'idle');let currentJob=String(lastStatus.job_id||rememberedUpdateJob||'');let watchedJob='';try{watchedJob=sessionStorage.getItem('fargovpn_update_watch_job')||'';}catch(_){}let serverProgress=Math.max(0,Math.min(100,Number(lastStatus.progress||0)));let shownProgress=serverProgress;let reloadScheduled=false;let recoveryInFlight=false;
const bar=document.getElementById('update-progress-bar');const value=document.getElementById('update-progress-value');const note=document.getElementById('update-connection-note');const phase=document.getElementById('update-phase');const elapsed=document.getElementById('update-elapsed');let progressStartedAt=0;
function paintProgress(){if(bar)bar.style.width=shownProgress.toFixed(2)+'%';if(value)value.textContent=Math.floor(shownProgress)+'%';}
function animateProgress(){if(lastState&&busyStates.has(lastState)&&serverProgress<100){const now=Date.now();if(!progressStartedAt)progressStartedAt=now;const seconds=Math.max(0,Math.floor((now-progressStartedAt)/1000));if(elapsed)elapsed.textContent='Идёт '+Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0');}shownProgress=serverProgress;paintProgress();requestAnimationFrame(animateProgress);}
function setRequestError(text){const error=document.getElementById('update-error');if(error){error.textContent=text||'';error.style.display=text?'block':'none';}if(note&&text)note.textContent='Задача не была подтверждена сервером. Исправьте указанную ошибку и повторите запуск.';}
function rememberJob(job){if(job){try{sessionStorage.setItem('fargovpn_update_job',job)}catch(_){}}}
function showReconnect(message){let box=document.getElementById('update-reconnect');if(!box){box=document.createElement('div');box.id='update-reconnect';box.className='update-reconnect card';box.innerHTML='<strong>Веб-панель перезапускается</strong><span></span>';document.body.appendChild(box)}const span=box.querySelector('span');if(span)span.textContent=message||'Соединение будет восстановлено автоматически.';box.classList.add('visible')}
function hideReconnect(){const box=document.getElementById('update-reconnect');if(box)box.classList.remove('visible')}
async function fetchWithTimeout(url,options={},timeout=5000){const controller=new AbortController();const timer=setTimeout(()=>controller.abort(),timeout);try{return await fetch(url,{...options,signal:controller.signal})}finally{clearTimeout(timer)}}

function renderStatus(data){data=data||{};const nextJob=String(data.job_id||currentJob||'');const nextProgress=Math.max(0,Math.min(100,Number(data.progress||0)));if(nextJob&&currentJob&&nextJob!==currentJob){shownProgress=nextProgress;}currentJob=nextJob;rememberJob(currentJob);try{if(currentJob&&sessionStorage.getItem('fargovpn_update_watch_job')==='pending'){watchedJob=currentJob;sessionStorage.setItem('fargovpn_update_watch_job',currentJob);}}catch(_){}serverProgress=nextProgress;shownProgress=Math.max(shownProgress,nextProgress);lastStatus=data;lastState=String(data.state||'idle');const live=document.getElementById('update-live-output');if(live&&typeof data.output==='string')live.textContent=data.output;const message=document.getElementById('update-message');if(message)message.textContent=data.message||data.detail||'Ожидание запуска';const badge=document.getElementById('update-state');if(badge){badge.textContent=stateLabels[lastState]||lastState||'Ожидание';badge.className='badge '+(lastState==='failed'?'bad':(lastState==='completed'||lastState==='idle'?'good':'warn'));}const error=document.getElementById('update-error');if(error){error.textContent=(data.error||'')+(data.exit_code!=null?' (код '+data.exit_code+')':'');error.style.display=data.error?'block':'none';}const busy=busyStates.has(lastState);if(busy){if(!progressStartedAt)progressStartedAt=Date.now();}if(phase)phase.textContent='Этап: '+String(data.phase||lastState||'ожидание');if(elapsed&&(lastState==='completed'||lastState==='failed'))elapsed.textContent=(lastState==='completed'?'Завершено':'Остановлено');if(bar){bar.classList.toggle('active',busy);const fill=bar.querySelector('span');if(fill)fill.classList.toggle('active',busy);}if(lastState==='completed'){serverProgress=100;shownProgress=100;}const apply=document.getElementById('apply-update-button');if(apply)apply.disabled=busy;const manual=document.getElementById('manual-update-button');if(manual)manual.disabled=busy;const version=document.getElementById('update-current-version');if(version&&data.installed_version)version.textContent=data.installed_version;if(note)note.textContent='Статус получен: '+(data.updated_at||'только что')+'. Во время перезапуска подключение восстановится автоматически.';if(lastState==='completed'&&!reloadScheduled&&!updateDoneQuery&&currentJob&&(!watchedJob||watchedJob===currentJob)){reloadScheduled=true;if(note)note.textContent='Обновление завершено. Интерфейс будет обновлён автоматически.';try{sessionStorage.removeItem('fargovpn_update_watch_job');}catch(_){}setTimeout(()=>{window.location.replace(purl('/updates')+'?installed='+encodeURIComponent(String(data.installed_version||pageVersion))+'&job='+encodeURIComponent(currentJob)+'&update_done=1');},700);}if(!busy)hideReconnect();paintProgress();return data;}
async function fetchStatus(){const response=await fetchWithTimeout(purl('/api/updates/status'),{cache:'no-store',credentials:'same-origin',headers:{Accept:'application/json'}},5000);if(!response.ok)throw new Error('HTTP '+response.status);return renderStatus(await response.json());}
const checkUpdatesForm=document.getElementById('check-updates-form');
if(checkUpdatesForm)checkUpdatesForm.addEventListener('submit',async event=>{event.preventDefault();const button=document.getElementById('check-updates-button'),statusBox=document.getElementById('check-updates-status');if(button)button.disabled=true;if(statusBox)statusBox.textContent='Проверяю GitHub Releases…';try{const response=await fetchWithTimeout(checkUpdatesForm.action,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json','X-Requested-With':'XMLHttpRequest'}},30000);let data={};try{data=await response.json();}catch(_e){}if(!response.ok||!data.ok)throw new Error(data.error||data.detail||('HTTP '+response.status));if(statusBox)statusBox.textContent=data.available?'Доступно обновление '+(data.version||'новой версии')+'.':'Установлена последняя версия ('+(data.installed_version||pageVersion)+').';if(data.available){setTimeout(()=>window.location.replace(purl('/updates')+'?checked=1'),450);}}catch(error){if(statusBox)statusBox.textContent='Не удалось проверить обновления: '+(error.message||error);}finally{if(button)button.disabled=false;}});
function scheduleStatusCheck(delay){setTimeout(()=>{fetchStatus().catch(()=>{});},Math.max(0,Number(delay)||0));}
async function recover(){if(recoveryInFlight)return;recoveryInFlight=true;try{showReconnect('Проверяем, восстановилась ли веб-служба после перезапуска…');for(;;){try{const health=await fetchWithTimeout(purl('/health'),{cache:'no-store',credentials:'same-origin'},3500);if(health.ok){await fetchStatus();hideReconnect();break;}}catch(_e){}await new Promise(r=>setTimeout(r,1500));}}finally{recoveryInFlight=false}}
async function poll(){try{await fetchStatus();}catch(_error){if(busyStates.has(lastState)){recover().catch(()=>{});}else if(note)note.textContent='Не удалось обновить статус задачи. Повторная проверка выполняется автоматически.';}finally{setTimeout(poll,busyStates.has(lastState)?1200:5000);}}
function optimisticStart(messageText){try{sessionStorage.setItem('fargovpn_update_watch_job','pending');}catch(_){}lastState='queued';lastStatus={...lastStatus,state:'queued',phase:'queue',message:messageText||'Запрос отправлен; ожидается подтверждение фоновой задачи'};serverProgress=0;shownProgress=0;progressStartedAt=Date.now();paintProgress();const message=document.getElementById('update-message');if(message)message.textContent=lastStatus.message;const badge=document.getElementById('update-state');if(badge){badge.textContent='В очереди';badge.className='badge warn';}if(bar)bar.classList.add('active');setRequestError('');if(note)note.textContent='Запрос передан серверу. Даже если веб-служба перезапустится до HTTP-ответа, статус будет восстановлен из файла задачи.';}
const applyForm=document.getElementById('apply-update-form');
if(applyForm)applyForm.addEventListener('submit',async(event)=>{event.preventDefault();if(!window.confirm('Установить обновление и автоматически перезапустить службы?'))return;window.dispatchEvent(new Event('vpn:update-starting'));const button=document.getElementById('apply-update-button');if(button)button.disabled=true;optimisticStart('Запрос на онлайн-обновление отправлен');try{const response=await fetchWithTimeout(purl('/updates/apply'),{method:'POST',headers:{Accept:'application/json'},credentials:'same-origin'},3500);let data={};try{data=await response.json();}catch(_e){}if(!response.ok){setRequestError(data.detail||data.error||'Сервер отклонил запуск обновления');lastState=String((lastStatus&&lastStatus.state)||'idle');if(button)button.disabled=false;return;}renderStatus(data.status||data);scheduleStatusCheck(250);}catch(_error){showReconnect('Задача могла уже запуститься. Ждём перезапуска веб-службы и читаем сохранённый статус.');recover().catch(()=>{});scheduleStatusCheck(1000);}});
const githubTestForm=document.getElementById('github-test-form');const githubTestButton=document.getElementById('github-test-button');const githubTestStatus=document.getElementById('github-test-status');if(githubTestForm)githubTestForm.addEventListener('submit',async(event)=>{event.preventDefault();if(githubTestButton)githubTestButton.disabled=true;if(githubTestStatus)githubTestStatus.textContent='Проверяю токен, репозиторий и права GitHub…';try{const r=await fetchWithTimeout(githubTestForm.action,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json','X-Requested-With':'XMLHttpRequest','X-CSRF-Token':csrfToken}},15000);let d={};try{d=await r.json();}catch(_){}if(!r.ok||!d.ok)throw new Error(d.detail||('HTTP '+r.status));if(githubTestStatus)githubTestStatus.textContent='✓ GitHub доступ подтверждён: '+(d.login||'')+' → '+(d.repository||'');window.panelToast&&window.panelToast('GitHub авторизация подтверждена','good');}catch(error){if(githubTestStatus)githubTestStatus.textContent='✗ GitHub не прошёл проверку: '+(error.message||error);window.panelToast&&window.panelToast(githubTestStatus.textContent,'bad');}finally{if(githubTestButton)githubTestButton.disabled=false;}});
const publishForm=document.getElementById('publish-update-form');
const publishProgress=document.getElementById('github-publish-progress');const publishBar=document.getElementById('github-publish-progress-bar');const publishValue=document.getElementById('github-publish-progress-value');const publishText=document.getElementById('github-publish-progress-text');let publishTimer=0;
function renderPublishStatus(data){if(!data)return;const live=document.getElementById('github-publish-live-log');if(live&&typeof data.output==='string'){live.textContent=data.output||'Лог пока пуст.';live.scrollTop=live.scrollHeight;}const raw=Math.max(0,Math.min(100,Number(data.progress||0)));if(publishProgress)publishProgress.classList.add('visible');if(publishBar){publishBar.style.width=raw+'%';publishBar.classList.toggle('active',Boolean(data.busy));}if(publishValue)publishValue.textContent=Math.round(raw)+'%';if(publishText){publishText.textContent=data.message||'Публикация GitHub…';}if(data.state==='completed'){if(publishBar)publishBar.classList.remove('active');if(publishText)publishText.textContent='✓ GitHub: публикация завершена. '+(data.github_tag||data.version||'');if(window.panelToast)window.panelToast('Публикация '+(data.version||'релиза')+' завершена','good');}if(data.state==='cancelled'){if(publishBar)publishBar.classList.remove('active');if(publishText)publishText.textContent='Публикация отменена.';if(window.panelToast)window.panelToast('Публикация отменена','warn');}if(data.state==='failed'){if(publishBar)publishBar.classList.remove('active');if(publishText)publishText.textContent='Ошибка публикации GitHub: '+(data.error||data.message||'неизвестная ошибка');if(window.panelToast)window.panelToast(publishText.textContent,'bad');}}
function startPublishPolling(jobId){try{sessionStorage.setItem('fargovpn_publish_job',jobId);}catch(_){}clearInterval(publishTimer);const poll=async()=>{try{const r=await fetchWithTimeout(purl('/api/updates/publish-status?job_id='+encodeURIComponent(jobId)),{cache:'no-store',credentials:'same-origin',headers:{Accept:'application/json'}},5000);if(!r.ok)throw new Error('HTTP '+r.status);const data=await r.json();renderPublishStatus(data);if(data.state==='completed'||data.state==='failed'||data.state==='cancelled'){clearInterval(publishTimer);const cancelBtn=document.getElementById('publish-cancel-button');if(cancelBtn)cancelBtn.disabled=true;try{sessionStorage.removeItem('fargovpn_publish_job')}catch(_){}const text=document.getElementById('upload-progress-text');if(text){text.textContent=data.state==='completed'?'Архив принят. Серверная публикация GitHub завершена.':'Публикация остановлена: '+(data.error||data.message||'неизвестная ошибка');}return;}}catch(error){const text=document.getElementById('github-publish-progress-text');if(text&&lastStatus&&publishTimer)text.textContent='Ожидание статуса GitHub…';} };poll();publishTimer=setInterval(poll,1000);}
try{const rememberedPublish=sessionStorage.getItem('fargovpn_publish_job');if(rememberedPublish)startPublishPolling(rememberedPublish);}catch(_){}
const startPublishUpload=(event)=>{if(event)event.preventDefault();const archive=document.getElementById('publish-archive');const file=archive?.files?.[0];const button=document.getElementById('publish-button');const status=document.getElementById('upload-progress-text');if(!file){if(status)status.textContent='Выберите .tar.gz архив перед загрузкой.';if(window.panelToast)window.panelToast('Выберите архив .tar.gz','bad');archive?.focus();return;}if(!/\.tar\.gz$/i.test(String(file.name||''))){if(status)status.textContent='Нужен архив с расширением .tar.gz';if(window.panelToast)window.panelToast('Нужен архив .tar.gz','bad');archive?.focus();return;}if(!window.FormData||!window.XMLHttpRequest){if(status)status.textContent='Браузер не поддерживает фоновую загрузку.';return;}const xhr=new XMLHttpRequest();const progress=document.getElementById('upload-progress');const uploadBar=document.getElementById('upload-progress-bar');const text=document.getElementById('upload-progress-text');progress.classList.add('visible');button.disabled=true;text.textContent='1/2 · Передача архива на панель…';if(publishProgress)publishProgress.classList.remove('visible');xhr.open('POST',purl('/updates/publish'));xhr.setRequestHeader('Accept','application/json');xhr.setRequestHeader('X-Requested-With','XMLHttpRequest');if(csrfToken)xhr.setRequestHeader('X-CSRF-Token',csrfToken);xhr.upload.onprogress=(e)=>{if(e.lengthComputable){const p=Math.round(e.loaded/e.total*100);uploadBar.style.width=p+'%';text.textContent='1/2 · Архив загружен на панель: '+p+'%';}};xhr.onload=()=>{let data={};try{data=JSON.parse(xhr.responseText);}catch(_e){}if(xhr.status>=200&&xhr.status<300&&data.ok&&data.job?.job_id){uploadBar.style.width='100%';text.textContent='2/2 · Архив принят. Публикация GitHub выполняется…';button.disabled=true;try{publishForm.dataset.jobId=data.job.job_id;sessionStorage.setItem('fargovpn_publish_job',data.job.job_id)}catch(_){};const cancelBtn=document.getElementById('publish-cancel-button');if(cancelBtn)cancelBtn.disabled=false;startPublishPolling(data.job.job_id);return;}button.disabled=false;text.textContent='Ошибка запуска публикации: '+(data.detail||data.error||'HTTP '+xhr.status);if(window.panelToast)window.panelToast(text.textContent,'bad');};xhr.onabort=()=>{button.disabled=false;text.textContent='Загрузка архива отменена.';};xhr.onerror=()=>{button.disabled=false;text.textContent='Не удалось передать архив: соединение прервалось.';if(window.panelToast)window.panelToast(text.textContent,'bad');};xhr.timeout=900000;xhr.ontimeout=xhr.onerror;xhr.send(new FormData(publishForm));};if(publishForm)publishForm.addEventListener('submit',startPublishUpload);document.getElementById('publish-button')?.addEventListener('click',startPublishUpload);const cancelPublish=async()=>{const job=document.getElementById('publish-update-form')?.dataset?.jobId||sessionStorage.getItem('fargovpn_publish_job')||'';if(!job)return;const ok=window.confirm?window.confirm('Отменить публикацию GitHub?'):true;if(!ok)return;try{const r=await fetch(purl('/api/updates/publish-cancel?job_id='+encodeURIComponent(job)),{method:'POST',credentials:'same-origin',headers:{Accept:'application/json','X-CSRF-Token':csrfToken}});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.detail||('HTTP '+r.status));document.getElementById('github-publish-progress-text')&&(document.getElementById('github-publish-progress-text').textContent='Запрошена отмена…');}catch(e){window.panelToast&&window.panelToast('Не удалось отменить публикацию: '+(e.message||e),'bad')}};document.getElementById('publish-cancel-button')?.addEventListener('click',cancelPublish);
const manualForm=document.getElementById('manual-update-form');
if(manualForm)manualForm.addEventListener('submit',(event)=>{event.preventDefault();if(!window.confirm('Проверить загруженный архив и установить его на этой панели?'))return;window.dispatchEvent(new Event('vpn:update-starting'));const xhr=new XMLHttpRequest();const progress=document.getElementById('manual-upload-progress');const uploadBar=document.getElementById('manual-upload-progress-bar');const text=document.getElementById('manual-upload-progress-text');const button=document.getElementById('manual-update-button');progress.classList.add('visible');button.disabled=true;text.textContent='Загрузка архива на панель…';xhr.open('POST',purl('/updates/upload-and-apply'));xhr.setRequestHeader('Accept','application/json');if(csrfToken)xhr.setRequestHeader('X-CSRF-Token',csrfToken);xhr.upload.onprogress=(e)=>{if(e.lengthComputable){const p=Math.round(e.loaded/e.total*100);uploadBar.style.width=p+'%';text.textContent='Загружено '+p+'%';}};xhr.onload=()=>{let data={};try{data=JSON.parse(xhr.responseText);}catch(_e){}if(xhr.status>=200&&xhr.status<300){uploadBar.style.width='100%';text.textContent='Архив проверен; установка запущена';optimisticStart('Ручной архив принят, запускается фоновая установка');renderStatus(data.status||data);scheduleStatusCheck(250);}else{button.disabled=false;text.textContent='Ошибка: '+(data.detail||data.error||'HTTP '+xhr.status);setRequestError(data.detail||data.error||'Архив не принят');}};xhr.onerror=()=>{optimisticStart('Загрузка завершилась разрывом соединения; проверяется статус задачи');text.textContent='Соединение прервалось. Если архив был принят, прогресс появится автоматически.';scheduleStatusCheck(700);};xhr.send(new FormData(manualForm));});
renderStatus(initial);requestAnimationFrame(animateProgress);setTimeout(poll,450);
})();
</script>'''.replace('__INITIAL__', initial).replace('__PAGE_VERSION__', json.dumps(update_manager.current_version())).replace('__PUBLISHER__', json.dumps(bool(publisher))).replace('__BASE_PATH__', json.dumps(public_prefix()))
    return page(request, "Обновления", body, "updates", script)

@app.post("/updates/check")
def updates_check(request: Request):
    require_auth(request)
    try:
        info = update_manager.check_available_update(force=True)
    except Exception as error:
        info = {"available": False, "error": str(error), "installed_version": update_manager.current_version()}
    wants_json = "application/json" in request.headers.get("accept", "").lower() or request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"
    if wants_json:
        return JSONResponse({
            "ok": not bool(info.get("error")),
            "available": bool(info.get("available")),
            "version": str(info.get("version") or ""),
            "installed_version": str(info.get("installed_version") or update_manager.current_version()),
            "source": str(info.get("source") or ""),
            "error": str(info.get("error") or ""),
        }, status_code=200 if not info.get("error") else 502)
    if info.get("available"):
        set_flash(request, f"Доступно обновление {info.get('version')}")
    elif info.get("error"):
        set_flash(request, str(info["error"]), "bad")
    else:
        set_flash(request, "Установлена актуальная версия")
    return RedirectResponse(public_path("/updates"), 303)


@app.post("/updates/github/test")
def updates_github_test(request: Request):
    require_auth(request)
    if not can_configure_github(request):
        raise HTTPException(403, "Настройка GitHub доступна только главной панели или до первичной настройки")
    wants_json = "application/json" in request.headers.get("accept", "").lower() or request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"
    try:
        result = update_manager.github_validate_configuration()
        payload = {
            "ok": True,
            "login": str(result.get("login") or ""),
            "repository": str(result.get("repository") or ""),
            "branch": str(result.get("target_branch") or result.get("default_branch") or ""),
            "can_write": bool(result.get("can_write")),
            "detail": "GitHub авторизация, репозиторий, ветка и права записи подтверждены",
        }
        if wants_json:
            return JSONResponse(payload, status_code=200)
        set_flash(request, f"GitHub подключён: {result.get('login')} → {result.get('repository')} / {result.get('target_branch')}", "good")
    except Exception as error:
        detail = str(error)
        status = 502
        if "HTTP 401" in detail:
            status = 401
        elif "HTTP 403" in detail:
            status = 403
        elif "HTTP 404" in detail:
            status = 404
        if wants_json:
            return JSONResponse({"ok": False, "detail": detail}, status_code=status)
        set_flash(request, f"Проверка GitHub не пройдена: {detail}", "bad")
    return RedirectResponse(public_path("/updates"), 303)

@app.post("/updates/github/config")
async def updates_github_config(request: Request):
    require_auth(request)
    if not can_configure_github(request):
        raise HTTPException(403, "Настройка GitHub доступна только главной панели или до первичной настройки")
    form = await request.form()
    return await run_in_threadpool(_updates_github_config, request, form)


def _updates_github_config(request: Request, form):
    if str(form.get("github_target_branch") or "main").strip() != "main":
        raise HTTPException(400, "Публикация FargoVPN выполняется только в main")
    token = str(form.get("github_api_token") or "").strip()
    values = {
        "GITHUB_REPOSITORY_OWNER": str(form.get("github_repository_owner") or "").strip(),
        "GITHUB_REPOSITORY_NAME": str(form.get("github_repository_name") or "FargoVPN").strip(),
        "GITHUB_TARGET_BRANCH": str(form.get("github_target_branch") or "main").strip(),
        "GITHUB_RELEASE_TAG_PREFIX": str(form.get("github_release_tag_prefix") or "v").strip(),
        "GITHUB_RELEASE_NAME_TEMPLATE": str(form.get("github_release_name_template") or "FargoVPN {version}").strip(),
        "GITHUB_RELEASE_ASSET_NAME": str(form.get("github_release_asset_name") or "VPN_Service_Platform_{version}_FULL.tar.gz").strip(),
        "GITHUB_MAIN_SYNC_ENABLED": True,
        "GITHUB_RELEASE_MAKE_LATEST": str(form.get("github_release_make_latest") or "0") == "1",
        "GITHUB_RELEASE_DRAFT": str(form.get("github_release_draft") or "0") == "1",
        "GITHUB_RELEASE_PRERELEASE": str(form.get("github_release_prerelease") or "0") == "1",
    }
    if token:
        if len(token) < 20 or len(token) > 500:
            raise HTTPException(400, "GitHub token имеет недопустимую длину")
        values["GITHUB_API_TOKEN"] = token
    save_config_values(values)
    audit(str(request.session.get("user", "web")), "github_settings_saved", f"{values['GITHUB_REPOSITORY_OWNER']}/{values['GITHUB_REPOSITORY_NAME']}")
    try:
        result = update_manager.github_validate_configuration()
        set_flash(request, f"Настройки GitHub сохранены: {result.get('repository')}", "good")
    except Exception as error:
        set_flash(request, f"Настройки сохранены, но проверка GitHub не прошла: {error}", "bad")
    return RedirectResponse(public_path("/updates"), 303)

@app.post("/updates/config")
def updates_config_legacy(request: Request):
    require_auth(request)
    if not can_publish_update(request):
        raise HTTPException(403, "Настройки источника обновлений доступны только из основной панели")
    return JSONResponse({"ok": False, "detail": "Мастер-панель обновлений отключена в FargoVPN 3.0. Источник обновлений — GitHub Releases."}, status_code=410)

@app.post("/updates/token")
def updates_token_legacy(request: Request):
    require_auth(request)
    if not can_publish_update(request):
        raise HTTPException(403, "Настройки токена обновлений доступны только из основной панели")
    return JSONResponse({"ok": False, "detail": "Общий токен мастер-панели отключён в FargoVPN 3.0."}, status_code=410)

def _notify_github_publication(notice: str, commit_url: str) -> None:
    for admin_id in getattr(config, "ADMIN_IDS", []):
        try:
            ok, detail = telegram_send(int(admin_id), notice + "\n" + commit_url, message_kind="service", event_type="github_publish")
            if not ok:
                LOGGER.warning("Telegram-дублирование публикации не доставлено: %s", detail)
        except Exception:
            LOGGER.exception("Не удалось продублировать итог публикации в Telegram")


@app.post("/updates/publish")
def updates_publish(request: Request, background_tasks: BackgroundTasks, archive: UploadFile = File(...)):
    require_auth(request)
    wants_json = "application/json" in request.headers.get("accept", "").lower() or request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"
    if not can_publish_update(request):
        raise HTTPException(403, "Публикация доступна только назначенной главной панели")
    if update_manager.update_job_busy():
        detail = "Другая установка обновления уже выполняется; сначала дождитесь её завершения"
        if wants_json:
            return JSONResponse({"ok": False, "detail": detail}, status_code=409)
        set_flash(request, detail, "bad")
        return RedirectResponse(public_path("/updates"), 303)
    if update_manager.publish_job_busy():
        detail = "Другая публикация GitHub уже выполняется; дождитесь её завершения"
        if wants_json:
            return JSONResponse({"ok": False, "detail": detail}, status_code=409)
        set_flash(request, detail, "bad")
        return RedirectResponse(public_path("/updates"), 303)
    max_size = max(1, int(getattr(config, "UPDATE_MAX_ARCHIVE_MB", 1024))) * 1024 * 1024
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="vpn_update_upload_", suffix=".tar.gz", delete=False) as handle:
            temp_path = Path(handle.name)
            total = 0
            while True:
                chunk = archive.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_size:
                    raise update_manager.UpdateError("Архив превышает допустимый размер")
                handle.write(chunk)

        actor = str(request.session.get("user", "web"))
        job = update_manager.start_publish_job(temp_path, archive.filename or "update.tar.gz", actor)
        audit(actor, "publish_update_started", f"{job.get('version')}:{job.get('job_id')}")
        if wants_json:
            return JSONResponse({"ok": True, "job": job, "status": update_manager.read_publish_status()}, status_code=202)
        set_flash(request, f"Обновление {job.get('version')} принято; публикация GitHub выполняется в фоне", "good")
    except Exception as error:
        from log_security import redact
        detail = redact(str(error))
        LOGGER.error("Загрузка на GitHub не удалась: %s", detail)
        audit(str(request.session.get("user", "web")), "publish_update_failed", detail)
        if wants_json:
            return JSONResponse({"ok": False, "detail": detail}, status_code=400)
        set_flash(request, f"Архив отклонён: {error}", "bad")
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
        archive.file.close()
    return RedirectResponse(public_path("/updates"), 303)


@app.post("/updates/upload-and-apply")
def updates_upload_and_apply(
    request: Request,
    archive: UploadFile = File(...),
    allow_reinstall: str | None = Form(None),
):
    """Validate a locally uploaded release and install it on a follower panel."""
    require_auth(request)
    if not can_publish_update(request):
        raise HTTPException(403, "Ручная установка архива доступна только из основной панели")
    if update_manager.update_job_busy():
        return JSONResponse(
            {"ok": False, "detail": "Другая установка обновления уже выполняется"},
            status_code=409,
        )
    max_size = max(1, int(getattr(config, "UPDATE_MAX_ARCHIVE_MB", 1024))) * 1024 * 1024
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="vpn_manual_update_", suffix=".tar.gz", delete=False) as handle:
            temp_path = Path(handle.name)
            total = 0
            while True:
                chunk = archive.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_size:
                    raise update_manager.UpdateError("Архив превышает допустимый размер")
                handle.write(chunk)
        metadata = update_manager.store_manual_update(
            temp_path,
            archive.filename or "update.tar.gz",
            allow_reinstall=allow_reinstall == "1",
        )
        actor = str(request.session.get("user", "web"))
        job = update_manager.start_update_job(actor, update_info=metadata)
        try:
            status = update_manager.read_status()
        except Exception as error:
            LOGGER.warning("Обновление запущено, но статус задачи недоступен: %s", error)
            status = {"state": "unknown", "message": "Статус задачи временно недоступен"}
        audit(actor, "manual_update_uploaded", f"{metadata.get('version')}:{metadata.get('sha256')}")
        return JSONResponse(
            {"ok": True, "version": metadata.get("version"), "job": job, "status": status},
            status_code=202,
        )
    except update_manager.UpdateError as error:
        return JSONResponse({"ok": False, "detail": str(error)}, status_code=409)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
        archive.file.close()

@app.post("/updates/apply")
def updates_apply(request: Request):
    require_auth(request)
    wants_json = "application/json" in request.headers.get("accept", "")
    try:
        # Запуск обновления не должен ждать сетевой проверки GitHub. После
        # публикации главная панель устанавливает сохранённый локальный архив;
        # для обычного онлайн-обновления worker использует кэшированные
        # метаданные GitHub и получает пакет в фоне.
        info = update_manager.cached_update_info()
        publisher_local = update_manager.latest_local_update() if can_publish_update(request) else None
        if publisher_local and update_manager.is_newer(
            str(publisher_local.get("version") or ""), update_manager.current_version()
        ):
            info = dict(publisher_local)
            info["source"] = "local"
        elif not info.get("available"):
            raise update_manager.UpdateError(
                str(info.get("error") or "Актуальные метаданные обновления отсутствуют. Нажмите «Проверить сейчас».")
            )
        job = update_manager.start_update_job(
            str(request.session.get("user", "web")),
            update_info=info,
        )
        audit(str(request.session.get("user", "web")), "apply_update", str(info.get("version")))
        try:
            status = update_manager.read_status()
        except Exception as error:
            LOGGER.warning("Обновление запущено, но статус задачи недоступен: %s", error)
            status = {"state": "unknown", "message": "Статус задачи временно недоступен"}
        if wants_json:
            return JSONResponse({"ok": True, "job": job, "status": status}, status_code=202)
        set_flash(request, f"Обновление {info.get('version')} запущено; прогресс появится на этой странице")
    except Exception as error:
        if wants_json:
            return JSONResponse({"ok": False, "detail": str(error)}, status_code=409)
        set_flash(request, f"Не удалось запустить обновление: {error}", "bad")
    return RedirectResponse(public_path("/updates"), 303)



@app.get("/diagnostics", response_class=HTMLResponse)
def diagnostics(request: Request):
    require_auth(request)
    units = {
        name: service_state(name)
        for name in (
            "vpn-service-bot",
            "vpn-service-web",
            "vpn-service-backup.timer",
            "vpn-service-reminders.timer",
        )
    }
    try:
        snapshot = fetch_and_sync(force=True, db_path=config.DB_PATH)
        api_ok = not bool(snapshot.get("stale"))
        api_text = "Подключено" if api_ok else str(snapshot.get("error") or "Доступен только кэш")
    except Exception as error:
        snapshot = {"stale": True, "error": str(error), "clients": []}
        api_ok, api_text = False, str(error)
    try:
        tg = httpx.get(f"https://api.telegram.org/bot{config.BOT_TOKEN}/getMe", timeout=10, trust_env=False).json()
        tg_ok = bool(tg.get("ok"))
        tg_text = "Подключено" if tg_ok else str(tg.get("description") or tg)
    except Exception:
        tg_ok, tg_text = False, "Ошибка подключения к Telegram API"
    try:
        tesseract_path = shutil.which("tesseract")
        if not tesseract_path:
            raise RuntimeError("команда tesseract не найдена")
        language_result = subprocess.run(
            [tesseract_path, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        available_languages = {
            line.strip() for line in language_result.stdout.splitlines() if line.strip()
        }
        required_languages = {
            item for item in str(getattr(config, "RECEIPT_OCR_LANGUAGES", "rus+eng")).split("+") if item
        }
        missing_languages = sorted(required_languages - available_languages)
        ocr_ok = language_result.returncode == 0 and not missing_languages
        ocr_text = (
            "Tesseract доступен: " + ", ".join(sorted(required_languages))
            if ocr_ok
            else "Не найдены языки: " + ", ".join(missing_languages)
        )
    except Exception as error:
        ocr_ok, ocr_text = False, str(error)
    audit_result = service_audit.audit()
    update_info = update_manager.check_available_update(force=True)
    local_report = platform_diagnostics.build_report(
        snapshot=snapshot, db_path=config.DB_PATH, update_info=update_info
    )
    db_report = local_report["database"]
    storage_report = local_report["storage"]
    permissions_report = local_report["config_permissions"]
    update_report = local_report["updates"]
    publisher = update_manager.publisher_enabled()
    update_report = update_topology_public(update_report, publisher)
    traffic_report = local_report["traffic"]
    checks_data = [
        ("Telegram-бот", units["vpn-service-bot"] == "active", units["vpn-service-bot"]),
        ("Веб-панель", units["vpn-service-web"] == "active", units["vpn-service-web"]),
        ("3x-ui API", api_ok, api_text),
        ("Telegram API", tg_ok, tg_text),
        ("OCR чеков", ocr_ok, ocr_text),
        ("Таймер бэкапа", units["vpn-service-backup.timer"] == "active", units["vpn-service-backup.timer"]),
        ("Напоминания", units["vpn-service-reminders.timer"] == "active", units["vpn-service-reminders.timer"]),
        ("Дубликаты запуска", bool(audit_result.get("healthy")), "Не обнаружены" if audit_result.get("healthy") else "Обнаружены"),
        (
            "PostgreSQL",
            bool(db_report.get("healthy")),
            f"{db_report.get('database_name') or 'БД не определена'}; сервер {db_report.get('server_version') or 'неизвестен'}; записываемость: {'да' if db_report.get('writable') else 'нет'}",
        ),
        (
            "Свободное место",
            bool(storage_report.get("healthy")),
            f"Свободно {fmt_bytes(int(storage_report.get('free') or 0))} ({storage_report.get('free_percent')}%)",
        ),
        (
            "Права config.py",
            bool(permissions_report.get("healthy")),
            f"Режим {permissions_report.get('mode')}",
        ),
        (
            "Схема обновлений",
            bool(update_report.get("healthy")),
            "Главная панель" if update_report.get("role") == "publisher" else "Ведомая панель",
        ),
    ]
    checks = "".join(
        f'<div class="card metric"><div class="label">{html.escape(label)}</div><div class="value" style="font-size:20px">{status_badge(ok,"Работает","Ошибка")}</div><div class="hint">{html.escape(detail)}</div></div>'
        for label, ok, detail in checks_data
    )
    unit_rows = "".join(
        f'<tr><td>{html.escape(unit.get("name", ""))}</td><td>{html.escape(unit.get("active", ""))}</td><td>{html.escape(unit.get("enabled", ""))}</td><td>{"Да" if unit.get("canonical") else "Нет"}</td><td>{html.escape(unit.get("working_directory", ""))}</td></tr>'
        for unit in audit_result.get("units", [])
    )
    process_rows = "".join(
        f'<tr><td>{process.get("pid")}</td><td>{html.escape(process.get("command", ""))}</td></tr>'
        for process in audit_result.get("processes", [])
    )
    duplicate_details = html.escape(
        json.dumps(
            {
                "duplicate_units": audit_result.get("duplicate_units", []),
                "duplicate_processes": audit_result.get("duplicate_processes", {}),
                "cron_references": audit_result.get("cron_references", []),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    identity_ok = (
        int(db_report.get("placeholder_tg_ids") or 0) == 0
        and int(db_report.get("missing_usernames") or 0) == 0
        and int(db_report.get("duplicate_emails") or 0) == 0
        and int(db_report.get("duplicate_uuids") or 0) == 0
    )
    update_errors = update_report.get("errors") or []
    update_warnings = update_report.get("warnings") or []
    update_error_html = (
        "<div class=\"notice\">" + html.escape("; ".join(map(str, update_errors))) + "</div>"
        if update_errors else ""
    )
    update_warning_html = (
        "<div class=\"notice\">" + html.escape("; ".join(map(str, update_warnings))) + "</div>"
        if update_warnings else ""
    )
    update_endpoint_html = "".join(
        f'<li><span class="code">{html.escape(str(endpoint))}</span></li>'
        for endpoint in update_report.get("candidate_endpoints", [])
    )
    if update_endpoint_html:
        update_endpoint_html = f'<p>Проверяемые API:</p><ul>{update_endpoint_html}</ul>'
    resolved_update_html = ""
    if update_report.get("metadata_url"):
        resolved_update_html = (
            '<p>Ответил API: <span class="code">'
            + html.escape(str(update_report.get("metadata_url")))
            + '</span></p>'
        )
    last_update = update_report.get("last_status") if isinstance(update_report.get("last_status"), dict) else {}
    last_update_html = (
        '<p>Последняя задача: <span class="code">'
        + html.escape(str(last_update.get("job_id") or "—"))
        + '</span> · состояние <b>'
        + html.escape(str(last_update.get("state") or "idle"))
        + '</b> · этап '
        + html.escape(str(last_update.get("phase") or "—"))
        + ' · прогресс '
        + html.escape(str(int(last_update.get("progress") or 0)))
        + '% · запуск '
        + html.escape(str(last_update.get("launcher") or "—"))
        + ' · обновлено '
        + html.escape(str(last_update.get("updated_at") or "—"))
        + '</p>'
    )
    traffic_note = (
        "Главный виджет платформы использует netTraffic из server/status — тот же тип счётчика, что главная страница 3x-ui. "
        "Inbound хранит суммарную историю входящих подключений, а список пользователей — дедуплицированную детализацию; "
        "поэтому эти три значения не обязаны совпадать."
        if traffic_report.get("server_counter_available")
        else
        "Эта версия 3x-ui не вернула server/status, поэтому главный виджет использует резервную сумму inbound. "
        "Пользовательская сумма дедуплицирована и предназначена только для детализации."
    )
    if publisher:
        update_topology_html = (
            '<p>Локальный пользователь панели: <span class="code">'
            + html.escape(str(update_report.get("username") or "—"))
            + '</span></p>'
            + update_endpoint_html + resolved_update_html + last_update_html
            + '<p class="muted">Источник обновлений: GitHub Releases.</p>'
        )
    else:
        update_topology_html = (
            '<p>Проверка канала обновлений выполнена через GitHub Releases.</p>'
            '<p class="muted">Репозиторий и release-URL скрыты для обычной панели.</p>'
        )
    body = f'''<section class="card"><button type="button" id="diagnostic-collect">Запустить диагностику и собрать логи</button><pre id="diagnostic-progress" role="status" aria-live="polite">Диагностика ещё не запускалась.</pre><a id="diagnostic-download" class="button secondary" hidden>Скачать лог-файл</a></section><header><div><h1>Диагностика</h1><div class="subtitle">PostgreSQL, службы, Telegram, обновления, хранилище и сверка 3x-ui</div></div><div class="actions"><a class="button secondary" href="/api/diagnostics?download=1">Скачать JSON-отчёт</a><form method="post" action="/diagnostics/fix-duplicates"><button class="secondary">Удалить дубли запусков</button></form><form method="post" action="/diagnostics/auto-fix" onsubmit="return confirm('Найти и исправить типовые проблемы?')"><button class="secondary">🔧 Найти и исправить проблемы</button></form><form method="post" action="/service/all/restart"><button>Перезапустить всё</button></form></div></header>
<div class="grid">{checks}
<div class="card half"><div class="section-title"><h2>Telegram-привязки</h2>{status_badge(identity_ok, "Готово", "Нужна проверка")}</div><div class="numbers"><div><small>Всего</small><strong>{db_report.get('users', 0)}</strong></div><div><small>Положительный TG ID</small><strong>{db_report.get('positive_tg_ids', 0)}</strong></div><div><small>Временный ID</small><strong>{db_report.get('placeholder_tg_ids', 0)}</strong></div></div><p class="muted">Без ника: {db_report.get('missing_usernames', 0)} · без email: {db_report.get('missing_emails', 0)} · без UUID: {db_report.get('missing_uuids', 0)} · дубли email/UUID: {db_report.get('duplicate_emails', 0)}/{db_report.get('duplicate_uuids', 0)}</p><div class="actions"><a class="button small" href="/users/import-identities">Восстановить из старой БД</a><a class="button small secondary" href="/users">Проверить вручную</a></div></div>
<div class="card half"><div class="section-title"><h2>Защита и журнал</h2>{status_badge(True, "Включено", "Ошибка")}</div><div class="numbers"><div><small>Активные блокировки</small><strong>{db_report.get('blocked_logins', 0)}</strong></div><div><small>События пользователей</small><strong>{db_report.get('events', 0)}</strong></div><div><small>Размер БД</small><strong>{fmt_bytes(int(db_report.get('size') or 0))}</strong></div></div><p class="muted">Лимит применяется одновременно к паре IP + логин и ко всем попыткам с одного IP, поэтому смена вводимого логина не обходит блокировку. Состояние сохраняется после перезапуска.</p></div>
<div class="card full"><div class="section-title"><h2>Сверка трафика 3x-ui</h2>{status_badge(bool(traffic_report.get('healthy')), "Актуально", "Кэш/ошибка")}</div><div class="numbers"><div><small>Главная 3x-ui</small><strong>{fmt_bytes(int(traffic_report.get('server_used') or 0)) if traffic_report.get('server_counter_available') else 'Нет данных'}</strong></div><div><small>История inbound</small><strong>{fmt_bytes(int(traffic_report.get('inbound_used') or 0))}</strong></div><div><small>По пользователям</small><strong>{fmt_bytes(int(traffic_report.get('client_used') or 0))}</strong></div><div><small>Удалено повторов</small><strong>{traffic_report.get('duplicate_records_removed', 0)}</strong></div></div><p class="muted">Разница main↔users: {fmt_bytes(abs(int(traffic_report.get('dashboard_difference') or 0)))} · inbound↔users: {fmt_bytes(abs(int(traffic_report.get('difference') or 0)))} · пользователей: {traffic_report.get('clients', 0)}.</p><div class="notice">{html.escape(traffic_note)}</div></div>
<div class="card full"><div class="section-title"><h2>Обновления</h2><span class="badge {'good' if update_report.get('healthy') else 'bad'}">{html.escape('Издатель' if publisher else 'Ведомая панель')}</span></div>{update_error_html}{update_warning_html}{update_topology_html}</div><div class="card full table-wrap"><div class="section-title"><h2>Связанные systemd units</h2></div><table><thead><tr><th>Unit</th><th>Active</th><th>Enabled</th><th>Штатный</th><th>Рабочая папка</th></tr></thead><tbody>{unit_rows or '<tr><td colspan="5">systemd недоступен или units не найдены.</td></tr>'}</tbody></table></div>
<div class="card full table-wrap"><div class="section-title"><h2>Запущенные процессы проекта</h2></div><table><thead><tr><th>PID</th><th>Команда</th></tr></thead><tbody>{process_rows or '<tr><td colspan="2">Процессы не найдены.</td></tr>'}</tbody></table></div>
<div class="card full"><h2>Детали дубликатов</h2><pre>{duplicate_details}</pre></div><div class="card full"><h2>Сведения</h2><p>Версия: {html.escape(update_manager.current_version())}</p><p>Публичный вход: HTTPS 443</p><p>Backend: Unix socket</p><p>Основная БД: PostgreSQL</p><p>3x-ui: проверяется через API; внутренняя БД 3x-ui не используется как база FargoVPN.</p><p><a href="/health">Проверить /health</a></p></div></div>'''
    return page(request, "Диагностика", body, "diagnostics", f'<script src="{html.escape(public_path("/static/diagnostic.js"), quote=True)}?v={_panel_asset_version()}" defer></script>')


@app.get("/api/diagnostics")
def diagnostics_api(request: Request, download: bool = False):
    require_auth(request)
    try:
        snapshot = fetch_and_sync(force=True, db_path=config.DB_PATH)
    except Exception as error:
        snapshot = {"stale": True, "error": str(error), "clients": []}
    update_info = update_manager.check_available_update(force=True)
    publisher = update_manager.publisher_enabled()
    report = platform_diagnostics.build_report(snapshot=snapshot, update_info=update_info)
    report["updates"] = update_topology_public(report.get("updates") or {}, publisher)
    if download:
        return Response(
            content=json.dumps(report, ensure_ascii=False, indent=2, default=str),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="fargovpn-diagnostics.json"'},
        )
    return report


@app.post("/diagnostics/fix-duplicates")
def diagnostics_fix_duplicates(request: Request):
    require_auth(request)
    result = service_audit.fix()
    actions = result.get("actions", [])
    if actions:
        set_flash(request, "Устранено: " + "; ".join(map(str, actions)))
    elif result.get("after", {}).get("healthy"):
        set_flash(request, "Дублирующие службы и cron-задания не обнаружены")
    else:
        set_flash(request, "Часть дублей требует ручной проверки процессов", "bad")
    audit(str(request.session.get("user", "web")), "fix_duplicate_services", json.dumps(actions, ensure_ascii=False))
    return RedirectResponse(public_path("/diagnostics"), 303)


@app.post("/service/{target}/restart")
def restart_service(request: Request, target: str):
    require_auth(request)
    mapping = {
        "bot": ["vpn-service-bot"],
        "web": ["vpn-service-web"],
        "all": ["vpn-service-bot", "vpn-service-web", "vpn-service-backup.timer", "vpn-service-reminders.timer"],
    }
    units = mapping.get(target)
    if not units:
        raise HTTPException(404)
    audit(str(request.session.get("user", "web")), "restart_service", target)
    try:
        schedule_restart(units, delay=2)
    except Exception as error:
        LOGGER.exception("Не удалось запланировать перезапуск %s", target)
        set_flash(request, f"Не удалось запланировать перезапуск служб: {error}", "bad")
    else:
        set_flash(request, "Службы перезапускаются")
    return RedirectResponse(public_path("/diagnostics" if target == "all" else "/"), 303)


@app.post("/sync")
def sync(request: Request):
    require_auth(request)
    try:
        snapshot = fetch_and_sync(force=True, db_path=config.DB_PATH)
        if snapshot.get("stale"):
            raise RuntimeError(str(snapshot.get("error") or "3x-ui API недоступна"))
        set_flash(request, f"Получены актуальные данные: {len(snapshot.get('clients', []))} пользователей")
    except Exception as error:
        set_flash(request, f"Синхронизация не выполнена: {error}", "bad")
    referer = request.headers.get("referer", "/")
    parsed = urlsplit(referer)
    destination = parsed.path or "/"
    destination = public_path(destination)
    if parsed.query:
        destination += f"?{parsed.query}"
    return RedirectResponse(destination, 303)


@app.get("/health", response_class=PlainTextResponse)
async def health():
    return f"OK {config.SERVICE_NAME} Web Panel v{update_manager.current_version()}"


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz():
    """Lightweight reverse-proxy/systemd healthcheck; never calls 3x-ui."""
    return f"OK {config.SERVICE_NAME} v{update_manager.current_version()}"


@app.post("/api/diagnostics/collect")
def collect_diagnostics(request: Request):
    require_auth(request)
    import diagnostic_jobs
    try:
        domain = str(getattr(config, "WEB_DOMAIN", "") or "").strip()
        url = "https://" + domain + public_prefix() if domain and re.fullmatch(r"[A-Za-z0-9.-]+", domain) else ""
        job = diagnostic_jobs.start(APP_DIR, str(request.session.get("user", "")), url=url, cookie=request.headers.get("cookie", ""))
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "data": {"job_id": job, "state": "running"}, "job_id": job, "job": {"job_id": job}, "state": "running", "error": ""}


def _diagnostic_job(request: Request, job: str):
    require_auth(request)
    import diagnostic_jobs
    try:
        return diagnostic_jobs.read(job, str(request.session.get("user", "")))
    except (KeyError, FileNotFoundError):
        raise HTTPException(404, "Отчёт не найден")


@app.get("/api/diagnostics/collect/{job}")
def diagnostic_job_status(request: Request, job: str):
    data = _diagnostic_job(request, job)
    report_url = public_path(f"/api/diagnostics/collect/{job}/download") if data.get("state") == "completed" else ""
    payload = {key: data[key] for key in ("state", "error", "checks", "path") if key in data}
    payload["job_id"] = job
    payload["report_url"] = report_url
    return {"ok": True, "data": payload, **payload}


@app.get("/api/diagnostics/collect/{job}/download")
def diagnostic_job_download(request: Request, job: str):
    data = _diagnostic_job(request, job)
    if data["state"] != "completed":
        raise HTTPException(409, "Отчёт ещё не готов")
    return FileResponse(data["path"], media_type="text/plain", filename=Path(data["path"]).name)


@app.get("/api/diagnostics/read-only")
def diagnostic_read_only_api(request: Request, q: str = "", status: str = "all"):
    """Evidence-only database view. No migrations, key generation or 3x-ui sync."""
    require_auth(request)
    if status not in {"all", "active", "expired", "blocked"}:
        raise HTTPException(400, "Неизвестный фильтр")
    import psycopg
    dsn = database_adapter.database_url().replace("postgresql+psycopg://", "postgresql://")
    where = "(lower(coalesce(username,'')) LIKE lower(%s) OR lower(coalesce(display_name,'')) LIKE lower(%s))"
    pattern = "%" + q[:200].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    params = [pattern, pattern]
    now_ms = int(time.time() * 1000)
    if status == "blocked": where += " AND enable=0"
    elif status == "active": where += " AND enable=1 AND (expiry_time=0 OR expiry_time>%s)"; params.append(now_ms)
    elif status == "expired": where += " AND enable=1 AND expiry_time>0 AND expiry_time<=%s"; params.append(now_ms)
    try:
        with psycopg.connect(dsn, connect_timeout=5, options="-c default_transaction_read_only=on -c statement_timeout=5000") as conn:
            with conn.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM users WHERE " + where, params); count = cursor.fetchone()[0]
                cursor.execute("SELECT tg_id,username,display_name FROM users WHERE " + where + " ORDER BY tg_id LIMIT 20", params)
                items = [{"tg_id": row[0], "username": row[1], "display_name": row[2]} for row in cursor.fetchall()]
                cursor.execute("SELECT count(*),count(*) FILTER(WHERE enabled=1) FROM panel_push_subscriptions WHERE username=%s", (str(request.session.get("user", "")),))
                total, enabled = cursor.fetchone()
        return {"read_only": True, "count": count, "items": items, "push": {"total": total, "enabled": enabled}}
    except Exception as exc:
        LOGGER.warning("Read-only diagnostic API unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Диагностическое чтение PostgreSQL недоступно: " + type(exc).__name__) from exc


