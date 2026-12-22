#!/usr/bin/env python3
"""Isolated RFC 8291 + VAPID Web Push sender for FargoVPN 4.0"""
from __future__ import annotations

import db as database_adapter
from services import push_preferences as prefs
import threading
import base64, fcntl, hashlib, hmac, ipaddress, json, logging, os, secrets, socket, sqlite3, tempfile, time
from pathlib import Path
from urllib.parse import urlsplit
import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import config
log=logging.getLogger(__name__)

def b64u(data: bytes)->str: return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')
def b64ud(value: str)->bytes: return base64.urlsafe_b64decode((value+'='*(-len(value)%4)).encode('ascii'))
def _pub(key)->bytes: return key.public_key().public_bytes(serialization.Encoding.X962,serialization.PublicFormat.UncompressedPoint)
def _path()->Path: return Path(str(getattr(config,'PUSH_VAPID_PRIVATE_KEY_PATH','/var/lib/vpn-service/vapid_private.pem')))
def _load(path:Path): return serialization.load_pem_private_key(path.read_bytes(),password=None)

def ensure_vapid_keys()->str:
    path=_path(); path.parent.mkdir(parents=True,exist_ok=True)
    # Bot/web workers may initialize Push concurrently. Publish one complete
    # private key atomically, never replace a key another worker just created.
    lock_path=path.with_name(path.name+'.lock')
    with lock_path.open('a+') as lock:
        os.chmod(lock_path,0o600)
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        if not path.exists():
            key=ec.generate_private_key(ec.SECP256R1())
            temporary=None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent,prefix=path.name+'.',delete=False) as handle:
                    temporary=Path(handle.name)
                    handle.write(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
                    handle.flush(); os.fsync(handle.fileno())
                temporary.replace(path)
            finally:
                if temporary is not None: temporary.unlink(missing_ok=True)
        os.chmod(path,0o600)
        public=b64u(_pub(_load(path)))
    _repair_config_public(public)
    return public

def _subject()->str:
    explicit=str(getattr(config,'PUSH_VAPID_SUBJECT','') or '').strip()
    domain=str(getattr(config,'WEB_DOMAIN','') or '').strip()
    value=explicit or domain
    if not value:
        raise ValueError('VAPID subject не настроен: задайте PUSH_VAPID_SUBJECT как HTTPS URL или mailto: адрес')
    if not explicit and '://' not in value and not value.lower().startswith('mailto:'):
        value='https://'+value
    if value.lower().startswith('mailto:'):
        local=value[7:]
        if '@' not in local or local.split('@',1)[1].strip().lower() in {'localhost','local','invalid'}:
            raise ValueError('VAPID subject mailto: должен содержать реальный домен, а не localhost/example')
        return value
    parsed=urlsplit(value)
    if parsed.scheme not in ('https','http') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('VAPID subject должен быть валидным HTTP(S) URL или mailto: адресом')
    host=parsed.hostname.lower()
    if host in {'localhost','127.0.0.1','::1'} or host.endswith('.local') or host.endswith('.invalid'):
        raise ValueError('VAPID subject не должен использовать localhost/local/invalid host')
    return value.rstrip('/')

def _repair_config_public(public: str) -> None:
    try:
        from webapp import CONFIG_PATH, replace_assignment
        from config_store import config_write_lock
        with config_write_lock(CONFIG_PATH):
            text = CONFIG_PATH.read_text(encoding='utf-8')
            text = replace_assignment(text, 'PUSH_VAPID_PUBLIC_KEY', public)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=CONFIG_PATH.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(text); handle.flush(); os.fsync(handle.fileno())
                temporary.replace(CONFIG_PATH)
            finally:
                if temporary is not None: temporary.unlink(missing_ok=True)
            setattr(config, 'PUSH_VAPID_PUBLIC_KEY', public)
    except Exception as exc:
        log.warning('Не удалось синхронизировать VAPID public key: %s', exc)


def public_key()->str:
    # The private key is the source of truth. A restored/mismatched config.py
    # must not expose a stale public key to PushManager.subscribe().
    path=_path()
    if not path.exists():
        return ensure_vapid_keys()
    key=_load(path)
    expected=b64u(_pub(key))
    configured=str(getattr(config,'PUSH_VAPID_PUBLIC_KEY','') or '').strip()
    if configured != expected:
        _repair_config_public(expected)
    return expected

def _jwt(key,aud:str)->str:
    head=b64u(b'{"typ":"JWT","alg":"ES256"}')
    exp=int(time.time())+min(86400,max(300,int(getattr(config,'PUSH_TTL_SECONDS',3600))))
    body=b64u(json.dumps({'aud':aud,'exp':exp,'sub':_subject()},separators=(',',':')).encode())
    signing=head+'.'+body
    der=key.sign(signing.encode(),ec.ECDSA(hashes.SHA256())); r,s=decode_dss_signature(der)
    return signing+'.'+b64u(r.to_bytes(32,'big')+s.to_bytes(32,'big'))

def _validate_push_endpoint(endpoint: str) -> str:
    """Validate a browser PushSubscription endpoint before the server connects to it.

    Web Push provider endpoints are HTTPS URLs. Reject credentials, malformed
    ports, non-global destinations and hosts that resolve to private/link-local
    addresses. This prevents authenticated panel users from turning push
    delivery into a server-side request primitive. The check is repeated at
    send-time because a previously stored hostname may change its DNS result.
    """
    value = str(endpoint or '').strip()
    u = urlsplit(value)
    if u.scheme.lower() != 'https' or not u.netloc or not u.hostname:
        raise ValueError('Push endpoint должен быть HTTPS URL с именем хоста')
    if u.username or u.password:
        raise ValueError('Push endpoint не должен содержать учётные данные')
    try:
        port = u.port or 443
    except ValueError as exc:
        raise ValueError('Некорректный порт push endpoint') from exc
    host = u.hostname.rstrip('.').lower()
    try:
        resolved = {
            ipaddress.ip_address(info[4][0])
            for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        }
    except OSError as exc:
        raise ValueError('Push endpoint host не удалось безопасно разрешить через DNS') from exc
    if not resolved or any(not ip.is_global for ip in resolved):
        raise ValueError('Push endpoint должен разрешаться только в глобально маршрутизируемый адрес')
    return value

def _origin(endpoint:str)->str:
    value = _validate_push_endpoint(endpoint)
    u=urlsplit(value)
    return f'https://{u.netloc}'

def _encrypt(sub:dict,payload:bytes)->bytes:
    ua=b64ud(str(sub['keys']['p256dh'])); auth=b64ud(str(sub['keys']['auth']))
    if len(ua)!=65: raise ValueError('p256dh должен быть P-256 uncompressed point')
    ua_key=ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(),ua)
    as_key=ec.generate_private_key(ec.SECP256R1()); as_pub=_pub(as_key)
    shared=as_key.exchange(ec.ECDH(),ua_key)
    prk_key=hmac.new(auth,shared,hashlib.sha256).digest()
    info=b'WebPush: info\0'+ua+as_pub
    key_info_prk=hmac.new(prk_key,info+b'\x01',hashlib.sha256).digest()
    salt=secrets.token_bytes(16)
    prk=hmac.new(salt,key_info_prk,hashlib.sha256).digest()
    # For aes128gcm the content-encoding info is expanded from PRK using one HMAC block.
    cek=hmac.new(prk,b'Content-Encoding: aes128gcm\0\x01',hashlib.sha256).digest()[:16]
    nonce=hmac.new(prk,b'Content-Encoding: nonce\0\x01',hashlib.sha256).digest()[:12]
    ciphertext=AESGCM(cek).encrypt(nonce,payload+b'\x02',None)
    return salt+(4096).to_bytes(4,'big')+bytes([65])+as_pub+ciphertext


_migration_lock = threading.Lock()
_migrated_paths: set[str] = set()

def migrate_tables(db_path: str) -> None:
    key = str(db_path)
    with _migration_lock:
        if key not in _migrated_paths:
            # Installation and startup own DDL. Running the full data migration
            # from a delivery thread would also lock unrelated payments.
            with database_adapter.connect(db_path, timeout=5) as conn:
                conn.execute("SELECT username,preferences FROM panel_push_preferences WHERE 1=0")
            _migrated_paths.add(key)

def _log(db_path: str, username: str, event: str, message: str, level: str = 'INFO') -> None:
    try:
        migrate_tables(db_path)
        with database_adapter.connect(db_path, timeout=30) as c:
            c.execute("INSERT INTO panel_push_logs(username,level,event,message) VALUES(?,?,?,?)", (str(username or '')[:100], str(level or 'INFO')[:16], str(event or '')[:80], str(message or '')[:2000]))
            c.execute("DELETE FROM panel_push_logs WHERE id NOT IN (SELECT id FROM panel_push_logs ORDER BY id DESC LIMIT 500)")
            c.commit()
    except Exception:
        log.exception('Не удалось записать Push log')

def panel_logs(db_path: str, limit: int = 80, username: str = "") -> list[dict]:
    """Return recent administrative Push diagnostics without leaking secrets.

    Results are returned oldest-to-newest so the browser can keep the newest entry
    visible at the bottom of the log window.  An optional username filters entries
    to the current administrative account.
    """
    migrate_tables(db_path)
    safe_limit = max(10, min(int(limit or 80), 200))
    username = str(username or "").strip()
    with database_adapter.connect(db_path, timeout=30) as c:
        c.row_factory = sqlite3.Row
        if username:
            rows = c.execute(
                "SELECT created_at,level,event,message FROM panel_push_logs WHERE username IN (?, '') ORDER BY id DESC LIMIT ?",
                (username, safe_limit),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT created_at,level,event,message FROM panel_push_logs ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
    result = [dict(r) for r in rows]
    result.reverse()
    return result



def panel_subscribe(db_path: str, username: str, subscription: dict, user_agent: str = "") -> None:
    username = str(username or "").strip()
    endpoint = str(subscription.get("endpoint") or "").strip()
    keys = subscription.get("keys") or {}
    if not isinstance(keys, dict):
        raise ValueError("Некорректные ключи PushSubscription")
    if not username:
        raise ValueError("Не указана учётная запись панели")
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("Некорректная PushSubscription")
    try:
        point = b64ud(str(keys["p256dh"]))
        auth = b64ud(str(keys["auth"]))
        if len(auth) != 16:
            raise ValueError("auth должен содержать 16 байт")
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except (ValueError, TypeError) as exc:
        raise ValueError("Некорректные ключи PushSubscription") from exc
    _validate_push_endpoint(endpoint)
    migrate_tables(db_path)
    vapid_ok, _, vapid_detail = _vapid_keypair_health()
    if not vapid_ok:
        raise ValueError(f"VAPID configuration is invalid: {vapid_detail}")
    current_public = public_key()
    with database_adapter.connect(db_path, timeout=30) as c:
        c.execute("""INSERT INTO panel_push_subscriptions
            (username, endpoint, p256dh, auth, user_agent, vapid_public_key, updated_at, last_error, enabled)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, NULL, 1)
            ON CONFLICT(endpoint) DO UPDATE SET
              username=excluded.username, p256dh=excluded.p256dh, auth=excluded.auth,
              user_agent=excluded.user_agent, vapid_public_key=excluded.vapid_public_key,
              updated_at=CURRENT_TIMESTAMP, last_error=NULL, enabled=1""",
            (username, endpoint, str(keys["p256dh"]), str(keys["auth"]), str(user_agent)[:500], current_public))
        # Limit to the newest subscriptions for one admin account.
        rows = c.execute(
            "SELECT id FROM panel_push_subscriptions WHERE username=? AND enabled=1 ORDER BY updated_at DESC, id DESC",
            (username,),
        ).fetchall()
        for row in rows[8:]:
            c.execute("DELETE FROM panel_push_subscriptions WHERE id=?", (row[0],))
        c.commit()
    try:
        endpoint_host = urlsplit(endpoint).netloc[:120]
    except Exception:
        endpoint_host = "unknown"
    _log(db_path, username, 'subscribe', f'Push-подписка зарегистрирована; provider={endpoint_host}', 'INFO')


def panel_unsubscribe(db_path: str, username: str, endpoint: str) -> None:
    migrate_tables(db_path)
    _log(db_path, username, 'unsubscribe', 'Отключение устройства')
    with database_adapter.connect(db_path, timeout=30) as c:
        c.execute(
            "DELETE FROM panel_push_subscriptions WHERE username=? AND endpoint=?",
            (str(username or "").strip(), str(endpoint or "").strip()),
        )
        c.commit()



def active_subscription_count(db_path: str, username: str) -> int:
    migrate_tables(db_path)
    with database_adapter.connect(db_path, timeout=30) as c:
        row = c.execute(
            "SELECT COUNT(*) FROM panel_push_subscriptions WHERE username=? AND enabled=1",
            (str(username or "").strip(),),
        ).fetchone()
    return int(row[0] or 0) if row else 0

def _vapid_keypair_health() -> tuple[bool, bool, str]:
    """Return (valid, private_exists, detail) for the configured VAPID pair."""
    path = _path()
    private_exists = path.is_file()
    if not private_exists:
        return False, False, "VAPID private key is missing"
    try:
        key = _load(path)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            return False, True, "VAPID private key is not an EC P-256 key"
        expected_public = b64u(_pub(key))
        configured_public = str(getattr(config, "PUSH_VAPID_PUBLIC_KEY", "") or "").strip()
        if not configured_public:
            _repair_config_public(expected_public)
            configured_public = expected_public
            detail = "ok; public key restored from private key"
        elif expected_public != configured_public:
            _repair_config_public(expected_public)
            configured_public = expected_public
            detail = "ok; public key synchronized from private key"
        else:
            detail = "ok"
        if len(b64ud(configured_public)) != 65:
            return False, True, "VAPID public key is not a 65-byte P-256 point"
        subject=_subject()
        return True, True, f"{detail}; subject={subject}"
    except ValueError as exc:
        return False, private_exists, str(exc)[:300]
    except Exception as exc:
        return False, private_exists, str(exc)[:300]


def panel_status(db_path: str, username: str) -> dict:
    username = str(username or "").strip()
    db_ok = True
    try:
        migrate_tables(db_path)
    except Exception as exc:
        db_ok = False
        _log(db_path, username, 'status', f'База Push недоступна: {exc}', 'ERROR') if db_path else None
    vapid_ok, private_exists, vapid_detail = _vapid_keypair_health()
    if not vapid_ok:
        _log(db_path, username, 'vapid', f'Ошибка VAPID: {vapid_detail}', 'ERROR')
    count = 0; last_error = ''; endpoint_hashes = []
    if db_ok:
        with database_adapter.connect(db_path, timeout=30) as c:
            count = int(c.execute("SELECT COUNT(*) FROM panel_push_subscriptions WHERE username=? AND enabled=1", (username,)).fetchone()[0])
            endpoint_hashes = [hashlib.sha256(str(row[0]).encode()).hexdigest() for row in c.execute(
                "SELECT endpoint FROM panel_push_subscriptions WHERE username=? AND enabled=1", (username,)).fetchall()]
            last_error_row = c.execute("SELECT last_error FROM panel_push_subscriptions WHERE username=? AND enabled=1 AND last_error IS NOT NULL ORDER BY updated_at DESC LIMIT 1", (username,)).fetchone()
            last_error = str(last_error_row[0]) if last_error_row else ''
    ok = bool(db_ok and vapid_ok)
    _log(db_path, username, 'status', f'Проверка Push: ok={ok}, subscriptions={count}, vapid={vapid_ok}, private_key={private_exists}, db={db_ok}', 'INFO')
    return {
        "ok": ok, "enabled": bool(count), "count": count, "supported": True,
        "vapid_configured": vapid_ok, "private_key_exists": private_exists,
        "vapid_detail": vapid_detail, "vapid_subject": (_subject() if vapid_ok else ""),
        "db_ok": db_ok, "last_error": last_error, "endpoint_hashes": endpoint_hashes,
    }


def _send_push(endpoint: str, p256dh: str, auth: str, payload: bytes, urgency: str) -> tuple[bool, int, str]:
    sub = {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}
    try:
        encrypted = _encrypt(sub, payload)
        key = _load(_path())
        audience = _origin(endpoint)
        token = _jwt(key, audience)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "aes128gcm",
            "TTL": str(max(1, min(86400, int(getattr(config, "PUSH_TTL_SECONDS", 3600))))),
            "Urgency": str(urgency or "normal"),
            "Authorization": f"vapid t={token}, k={b64u(_pub(key))}",
        }
        response = httpx.post(endpoint, content=encrypted, headers=headers, timeout=15, verify=True, trust_env=False, follow_redirects=False)
        detail=(response.text or "")[:500]
        try:
            decoded=response.json() if response.content else {}
            if isinstance(decoded,dict) and decoded.get("reason"):
                detail=f"reason={decoded.get('reason')}"
        except Exception:
            log.debug("Ответ службы Web Push обработан как текст")
        return response.is_success, response.status_code, detail
    except Exception as exc:
        return False, 0, str(exc)[:500]


def notify_panel(db_path: str, username: str, title: str, body: str, url: str = "/", tag: str = "fargovpn", urgency: str = "normal") -> dict:
    """Send a browser/PWA push only to the authenticated admin panel account."""
    push_id = secrets.token_hex(8)
    started = time.monotonic()
    log.info("performance operation=push_send_start push_id=%s t0_unix_ms=%s", push_id, int(time.time()*1000))
    migrate_tables(db_path)
    username = str(username or "").strip()
    result = {"sent": 0, "removed": 0, "failed": 0}
    if not username or not getattr(config, "PUSH_ENABLED", True):
        return result
    if tag in prefs.EVENTS:
        settings = preferences(db_path, username)
        if not settings[tag]:
            return result
        if settings["private"]:
            title, body = "FargoVPN", prefs.EVENTS[tag][3]
    message = {
        "title": str(title)[:120],
        "body": str(body)[:500],
        "url": str(url or "/")[:1000],
        # Distinct winners should not replace each other on a lock screen.
        # Personal preferences and privacy above always use the stable topic.
        "tag": f"holiday-win-{push_id}" if tag == "holiday-win" else str(tag)[:100],
        "urgency": str(urgency or "normal"),
        "server_sent_at_ms": int(time.time() * 1000),
    }
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with database_adapter.connect(db_path, timeout=30) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT * FROM panel_push_subscriptions WHERE username=? AND enabled=1",
            (username,),
        ).fetchall()
    if not rows:
        return result
    current_public = public_key()
    for row in rows:
        stored_public = str(row["vapid_public_key"] or "").strip() if "vapid_public_key" in row.keys() else ""
        if stored_public and stored_public != current_public:
            with database_adapter.connect(db_path, timeout=30) as c:
                c.execute("DELETE FROM panel_push_subscriptions WHERE id=?", (row["id"],))
                c.commit()
            result["removed"] += 1
            _log(db_path, username, 'delivery', 'Старая Push-подписка удалена: VAPID public key изменился; требуется повторно включить Push', 'ERROR')
            continue
        endpoint_started = time.monotonic()
        ok, code, detail = _send_push(str(row["endpoint"]), str(row["p256dh"]), str(row["auth"]), payload, str(urgency or "normal"))
        log.info("performance operation=push_provider_response push_id=%s subscription_id=%s duration_ms=%s status=%s success=%s t2_unix_ms=%s", push_id, int(row["id"]), int((time.monotonic()-endpoint_started)*1000), code, bool(ok), int(time.time()*1000))
        with database_adapter.connect(db_path, timeout=30) as c:
            if ok:
                c.execute("UPDATE panel_push_subscriptions SET last_success_at=CURRENT_TIMESTAMP,last_error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
                result["sent"] += 1
                message, level = f'Сервис принял Push, HTTP {code}', 'INFO'
            elif code in (404, 410) or (code == 403 and detail == "reason=VapidPkHashMismatch"):
                c.execute("DELETE FROM panel_push_subscriptions WHERE id=?", (row["id"],))
                result["removed"] += 1
                message, level = f'Неактивная подписка удалена, HTTP {code}', 'WARNING'
            else:
                c.execute("UPDATE panel_push_subscriptions SET last_error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (f"HTTP {code}" if code else "Ошибка соединения", row["id"]))
                extra = ''
                if code == 403 and detail == 'reason=BadJwtToken':
                    extra = ' Проверьте PUSH_VAPID_SUBJECT, aud push-service origin и соответствие private/public VAPID key.'
                message, level = f'Ошибка доставки HTTP {code}.{extra}', 'ERROR'
                result["failed"] += 1
            c.commit()
        # Write via a separate connection only after leaving the transaction.
        _log(db_path, username, 'delivery', message, level)
    log.info("performance operation=push_send_end push_id=%s duration_ms=%s sent=%s failed=%s removed=%s t2_unix_ms=%s", push_id, int((time.monotonic()-started)*1000), result["sent"], result["failed"], result["removed"], int(time.time()*1000))
    return result

def preferences(db_path, username, changes=None):
    account = str(username or "").strip()
    if not account:
        raise ValueError("Требуется вход в панель")
    migrate_tables(db_path)
    with database_adapter.connect(db_path, timeout=10) as conn:
        return prefs.read(conn, account) if changes is None else prefs.write(conn, account, changes)


def publish_event(event, detail=""):
    """Best-effort admin notification, called only after the operation is committed."""
    try:
        if not getattr(config, "PUSH_ENABLED", True):
            return
        _, _, route, summary = prefs.EVENTS[event]
        url = str(getattr(config, "WEB_PUBLIC_PREFIX", "") or "").rstrip("/") + route
        return notify_panel(config.DB_PATH, getattr(config, "WEB_USERNAME", "admin") or "admin",
                            "FargoVPN", detail or summary, url, event,
                            "high" if event in {"payment-review", "backup-error"} else "normal")
    except Exception as exc:
        log.warning("Push %s failed (%s)", event, type(exc).__name__)


# Do not hold up the bot, payment handler or event loop for network retries.
_event_slots = threading.BoundedSemaphore(6)


def schedule_event(event, detail=""):
    if not getattr(config, "PUSH_ENABLED", True):
        return
    if not _event_slots.acquire(blocking=False):
        log.warning("Push queue busy: %s", event)
        return

    def send():
        try:
            publish_event(event, detail)
        finally:
            _event_slots.release()
    try:
        threading.Thread(target=send, name="admin-push", daemon=True).start()
    except Exception as exc:
        _event_slots.release()
        log.warning("Push unavailable (%s)", type(exc).__name__)
