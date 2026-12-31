"""3x-ui API access, normalization and live snapshot synchronization.

Traffic, expiry and last-online values from 3x-ui are authoritative. The application
uses PostgreSQL for its own data. The explicit comment repair can backfill an empty
comment in the verified local 3x-ui database without rewriting its client settings.
"""
from __future__ import annotations

import db as database_adapter

import asyncio
import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import time
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

import httpx
import psycopg

import config
from time_utils import from_timestamp as panel_from_timestamp
import user_events
from user_identity import build_unique_identity_index, is_generated_identity_comment, match_local_identity, normalize_username

logger = logging.getLogger(__name__)

_CACHE_LOCK = threading.Lock()
_CACHE_REFRESH_LOCK = threading.Lock()
_INTERNAL_BASE_LOCK = threading.Lock()
_INTERNAL_BASE_CACHE: dict[str, Any] = {"value": "", "ts": 0.0, "error": ""}
_CACHE: dict[str, Any] = {}
_HTTP_CLIENTS = threading.local()
_XUI_RATE_LOCK = threading.Lock()
_XUI_LAST_REQUEST_AT = 0.0
_XUI_REQUEST_GATE = threading.BoundedSemaphore(4)


def _panel_key() -> bytes:
    """Identify a panel and its credentials without I/O or storing raw secrets."""
    fields = ("BASE_URL", "XUI_PANEL_URL", "XUI_INTERNAL_BASE_URL", "XUI_INTERNAL_AUTO_DETECT",
              "XUI_DB_PATH", "XUI_DB_ENV_FILE", "XUI_POSTGRES_DSN", "XUI_VERIFY_TLS",
              "MASTER_API_TOKEN", "XUI_USERNAME", "XUI_PASSWORD")
    values = tuple(str(getattr(config, name, "")) for name in fields)
    return hashlib.sha256(repr(values).encode()).digest()


def _panel_cache_locked() -> dict[str, Any]:
    """The dictionary identity doubles as a generation for in-flight requests."""
    global _CACHE
    key = _panel_key()
    if _CACHE.get("panel") != key:
        _CACHE = {"panel": key, "stale": True, "error": "Снимок 3x-ui ещё не загружен"}
    return _CACHE


def _http_client() -> httpx.Client:
    verify = _verify_tls()
    key = _panel_key()
    client = getattr(_HTTP_CLIENTS, "client", None)
    if client is None or getattr(_HTTP_CLIENTS, "panel", None) != key or _HTTP_CLIENTS.verify != verify:
        if client is not None:
            client.close()
        client = httpx.Client(verify=verify, trust_env=False)
        _HTTP_CLIENTS.client = client
        _HTTP_CLIENTS.panel = key
        _HTTP_CLIENTS.verify = verify
        _HTTP_CLIENTS.session_signature = None
        _HTTP_CLIENTS.cookie_base = ""
    return client


def _normalize_internal_base_url(value: str) -> str:
    value = str(value or "").strip().rstrip("/")
    if not value:
        return ""
    # The 3x-ui API endpoints themselves start with /panel/api/... .
    # XUI_INTERNAL_BASE_URL must therefore point at the webBasePath root,
    # not at the UI's extra /panel route.
    parsed = urlsplit(value)
    path = parsed.path.rstrip("/")
    if path.lower().endswith("/panel"):
        path = path[:-len("/panel")].rstrip("/") or "/"
        value = parsed._replace(path=path).geturl().rstrip("/")
    return value

def _configured_internal_base_url() -> str:
    value = _normalize_internal_base_url(getattr(config, "XUI_INTERNAL_BASE_URL", ""))
    return value


def _xui_postgres_dsn() -> str:
    override = str(getattr(config, "XUI_POSTGRES_DSN", "") or "").strip()
    if override:
        return override
    env_path = Path(str(getattr(config, "XUI_DB_ENV_FILE", "/etc/default/x-ui"))).expanduser()
    if not env_path.is_file():
        return ""
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if line.startswith("XUI_DB_DSN="):
            value = line.split("=",1)[1].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            return value
    return ""


def _db_xui_internal_base_url() -> str:
    """Build a local 3x-ui API base URL from its settings database.

    Modern 3x-ui installations may use PostgreSQL. Prefer its configured
    PostgreSQL settings table and retain a read-only SQLite fallback for older
    installations. This function never writes to the 3x-ui database.
    """
    values: dict[str, str] = {}
    dsn = _xui_postgres_dsn()
    if dsn:
        try:
            normalized = dsn
            if normalized.startswith("postgresql+psycopg://"):
                normalized = "postgresql://" + normalized[len("postgresql+psycopg://"):]
            with psycopg.connect(normalized, connect_timeout=2) as connection:
                rows = connection.execute(
                    "SELECT key,value FROM settings WHERE key IN ('webPort','webBasePath','webCertFile','webKeyFile')"
                ).fetchall()
            values = {str(k): str(v or "").strip() for k,v in rows}
        except Exception as exc:
            with _INTERNAL_BASE_LOCK:
                _INTERNAL_BASE_CACHE["error"] = str(exc)
    if not values:
        db_path = str(getattr(config, "XUI_DB_PATH", "/etc/x-ui/x-ui.db") or "/etc/x-ui/x-ui.db").strip()
        if db_path and Path(db_path).is_file():
            try:
                uri = f"file:{db_path}?mode=ro"
                connection = sqlite3.connect(uri, uri=True, timeout=1.0)
                try:
                    rows = connection.execute(
                        "SELECT key, value FROM settings WHERE key IN ('webPort','webBasePath','webCertFile','webKeyFile')"
                    ).fetchall()
                finally:
                    connection.close()
                values = {str(k): str(v or "").strip() for k, v in rows}
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                with _INTERNAL_BASE_LOCK:
                    _INTERNAL_BASE_CACHE["error"] = str(exc)
    if not values:
        return ""
    port = _int(values.get("webPort"), 2053)
    if not (1 <= port <= 65535):
        return ""
    base_path = values.get("webBasePath", "/").strip() or "/"
    if not base_path.startswith("/"):
        base_path = "/" + base_path
    base_path = base_path.rstrip("/")
    cert = values.get("webCertFile", "")
    key = values.get("webKeyFile", "")
    scheme = "https" if cert and key else "http"
    return _normalize_internal_base_url(f"{scheme}://127.0.0.1:{port}{base_path}")


def _base_url() -> str:
    now = time.time()
    configured = _configured_internal_base_url()
    if configured:
        return configured
    key = _panel_key()
    with _INTERNAL_BASE_LOCK:
        cached = str(_INTERNAL_BASE_CACHE.get("value") or "")
        cached_ts = float(_INTERNAL_BASE_CACHE.get("ts") or 0.0)
        if cached and _INTERNAL_BASE_CACHE.get("panel") == key and 0 <= now - cached_ts < 300:
            return cached
    if bool(getattr(config, "XUI_INTERNAL_AUTO_DETECT", True)):
        detected = _db_xui_internal_base_url()
        if detected:
            with _INTERNAL_BASE_LOCK:
                _INTERNAL_BASE_CACHE.update({"panel": key, "value": detected, "ts": now, "error": ""})
            logger.info("3x-ui API uses local endpoint: %s", detected)
            return detected
    return str(config.BASE_URL).rstrip("/")


def _headers() -> dict[str, str]:
    token = str(getattr(config, "MASTER_API_TOKEN", "") or "").strip()
    if not token and not (getattr(config, "XUI_USERNAME", "") and getattr(config, "XUI_PASSWORD", "")):
        raise RuntimeError("Настройте API-токен 3x-ui либо логин и пароль для cookie-сессии")
    return {
        **({"Authorization": f"Bearer {token}"} if token else {}),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _verify_tls() -> bool:
    """Verify 3x-ui TLS by default; explicit False preserves legacy deployments."""
    return bool(getattr(config, "XUI_VERIFY_TLS", True))


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    return default


def _client_credential_id(client: dict[str, Any] | None) -> str:
    """Return the Xray credential ID, never the numeric database row ID."""
    if not isinstance(client, dict):
        return ""
    uuid_value = client.get("uuid")
    if isinstance(uuid_value, str) and uuid_value.strip():
        return uuid_value.strip()
    id_value = client.get("id")
    if isinstance(id_value, str) and id_value.strip():
        return id_value.strip()
    return ""


def _string_list(value: Any) -> list[str]:
    """Convert ClientRecord CSV/JSON storage into Client.allowedIPs []."""
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return [item.strip() for item in text.split(",") if item.strip()]


def _reverse_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        tag = str(value.get("tag") or "").strip()
        return {"tag": tag} if tag else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.lower() == "null":
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    tag = str(parsed.get("tag") or "").strip()
    return {"tag": tag} if tag else None


def _editable_client_payload(
    client: dict[str, Any] | None,
    fallback_id: str = "",
) -> dict[str, Any]:
    """Convert clients/get ClientRecord JSON to the Client update model.

    3x-ui's ClientRecord uses an integer ``id`` database primary key and a
    string ``uuid`` credential. The update endpoint decodes ``Client.id`` as a
    string and performs a full-row replacement, so credentials and every
    protocol-specific field must be preserved with the correct JSON types.
    """
    source = dict(client) if isinstance(client, dict) else {}
    payload: dict[str, Any] = {}

    credential_id = _client_credential_id(source) or str(fallback_id or "").strip()
    if credential_id:
        payload["id"] = credential_id

    string_fields = (
        "email",
        "subId",
        "security",
        "password",
        "flow",
        "auth",
        "group",
        "comment",
        "privateKey",
        "publicKey",
        "preSharedKey",
        "secret",
        "adTag",
    )
    for key in string_fields:
        if key in source and source[key] is not None:
            payload[key] = str(source[key])

    for key in ("totalGB", "expiryTime", "limitIp", "tgId", "reset"):
        if key in source:
            payload[key] = _int(source.get(key))

    keep_alive = source.get("keepAlive")
    # Omission preserves the current peer setting. Zero disables it, so empty
    # responses cannot be coerced to zero.
    if isinstance(keep_alive, int) and not isinstance(keep_alive, bool):
        payload["keepAlive"] = keep_alive
    elif isinstance(keep_alive, str) and keep_alive:
        payload["keepAlive"] = int(keep_alive) if keep_alive.isascii() and keep_alive.isdigit() else keep_alive

    if "enable" in source:
        payload["enable"] = _bool(source.get("enable"), True)

    if "allowedIPs" in source:
        # 3x-ui v3.8.x returns ClientRecord.allowedIPs as a single string,
        # but POST /panel/api/clients/update/{email} decodes model.Client,
        # whose AllowedIPs field is []string. Round-trip the value using the
        # exact JSON type expected by the update endpoint.
        value = source.get("allowedIPs")
        if value is not None:
            payload["allowedIPs"] = _string_list(value)

    reverse = _reverse_object(source.get("reverse"))
    if reverse is not None:
        payload["reverse"] = reverse

    created = source.get("createdAt") or source.get("created_at")
    updated = source.get("updatedAt") or source.get("updated_at")
    if _int(created) > 0:
        payload["createdAt"] = _int(created)
    if _int(updated) > 0:
        payload["updatedAt"] = _int(updated)

    # Fields added to the current 3x-ui client model after the original
    # FargoVPN integration. Preserve them so a full-row update cannot silently
    # reset subscription/traffic-reset settings on v3.8.x.
    for key in ("resetDay", "resetWeekday", "resetMax", "trafficResetDay", "limitHwid"):
        if key in source:
            payload[key] = _int(source.get(key))
    for key in ("trafficReset", "forwardedPorts"):
        if key in source and source[key] is not None:
            payload[key] = str(source[key])

    return payload


def bytes_to_gb(value: Any, digits: int = 2) -> float:
    """Convert a byte counter to GiB without failing on empty API values."""
    try:
        number = max(0.0, float(value or 0))
    except (TypeError, ValueError):
        number = 0.0
    return round(number / (1024 ** 3), max(0, int(digits)))


def telegram_id_from_email(email: str) -> int:
    """Recover the legacy Telegram ID stored as the final ``_<digits>`` suffix."""
    match = re.search(r"_([1-9][0-9]{4,19})$", str(email or "").strip())
    if not match:
        return 0
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return 0


def normalize_timestamp_ms(value: Any) -> int:
    """Normalize Unix seconds/milliseconds to milliseconds."""
    timestamp = _int(value)
    if timestamp <= 0:
        return 0
    if timestamp < 10_000_000_000:
        return timestamp * 1000
    return timestamp


def _has_expiry_value(raw: dict[str, Any]) -> bool:
    """Distinguish absent expiry from the explicit unlimited value zero."""
    if not isinstance(raw, dict):
        return False
    nested = raw.get('client') if isinstance(raw.get('client'), dict) else {}
    for obj in (raw, nested, raw.get('traffic'), nested.get('traffic')):
        if isinstance(obj, dict) and 'expiryTime' in obj:
            return True
    return False


def _parsed_expiry(value: Any, *, allow_deferred: bool = False) -> int:
    """Validate the raw value without changing its units on a round trip."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError('3x-ui вернула некорректный срок клиента; синхронизация отменена')
    text = str(value).strip()
    negative = text.startswith("-")
    digits = text[1:] if negative and allow_deferred else text
    if not digits or not digits.isascii() or not digits.isdigit():
        raise ValueError('3x-ui вернула некорректный или отложенный срок; требуется сверка')
    result = int(text)
    if abs(result) > 2**63 - 1:
        raise ValueError('3x-ui вернула срок вне допустимого диапазона')
    return result


def _validated_expiry(value: Any, *, allow_deferred: bool = False) -> int:
    parsed = _parsed_expiry(value, allow_deferred=allow_deferred)
    # 3x-ui stores the duration before first use as negative milliseconds.
    return parsed if parsed < 0 else normalize_timestamp_ms(parsed)


def _client_field_present(raw: dict[str, Any], field: str) -> bool:
    """An explicit empty ClientRecord field clears a value. Traffic cannot clear it."""
    nested = raw.get("client")
    return field in raw or (isinstance(nested, dict) and field in nested)


def normalize_client(raw: dict[str, Any], *, allow_deferred: bool = False) -> dict[str, Any]:
    """Normalize current and legacy 3x-ui client list response shapes.

    Current 3x-ui keeps per-client counters in ``traffic`` on clients/list and
    also exposes them as ``clientStats`` on inbounds/list.  The latter is used
    as a fallback by the snapshot builder so a panel upgrade cannot silently
    make traffic disappear.
    """
    if not isinstance(raw, dict):
        return {}
    nested = raw.get("client") if isinstance(raw.get("client"), dict) else {}
    traffic = raw.get("traffic") if isinstance(raw.get("traffic"), dict) else {}
    # Some versions put traffic under client. Keep the explicit traffic object authoritative.
    nested_traffic = nested.get("traffic") if isinstance(nested.get("traffic"), dict) else {}
    traffic = {**nested_traffic, **traffic}
    client = {**nested, **raw}

    email = str(client.get("email") or traffic.get("email") or "").strip()
    up = _int(traffic.get("up", client.get("up", 0)))
    down = _int(traffic.get("down", client.get("down", 0)))
    total = _int(
        traffic.get(
            "total",
            traffic.get("totalGB", client.get("total", client.get("totalGB", 0))),
        )
    )
    # 3x-ui's clients/list returns ClientRecord alongside a traffic record;
    # the ClientRecord's expiry (including zero) describes the subscription.
    if 'expiryTime' in client:
        expiry = _validated_expiry(client['expiryTime'], allow_deferred=allow_deferred)
    elif 'expiryTime' in traffic:
        expiry = _validated_expiry(traffic['expiryTime'], allow_deferred=allow_deferred)
    else:
        expiry = 0  # Not authoritative until resolved from clientStats below.
    last_online = normalize_timestamp_ms(
        traffic.get("lastOnline", client.get("lastOnline", nested.get("lastOnline", 0)))
    )
    traffic_enable = traffic.get("enable")
    enable_value = client.get("enable", nested.get("enable", True))
    enable = _bool(enable_value if traffic_enable is None else traffic_enable, True)
    uuid_value = _client_credential_id(nested) or _client_credential_id(raw)
    # A reduced clients/list response may only expose traffic.uuid.
    # traffic.id is a database key, never the client's credential.
    if not uuid_value and "uuid" not in client and isinstance(traffic.get("uuid"), str):
        uuid_value = traffic["uuid"].strip()

    return {
        "email": email,
        "uuid": str(uuid_value or ""),
        "sub_id": str(client.get("subId", traffic.get("subId")) or "").strip(),
        "comment": str(client.get("comment") or "").strip(),
        "expiry_time": expiry,
        "enable": enable,
        "up": max(0, up),
        "down": max(0, down),
        "total": max(0, total),
        "last_online_ts": max(0, last_online),
        "online": False,
        "inbound_ids": client.get("inboundIds") if isinstance(client.get("inboundIds"), list) else [],
        "tg_id": _int(client.get("tgId", nested.get("tgId", 0))),
        "raw": raw,
    }


_SUB_SETTINGS_LOCK = threading.Lock()
_SUB_SETTINGS_CACHE: dict[str, Any] = {"ts": 0.0, "data": {}}


def _normalize_subscription_settings(value: Any) -> dict[str, Any]:
    """Keep only public subscription settings needed to build a client URL."""
    source = value if isinstance(value, dict) else {}
    keys = (
        "subEnable", "subURI", "subDomain", "webDomain", "subPort", "subPath",
        "subCertFile", "subKeyFile", "subJsonEnable", "subJsonURI", "subJsonPath",
    )
    result = {key: source.get(key) for key in keys if key in source}
    result["subEnable"] = _bool(source.get("subEnable"), True)
    for key in ("subPort",):
        result[key] = _int(source.get(key), 2096)
    return result


def fetch_subscription_settings_sync(force: bool = False) -> dict[str, Any]:
    """Read the live subscription settings from 3x-ui, with a short cache."""
    ttl = max(5, _int(getattr(config, "XUI_SUBSCRIPTION_SETTINGS_CACHE_SECONDS", 30), 30))
    now = time.time()
    key = _panel_key()
    with _SUB_SETTINGS_LOCK:
        cached = _SUB_SETTINGS_CACHE.get("data")
        if (not force and _SUB_SETTINGS_CACHE.get("panel") == key and isinstance(cached, dict)
                and 0 <= now - float(_SUB_SETTINGS_CACHE.get("ts", 0.0)) < ttl):
            return dict(cached)
    payload = request_json_sync("POST", "panel/api/setting/defaultSettings", timeout=6.0)
    settings = _normalize_subscription_settings(payload.get("obj"))
    with _SUB_SETTINGS_LOCK:
        if key != _panel_key():
            raise RuntimeError("Настройки 3x-ui изменились во время запроса")
        _SUB_SETTINGS_CACHE["panel"] = key
        _SUB_SETTINGS_CACHE["ts"] = now
        _SUB_SETTINGS_CACHE["data"] = dict(settings)
    return settings


def subscription_url_from_settings(
    settings: dict[str, Any],
    sub_id: str,
    *,
    fallback_base_url: str = "",
) -> str:
    """Build the same subscription URL format used by current 3x-ui."""
    token = str(sub_id or "").strip()
    if not token:
        return ""
    sub_uri = str(settings.get("subURI") or "").strip()
    if sub_uri:
        return sub_uri.rstrip("/") + "/" + quote(token, safe="")
    host = str(settings.get("subDomain") or settings.get("webDomain") or "").strip()
    port = _int(settings.get("subPort"), 2096)
    sub_path = str(settings.get("subPath") or "/sub/").strip() or "/sub/"
    if not host and fallback_base_url:
        try:
            parsed = urlsplit(str(fallback_base_url).strip())
            host = parsed.hostname or ""
            if not port and parsed.port:
                port = int(parsed.port)
        except ValueError:
            host = ""
    if not host:
        return ""
    tls = bool(str(settings.get("subCertFile") or "").strip() and str(settings.get("subKeyFile") or "").strip())
    scheme = "https" if tls else "http"
    if (tls and port == 443) or ((not tls) and port == 80):
        authority = host
    else:
        authority = f"{host}:{port}"
    if not sub_path.startswith("/"):
        sub_path = "/" + sub_path
    if not sub_path.endswith("/"):
        sub_path += "/"
    return f"{scheme}://{authority}{sub_path}{quote(token, safe='')}"


def current_subscription_url_sync(
    sub_id: str,
    *,
    force_settings: bool = False,
    fallback_base_url: str = "",
) -> str:
    """Resolve one subscription URL from live 3x-ui settings.

    The configured FargoVPN URL is used only as a backward-compatible fallback
    when 3x-ui cannot be queried; successful live reads always win.
    """
    try:
        settings = fetch_subscription_settings_sync(force=force_settings)
        if not bool(settings.get("subEnable", True)):
            return ""
        return subscription_url_from_settings(settings, sub_id, fallback_base_url=fallback_base_url or str(getattr(config, "BASE_URL", "")))
    except Exception:
        base = str(fallback_base_url or getattr(config, "SUB_BASE_URL", "")).strip()
        if not base or not str(sub_id or "").strip():
            return ""
        return base.rstrip("/") + "/" + quote(str(sub_id).strip(), safe="")


def _request_url_candidates(path: str) -> list[str]:
    """Return ordered API URL candidates for mixed 3x-ui base-path deployments.

    Official 3x-ui API endpoints are rooted at /panel/api/... .  The local
    webBasePath may be stored as /prefix, while some reverse-proxy setups
    expose an additional /panel UI route.  Try the canonical route first and
    then conservative fallbacks only after a 404.
    """
    clean_path = "/" + str(path or "").lstrip("/")
    base = _base_url().rstrip("/")
    candidates: list[str] = [base + clean_path]

    # If a caller supplied panel/api but the base already ends with /panel,
    # _normalize_internal_base_url removes that suffix. Keep a defensive
    # candidate for legacy installations that really serve /api directly.
    if clean_path.lower().startswith("/panel/api/"):
        candidates.append(base + clean_path[len("/panel"):])
        if clean_path.startswith("/panel/api/server/"):
            candidates.append(base + clean_path[len("/panel/api"):])
        if clean_path in {"/panel/api/clients/onlines", "/panel/api/clients/lastOnline"}:
            candidates.append(base + clean_path.replace("/clients/", "/inbounds/"))

    # The administrator's URL is an independent fallback when the detected
    # local 3x-ui endpoint is stale. Strip the UI's /panel suffix before
    # appending /panel/api, including on custom webBasePath deployments.
    public = _normalize_internal_base_url(
        str(getattr(config, "BASE_URL", "") or getattr(config, "XUI_PANEL_URL", "") or "")
    )
    if public and public != base:
        candidates.append(public + clean_path)
        if clean_path.lower().startswith("/panel/api/"):
            candidates.append(public + clean_path[len("/panel"):])

    # Deduplicate while preserving order.
    result: list[str] = []
    seen: set[str] = set()
    for url in candidates:
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


def _client_list_sync() -> dict[str, Any]:
    try:
        return request_json_sync("GET", "panel/api/clients/list")
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 404:
            raise
    inbound_data = request_json_sync("GET", "panel/api/inbounds/list")
    records = []
    inbounds = inbound_data.get('obj')
    if not isinstance(inbounds, list):
        raise ValueError('3x-ui вернула некорректный список подключений; синхронизация отменена')
    for inbound in inbounds:
        if not isinstance(inbound, dict) or 'settings' not in inbound:
            raise ValueError('3x-ui вернула неполные настройки подключения; синхронизация отменена')
        settings = inbound.get("settings")
        if isinstance(settings, str):
            settings = json.loads(settings)
        if not isinstance(settings, dict):
            raise ValueError('3x-ui вернула некорректные настройки подключения; синхронизация отменена')
        protocol = str(inbound.get('protocol') or '').strip().lower()
        if not protocol:
            raise ValueError('3x-ui не указала протокол подключения; синхронизация отменена')
        if protocol in {'vless', 'vmess', 'trojan'} and 'clients' not in settings:
            raise ValueError('3x-ui не указала клиентов подключения; синхронизация отменена')
        stats_items = inbound.get('clientStats', [])
        if stats_items is None:
            stats_items = []
        if not isinstance(stats_items, list) or any(not isinstance(x, dict) for x in stats_items):
            raise ValueError('3x-ui вернула неполную статистику; синхронизация отменена')
        stats = {str(x.get("email")): x for x in stats_items}
        clients = settings.get('clients', [])
        if not isinstance(clients, list) or any(not isinstance(x, dict) for x in clients):
            raise ValueError('3x-ui вернула неполный список клиентов подключения; синхронизация отменена')
        for client in clients:
            traffic = stats.get(str(client.get("email")), {})
            record = {**traffic, **client}
            # Keep credential provenance in the legacy inbounds/list path too.
            for key in ("id", "uuid", "subId"):
                if key not in client:
                    record.pop(key, None)
            record["traffic"] = {key: traffic[key] for key in ("uuid", "subId") if key in traffic}
            record["inboundId"] = inbound.get("id")
            records.append(record)
    return {"success": True, "obj": records}


def _session_headers(client: httpx.Client, base: str, timeout: float) -> dict[str, str]:
    """Login at webBasePath, keep cookies per thread and per origin/base path."""
    signature = hashlib.sha256((base + str(getattr(config, "XUI_USERNAME", "")) +
                                str(getattr(config, "XUI_PASSWORD", ""))).encode()).hexdigest()
    if getattr(_HTTP_CLIENTS, "session_signature", None) != signature:
        client.cookies.clear()
        # Current panels require the pre-login session CSRF token too.
        csrf_before = client.get(base + "/csrf-token", timeout=timeout)
        login_headers = {}
        if csrf_before.status_code != 404:
            csrf_before.raise_for_status()
            csrf_data = csrf_before.json()
            obj = csrf_data.get("obj") if isinstance(csrf_data, dict) else None
            if isinstance(obj, str) and obj:
                login_headers["X-CSRF-Token"] = obj
        response = client.post(base + "/login", headers=login_headers, data={
            "username": str(getattr(config, "XUI_USERNAME", "")),
            "password": str(getattr(config, "XUI_PASSWORD", ""))}, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not data.get("success"):
            raise RuntimeError("3x-ui: вход по логину и паролю отклонён")
        _HTTP_CLIENTS.csrf = ""
        csrf = client.get(base + "/csrf-token", timeout=timeout)
        if csrf.status_code != 404:
            csrf.raise_for_status()
            data = csrf.json()
            obj = data.get("obj") or {} if isinstance(data, dict) else {}
            _HTTP_CLIENTS.csrf = str(data.get("csrfToken") or data.get("token") or
                                      (obj.get("token") if isinstance(obj, dict) else obj) or "")
        _HTTP_CLIENTS.session_signature = signature
        _HTTP_CLIENTS.cookie_base = base
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if getattr(_HTTP_CLIENTS, "csrf", ""):
        headers["X-CSRF-Token"] = _HTTP_CLIENTS.csrf
    return headers


def request_json_sync(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float | None = None,
    *,
    local_base_url: str | None = None,
) -> dict[str, Any]:
    """Perform an authenticated 3x-ui request with bounded concurrency and safe retries."""
    method = method.upper()
    # HWID URLs contain a client identifier; never put it in performance or
    # fallback logs, even when 3x-ui is slow or reports an error.
    hwid_path = 'panel/api/clients/hwids/' in path
    log_path = 'panel/api/clients/hwids/[redacted]' if hwid_path else path
    configured_timeout = max(3.0, float(getattr(config, "XUI_REQUEST_TIMEOUT_SECONDS", 12.0)))
    timeout_value = max(3.0, min(float(timeout if timeout is not None else configured_timeout), 60.0))
    headers = _headers()
    if local_base_url is None:
        candidates = _request_url_candidates(path)
    else:
        parsed_base = urlsplit(local_base_url)
        if parsed_base.scheme not in {"http", "https"} or parsed_base.hostname not in {"127.0.0.1", "::1"}:
            raise ValueError("Точечное заполнение комментария требует локальную 3x-ui")
        candidates = [local_base_url.rstrip("/") + "/" + path.lstrip("/")]
    retry_methods = {"GET", "HEAD"}
    retry_statuses = {429, 502, 503, 504}
    retry_attempts = 3 if method in retry_methods else 1
    last_response = None
    last_error = None

    acquired = _XUI_REQUEST_GATE.acquire(timeout=min(10.0, timeout_value + 1.0))
    if not acquired:
        raise RuntimeError("3x-ui временно перегружена: превышен лимит параллельных запросов")
    try:
        for index, url in enumerate(candidates):
            for attempt in range(1, retry_attempts + 1):
                global _XUI_LAST_REQUEST_AT
                min_interval = max(0.0, float(getattr(config, "XUI_MIN_REQUEST_INTERVAL_MS", 100)) / 1000.0)
                with _XUI_RATE_LOCK:
                    now = time.monotonic()
                    wait = min_interval - (now - _XUI_LAST_REQUEST_AT)
                    if wait > 0:
                        time.sleep(min(wait, 1.0))
                    _XUI_LAST_REQUEST_AT = time.monotonic()
                started = time.monotonic()
                try:
                    client = _http_client()
                    base = url.split("/panel/api/", 1)[0] if "/panel/api/" in url else (url.split("/api/", 1)[0] if "/api/" in url else url.split("/server/", 1)[0])
                    if not str(getattr(config, "MASTER_API_TOKEN", "") or "").strip() or getattr(_HTTP_CLIENTS, "cookie_base", "") == base:
                        headers = _session_headers(client, base, timeout_value)
                    response = client.request(
                        method,
                        url,
                        headers=headers,
                        json=payload,
                        timeout=httpx.Timeout(timeout_value, connect=min(4.0, timeout_value)),
                    )
                    if response.status_code in (401, 403) and getattr(config, "XUI_USERNAME", "") and getattr(config, "XUI_PASSWORD", ""):
                        # Explicit auth rejection occurs before mutation; safe to authenticate once.
                        _HTTP_CLIENTS.session_signature = None
                        headers = _session_headers(client, base, timeout_value)
                        response = client.request(method, url, headers=headers, json=payload, timeout=timeout_value)
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    if elapsed_ms >= 1000:
                        logger.warning(
                            "performance operation=xui_http method=%s path=%s duration_ms=%s status=%s attempt=%s",
                            method, log_path, elapsed_ms, response.status_code, attempt,
                        )
                    last_response = response
                    if response.status_code == 404 and index < len(candidates) - 1:
                        logger.warning("3x-ui returned 404 for %s; trying API fallback", log_path if hwid_path else url)
                        break
                    if response.status_code in retry_statuses and attempt < retry_attempts:
                        retry_after = 0.0
                        try:
                            retry_after = float(response.headers.get("Retry-After", "0"))
                        except (TypeError, ValueError):
                            retry_after = 0.0
                        delay = max(0.25, min(retry_after, 3.0), 0.5 * (2 ** (attempt - 1)))
                        logger.warning(
                            "3x-ui transient status=%s method=%s path=%s retry_in=%.2fs attempt=%s/%s",
                            response.status_code, method, log_path, delay, attempt, retry_attempts,
                        )
                        time.sleep(delay)
                        continue
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, dict):
                        raise RuntimeError("3x-ui вернула некорректный JSON")
                    if not data.get("success"):
                        raise RuntimeError(str(data.get("msg") or "3x-ui отклонила запрос"))
                    logger.debug("3x-ui API endpoint selected: %s %s", method, log_path if hwid_path else candidates[min(index, len(candidates)-1)])
                    return data
                except httpx.HTTPStatusError as exc:
                    # Non-transient HTTP failures must not be retried; in particular,
                    # repeated 401/403 requests only add load while the configuration is wrong.
                    last_response = exc.response
                    if method not in retry_methods:
                        raise
                    if exc.response.status_code not in retry_statuses or index == len(candidates) - 1:
                        raise
                    last_error = exc
                    if attempt < retry_attempts:
                        delay = 0.5 * (2 ** (attempt - 1))
                        logger.warning(
                            "3x-ui HTTP status error method=%s path=%s status=%s retry_in=%.2fs attempt=%s/%s",
                            method, log_path, exc.response.status_code, delay, attempt, retry_attempts,
                        )
                        time.sleep(delay)
                        continue
                    if index == len(candidates) - 1:
                        raise
                    break
                except httpx.RequestError as exc:
                    last_error = exc
                    # A timed-out POST may already have changed the panel.
                    # Trying another URL would repeat add/extend/delete actions.
                    if method not in retry_methods:
                        raise
                    if attempt < retry_attempts:
                        delay = 0.5 * (2 ** (attempt - 1))
                        logger.warning(
                            "3x-ui transport error method=%s path=%s retry_in=%.2fs attempt=%s/%s: %s",
                            method, log_path, delay, attempt, retry_attempts, type(exc).__name__ if hwid_path else exc,
                        )
                        time.sleep(delay)
                        continue
                    if index == len(candidates) - 1:
                        raise
            # 404 fallback exhausted this candidate; next URL is attempted.
        if last_response is not None:
            last_response.raise_for_status()
        if last_error:
            raise last_error
        raise RuntimeError("Не удалось выбрать endpoint 3x-ui")
    finally:
        _XUI_REQUEST_GATE.release()


def _last_online_map(value: Any) -> dict[str, int]:
    result: dict[str, int] = {}
    if isinstance(value, dict):
        for key, timestamp in value.items():
            if isinstance(timestamp, dict):
                email = str(timestamp.get("email") or key).strip().lower()
                ts = timestamp.get("lastOnline", timestamp.get("time", 0))
            else:
                email = str(key).strip().lower()
                ts = timestamp
            if email:
                result[email] = normalize_timestamp_ms(ts)
    elif isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            email = str(item.get("email") or item.get("clientEmail") or "").strip().lower()
            if email:
                result[email] = normalize_timestamp_ms(item.get("lastOnline", item.get("time", 0)))
    return result


def _copy_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        "ts": float(snapshot.get("ts", 0)),
        "generation": snapshot.get("generation"),
        "clients": [dict(item) for item in snapshot.get("clients", [])],
        "by_email": {key: dict(value) for key, value in snapshot.get("by_email", {}).items()},
        "by_tg_id": {int(key): dict(value) for key, value in snapshot.get("by_tg_id", {}).items()},
        "online": set(snapshot.get("online", set())),
        "online_available": snapshot.get("online_available", True),
        "traffic_summary": dict(snapshot.get("traffic_summary", {})),
        "server_traffic_summary": dict(snapshot.get("server_traffic_summary", {})),
        "duplicate_records": _int(snapshot.get("duplicate_records")),
        "error": str(snapshot.get("error", "")),
        "stale": bool(snapshot.get("stale", False)),
    }


def _client_identity_key(item: dict[str, Any]) -> str:
    # 3x-ui uses email as the stable client identity across several inbound
    # protocols. A UUID may be blank or protocol-specific, so keying on it
    # would still duplicate the same user in the dashboard.
    return str(item.get("email") or "").strip().lower()


def deduplicate_clients(clients: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Collapse the same 3x-ui client returned from several inbounds.

    Some 3x-ui builds expose one traffic row per inbound. Those counters are
    often mirrors of the same client total, therefore summing them can inflate
    dashboard traffic many times over. We keep the maximum counter for each
    direction and retain all inbound IDs for diagnostics.
    """
    merged: dict[str, dict[str, Any]] = {}
    expiry_explicit: dict[str, bool] = {}
    duplicate_records = 0
    for source in clients:
        if not isinstance(source, dict) or not source.get("email"):
            continue
        key = _client_identity_key(source)
        if key not in merged:
            merged[key] = dict(source)
            merged[key]["inbound_ids"] = list(source.get("inbound_ids") or [])
            raw = source.get('raw')
            expiry_explicit[key] = _has_expiry_value(raw) if isinstance(raw, dict) else source.get('expiry_time') is not None
            continue
        duplicate_records += 1
        target = merged[key]
        # 3x-ui 3.11 permits case-sensitive email identities. Never collapse
        # differently cased identities or conflicting positive Telegram IDs.
        if str(target.get('email') or '').strip() != str(source.get('email') or '').strip():
            raise ValueError('3x-ui вернула конфликт регистров идентификаторов; требуется сверка')
        target_tg, source_tg = _int(target.get('tg_id')), _int(source.get('tg_id'))
        if target_tg > 0 and source_tg > 0 and target_tg != source_tg:
            raise ValueError('3x-ui вернула конфликт Telegram ID; требуется сверка')
        raw = source.get('raw')
        incoming_explicit = _has_expiry_value(raw) if isinstance(raw, dict) else source.get('expiry_time') is not None
        previous_explicit = expiry_explicit[key]
        if previous_explicit and incoming_explicit and _int(target.get('expiry_time')) != _int(source.get('expiry_time')):
            raise ValueError('3x-ui вернула дублирующиеся записи с разными сроками; требуется сверка')
        if incoming_explicit and not previous_explicit:
            target['expiry_time'] = _int(source.get('expiry_time'))
        elif not previous_explicit and not incoming_explicit:
            target['expiry_time'] = max(_int(target.get('expiry_time')), _int(source.get('expiry_time')))
        expiry_explicit[key] = previous_explicit or incoming_explicit
        for field in ("up", "down", "total", "last_online_ts"):
            target[field] = max(_int(target.get(field)), _int(source.get(field)))
        target["enable"] = bool(target.get("enable")) or bool(source.get("enable"))
        target["online"] = bool(target.get("online")) or bool(source.get("online"))
        target_uuid = str(target.get("uuid") or "").strip()
        source_uuid = str(source.get("uuid") or "").strip()
        variants = set(str(value) for value in target.get("credential_variants", []) if value)
        if target_uuid:
            variants.add(target_uuid)
        if source_uuid:
            variants.add(source_uuid)
        if not target_uuid and source_uuid:
            target["uuid"] = source_uuid
        if variants:
            target["credential_variants"] = sorted(variants)
        if not target.get("sub_id") and source.get("sub_id"):
            target["sub_id"] = str(source["sub_id"])
        if _int(target.get("tg_id")) <= 0 and _int(source.get("tg_id")) > 0:
            target["tg_id"] = _int(source.get("tg_id"))
        inbound_ids = {
            _int(value)
            for value in list(target.get("inbound_ids") or []) + list(source.get("inbound_ids") or [])
            if _int(value) > 0
        }
        target["inbound_ids"] = sorted(inbound_ids)
    return list(merged.values()), duplicate_records


_SERVER_TRAFFIC_SAMPLE: dict[str, Any] = {}
_SERVER_TRAFFIC_SAMPLE_LOCK = threading.Lock()

def _sample_network_rate(
    sent: int | None, received: int | None, source: str = "netTraffic",
) -> tuple[float | None, float | None, bool]:
    """Keep the original baseline for rapid polls, and recover each counter independently."""
    panel = _panel_key()
    with _SERVER_TRAFFIC_SAMPLE_LOCK:
        now = time.monotonic()
        prev = _SERVER_TRAFFIC_SAMPLE
        elapsed = now - prev.get("ts", now)
        same = prev.get("panel") == panel and prev.get("source") == source
        if same and 0 <= elapsed < 0.5:
            return prev["rates"]

        def speed(key, current):
            if not same or elapsed <= 0 or current is None or prev[key] is None or current < prev[key]:
                return None
            return round((current - prev[key]) / elapsed, 2)

        up, down = speed("up", sent), speed("down", received)
        rates = up, down, up is not None or down is not None
        prev.update(ts=now, up=sent, down=received, panel=panel, source=source, rates=rates)
        return rates

def _traffic_counter(obj: dict[str, Any], *names: str) -> int:
    for name in names:
        if name in obj and obj.get(name) is not None:
            try:
                return max(0, _int(obj.get(name)))
            except OverflowError:
                return 0
    return 0


def _finite_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default

def summarize_server_traffic(value: Any) -> dict[str, Any]:
    """Normalize current and legacy 3x-ui cumulative network counters.

    Different 3x-ui generations expose these as netTraffic.sent/recv or as
    netIO up/down (and some builds use tx/rx).  FargoVPN normalizes all of them
    and derives a short-window bytes/sec value for the monitoring page.
    """
    status = value if isinstance(value, dict) else {}
    counters = status.get("netTraffic") if isinstance(status.get("netTraffic"), dict) else {}
    netio = status.get("netIO") if isinstance(status.get("netIO"), dict) else {}
    source = counters or netio or status
    sent = _traffic_counter(source, "sent", "up", "tx", "netUp")
    received = _traffic_counter(source, "recv", "received", "down", "rx", "netDown")
    if not source or (sent == 0 and received == 0 and not any(k in source for k in ("sent","recv","up","down","tx","rx","netUp","netDown"))):
        return {}
    # Speed is sampled by _normalize_server_status(), the single authoritative
    # consumer for the monitoring card. Sampling here too would overwrite the
    # previous sample during the same refresh and make the displayed speed 0.
    return {
        "up": sent,
        "down": received,
        "used": sent + received,
        "up_speed": 0.0,
        "down_speed": 0.0,
        "source": "server-status",
    }


def summarize_inbound_traffic(value: Any) -> dict[str, Any]:
    inbounds = [item for item in (value if isinstance(value, list) else []) if isinstance(item, dict)]
    enabled = [item for item in inbounds if _bool(item.get("enable"), True)]

    def totals(rows: list[dict[str, Any]]) -> tuple[int, int]:
        up = down = 0
        for item in rows:
            # Current 3x-ui stores the per-client counters in clientStats while
            # inbound.up/down are the inbound aggregate. Prefer the aggregate,
            # but fall back to clientStats for older/newer response variants.
            item_up = _int(item.get("up"))
            item_down = _int(item.get("down"))
            stats = item.get("clientStats") if isinstance(item.get("clientStats"), list) else []
            if item_up == 0 and stats:
                item_up = sum(_int(stat.get("up")) for stat in stats if isinstance(stat, dict))
            if item_down == 0 and stats:
                item_down = sum(_int(stat.get("down")) for stat in stats if isinstance(stat, dict))
            up += max(0, item_up)
            down += max(0, item_down)
        return up, down

    up, down = totals(inbounds)
    enabled_up, enabled_down = totals(enabled)
    return {
        # The 3x-ui aggregate is based on inbound counters, including disabled
        # inbounds that still contain historical usage.
        "up": up,
        "down": down,
        "used": up + down,
        "enabled_up": enabled_up,
        "enabled_down": enabled_down,
        "enabled_used": enabled_up + enabled_down,
        "inbounds": len(inbounds),
        "enabled_inbounds": len(enabled),
        "source": "inbounds",
    }


_CONTROL_LOCK = threading.Lock()
_CONTROL_REFRESH_LOCK = threading.Lock()
_CONTROL_CACHE: dict[str, Any] = {
    "ts": 0.0,
    "status": {},
    "fail2ban": {},
    "xray_metrics": {},
    "observatory": {},
    "nodes": [],
    "error": "",
}


def _control_ttl() -> int:
    return max(15, _int(getattr(config, "XUI_CONTROL_CACHE_SECONDS", 30), 30))


def _copy_control_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    from services.node_performance import FRESH

    nodes = [dict(item) for item in value.get("nodes", []) if isinstance(item, dict)]
    now = int(time.time())
    for row in nodes:
        # A heartbeat can expire while the control snapshot is still in cache.
        heartbeat = row.pop("_heartbeat", None)
        if heartbeat and not 0 <= now - heartbeat <= FRESH:
            row.update(status="stale", cpu_pct=None, mem_pct=None, net_up=None,
                       net_down=None, latency_ms=None)
    return {
        "ts": float(value.get("ts", 0.0)),
        "cache_seconds": _control_ttl(),
        "status": dict(value.get("status") or {}),
        "fail2ban": dict(value.get("fail2ban") or {}),
        "xray_metrics": dict(value.get("xray_metrics") or {}),
        "observatory": dict(value.get("observatory") or {}),
        "nodes": nodes,
        "error": str(value.get("error") or ""),
    }


def _normalize_server_status(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    unavailable = raw.get("unavailableMetrics")
    missing = {str(k).lower().replace("_", "") for k in unavailable} if isinstance(unavailable, list) else set()

    def provided(source: dict, keys: tuple[str, ...]) -> bool:
        for key in keys:
            if source.get(key) is not None:
                return not isinstance(source[key], bool) and _finite_float(source[key], -1) >= 0
        return False

    mem = raw.get("mem") if isinstance(raw.get("mem"), dict) else {}
    swap = raw.get("swap") if isinstance(raw.get("swap"), dict) else {}
    disk = raw.get("disk") if isinstance(raw.get("disk"), dict) else {}
    # Legacy status responses contain both netIO (instantaneous bytes/sec)
    # and netTraffic (cumulative bytes). Never differentiate an instant rate.
    counters = raw.get("netTraffic") if isinstance(raw.get("netTraffic"), dict) else {}
    netio = raw.get("netIO") if isinstance(raw.get("netIO"), dict) else {}
    net = counters or netio
    load = raw.get("load") if isinstance(raw.get("load"), dict) else {}
    xray = raw.get("xray") if isinstance(raw.get("xray"), dict) else {}
    net_up = _traffic_counter(net, "up", "sent", "tx", "netUp")
    net_down = _traffic_counter(net, "down", "recv", "received", "rx", "netDown")
    net_up_speed = net_down_speed = None
    blocked = missing.intersection({"network", "net"})
    if counters and netio:
        if not blocked and "netio" not in missing:
            if "netup" not in missing and provided(netio, ("up", "tx")):
                net_up_speed = _finite_float(netio.get("up", netio.get("tx")))
            if "netdown" not in missing and provided(netio, ("down", "rx")):
                net_down_speed = _finite_float(netio.get("down", netio.get("rx")))
    elif (net and not blocked and ("nettraffic" if counters else "netio") not in missing
          and provided(net, ("up", "sent", "tx", "netUp"))
          and provided(net, ("down", "recv", "received", "rx", "netDown"))):
        # An unavailable direction can contain a placeholder zero. Do not
        # subtract that zero from the cumulative counter when it comes back.
        net_up_speed, net_down_speed, _ = _sample_network_rate(
            None if "netup" in missing else net_up, None if "netdown" in missing else net_down,
            "netTraffic" if counters else "netIO")
        if "netup" in missing:
            net_up_speed = None
        if "netdown" in missing:
            net_down_speed = None
    return {
        "_available": {
            "cpu": "cpu" not in missing and provided(raw, ("cpu",)),
            "tcp_count": "tcpcount" not in missing and provided(raw, ("tcpCount",)),
            "network": net_up_speed is not None or net_down_speed is not None,
        },
        "cpu": _finite_float(raw.get("cpu")),
        "mem_current": _int(mem.get("current")),
        "mem_total": _int(mem.get("total")),
        "swap_current": _int(swap.get("current")),
        "swap_total": _int(swap.get("total")),
        "disk_current": _int(disk.get("current")),
        "disk_total": _int(disk.get("total")),
        "net_up": net_up,
        "net_down": net_down,
        "net_up_speed": net_up_speed,
        "net_down_speed": net_down_speed,
        "tcp_count": _int(raw.get("tcpCount")),
        "load1": _finite_float(load.get("load1")),
        "load5": _finite_float(load.get("load5")),
        "load15": _finite_float(load.get("load15")),
        "xray_state": str(xray.get("state") or "unknown"),
        "xray_version": str(xray.get("version") or ""),
    }


def chart_snapshot_sync() -> tuple[float | None, float | None, float | None, str | None]:
    """3x-ui CPU and network only. Do not fetch nodes, Fail2ban or client data."""
    missing = (None, None, None, None)
    ttl = min(60, _control_ttl())
    key = _panel_key()
    with _CONTROL_LOCK:
        cache = _CONTROL_CACHE
        fresh = cache.get("panel") == key and 0 <= time.time() - cache["ts"] < ttl
        status = cache["status"] if fresh else None
        stamp = cache["ts"]
    if status is None:
        result = request_json_sync("GET", "panel/api/server/status", timeout=3)
        if key != _panel_key():
            return missing
        status = _normalize_server_status(result.get("obj"))
        stamp = time.time()
    available = status.get("_available", {})
    return (
        status.get("cpu") if available.get("cpu") else None,
        status.get("net_down_speed") if available.get("network") else None,
        status.get("net_up_speed") if available.get("network") else None,
        datetime.fromtimestamp(stamp, timezone.utc).isoformat() if status else None,
    )


def chart_status_sync() -> tuple[float | None, float | None, float | None]:
    """Compatibility for callers requiring a complete speed pair."""
    cpu, down, up, _ = chart_snapshot_sync()
    return (cpu, down, up) if down is not None and up is not None else (cpu, None, None)


def _normalize_node_summaries(value: Any) -> list[dict[str, Any]]:
    """Keep only safe read-only node summary fields from the 3x-ui API."""
    from services.node_performance import normalize_node

    now = int(time.time())
    rows = value if isinstance(value, list) else []
    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sample = normalize_node(row, now)
        result.append({
            "guid": str(row.get("guid") or ""),
            "parent_guid": str(row.get("parentGuid") or ""),
            "name": str(row.get("name") or row.get("remark") or "Без имени"),
            "address": str(row.get("address") or ""),
            "status": sample["status"],
            "_heartbeat": sample["ts"],
            "version": str(row.get("panelVersion") or row.get("version") or row.get("xrayVersion") or ""),
            "enabled": _bool(row.get("enabled", row.get("enable", True)), True),
            **{name: sample[name] for name in ("cpu_pct", "mem_pct", "net_up", "net_down", "latency_ms")},
        })
    return result


def fetch_control_snapshot_sync(force: bool = False) -> dict[str, Any]:
    """Fetch a small cached set of 3x-ui control telemetry.

    3x-ui already caches its machine snapshot. We therefore avoid polling every
    history metric on every dashboard refresh; longer histories are fetched only
    by dedicated monitoring features. Unsupported optional endpoints are ignored
    without inventing replacement values.
    """
    ttl = _control_ttl()
    now = time.time()
    panel_key = _panel_key()
    with _CONTROL_LOCK:
        if not force and _CONTROL_CACHE.get("panel") == panel_key and 0 <= now - _CONTROL_CACHE["ts"] < ttl:
            return _copy_control_snapshot(_CONTROL_CACHE)
    with _CONTROL_REFRESH_LOCK:
        now = time.time()
        panel_key = _panel_key()
        with _CONTROL_LOCK:
            if not force and _CONTROL_CACHE.get("panel") == panel_key and 0 <= now - _CONTROL_CACHE["ts"] < ttl:
                return _copy_control_snapshot(_CONTROL_CACHE)
        result = {"ts": now, "status": {}, "fail2ban": {}, "xray_metrics": {}, "observatory": {}, "nodes": [], "error": ""}
        errors: list[str] = []
        # The dashboard only needs the cheap, authoritative server status and node list.
        # Heavier telemetry endpoints are fetched on the dedicated monitoring view.
        # Keeping this snapshot sequential avoids bursts of concurrent requests into
        # a small 3x-ui instance, which can otherwise contend for CPU/SQLite locks.
        optional = (
            ("status", "GET", "panel/api/server/status"),
            ("nodes", "GET", "panel/api/nodes/list"),
            ("fail2ban", "GET", "panel/api/server/fail2banStatus"),
        )
        for key, method, path in optional:
            try:
                data = request_json_sync(method, path, timeout=5.0)
                obj = data.get("obj")
                if key == "status":
                    if not isinstance(obj, dict) or not obj:
                        raise RuntimeError("3x-ui вернула пустой server/status")
                    result[key] = _normalize_server_status(obj)
                elif key == "nodes":
                    result[key] = _normalize_node_summaries(obj)
                elif key == "fail2ban" and isinstance(obj, dict):
                    installed = _bool(obj.get("installed"))
                    enabled = _bool(obj.get("enabled"))
                    result[key] = {
                        "installed": installed,
                        "enabled": enabled,
                        "usable": _bool(obj.get("usable")),
                        "status": "enabled" if enabled else ("disabled" if installed else "not installed"),
                    }
            except Exception as exc:
                # Optional routes do not exist on older panels. A missing
                # node/Fail2ban route must not make healthy Xray look offline.
                if key == "status":
                    errors.append(f"{key}: {exc}")
                else:
                    logger.debug("3x-ui optional telemetry %s unavailable: %s", key, exc)
        result["error"] = "; ".join(errors[:3])
        with _CONTROL_LOCK:
            if panel_key != _panel_key():
                return _copy_control_snapshot({"error": "Настройки 3x-ui изменились во время запроса"})
            _CONTROL_CACHE.update(result, panel=panel_key)
            return _copy_control_snapshot(_CONTROL_CACHE)


def fetch_client_extra_sync(email: str) -> dict[str, Any]:
    """Fetch optional per-client details from 3x-ui on demand.

    IP history is privacy-sensitive and relatively expensive, so it is never
    included in the global snapshot. The detail page may request it explicitly.
    """
    clean_email = str(email or "").strip()
    if not clean_email:
        return {"traffic": {}, "ips": [], "error": "Нет email 3x-ui"}
    result: dict[str, Any] = {"traffic": {}, "ips": [], "error": ""}
    errors: list[str] = []
    try:
        payload = request_json_sync("GET", f"panel/api/clients/traffic/{quote(clean_email, safe='')}", timeout=6.0)
        if isinstance(payload.get("obj"), dict):
            result["traffic"] = payload["obj"]
    except Exception as exc:
        errors.append(f"traffic: {exc}")
    try:
        payload = request_json_sync("POST", f"panel/api/clients/ips/{quote(clean_email, safe='')}", timeout=6.0)
        obj = payload.get("obj")
        if isinstance(obj, list):
            result["ips"] = [item for item in obj if isinstance(item, (dict, str)) and item][-20:]
    except Exception as exc:
        errors.append(f"ips: {exc}")
    result["error"] = "; ".join(errors)[:800]
    return result


def _reserve_snapshot_generation(target: str) -> int:
    """Order reads across workers in PostgreSQL before doing any panel I/O."""
    with database_adapter.connect(target, timeout=20) as connection:
        row = connection.execute(
            """INSERT INTO xui_sync_state(source,issued,applied) VALUES ('users',1,0)
               ON CONFLICT(source) DO UPDATE SET issued=xui_sync_state.issued+1
               RETURNING issued"""
        ).fetchone()
        return int(row[0])


def mark_panel_change(connection: Any) -> None:
    """Fence all earlier reads in the transaction writing a manual/paid change.

    One full panel list owns the entire users table. Credentials and panel URL
    changes must not split that table into independent ordering domains.
    """
    connection.execute(
        """INSERT INTO xui_sync_state(source,issued,applied) VALUES ('users',1,1)
           ON CONFLICT(source) DO UPDATE
           SET issued=xui_sync_state.issued+1, applied=xui_sync_state.issued+1"""
    )


def _online_users(timeout=None) -> set[str]:
    path = "panel/api/clients/onlines"
    data = request_json_sync("POST", path) if timeout is None else request_json_sync("POST", path, timeout=timeout)
    if not isinstance(data.get("obj"), list):
        raise ValueError("Нет данных об онлайне 3x-ui")
    users = set()
    for item in data["obj"]:
        name = item.get("email") if isinstance(item, dict) else item
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Некорректный ответ об онлайне 3x-ui")
        users.add(name.strip().lower())
    return users


def online_count_sync() -> int | None:
    """Reuse a fresh snapshot or fetch only the online list, never a full sync."""
    ttl = min(60, max(5, _int(getattr(config, "XUI_CACHE_SECONDS", 15), 15)))
    with _CACHE_LOCK:
        cache = _panel_cache_locked()
        if not cache.get("stale") and 0 <= time.time() - cache.get("ts", 0) < ttl:
            return len(cache["online"]) if cache.get("online_available") else None
    try:
        count = len(_online_users(timeout=3))
    except Exception as error:
        logger.debug("3x-ui online count unavailable (%s)", type(error).__name__)
        return None
    with _CACHE_LOCK:
        return count if cache is _panel_cache_locked() else None


def fetch_snapshot_sync(force: bool = False, *, sync_target: str | None = None) -> dict[str, Any]:
    """Fetch and cache current clients, traffic, online status and last-seen data."""
    ttl = max(5, _int(getattr(config, "XUI_CACHE_SECONDS", 15), 15))

    def reusable(cache: dict[str, Any]) -> bool:
        # A display-only read did not reserve a write generation. Never give it
        # a later generation after its response has already arrived.
        attempt = cache.get("attempt_ts")
        return (not force and attempt is not None and 0 <= time.time() - attempt < ttl
                and (sync_target is None or cache.get("stale") or cache.get("_sync_target") == sync_target))

    with _CACHE_LOCK:
        cache = _panel_cache_locked()
        if reusable(cache):
            return _copy_snapshot(cache)

    # Ordinary dashboard polls never queue behind slow 3x-ui requests.
    if not _CACHE_REFRESH_LOCK.acquire(blocking=force):
        with _CACHE_LOCK:
            cached = _copy_snapshot(_panel_cache_locked())
        cached["stale"] = True
        return cached
    try:
        with _CACHE_LOCK:
            cache = _panel_cache_locked()
            if reusable(cache):
                return _copy_snapshot(cache)

        refresh_started = time.monotonic()
        try:
            generation = _reserve_snapshot_generation(sync_target) if sync_target is not None else None
            list_data = _client_list_sync()
            raw_clients = list_data.get("obj")
            if not isinstance(raw_clients, list):
                raise ValueError("3x-ui вернула некорректный список клиентов; синхронизация отменена")
            if any(not isinstance(item, dict) for item in raw_clients):
                raise ValueError("3x-ui вернула неполный список клиентов; синхронизация отменена")
            clients = [normalize_client(item, allow_deferred=True) for item in raw_clients]
            if any(not item.get("email") for item in clients):
                raise ValueError("3x-ui вернула клиента без идентификатора; синхронизация отменена")
            # 3x-ui current builds expose authoritative per-client counters as
            # inbound.clientStats too. Merge them only when clients/list did not
            # provide usable traffic, keeping clients/list as the primary source.
            inbound_rows = None
            expiry_resolved: set[str] = set()
            try:
                inbound_rows = _inbounds_sync(force=force, snapshot_cache=cache)
                stats_by_email: dict[str, dict[str, Any]] = {}
                for inbound in inbound_rows:
                    if not isinstance(inbound, dict):
                        continue
                    for stat in inbound.get("clientStats") or []:
                        if not isinstance(stat, dict):
                            continue
                        email = str(stat.get("email") or "").strip().lower()
                        if not email:
                            continue
                        current = stats_by_email.setdefault(email, {})
                        current["up"] = max(_int(current.get("up")), _int(stat.get("up")))
                        current["down"] = max(_int(current.get("down")), _int(stat.get("down")))
                        current["total"] = max(_int(current.get("total")), _int(stat.get("total")))
                        if 'expiryTime' in stat:
                            current.setdefault('_expiry_values', []).append(stat['expiryTime'])
                        current["lastOnline"] = max(_int(current.get("lastOnline")), _int(stat.get("lastOnline")))
                        if not current.get("uuid") and stat.get("uuid"):
                            current["uuid"] = stat.get("uuid")
                for item in clients:
                    fallback = stats_by_email.get(str(item.get("email") or "").strip().lower())
                    if not fallback:
                        continue
                    if _int(item.get("up")) == 0:
                        item["up"] = _int(fallback.get("up"))
                    if _int(item.get("down")) == 0:
                        item["down"] = _int(fallback.get("down"))
                    if _int(item.get("total")) == 0:
                        item["total"] = _int(fallback.get("total"))
                    if not _has_expiry_value(item.get("raw")):
                        values = fallback.get('_expiry_values', [])
                        if values:
                            parsed = {_validated_expiry(value, allow_deferred=True) for value in values}
                            if len(parsed) != 1:
                                raise ValueError('3x-ui вернула конфликтующие сроки статистики; требуется сверка')
                            item['expiry_time'] = parsed.pop()
                            expiry_resolved.add(str(item.get('email') or '').strip().lower())
                    if _int(item.get("last_online_ts")) == 0:
                        item["last_online_ts"] = normalize_timestamp_ms(fallback.get("lastOnline"))
                    if (not item.get("uuid") and fallback.get("uuid")
                            and not _client_field_present(item["raw"], "uuid")):
                        item["uuid"] = str(fallback.get("uuid"))
            except Exception as error:
                logger.debug("3x-ui clientStats fallback unavailable: %s", error)
            if any(not _has_expiry_value(item.get('raw')) and
                   str(item.get('email') or '').strip().lower() not in expiry_resolved for item in clients):
                raise ValueError('Срок клиента 3x-ui неизвестен; синхронизация отменена')
            clients, duplicate_records = deduplicate_clients(clients)
    
            traffic_summary: dict[str, Any] = {}
            try:
                if inbound_rows is None:
                    inbound_rows = _inbounds_sync(force=force, snapshot_cache=cache)
                traffic_summary = summarize_inbound_traffic(inbound_rows)
            except Exception as error:
                logger.debug("3x-ui inbound traffic unavailable: %s", error)
    
            server_traffic_summary: dict[str, Any] = {}
            try:
                server_data = request_json_sync("GET", "panel/api/server/status")
                server_traffic_summary = summarize_server_traffic(server_data.get("obj"))
            except Exception as error:
                # Older 3x-ui versions may not expose this endpoint through the API
                # token. The dashboard then falls back to inbound/client counters.
                logger.debug("3x-ui server traffic unavailable: %s", error)
    
            last_online: dict[str, int] = {}
            online: set[str] = set()
            try:
                last_data = request_json_sync("POST", "panel/api/clients/lastOnline")
                last_online = _last_online_map(last_data.get("obj"))
            except Exception as error:
                logger.debug("3x-ui lastOnline unavailable: %s", error)
            online_available = False
            try:
                online = _online_users()
                online_available = True
            except Exception as error:
                logger.debug("3x-ui onlines unavailable: %s", error)
    
            for item in clients:
                email_key = str(item["email"]).lower()
                if last_online.get(email_key, 0) > 0:
                    item["last_online_ts"] = last_online[email_key]
                item["online"] = email_key in online
    
            snapshot = {
                "ts": time.time(),
                "generation": generation,
                "clients": clients,
                "by_email": {str(item["email"]).lower(): item for item in clients},
                # Keep this index strictly authoritative. Legacy email suffixes are
                # considered only by find_client_by_telegram_id_sync() for the one
                # concrete Telegram user currently being recovered.
                "by_tg_id": {
                    int(item.get("tg_id") or 0): item
                    for item in clients
                    if int(item.get("tg_id") or 0) > 0
                },
                "online": online,
                "online_available": online_available,
                "traffic_summary": traffic_summary,
                "server_traffic_summary": server_traffic_summary,
                "duplicate_records": duplicate_records,
                "error": "",
                "stale": False,
            }
            with _CACHE_LOCK:
                if cache is not _panel_cache_locked():
                    return _copy_snapshot({"stale": True, "error": "Кэш 3x-ui сброшен во время запроса"})
                cache.update(snapshot, attempt_ts=snapshot["ts"], _sync_target=sync_target)
            refresh_ms = int((time.monotonic() - refresh_started) * 1000)
            if refresh_ms >= 1000:
                logger.warning(
                    "performance operation=xui_snapshot_refresh duration_ms=%s clients=%s",
                    refresh_ms, len(clients),
                )
            return _copy_snapshot(snapshot)
        except Exception as error:
            logger.warning("Не удалось получить свежие данные 3x-ui: %s", error)
            with _CACHE_LOCK:
                if cache is not _panel_cache_locked():
                    return _copy_snapshot({"stale": True, "error": "Кэш 3x-ui сброшен во время запроса"})
                # Throttle retries without advancing the last successful timestamp.
                cache.update(error=str(error), stale=True, attempt_ts=time.time())
                return _copy_snapshot(cache)

    finally:
        _CACHE_REFRESH_LOCK.release()


def invalidate_snapshot_cache() -> None:
    global _CACHE
    with _CACHE_LOCK:
        _CACHE = {}


def snapshot_cache_status() -> dict[str, Any]:
    """Return the current in-memory 3x-ui snapshot without starting network I/O.

    This is intentionally read-only and is used by frequent health/status polling.
    A status endpoint must not turn a 10-second browser poll into a 3x-ui refresh
    plus a SQLite write transaction every time the cache expires.
    """
    with _CACHE_LOCK:
        cache = _panel_cache_locked()
        snapshot = _copy_snapshot(cache)
        snapshot["last_attempt_ts"] = cache.get("attempt_ts")
    ttl = max(5, _int(getattr(config, "XUI_CACHE_SECONDS", 15), 15))
    age = time.time() - float(snapshot.get("ts") or 0) if snapshot.get("ts") else float("inf")
    snapshot["cache_age_seconds"] = max(0.0, age) if age != float("inf") else None
    snapshot["cache_fresh"] = bool(snapshot["ts"] and not snapshot["stale"] and 0 <= age < ttl)
    snapshot["stale"] = not snapshot["cache_fresh"]
    return snapshot


def _stable_negative_id(email: str) -> int:
    digest = hashlib.sha256(email.lower().encode("utf-8")).digest()
    return -(int.from_bytes(digest[:7], "big") % 9_000_000_000 + 1)


def _ensure_user_columns(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(users)")}
    additions = {
        "last_online_ts": "INTEGER DEFAULT 0",
        "last_sync_at": "TEXT",
        "identity_source": "TEXT",
        "identity_updated_at": "TEXT",
        "notes": "TEXT",
        "remote_comment": "TEXT",
    }
    for name, ddl in additions.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")


def _rekey_related_rows(connection: sqlite3.Connection, old_tg_id: int, new_tg_id: int) -> None:
    """Move user-linked records when a restored placeholder ID is repaired.

    The old implementation only moved payments/messages/events. A restore can
    also leave referral, push, access-token and pending-registration rows pinned
    to the placeholder, which later makes the account look split in the panel.
    """
    old_tg_id = int(old_tg_id)
    new_tg_id = int(new_tg_id)
    if old_tg_id == new_tg_id:
        return

    def has_table(name: str) -> bool:
        return bool(connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone())

    def has_column(name: str, column: str) -> bool:
        return column in {
            str(row[1]) for row in connection.execute(f"PRAGMA table_info({name})")
        }

    # These tables carry the same Telegram identity without a uniqueness
    # constraint on tg_id, so moving them is lossless.
    for table in (
        "payments", "message_log", "user_events", "push_subscriptions",
        "pending_registrations", "cabinet_access_tokens",
    ):
        if has_table(table) and has_column(table, "tg_id"):
            connection.execute(
                f"UPDATE {table} SET tg_id=? WHERE tg_id=?",
                (new_tg_id, old_tg_id),
            )

    if has_table("access_invites") and has_column("access_invites", "owner_id"):
        # owner_id is unique. If the real account already has an invite, keep
        # the existing row and retire the stale placeholder reference.
        target_exists = connection.execute(
            "SELECT 1 FROM access_invites WHERE owner_id=?", (new_tg_id,)
        ).fetchone()
        if target_exists:
            connection.execute("DELETE FROM access_invites WHERE owner_id=?", (old_tg_id,))
        else:
            connection.execute(
                "UPDATE access_invites SET owner_id=? WHERE owner_id=?",
                (new_tg_id, old_tg_id),
            )

    if has_table("access_attempts") and has_column("access_attempts", "tg_id"):
        target_exists = connection.execute(
            "SELECT 1 FROM access_attempts WHERE tg_id=?", (new_tg_id,)
        ).fetchone()
        if target_exists:
            connection.execute("DELETE FROM access_attempts WHERE tg_id=?", (old_tg_id,))
        else:
            connection.execute(
                "UPDATE access_attempts SET tg_id=? WHERE tg_id=?",
                (new_tg_id, old_tg_id),
            )

    if has_table("referral_rewards"):
        if has_column("referral_rewards", "referrer_tg_id"):
            connection.execute(
                "UPDATE referral_rewards SET referrer_tg_id=? WHERE referrer_tg_id=?",
                (new_tg_id, old_tg_id),
            )
        if has_column("referral_rewards", "referred_tg_id"):
            # referred_tg_id is UNIQUE. If a target row already exists, it is the
            # surviving account's ledger entry; discard only the stale duplicate.
            target_exists = connection.execute(
                "SELECT 1 FROM referral_rewards WHERE referred_tg_id=?", (new_tg_id,)
            ).fetchone()
            if target_exists:
                connection.execute("DELETE FROM referral_rewards WHERE referred_tg_id=?", (old_tg_id,))
            else:
                connection.execute(
                    "UPDATE referral_rewards SET referred_tg_id=? WHERE referred_tg_id=?",
                    (new_tg_id, old_tg_id),
                )

    if has_table("telegram_link_requests"):
        if has_column("telegram_link_requests", "local_tg_id"):
            connection.execute(
                "UPDATE telegram_link_requests SET local_tg_id=? WHERE local_tg_id=?",
                (new_tg_id, old_tg_id),
            )
        if has_column("telegram_link_requests", "resolved_tg_id"):
            connection.execute(
                "UPDATE telegram_link_requests SET resolved_tg_id=? WHERE resolved_tg_id=?",
                (new_tg_id, old_tg_id),
            )

    from identity_migration import _rekey_family_metadata
    _rekey_family_metadata(connection, old_tg_id, new_tg_id)

    # user_events.rekey_message_state handles the primary-key state table and
    # its own collision-safe merge logic.
    user_events.rekey_message_state(connection, old_tg_id, new_tg_id)

    # Referral ownership stored on the users table is another foreign-key-like
    # reference that must follow the repaired identity.
    if has_table("users") and has_column("users", "referred_by_tg_id"):
        connection.execute(
            "UPDATE users SET referred_by_tg_id=? WHERE referred_by_tg_id=?",
            (new_tg_id, old_tg_id),
        )


def sync_snapshot_to_db(snapshot: dict[str, Any], db_path: str | Path | None = None) -> int:
    """Persist a live snapshot and repair legacy rows whose TG ID was lost.

    A positive ``tgId`` from 3x-ui is authoritative. Numeric email suffixes are
    deliberately *not* promoted here: old manual clients used Unix timestamps in
    the same position. The suffix is considered only when a concrete Telegram ID
    is being recovered by the bot/payment flow. Username alone is never identity.
    """
    if not isinstance(snapshot, dict) or snapshot.get("stale"):
        return 0
    generation = snapshot.get("generation")
    if generation is None and "ts" in snapshot:
        # Only fetch_and_sync may persist cached or timed panel reads.
        return 0
    clients = snapshot.get("clients")
    if not isinstance(clients, list):
        return 0
    target = str(db_path or config.DB_PATH)
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    changed = 0

    connection = database_adapter.connect(target, timeout=20)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=20000")
        if generation is not None:
            # The conditional update locks this source until the users commit.
            # A rollback also rolls back the claim, so the same cache can retry.
            # A single-profile lookup can consume this same cached generation
            # first. It must not suppress the other rows in the complete list.
            claimed = connection.execute(
                """UPDATE xui_sync_state SET applied=?,full_applied=?
                   WHERE source='users' AND applied<=? AND full_applied<? AND issued>=? RETURNING applied""",
                (generation,) * 5,
            ).fetchone()
            if not claimed:
                state = connection.execute("SELECT applied FROM xui_sync_state WHERE source='users'").fetchone()
                if not state or int(state[0]) != generation:
                    snapshot.update(stale=True, error="Снимок заменён более свежими данными 3x-ui")
                    with _CACHE_LOCK:
                        if _CACHE.get("generation") == generation:
                            _CACHE.clear()
                return 0
        _ensure_user_columns(connection)
        if not clients:
            # A genuinely empty 3x-ui list is valid, but interpreting it as
            # proof that every local profile should be disabled is unsafe.
            if connection.execute("SELECT 1 FROM users WHERE TRIM(email) <> '' LIMIT 1").fetchone():
                logger.warning('3x-ui вернула пустой список при существующих клиентах FargoVPN; требуется сверка')
            connection.commit()
            return 0
        rows = connection.execute(
            "SELECT tg_id,username,uuid,email,expiry_time,enable,last_reminder_days,notes,"
            "sub_id,remote_comment,up,down,total,last_online_ts,identity_source FROM users"
        ).fetchall()
        row_dicts = [dict(row) for row in rows]
        by_email, ambiguous_emails = build_unique_identity_index(row_dicts, "email")
        by_uuid, ambiguous_uuids = build_unique_identity_index(row_dicts, "uuid")
        matched_ids: set[int] = set()
        protected_local_ids: set[int] = set()

        for item in clients:
            if not isinstance(item, dict) or not item.get("email"):
                continue
            email = str(item["email"]).strip()
            email_key = email.casefold()
            uuid_key = str(item.get("uuid") or "").strip().casefold()
            source_row, identity_conflict = match_local_identity(
                email_key, uuid_key, by_email, by_uuid, ambiguous_emails, ambiguous_uuids
            )
            if identity_conflict:
                # Keep every candidate intact and never let an ambiguous
                # panel client overwrite a real Telegram account.
                for candidate in row_dicts:
                    candidate_email = str(candidate.get("email") or "").strip().casefold()
                    candidate_uuid = str(candidate.get("uuid") or "").strip().casefold()
                    if ((email_key and candidate_email == email_key) or
                            (uuid_key and candidate_uuid == uuid_key)):
                        protected_local_ids.add(int(candidate.get("tg_id") or 0))
                logger.error(
                    "Неоднозначная идентичность клиента 3x-ui; связь оставлена без изменения "
                    "(email_present=%s uuid_present=%s)", bool(email_key), bool(uuid_key),
                )
            row = dict(source_row) if source_row and not identity_conflict else None
            panel_tg_id = _int(item.get("tg_id"))
            if _int(item.get("expiry_time")) < 0:
                # FargoVPN's billing stores deadlines. Preserve the local row until
                # 3x-ui reports an activated deadline, including its current enable flag.
                if row:
                    protected_local_ids.add(int(row["tg_id"]))
                continue
            inferred_tg_id = panel_tg_id if panel_tg_id > 0 and not identity_conflict else 0

            if row:
                current_tg_id = int(row["tg_id"])
                old_uuid = str(row.get("uuid") or "").strip().casefold()
                old_sub = str(row.get("sub_id") or "")
                same_owner = panel_tg_id > 0 and panel_tg_id == current_tg_id
                uuid_conflict = bool(old_uuid and uuid_key and old_uuid != uuid_key)
                sub_conflict = bool(old_sub and item.get("sub_id") and old_sub != item["sub_id"])
                credential_conflict = uuid_conflict or (sub_conflict and not (old_uuid and old_uuid == uuid_key))
                legacy_merge = current_tg_id <= 0 and inferred_tg_id > 0
                # An email can be reused. Accept a credential rotation only with
                # independent owner evidence, never by email alone.
                if ((current_tg_id > 0 and panel_tg_id > 0 and not same_owner)
                        or (credential_conflict and not same_owner and not legacy_merge)):
                    protected_local_ids.update({current_tg_id, panel_tg_id})
                    logger.warning("3x-ui: конфликт привязки клиента; локальная запись сохранена до сверки")
                    continue
                if legacy_merge:
                    existing = connection.execute(
                        "SELECT * FROM users WHERE tg_id=?",
                        (inferred_tg_id,),
                    ).fetchone()
                    if existing:
                        existing_dict = dict(existing)
                        # A placeholder may merge into a positive ID only if
                        # the occupied row independently matches this client.
                        occupied_email = str(existing_dict.get("email") or "").strip().casefold()
                        occupied_uuid = str(existing_dict.get("uuid") or "").strip().casefold()
                        identity_agrees = bool(
                            (email_key and occupied_email == email_key) or
                            (uuid_key and occupied_uuid == uuid_key)
                        )
                        conflicting_fields = bool(
                            (occupied_email and email_key and occupied_email != email_key) or
                            (occupied_uuid and uuid_key and occupied_uuid != uuid_key)
                        )
                        if identity_agrees and not conflicting_fields:
                            existing_username = normalize_username(existing_dict.get("username"), inferred_tg_id)
                            # A negative-ID row is a 3x-ui/local display identity, not
                            # a Telegram observation. Never promote it to a Telegram
                            # handle during merge, even when it looks syntactically valid.
                            # Invalid target placeholders become NULL; a trusted direct
                            # Telegram update can repopulate the handle later.
                            if not existing_username:
                                if existing_dict.get("username"):
                                    connection.execute(
                                        "UPDATE users SET username=NULL WHERE tg_id=?",
                                        (inferred_tg_id,),
                                    )
                                existing_dict["username"] = None
                            from identity_migration import _merge_duplicate_user, IdentityImportError
                            try:
                                _merge_duplicate_user(connection, inferred_tg_id, current_tg_id, existing_username or "")
                            except IdentityImportError:
                                # A disputed business profile must remain unchanged; do
                                # not apply the remote snapshot to either side.
                                protected_local_ids.update({current_tg_id, inferred_tg_id})
                                logger.error("Конфликт данных при восстановлении identity; требуется ручная сверка")
                                continue
                            _rekey_related_rows(connection, current_tg_id, inferred_tg_id)
                            row = existing_dict
                            tg_id = inferred_tg_id
                            changed += 1
                        else:
                            logger.error(
                                "Запрошенное переназначение TG ID отклонено из-за конфликта identity "
                                "(old_id=%s target_id=%s)", current_tg_id, inferred_tg_id,
                            )
                            tg_id = current_tg_id
                            protected_local_ids.add(current_tg_id)
                    elif credential_conflict:
                        protected_local_ids.add(current_tg_id)
                        logger.warning("3x-ui: конфликт при восстановлении привязки; требуется сверка")
                        continue
                    else:
                        _rekey_related_rows(connection, current_tg_id, inferred_tg_id)
                        connection.execute(
                            "UPDATE users SET tg_id=? WHERE tg_id=?",
                            (inferred_tg_id, current_tg_id),
                        )
                        row["tg_id"] = inferred_tg_id
                        tg_id = inferred_tg_id
                        changed += 1
                else:
                    tg_id = current_tg_id
            else:
                tg_id = inferred_tg_id or _stable_negative_id(email)
                # A positive Telegram ID already owned by another local row is
                # never sufficient evidence to overwrite that row.
                if tg_id > 0:
                    occupied = connection.execute(
                        "SELECT tg_id,email,uuid FROM users WHERE tg_id=?", (tg_id,)
                    ).fetchone()
                    if occupied:
                        occupied_dict = dict(occupied)
                        email_matches = bool(email_key and str(occupied_dict.get("email") or "").strip().casefold() == email_key)
                        uuid_matches = bool(uuid_key and str(occupied_dict.get("uuid") or "").strip().casefold() == uuid_key)
                        if not (email_matches or uuid_matches):
                            logger.error(
                                "Клиент 3x-ui с занятым TG ID сохранён без привязки (tg_id=%s)", tg_id
                            )
                            protected_local_ids.add(tg_id)
                            tg_id = _stable_negative_id(email)
                        else:
                            # It matches identity evidence despite an unmatched
                            # local index; this can happen on legacy malformed keys.
                            row = occupied_dict
                            tg_id = int(occupied_dict["tg_id"])

            if tg_id in matched_ids:
                logger.warning("Повторяющийся TG ID %s у клиента %s; запись оставлена без Telegram-привязки", tg_id, email)
                tg_id = _stable_negative_id(email)
            matched_ids.add(tg_id)

            raw_username = str((row or {}).get("username") or "")
            current_username = normalize_username(raw_username, tg_id)
            # A 3x-ui email such as "demo+12345" is not a Telegram
            # username. For Telegram-linked IDs, keep only a verified current
            # handle (or NULL); unbound negative-ID clients retain the legacy
            # email-derived label for backward-compatible panel display.
            if tg_id > 0:
                username = current_username or None
            else:
                username = current_username or (email.rsplit("_", 1)[0] or "Веб-клиент")
            username_changed = row is None or (
                bool(raw_username) and not current_username and tg_id > 0
            ) or (bool(current_username) and current_username != raw_username.strip().lstrip("@"))
            old = row or {}
            raw = item.get("raw") or {}
            # Compact list records omit credentials and comments present in
            # clients/get. Keep local values without issuing one GET per user.
            def projected(field: str, original: str, column: str) -> str:
                value = str(item.get(field) or "")
                if value or _client_field_present(raw, original):
                    return value
                return str(old.get(column) or "")

            panel_comment = projected("comment", "comment", "remote_comment").strip()[:255]
            if tg_id > 0 and is_generated_identity_comment(panel_comment, tg_id, email):
                panel_comment = ""
            last_online_ts = _int(item.get("last_online_ts"))
            last_online = (
                panel_from_timestamp(last_online_ts / 1000).strftime("%Y-%m-%d %H:%M:%S")
                if last_online_ts > 0
                else None
            )
            new_uuid = projected("uuid", "uuid", "uuid")
            new_sub_id = projected("sub_id", "subId", "sub_id")
            new_expiry = _int(item.get("expiry_time"))
            new_enable = int(bool(item.get("enable")))
            new_up = _int(item.get("up"))
            new_down = _int(item.get("down"))
            new_total = _int(item.get("total"))
            old_last_online_ts = _int(old.get("last_online_ts")) if row else 0
            merged_last_online_ts = max(last_online_ts, old_last_online_ts)
            data_changed = (
                row is None
                or username_changed
                or str(old.get("uuid") or "") != new_uuid
                or str(old.get("email") or "") != email
                or _int(old.get("expiry_time")) != new_expiry
                or _int(old.get("enable"), 1) != new_enable
                or _int(old.get("up")) != new_up
                or _int(old.get("down")) != new_down
                or _int(old.get("total")) != new_total
                or str(old.get("sub_id") or "") != new_sub_id
                or old_last_online_ts != merged_last_online_ts
                or str(old.get("remote_comment") or "") != panel_comment
            )
            if data_changed:
                connection.execute(
                    """
                    INSERT INTO users(
                        tg_id,username,uuid,email,expiry_time,enable,up,down,total,sub_id,remote_comment,
                        last_online,last_online_ts,last_sync_at,last_reminder_days
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,-1)
                    ON CONFLICT(tg_id) DO UPDATE SET
                        username=CASE WHEN ? THEN excluded.username
                                      ELSE COALESCE(NULLIF(users.username,''),excluded.username) END,
                        uuid=excluded.uuid,email=excluded.email,
                        last_reminder_days=CASE
                            WHEN COALESCE(users.expiry_time,0) <> COALESCE(excluded.expiry_time,0) THEN -1
                            ELSE users.last_reminder_days
                        END,
                        expiry_time=excluded.expiry_time,
                        enable=excluded.enable,up=excluded.up,down=excluded.down,total=excluded.total,
                        sub_id=excluded.sub_id,
                        notes=users.notes,
                        remote_comment=excluded.remote_comment,
                        last_online=COALESCE(excluded.last_online,users.last_online),
                        last_online_ts=GREATEST(COALESCE(excluded.last_online_ts,0),COALESCE(users.last_online_ts,0)),
                        last_sync_at=excluded.last_sync_at
                    """,
                    (
                        tg_id, username, new_uuid, email, new_expiry, new_enable,
                        new_up, new_down, new_total, new_sub_id, panel_comment, last_online,
                        last_online_ts, now_text, username_changed,
                    ),
                )
                changed += 1
            old_identity_source = str(old.get("identity_source") or "").strip().casefold()
            # A 3x-ui sync confirms the subscription/client record, not a
            # Telegram username. Keep stronger identity provenance (Telegram
            # update or explicit admin confirmation) across recurring syncs.
            if panel_tg_id > 0 and tg_id == panel_tg_id and not identity_conflict and (row is None or not old_identity_source):
                connection.execute(
                    "UPDATE users SET identity_source='3x-ui',identity_updated_at=? WHERE tg_id=?",
                    (now_text, tg_id),
                )
                changed += 1

        # A successful full list is authoritative. Keep metadata, but disable local
        # rows that no longer exist in 3x-ui so reminders cannot target them.
        for source_row in rows:
            tg_id = int(source_row["tg_id"])
            if source_row["email"] and tg_id not in matched_ids and tg_id not in protected_local_ids and _int(source_row["enable"], 1) != 0:
                connection.execute(
                    "UPDATE users SET enable=0,last_sync_at=? WHERE tg_id=?",
                    (now_text, tg_id),
                )
                changed += 1
        connection.commit()
    finally:
        connection.close()
    return changed


def fetch_and_sync(force: bool = False, db_path: str | Path | None = None) -> dict[str, Any]:
    """Persist a fresh panel list at most once across bot and web processes."""
    target = str(Path(db_path or config.DB_PATH).resolve())
    snapshot = fetch_snapshot_sync(force=force, sync_target=target)
    if not snapshot.get("stale"):
        sync_snapshot_to_db(snapshot, db_path=target)
    return snapshot


def _enabled_inbounds(items: list) -> list[dict[str, Any]] | None:
    rows = []
    for item in items:
        if not isinstance(item, dict):
            return None
        inbound_id = _int(item.get("id"))
        if inbound_id <= 0:
            return None
        if _bool(item.get("enable"), True):
            rows.append({
                "id": inbound_id,
                "remark": str(item.get("remark") or item.get("tag") or f"Inbound {inbound_id}").strip()[:200],
                "protocol": str(item.get("protocol") or "unknown").strip().lower()[:32],
                "port": _int(item.get("port")),
                "enable": True,
            })
    rows.sort(key=lambda x: (x["remark"].lower(), x["id"]))
    return rows


def fetch_inbounds_sync(force: bool = False) -> list[dict[str, Any]]:
    """Return a detached list of enabled 3x-ui inbounds."""
    return _inbounds_sync(force=force)


def _inbounds_sync(*, force: bool, snapshot_cache: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Share live reads, but cache only selection fields, never client stats or keys."""
    ttl = max(5, _int(getattr(config, "XUI_INBOUND_CACHE_SECONDS", 60), 60))
    with _CACHE_LOCK:
        cache = _panel_cache_locked()
        if snapshot_cache is not None and snapshot_cache is not cache:
            raise RuntimeError("Кэш 3x-ui сброшен во время запроса")
        entry = cache.get("inbounds_cache")
        # Snapshot counters and expiry require live data even with a warm selection.
        if snapshot_cache is None and not force and entry and 0 <= time.time() - entry["ts"] < ttl:
            return [dict(item) for item in entry["items"]]
        if force:
            cache.pop("inbounds_cache", None)
        flight = cache.get("inbound_flight")
        owner = flight is None
        if owner:
            flight = cache["inbound_flight"] = Future()
    if owner:
        try:
            raw = request_json_sync("GET", "panel/api/inbounds/list").get("obj")
            if not isinstance(raw, list):
                raise ValueError("3x-ui вернула некорректный список inbound")
            rows = _enabled_inbounds(raw)
            with _CACHE_LOCK:
                if cache is not _panel_cache_locked():
                    raise RuntimeError("Кэш 3x-ui сброшен во время запроса")
                if rows is not None:
                    cache["inbounds_cache"] = {"ts": time.time(), "items": rows}
                cache.pop("inbound_flight")
            flight.set_result((raw, rows))
        except Exception as error:
            with _CACHE_LOCK:
                cache.pop("inbound_flight", None)
            flight.set_exception(error)
            raise
    else:
        timeout = max(3, min(60, _int(getattr(config, "XUI_REQUEST_TIMEOUT_SECONDS", 12), 12)))
        raw, rows = flight.result(timeout=timeout)
        with _CACHE_LOCK:
            if cache is not _panel_cache_locked():
                raise RuntimeError("Кэш 3x-ui сброшен во время запроса")
    if snapshot_cache is not None:
        return raw
    if rows is None:
        raise ValueError("3x-ui вернула неполный список inbound")
    return [dict(item) for item in rows]


def inbound_selection_status_sync(force: bool = False) -> dict[str, Any]:
    """Return current enabled inbounds and which ones are selected for new clients."""
    configured = sorted({_int(value) for value in getattr(config, "XUI_MANAGED_INBOUND_IDS", []) if _int(value) > 0})
    try:
        rows = fetch_inbounds_sync(force=force)
        available_ids = {int(item["id"]) for item in rows}
        selected = sorted(set(configured) & available_ids) if configured else sorted(available_ids)
        missing = sorted(set(configured) - available_ids)
        return {"ok": True, "items": rows, "selected": selected, "missing": missing, "configured": bool(configured), "error": ""}
    except Exception as exc:
        return {"ok": False, "items": [], "selected": configured, "missing": [], "configured": bool(configured), "error": str(exc)}


def inbound_ids_sync() -> list[int]:
    """Return enabled inbound IDs, honoring the configured allowlist for new clients."""
    rows = fetch_inbounds_sync(force=False)
    eligible = {int(item["id"]) for item in rows}
    configured = {_int(value) for value in getattr(config, "XUI_MANAGED_INBOUND_IDS", []) if _int(value) > 0}
    if configured:
        valid = sorted(configured & eligible)
        missing = sorted(configured - eligible)
        if not valid:
            detail = "; отсутствуют/отключены: " + ", ".join(map(str, missing)) if missing else ""
            raise RuntimeError("Все настроенные inbound 3x-ui недоступны" + detail)
        if missing:
            logger.warning("Часть настроенных inbound 3x-ui недоступна: %s", ", ".join(map(str, missing)))
        return valid
    result = sorted(eligible)
    if not result:
        raise RuntimeError("Нет активных inbound 3x-ui для выдачи клиентов")
    return result


def ensure_client_inbounds_sync(
    email: str,
    inbound_ids: list[int],
    record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify that a client is attached to every requested inbound and repair gaps."""
    desired = sorted({_int(value) for value in inbound_ids if _int(value) > 0})
    if not desired:
        raise RuntimeError("Не передан ни один inbound 3x-ui для клиента")
    current_record = record or get_client_record_sync(email)
    current_ids = sorted({_int(value) for value in current_record.get("inbound_ids", []) if _int(value) > 0})
    missing = sorted(set(desired) - set(current_ids))
    if missing:
        try:
            request_json_sync(
                "POST",
                f"panel/api/clients/{quote(str(email).strip(), safe='')}/attach",
                {"inboundIds": missing},
            )
        except Exception as error:
            # A lost response can follow a successful write. Read once, never resend.
            logger.warning("3x-ui attach failed (%s), verifying state", type(error).__name__)
        finally:
            invalidate_snapshot_cache()
        current_record = get_client_record_sync(email)
        current_ids = sorted({_int(value) for value in current_record.get("inbound_ids", []) if _int(value) > 0})
    missing = sorted(set(desired) - set(current_ids))
    if missing:
        raise RuntimeError(
            "3x-ui не привязала клиента ко всем inbound; отсутствуют: "
            + ", ".join(map(str, missing))
        )
    current_record["inbound_ids"] = current_ids
    return current_record


def verify_created_client(
    record: dict[str, Any], plan: dict[str, Any], *, identity_only: bool = False,
) -> dict[str, Any]:
    """Verify the actual ClientRecord before attach and again after the last write."""
    return _verify_client_plan(record, plan, identity_only=identity_only, renewal=False)


def verify_paid_renewal(record: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """Verify the same wire fields for payment read-back and restart recovery."""
    return _verify_client_plan(record, plan, identity_only=False, renewal=True)


def _verify_client_plan(
    record: dict[str, Any], plan: dict[str, Any], *, identity_only: bool, renewal: bool,
) -> dict[str, Any]:
    client = record["normalized"]
    # get_client_record_sync fills absent display fields for older panel APIs.
    # A missing email or implicit enable=True cannot confirm a paid activation.
    raw = record.get("raw") or {}
    source = raw.get("client") if isinstance(raw.get("client"), dict) else raw
    # Validate the wire values before the general-purpose normalizer can turn
    # True or 1.8 into inbound 1 or silently drop a malformed extra attachment.
    attachments = raw.get("inboundIds", source.get("inboundIds", record["inbound_ids"]))
    if not isinstance(attachments, list) or any(
        not (type(value) is int or (isinstance(value, str) and value.isascii() and value.isdigit()))
        or int(value) <= 0 for value in attachments
    ):
        raise RuntimeError("3x-ui вернула неверные идентификаторы подключений")
    expected_owner = int(plan["tg_id"])
    alternate_id = source.get("id")
    # Current APIs can use a numeric row id alongside the credential UUID.
    # A second non-numeric credential must agree with the first one.
    if (isinstance(alternate_id, str) and alternate_id and not alternate_id.isdigit()
            and alternate_id != plan["uuid"]):
        raise RuntimeError("3x-ui вернула противоречивые идентификаторы клиента")
    if (client.get("email") != plan["email"] or client.get("uuid") != plan["uuid"]
            or (not renewal and not plan.get("sub_id")) or client.get("sub_id") != plan["sub_id"]
            or client.get("tg_id") != expected_owner
            or (source and (source.get("email") != plan["email"]
                            or _client_credential_id(source) != plan["uuid"]
                            or source.get("subId", "") != plan["sub_id"]
                            or str(source.get("tgId", 0)) != str(expected_owner)))):
        raise RuntimeError("3x-ui не подтвердила владельца, email, UUID или subId клиента")
    if not identity_only:
        expected_enable = plan.get("enable", True)
        flags = [source.get("enable")] if source else []
        for item in (raw, source):
            traffic = item.get("traffic")
            if isinstance(traffic, dict) and "enable" in traffic:
                flags.append(traffic["enable"])
        if (client.get("enable") is not expected_enable
                or any(str(flag).strip().lower() not in ({"true", "1"} if expected_enable else {"false", "0"})
                       for flag in flags)
                or client.get("expiry_time") != plan["expiry"]
                or (source and ("expiryTime" not in source
                                or _validated_expiry(source["expiryTime"]) != plan["expiry"]))
                or not plan["inbounds"] or {int(value) for value in attachments} != set(plan["inbounds"])):
            raise RuntimeError("3x-ui не подтвердила ожидаемый срок, активность или подключения клиента")
    return client


def add_client_sync(client: dict[str, Any], inbound_ids: list[int] | None = None) -> dict[str, Any]:
    """Return the verified normalized client, including after a lost POST response."""
    # FargoVPN-created clients must not inherit the panel's XTLS Vision default.
    # This is a create-only normalization; update_client_sync preserves existing
    # client flow values and therefore does not rewrite deployed subscriptions.
    new_client = dict(client)
    new_client["flow"] = ""
    target_inbounds = list(inbound_ids if inbound_ids is not None else inbound_ids_sync())
    email = str(new_client.get("email") or "").strip()
    plan = dict(email=email, uuid=_client_credential_id(new_client), sub_id=new_client.get("subId"),
                tg_id=int(new_client.get("tgId") or 0), expiry=_validated_expiry(new_client["expiryTime"]),
                enable=new_client["enable"], inbounds=target_inbounds)
    if (not email or not plan["uuid"] or not plan["sub_id"] or not target_inbounds
            or any(type(value) is not int or value <= 0 for value in target_inbounds)):
        raise ValueError("Для создания клиента нужны email, UUID, subId и подключения")
    try:
        request_json_sync("POST", "panel/api/clients/add", {"client": new_client, "inboundIds": target_inbounds})
    except Exception as error:
        logger.warning("3x-ui add failed (%s), verifying state", type(error).__name__)
    finally:
        invalidate_snapshot_cache()
    record = get_client_record_sync(email)
    verify_created_client(record, plan, identity_only=True)
    final = ensure_client_inbounds_sync(email, target_inbounds, record=record)
    return verify_created_client(final, plan)


def resolve_hwid_client_email_sync(email: str, uuid: str) -> str:
    """Resolve the exact 3x-ui spelling only after a unique identity match.

    3x-ui's HWID endpoint is case-sensitive. Never accept an email from a
    browser/callback as authority: callers must supply a trusted local row.
    """
    expected_email = str(email or '').strip()
    expected_uuid = str(uuid or '').strip()
    if not expected_uuid:
        raise ValueError('У профиля нет подтверждённого идентификатора 3x-ui')
    data = _client_list_sync()
    records = data.get('obj')
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        raise RuntimeError('Не удалось проверить список клиентов 3x-ui')
    found = set()
    for item in records:
        nested = item.get('client') if isinstance(item.get('client'), dict) else {}
        actual_uuid = _client_credential_id(item) or _client_credential_id(nested)
        actual_email = str(item.get('email') or nested.get('email') or '').strip()
        uuid_matches = actual_uuid.casefold() == expected_uuid.casefold()
        email_matches = bool(expected_email and actual_email.casefold() == expected_email.casefold())
        if uuid_matches or email_matches:
            if not uuid_matches or not actual_email or (expected_email and not email_matches):
                raise RuntimeError('Идентификация клиента неоднозначна; требуется сверка')
            found.add(actual_email)
    if len(found) != 1:
        raise RuntimeError('Идентификация клиента неоднозначна; требуется сверка')
    return next(iter(found))


def list_client_hwids_sync(email: str) -> list[dict[str, Any]]:
    """List subscription HWID records (not current VPN connections).

    Some panels return null when a client has no subscription ID; successful
    null is an empty list, while unsupported/failed requests remain errors.
    """
    clean_email = str(email or '').strip()
    if not clean_email:
        raise ValueError('Не удалось определить клиента 3x-ui')
    try:
        data = request_json_sync('POST', f"panel/api/clients/hwids/{quote(clean_email, safe='')}")
    except Exception:
        raise RuntimeError('Не удалось получить список устройств 3x-ui') from None
    if not isinstance(data, dict) or not data.get('success') or 'obj' not in data:
        raise RuntimeError('3x-ui вернула некорректный список устройств')
    devices = data['obj']
    if devices is None:
        return []
    if not isinstance(devices, list) or any(not isinstance(item, dict) for item in devices):
        raise RuntimeError('3x-ui вернула некорректный список устройств')
    seen: set[int] = set()
    for item in devices:
        raw_id = item.get('id')
        text_id = str(raw_id).strip()
        if isinstance(raw_id, bool) or not text_id.isascii() or not text_id.isdigit():
            raise RuntimeError('3x-ui вернула некорректный список устройств')
        value = int(text_id)
        if value <= 0 or value > 2147483647 or value in seen:
            raise RuntimeError('3x-ui вернула некорректный список устройств')
        seen.add(value)
    return [dict(item) for item in devices]


def remove_client_hwid_sync(email: str, device_id: int) -> None:
    """Remove one HWID registration scoped to this subscription, never all."""
    clean_email = str(email or '').strip()
    if not clean_email or isinstance(device_id, bool):
        raise ValueError('Некорректное устройство')
    text_id = str(device_id).strip()
    if not text_id.isascii() or not text_id.isdigit() or not 0 < int(text_id) <= 2147483647:
        raise ValueError('Некорректное устройство')
    wanted = int(text_id)
    # The remote DELETE is scoped by subscription, and this pre-check gives a
    # clear failure before a stale/tampered callback can request another ID.
    if not any(str(d.get('id', '')).strip() == str(wanted) for d in list_client_hwids_sync(clean_email)):
        raise ValueError('Устройство не найдено; обновите список')
    try:
        data = request_json_sync('DELETE', f"panel/api/clients/hwids/{quote(clean_email, safe='')}/{wanted}")
    except Exception:
        raise RuntimeError('Не удалось удалить запись устройства в 3x-ui') from None
    if not isinstance(data, dict) or not data.get('success'):
        raise RuntimeError('Не удалось удалить запись устройства в 3x-ui')


def get_client_record_sync(email: str, *, local_base_url: str | None = None) -> dict[str, Any]:
    """Return the raw ClientRecord, typed update payload and attachments."""
    clean_email = str(email or "").strip()
    if not clean_email:
        raise ValueError("Email клиента не указан")
    path = f"panel/api/clients/get/{quote(clean_email, safe='')}"
    if local_base_url is None:
        data = request_json_sync("GET", path)
    else:
        data = request_json_sync("GET", path, local_base_url=local_base_url)
    obj = data.get("obj")
    if not isinstance(obj, dict):
        raise RuntimeError(f"Клиент {clean_email} не найден в 3x-ui")

    nested = obj.get("client") if isinstance(obj.get("client"), dict) else obj
    raw_client = dict(nested)
    if not raw_client.get("email"):
        raw_client["email"] = clean_email

    inbound_ids = obj.get("inboundIds")
    if not isinstance(inbound_ids, list):
        inbound_ids = raw_client.get("inboundIds") if isinstance(raw_client.get("inboundIds"), list) else []

    source = {**obj, "client": raw_client, "inboundIds": inbound_ids}
    if "expiryTime" in raw_client:
        source["expiryTime"] = raw_client["expiryTime"]
    normalized = normalize_client(source)
    editable = _editable_client_payload(raw_client, fallback_id=str(normalized.get("uuid") or ""))
    record = {
        "client": raw_client,
        "editable_client": editable,
        "inbound_ids": [_int(value) for value in inbound_ids],
        "normalized": normalized,
        "raw": obj,
    }
    if _has_expiry_value(source):
        editable["expiryTime"] = _client_record_expiry(record)
    else:
        normalized["expiry_time"] = None
    return record


def _client_record_expiry(record: dict[str, Any]) -> int:
    client = record.get("client")
    client = client if isinstance(client, dict) else {}
    source = record.get("raw")
    source = source if isinstance(source, dict) else {}
    for candidate in (client, source, source.get("traffic"), client.get("traffic")):
        if isinstance(candidate, dict) and "expiryTime" in candidate:
            return _parsed_expiry(candidate["expiryTime"])
    raise ValueError("3x-ui не вернула срок клиента; изменение отменено")


def require_client_record_expiry(record: dict[str, Any]) -> int:
    """Return an explicit, validated panel expiry, including a legitimate zero."""
    return normalize_timestamp_ms(_client_record_expiry(record))


def _fill_empty_comment_on_connection(
    connection: Any, record: dict[str, Any], comment: str, *, postgres: bool
) -> bool:
    client = record["client"]
    param = "%s" if postgres else "?"
    lock = " FOR UPDATE" if postgres else ""
    row_id = _int(client.get("id"))
    row = connection.execute(
        f"SELECT email, uuid, sub_id, tg_id, comment FROM clients WHERE id={param}{lock}", (row_id,)
    ).fetchone()
    uuid = str(client.get("uuid") or "")
    sub_id = str(client.get("subId") or "")
    if (
        row_id <= 0 or not (uuid or sub_id) or "tgId" not in client or row is None
        or (row[0], str(row[1] or ""), str(row[2] or ""), _int(row[3]))
        != (client["email"], uuid, sub_id, _int(client["tgId"]))
    ):
        raise RuntimeError("Локальная запись 3x-ui не подтверждена через API")
    if str(row[4] or "").strip():
        return False

    # A blank central comment may coexist with a manual comment in an
    # inbound. Leave that case for the administrator instead of hiding it.
    inbounds = connection.execute(
        f"""SELECT i.id, i.settings FROM inbounds i
            JOIN client_inbounds ci ON ci.inbound_id=i.id
            WHERE ci.client_id={param}""" + (" FOR SHARE OF i" if postgres else ""), (row_id,)
    ).fetchall()
    if {int(inbound_id) for inbound_id, _ in inbounds} != set(record["inbound_ids"]):
        raise RuntimeError("Список подключений изменился; требуется сверка")
    for _, settings in inbounds:
        document = json.loads(settings)
        clients = document.get("clients") if isinstance(document, dict) else None
        if not isinstance(clients, list):
            raise RuntimeError("Не удалось проверить комментарий в настройках подключения")
        matches = [entry for entry in clients if isinstance(entry, dict) and entry.get("email") == client["email"]]
        if len(matches) != 1:
            raise RuntimeError("Не удалось однозначно подтвердить клиента в подключении")
        inbound_comment = str(matches[0].get("comment") or "").strip()
        if inbound_comment and inbound_comment != comment:
            raise RuntimeError("В подключении уже есть другой комментарий; требуется сверка")

    current_comment = row[4]
    result = connection.execute(
        f"""UPDATE clients SET comment={param} WHERE id={param} AND email={param}
            AND COALESCE(comment, '')={param}""",
        (comment, row_id, client["email"], current_comment or ""),
    )
    if result.rowcount != 1:
        raise RuntimeError("Комментарий изменился во время проверки; повторите сверку")
    return True


def fill_empty_local_client_comment_sync(email: str, comment: str) -> bool:
    """Fill only the central client comment on a verified local panel.

    The full-row API also rewrites inbound settings, so a comment-only repair
    uses a narrowly scoped local database update instead.
    """
    clean_email = str(email or "").strip()
    clean_comment = str(comment or "").strip()
    if not clean_email or not clean_comment or len(clean_comment) > 255:
        raise ValueError("Укажите клиента и комментарий до 255 символов")
    base = _db_xui_internal_base_url()
    if not base or base != _base_url():
        raise RuntimeError("Автозаполнение доступно только для подтверждённой локальной 3x-ui")
    record = get_client_record_sync(clean_email, local_base_url=base)
    if record["client"].get("email") != clean_email:
        raise RuntimeError("3x-ui вернула другого клиента; требуется сверка")
    if str(record["client"].get("comment") or "").strip():
        return False

    dsn = _xui_postgres_dsn()
    if dsn:
        if dsn.startswith("postgresql+psycopg://"):
            dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
        with psycopg.connect(dsn, connect_timeout=3, options="-c lock_timeout=3000 -c statement_timeout=5000") as connection:
            changed = _fill_empty_comment_on_connection(connection, record, clean_comment, postgres=True)
    else:
        path = Path(str(getattr(config, "XUI_DB_PATH", "/etc/x-ui/x-ui.db") or "/etc/x-ui/x-ui.db")).expanduser().resolve()
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = _fill_empty_comment_on_connection(connection, record, clean_comment, postgres=False)
    if changed:
        invalidate_snapshot_cache()
    return changed


def update_client_sync(
    email: str,
    changes: dict[str, Any],
    record: dict[str, Any] | None = None,
    *,
    before_send: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Replace a 3x-ui client row while preserving every editable field."""
    record = record or get_client_record_sync(email)
    fallback_id = str(record.get("normalized", {}).get("uuid") or "")
    base = record.get("editable_client")
    client = dict(base) if isinstance(base, dict) else _editable_client_payload(record.get("client"), fallback_id)
    original_expiry = _client_record_expiry(record)
    client.update(changes)
    client["expiryTime"] = _parsed_expiry(changes["expiryTime"]) if "expiryTime" in changes else original_expiry
    client = _editable_client_payload(client, fallback_id=fallback_id)
    client["email"] = str(client.get("email") or email).strip()
    raw = record.get("raw") or {}
    tunnel_addresses = raw.get("tunnelAllowedIPs")
    if isinstance(tunnel_addresses, dict) and len(tunnel_addresses) > 1:
        # 3x-ui preserves per-inbound addresses/keys and keepAlive when the
        # multi-tunnel update supplies no shared peer overrides.
        for key in ("allowedIPs", "privateKey", "publicKey", "preSharedKey", "keepAlive", "forwardedPorts"):
            if key not in changes:
                client.pop(key, None)

    required = {"comment", "enable", "expiryTime", "limitIp", "reset", "security", "subId", "tgId", "totalGB"}
    missing = required - client.keys()
    if missing:
        raise ValueError("3x-ui вернула неполную карточку; изменение отменено: " + ", ".join(sorted(missing)))

    if before_send is not None:
        before_send(client)
    result = request_json_sync(
        "POST",
        f"panel/api/clients/update/{quote(str(email), safe='')}",
        client,
    )
    invalidate_snapshot_cache()
    return result


def _check_term_recipient(
    email: str, record: dict[str, Any], tg_id: int | None, expected_profile: dict[str, Any] | None,
) -> None:
    """Check independent identity evidence against the actual row we will replace."""
    if tg_id is None and expected_profile is None:
        return
    requested = int(tg_id or 0)
    raw = record["client"]
    actual = record["normalized"]
    owner = _int(raw.get("tgId"))
    expected = expected_profile or {}
    uid = str(expected.get("uuid") or "").strip().casefold()
    sub_id = str(expected.get("sub_id") or "")
    if (str(actual.get("email") or "").strip() != email
            or str(raw.get("email") or "").strip() != email
            or (owner and owner != requested)
            or (uid and uid != str(actual.get("uuid") or "").strip().casefold())
            or (sub_id and sub_id != str(actual.get("sub_id") or ""))
            or (requested > 0 and not owner and not (uid or sub_id)
                and telegram_id_from_email(email) != requested)):
        raise RuntimeError("3x-ui не подтвердила привязку клиента. Изменение срока остановлено")


def extend_client_sync(
    email: str,
    days: int,
    tg_id: int | None = None,
    display_name: str | None = None,
    *,
    before_write: Callable[..., None] | None = None,
    expected_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extend from the later of now/current expiry and re-enable the client.

    An existing unlimited client requires an explicit administrator expiry change;
    ordinary paid renewals must never shorten unlimited access.
    """
    days = int(days)
    if days <= 0:
        raise ValueError("Количество дней для продления должно быть положительным")
    client_key = str(email or "").strip()
    record = get_client_record_sync(client_key)
    client = record["client"]
    _check_term_recipient(client_key, record, tg_id, expected_profile)
    if int(client.get('expiryTime') or 0) < 0:
        raise ValueError('Подписка ожидает первого подключения; продление требует ручной сверки')
    current = require_client_record_expiry(record)
    if current <= 0:
        raise ValueError("Бессрочная подписка: конечный срок задаётся только явным действием администратора")
    now_ms = int(time.time() * 1000)
    expiry = max(now_ms, current) + days * 86_400_000
    changes: dict[str, Any] = {"expiryTime": expiry, "enable": True}
    if tg_id is not None and int(tg_id) > 0:
        changes["tgId"] = int(tg_id)
    clean_display_name = str(display_name or "").strip().lstrip("@")[:80]
    if clean_display_name:
        # Keep the human name in 3x-ui even when the technical email key must
        # be ASCII-only or include a Telegram-ID suffix.
        changes["comment"] = clean_display_name

    def identity(snapshot: dict[str, Any]) -> tuple[str, tuple[int, ...]]:
        raw = snapshot["client"]
        normalized = snapshot["normalized"]
        if any(str(row.get("email") or "").strip() != client_key for row in (raw, normalized)):
            raise RuntimeError("3x-ui вернула другого клиента; продление остановлено")
        uid = str(normalized.get("uuid") or "").strip()
        credential = _client_credential_id(raw)
        if not uid or (credential and credential.casefold() != uid.casefold()):
            raise RuntimeError("3x-ui не подтвердила UUID клиента; продление остановлено")
        ids = snapshot.get("inbound_ids") or ()
        if not ids or any(type(value) is not int or value <= 0 for value in ids):
            raise RuntimeError("3x-ui не подтвердила подключения клиента; продление остановлено")
        return uid, tuple(sorted(set(ids)))

    client_uuid, checked_inbounds = identity(record)
    original_sub_id = str(client.get("subId") or "")
    original_enable = _bool(client.get("enable"))
    original_owner = _int(client.get("tgId"))
    checkpoint_saved = False

    def checkpoint_before_send(payload: dict[str, Any]) -> None:
        nonlocal checkpoint_saved, submitted
        if str(payload.get("id") or "").casefold() != client_uuid.casefold() or payload["email"] != client_key:
            raise RuntimeError("UUID или email клиента изменился; продление остановлено")
        if before_write is not None and not checkpoint_saved:
            if expected_profile is not None:
                before_write(client_key, client_uuid, expiry, False, checked_inbounds, original_sub_id)
            else:
                before_write(client_key, client_uuid, expiry, False, checked_inbounds)
            checkpoint_saved = True
        submitted = True

    # A timeout may mean the write succeeded. Always read back the client,
    # even after a lost response. Retry only from a freshly verified, unchanged
    # baseline and reuse that very record for the full-row replacement.
    for cycle in range(2):
        submitted = False
        try:
            update_client_sync(client_key, changes, record=record, before_send=checkpoint_before_send)
        except Exception as error:
            if not submitted:
                raise  # Validation or durable payment checkpoint failed before POST.
            invalidate_snapshot_cache()
            logger.warning("3x-ui renewal POST failed (%s); verifying state", type(error).__name__)

        retry_allowed = True
        for attempt in range(3):
            if attempt:
                time.sleep(0.35)
            try:
                updated = get_client_record_sync(client_key)
            except ValueError:
                raise  # Invalid or deferred expiry must not be overwritten.
            except Exception as error:
                if attempt == 2:
                    raise RuntimeError("Не удалось сверить продление в 3x-ui; требуется ручная сверка") from error
                continue

            actual_uuid, actual_inbounds = identity(updated)
            if actual_uuid.casefold() != client_uuid.casefold():
                raise RuntimeError("UUID клиента изменился; требуется ручная сверка продления")
            if str(updated["client"].get("subId") or "") != original_sub_id:
                raise RuntimeError("Ссылка подписки изменилась. Требуется ручная сверка продления")
            if actual_inbounds != checked_inbounds:
                raise RuntimeError("Изменился состав подключений клиента; требуется ручная сверка продления")
            actual_expiry = require_client_record_expiry(updated)
            if actual_expiry == 0:
                raise RuntimeError("Подписка стала бессрочной; требуется ручная сверка продления")
            normalized = dict(updated["normalized"])
            actual = updated["client"]
            actual_enable = _bool(actual.get("enable"))
            actual_owner = _int(actual.get("tgId"))
            if (actual_expiry >= expiry and actual_enable and _bool(normalized.get("enable"))
                    and actual_owner == changes.get("tgId", original_owner)):
                if before_write is not None and expected_profile is not None:
                    return verify_paid_renewal(updated, {
                        "email": client_key, "uuid": client_uuid, "sub_id": original_sub_id,
                        "tg_id": changes.get("tgId", original_owner), "expiry": expiry,
                        "inbounds": checked_inbounds,
                    })
                normalized["expiry_time"] = actual_expiry
                normalized["tg_id"] = actual_owner
                return normalized

            # Never replay a stale full-row update after observing a concurrent
            # change, even if a subsequent GET returns an older snapshot.
            if (actual_expiry != current or actual_enable != original_enable
                    or actual_owner != original_owner):
                retry_allowed = False
            record = updated

        if not retry_allowed:
            break

    raise RuntimeError("3x-ui не подтвердила срок и доступ клиента; требуется ручная сверка продления")


def change_client_days_sync(
    email: str,
    days_delta: int,
    tg_id: int | None = None,
    *,
    expected_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add or subtract days without converting an expired term to unlimited.

    Positive values behave like a renewal and start from the later of now or
    the current expiry. Negative values subtract from the exact current expiry.
    If subtraction moves the date into the past, the client is disabled and a
    small positive timestamp is retained because expiryTime=0 means unlimited
    in 3x-ui.
    """
    days_delta = int(days_delta)
    if days_delta == 0:
        raise ValueError("Изменение количества дней не может быть равно нулю")
    if days_delta > 0:
        return extend_client_sync(email, days_delta, tg_id=tg_id, expected_profile=expected_profile)
    record = get_client_record_sync(email)
    _check_term_recipient(email, record, tg_id, expected_profile)
    normalized = dict(record.get("normalized") or {})
    if int(record.get('client', {}).get('expiryTime') or 0) < 0:
        raise ValueError('Подписка ожидает первого подключения; изменение срока требует ручной сверки')
    current = require_client_record_expiry(record)
    now_ms = int(time.time() * 1000)
    if current <= 0:
        raise ValueError("Нельзя убавить дни у бессрочной подписки: сначала задайте дату окончания")
    expiry = max(1, current + days_delta * 86_400_000)
    enable = bool(normalized.get("enable", True)) and expiry > now_ms
    changes: dict[str, Any] = {"expiryTime": expiry, "enable": enable}
    if tg_id is not None and int(tg_id) > 0:
        changes["tgId"] = int(tg_id)
    def identity(snapshot: dict[str, Any]) -> tuple:
        row = snapshot["normalized"]
        return (row.get("email"), row.get("uuid"), row.get("sub_id"),
                tuple(sorted(snapshot.get("inbound_ids") or ())))

    baseline = identity(record)
    original_owner = _int(record["client"].get("tgId"))
    original_enable = _bool(record["client"].get("enable"))
    for cycle in range(2):
        try:
            update_client_sync(email, changes, record=record)
        except Exception as error:
            # Even a timed-out POST may have succeeded. Check before any retry.
            invalidate_snapshot_cache()
            logger.warning("3x-ui day adjustment POST failed (%s); verifying state", type(error).__name__)
        for attempt in range(3):
            if attempt:
                time.sleep(0.35)
            try:
                updated = get_client_record_sync(email)
            except ValueError:
                raise
            except Exception as error:
                if attempt == 2:
                    raise RuntimeError("Не удалось сверить изменение срока в 3x-ui") from error
                continue
            actual = updated["client"]
            actual_expiry = require_client_record_expiry(updated)
            actual_enable = _bool(actual.get("enable"))
            actual_owner = _int(actual.get("tgId"))
            if identity(updated) != baseline:
                raise RuntimeError("Привязка клиента изменилась. Требуется ручная сверка")
            if (_client_record_expiry(updated) == expiry and actual_enable == enable
                    and actual_owner == changes.get("tgId", original_owner)):
                return {**updated["normalized"], "expiry_time": actual_expiry,
                        "enable": actual_enable, "tg_id": actual_owner}
            if (actual_expiry != current or actual_enable != original_enable
                    or actual_owner != original_owner):
                raise RuntimeError("Срок или владелец клиента изменился. Повтор отменён")
            record = updated
    raise RuntimeError("3x-ui не подтвердила изменение срока. Требуется ручная сверка")


def bind_client_tg_id_sync(email: str, tg_id: int) -> dict[str, Any]:
    tg_id = int(tg_id)
    if tg_id <= 0:
        raise ValueError("Telegram ID должен быть положительным")
    update_client_sync(email, {"tgId": tg_id})
    record = get_client_record_sync(email)
    normalized = dict(record["normalized"])
    normalized["tg_id"] = tg_id
    return normalized


def find_client_by_telegram_id_sync(
    tg_id: int, force: bool = True, *, sync_target: str | None = None,
) -> dict[str, Any] | None:
    """Find a panel client by explicit tgId, then by the legacy email suffix."""
    tg_id = int(tg_id)
    if tg_id <= 0:
        return None
    generation = _reserve_snapshot_generation(sync_target) if sync_target is not None else None
    try:
        data = request_json_sync("GET", f"panel/api/clients/get/tgId/{tg_id}")
        obj = data.get("obj")
        candidates = obj if isinstance(obj, list) else [obj]
        for candidate in candidates:
            if isinstance(candidate, dict):
                normalized = normalize_client(candidate)
                if normalized.get("email"):
                    if generation is not None:
                        normalized["_generation"] = generation
                    return normalized
    except Exception as error:
        logger.debug("Поиск клиента по tgId через прямой endpoint недоступен: %s", error)

    snapshot = fetch_snapshot_sync(force=force, sync_target=sync_target)
    if sync_target is not None and snapshot.get("stale"):
        return None
    extra = {"_generation": snapshot["generation"]} if sync_target is not None else {}
    explicit = snapshot.get("by_tg_id", {}).get(tg_id)
    if explicit:
        return dict(explicit, **extra)
    for item in snapshot.get("clients", []):
        if telegram_id_from_email(str(item.get("email") or "")) == tg_id:
            return dict(item, **extra)
    return None


def adjust_client_sync(email: str, days: int = 0, bytes_delta: int = 0) -> dict[str, Any]:
    result = request_json_sync(
        "POST",
        "panel/api/clients/bulkAdjust",
        {"emails": [email], "addDays": int(days), "addBytes": int(bytes_delta)},
    )
    invalidate_snapshot_cache()
    return result


def set_client_status_sync(email: str, enable: bool) -> dict[str, Any]:
    endpoint = "panel/api/clients/bulkEnable" if enable else "panel/api/clients/bulkDisable"
    result = request_json_sync("POST", endpoint, {"emails": [email]})
    invalidate_snapshot_cache()
    return result


def delete_client_sync(email: str, keep_traffic: bool = False) -> dict[str, Any]:
    result = request_json_sync(
        "POST",
        "panel/api/clients/bulkDel",
        {"emails": [email], "keepTraffic": bool(keep_traffic)},
    )
    invalidate_snapshot_cache()
    return result


class ServerClient:
    """Async compatibility wrapper used by the Telegram bot."""

    def __init__(self, *_args: Any, **_kwargs: Any):
        self.base_url = _base_url()
        self.headers = _headers()

    async def _request(self, method: str, path: str, data: dict | None = None) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(request_json_sync, method, path, data, 12.0)
        except Exception as error:
            logger.warning("3x-ui request failed: %s", error)
            return {"success": False, "msg": str(error)}

    async def add_or_update_client(
        self,
        uuid: str,
        email: str,
        sub_id: str,
        expiry_ts: int = 0,
        enable: bool = True,
    ) -> bool:
        check = await self._request("GET", f"panel/api/clients/get/{quote(email, safe='')}")
        current = check.get("obj") if isinstance(check.get("obj"), dict) else {}
        raw_client = current.get("client") if isinstance(current.get("client"), dict) else current
        inbound_ids = current.get("inboundIds") if isinstance(current.get("inboundIds"), list) else []
        if not inbound_ids and isinstance(raw_client, dict) and isinstance(raw_client.get("inboundIds"), list):
            inbound_ids = list(raw_client.get("inboundIds") or [])

        base = _editable_client_payload(raw_client, fallback_id=uuid)
        existing_client = bool(check.get("success") and current)
        payload = {
            **base,
            "email": email,
            "subId": base.get("subId") or sub_id,
            "totalGB": _int(base.get("totalGB")),
            "expiryTime": int(expiry_ts),
            "enable": bool(enable),
            "limitIp": _int(base.get("limitIp")),
            "flow": str(base.get("flow") or "") if existing_client else "",
        }
        payload = _editable_client_payload(payload, fallback_id=base.get("id") or uuid)

        if existing_client:
            result = await self._request("POST", f"panel/api/clients/update/{quote(email, safe='')}", payload)
        else:
            if not inbound_ids:
                inbound_ids = await asyncio.to_thread(inbound_ids_sync)
            result = await self._request(
                "POST",
                "panel/api/clients/add",
                {"client": payload, "inboundIds": inbound_ids},
            )
            if result.get("success"):
                await asyncio.to_thread(ensure_client_inbounds_sync, email, list(inbound_ids))
        invalidate_snapshot_cache()
        return bool(result.get("success"))

    async def delete_client(self, email: str) -> bool:
        result = await self._request("POST", "panel/api/clients/bulkDel", {"emails": [email], "keepTraffic": False})
        invalidate_snapshot_cache()
        return bool(result.get("success"))

    async def set_client_status(self, email: str, enable: bool) -> bool:
        path = "panel/api/clients/bulkEnable" if enable else "panel/api/clients/bulkDisable"
        result = await self._request("POST", path, {"emails": [email]})
        invalidate_snapshot_cache()
        return bool(result.get("success"))

    async def get_client_stats(self, email: str) -> dict[str, Any]:
        result = await self._request("GET", f"panel/api/clients/traffic/{quote(email, safe='')}")
        if result.get("success") and isinstance(result.get("obj"), dict):
            item = normalize_client({**result["obj"], "traffic": result["obj"]})
            item["exists"] = True
            return item
        snapshot = await asyncio.to_thread(fetch_snapshot_sync, False)
        item = snapshot.get("by_email", {}).get(email.lower())
        return {**item, "exists": True} if item else {"exists": False, "up": 0, "down": 0}

    async def get_system_status(self) -> dict[str, str]:
        try:
            import psutil

            return {
                "cpu": f"{psutil.cpu_percent():.0f}%",
                "ram": f"{psutil.virtual_memory().percent:.0f}%",
                "disk": f"{psutil.disk_usage('/').percent:.0f}%",
            }
        except Exception:
            return {"cpu": "Н/Д", "ram": "Н/Д", "disk": "Н/Д"}

    async def run_speedtest(self) -> str:
        try:
            process = await asyncio.create_subprocess_exec(
                "speedtest-cli",
                "--simple",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await process.communicate()
            text = stdout.decode(errors="replace").strip()
            return text or "⚠️ Скорость временно недоступна."
        except Exception as error:
            return f"❌ Ошибка: {error}"

    async def get_online_users_list(self) -> list[str]:
        result = await self._request("POST", "panel/api/clients/onlines")
        if result.get("success") and isinstance(result.get("obj"), list):
            return [
                str(item.get("email") if isinstance(item, dict) else item).strip()
                for item in result["obj"]
                if item
            ]
        return []
