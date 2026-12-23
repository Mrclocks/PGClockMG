"""Telegram delivery for backup zips (optional proxy, chunked when > ~50MB)."""

from __future__ import annotations

import contextlib
import logging
import math
import mimetypes
import re
import secrets
import shutil
import tempfile
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from app.config import TELEGRAM_BOT_MAX_BYTES, WORK_DIR
from app.services.backup_net import UnsafeDestinationError, assert_proxy_host
from app.services.backup_settings import (
    DEFAULT_TELEGRAM_CAPTION,
    load_settings,
    normalize_destinations,
    normalize_thread_id,
    update_settings,
)

log = logging.getLogger("pgclockmg.backup_telegram")

TELEGRAM_CAPTION_MAX = 1024
TELEGRAM_TEXT_MAX = 4000

# Transient transport / upstream blips are common (proxy, Iran routing, Telegram 5xx).
TELEGRAM_TRANSPORT_ATTEMPTS = 3
TELEGRAM_TRANSPORT_BACKOFF_SEC = 1.5
PART_SPACING_SEC = 1.2

_TG_JOBS: dict[str, dict[str, Any]] = {}
_TG_JOBS_LOCK = threading.RLock()
_TG_JOB_TTL_SEC = 60 * 60


def telegram_part_filename(path: Path, part_index: int, parts: int) -> str:
    """Build a Telegram part name that keeps the real archive extension last.

    Single part: ``backup.zip``
    Multi part:  ``backup-1-2.zip``, ``backup-2-2.zip``  (reads as 1/2, 2/2)
    Slash is avoided so downloads stay valid on Windows/Linux.
    """
    if parts <= 1:
        return path.name
    stem = path.stem or path.name
    suffix = path.suffix or ".zip"
    return f"{stem}-{part_index}-{parts}{suffix}"


_BOT_URL_TOKEN_RE = re.compile(r"(/bot)\d+:[A-Za-z0-9_-]+")
_BARE_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")


def redact_telegram_text(text: object) -> str:
    """Strip bot tokens (``/bot<id>:<secret>`` URLs or bare tokens) from error text."""
    out = str(text if text is not None else "")
    out = _BOT_URL_TOKEN_RE.sub(r"\1<redacted>", out)
    return _BARE_TOKEN_RE.sub("<redacted>", out)


DEFAULT_API_BASE = "https://api.telegram.org"


def _is_local_host(host: str) -> bool:
    import ipaddress

    h = (host or "").strip().lower().strip("[]")
    if h in ("localhost", "localhost.localdomain") or h.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def normalize_api_base(raw: object) -> str:
    """Telegram Bot API base URL (custom reverse-proxy / Worker allowed). '' → default."""
    text = (str(raw).strip() if raw is not None else "").rstrip("/")
    if not text:
        return DEFAULT_API_BASE
    if "://" not in text:
        text = "https://" + text
    from urllib.parse import urlparse

    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("api_base_invalid")
    if parsed.scheme == "http" and not _is_local_host(parsed.hostname):
        # the bot token travels in the URL path — never over plain HTTP across the internet
        raise ValueError("api_base_https_required")
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")


def _api_url(tg: dict, token: str, method: str) -> str:
    try:
        base = normalize_api_base(tg.get("api_base_url"))
    except ValueError:
        base = DEFAULT_API_BASE
    return f"{base}/bot{token}/{method}"


def _proxy_url(tg: dict) -> str | None:
    if not tg.get("proxy_enabled"):
        return None
    host = (tg.get("proxy_host") or "").strip()
    port = int(tg.get("proxy_port") or 0)
    if not host or not (1 <= port <= 65535):
        return None
    try:
        assert_proxy_host(host)
    except UnsafeDestinationError as exc:
        raise ValueError("proxy_host_invalid") from exc
    kind = (tg.get("proxy_type") or "socks5").lower()
    if kind not in ("socks5", "socks5h", "http", "https"):
        kind = "socks5"
    user = (tg.get("proxy_user") or "").strip()
    password = tg.get("proxy_password") or ""
    if user:
        auth = f"{quote(user, safe='')}:{quote(password, safe='')}@"
    else:
        auth = ""
    scheme = "socks5" if kind.startswith("socks") else kind
    return f"{scheme}://{auth}{host}:{port}"


def _client(tg: dict, timeout: float = 120.0) -> httpx.Client:
    proxy = _proxy_url(tg)
    kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": False}
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.Client(**kwargs)


def _purge_telegram_jobs(now: float | None = None) -> None:
    current = time.time() if now is None else now
    with _TG_JOBS_LOCK:
        dead = [
            jid
            for jid, job in _TG_JOBS.items()
            if current - float(job.get("started_at") or 0) > _TG_JOB_TTL_SEC
        ]
        for jid in dead:
            _TG_JOBS.pop(jid, None)


def get_telegram_job(job_id: str) -> dict | None:
    """Return a copy of an async Telegram job, or None."""
    _purge_telegram_jobs()
    with _TG_JOBS_LOCK:
        job = _TG_JOBS.get(job_id)
        return dict(job) if job else None


def _set_telegram_job(job_id: str, **fields: Any) -> None:
    with _TG_JOBS_LOCK:
        job = _TG_JOBS.get(job_id)
        if not job:
            return
        job.update(fields)
        _TG_JOBS[job_id] = job


def _is_transient_telegram_http(resp: httpx.Response) -> bool:
    if resp.status_code in (408, 429, 500, 502, 503, 504):
        return True
    try:
        body = resp.json()
    except Exception:
        return False
    if not isinstance(body, dict):
        return False
    desc = str(body.get("description") or "").lower()
    # Telegram sometimes returns 200 with ok=false for overload / retry-after.
    return "retry after" in desc or "too many requests" in desc or "timed out" in desc


def _retry_after_seconds(resp: httpx.Response, default: float) -> float:
    """Honor Telegram's ``parameters.retry_after`` (capped) instead of a fixed backoff."""
    try:
        body = resp.json()
        value = ((body or {}).get("parameters") or {}).get("retry_after")
        if value is not None:
            return max(1.0, min(float(value) + 1.0, 65.0))
    except Exception:
        pass
    header = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
    if header and str(header).isdigit():
        return max(1.0, min(float(header) + 1.0, 65.0))
    return default


def _post_with_transport_retry(
    client: httpx.Client,
    url: str,
    *,
    data: dict[str, Any] | None = None,
    files: dict | None = None,
    attempts: int = TELEGRAM_TRANSPORT_ATTEMPTS,
) -> httpx.Response:
    """POST with retries for proxy/TLS blips and Telegram 5xx/429."""
    last_exc: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            # Re-wrap BytesIO so retries re-send the same payload from the start.
            send_files = None
            if files:
                send_files = {}
                for key, value in files.items():
                    if isinstance(value, tuple) and len(value) >= 2 and hasattr(value[1], "seek"):
                        name, bio = value[0], value[1]
                        mime = value[2] if len(value) > 2 else None
                        try:
                            bio.seek(0)
                        except Exception:
                            pass
                        send_files[key] = (name, bio, mime) if mime is not None else (name, bio)
                    else:
                        send_files[key] = value
            resp = client.post(url, data=data, files=send_files)
            if _is_transient_telegram_http(resp) and attempt < attempts:
                log.warning(
                    "telegram transient HTTP %s on attempt %s/%s — retrying",
                    resp.status_code,
                    attempt,
                    attempts,
                )
                time.sleep(_retry_after_seconds(resp, TELEGRAM_TRANSPORT_BACKOFF_SEC * attempt))
                continue
            return resp
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt >= attempts:
                break
            log.warning(
                "telegram transport error on attempt %s/%s: %s",
                attempt,
                attempts,
                redact_telegram_text(exc),
            )
            time.sleep(TELEGRAM_TRANSPORT_BACKOFF_SEC * attempt)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("telegram_post_failed")


def format_caption(template: str | None, ctx: dict[str, Any]) -> str:
    text = template or DEFAULT_TELEGRAM_CAPTION
    safe = {k: ("" if v is None else str(v)) for k, v in ctx.items()}

    class _Safe(dict):
        def __missing__(self, key):
            return "{" + key + "}"

    try:
        return text.format_map(_Safe(safe))
    except Exception:
        return text


def clip_caption(text: str, limit: int = TELEGRAM_CAPTION_MAX) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def human_size(n: int | None) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def resolve_admin_chat_id(tg: dict) -> str:
    """Prefer chat_id; accept admin_id as UI/API alias."""
    return (tg.get("chat_id") or tg.get("admin_id") or "").strip()


def resolve_destinations(tg: dict | None = None) -> list[dict]:
    """
    Resolve send targets: primary chat (+ optional topic) plus extra destinations.
    """
    cfg = tg if tg is not None else telegram_config()
    primary = resolve_admin_chat_id(cfg)
    return normalize_destinations(
        cfg.get("destinations") or [],
        primary_chat=primary,
        primary_thread=cfg.get("message_thread_id"),
    )


def telegram_config(settings: dict | None = None) -> dict:
    cfg = settings or load_settings()
    tg = dict(cfg.get("telegram") or {})
    chat = resolve_admin_chat_id(tg)
    if chat:
        tg["chat_id"] = chat
    tg["message_thread_id"] = normalize_thread_id(tg.get("message_thread_id"))
    return tg


def telegram_ready(tg: dict | None = None) -> bool:
    cfg = tg if tg is not None else telegram_config()
    token = (cfg.get("bot_token") or "").strip()
    return bool(cfg.get("enabled") and token and resolve_destinations(cfg))


def probe_telegram_connection(settings: dict | None = None) -> dict:
    """Lightweight connectivity check (getMe only — does not send a chat message)."""
    tg = telegram_config(settings)
    token = (tg.get("bot_token") or "").strip()
    if not token:
        return {"ok": False, "connected": False, "error": "bot_token_missing"}
    if not resolve_destinations(tg):
        return {"ok": False, "connected": False, "error": "admin_id_missing"}
    try:
        with _client(tg, timeout=20.0) as client:
            last_exc: Exception | None = None
            me_data: dict | None = None
            for attempt in range(1, TELEGRAM_TRANSPORT_ATTEMPTS + 1):
                try:
                    me = client.get(_api_url(tg, token, "getMe"))
                    if _is_transient_telegram_http(me) and attempt < TELEGRAM_TRANSPORT_ATTEMPTS:
                        log.warning(
                            "telegram getMe HTTP %s on attempt %s — retrying",
                            me.status_code,
                            attempt,
                        )
                        time.sleep(TELEGRAM_TRANSPORT_BACKOFF_SEC * attempt)
                        continue
                    me.raise_for_status()
                    me_data = me.json()
                    break
                except httpx.TransportError as exc:
                    last_exc = exc
                    if attempt >= TELEGRAM_TRANSPORT_ATTEMPTS:
                        raise
                    log.warning("telegram getMe transport error on attempt %s: %s", attempt, redact_telegram_text(exc))
                    time.sleep(TELEGRAM_TRANSPORT_BACKOFF_SEC * attempt)
            if me_data is None:
                raise last_exc or RuntimeError("getMe_failed")
            if not me_data.get("ok"):
                return {
                    "ok": False,
                    "connected": False,
                    "error": me_data.get("description") or "getMe_failed",
                }
            return {"ok": True, "connected": True, "bot": me_data.get("result")}
    except httpx.HTTPError as exc:
        return {"ok": False, "connected": False, "error": redact_telegram_text(exc)}
    except Exception as exc:
        return {"ok": False, "connected": False, "error": redact_telegram_text(exc)}


def test_telegram_connection(settings: dict | None = None) -> dict:
    """
    Validate bot credentials, enable Telegram delivery, create a real backup,
    and send the zip document to the admin chat.
    """
    probe = probe_telegram_connection(settings)
    if not probe.get("ok"):
        return {"ok": False, "error": probe.get("error") or "telegram_probe_failed", "bot": probe.get("bot")}

    # Persist enabled so future manual backups auto-send.
    update_settings({"telegram": {"enabled": True}})
    cfg = load_settings()

    from app.services.backup_engine import create_backup_bundle, resolve_backup_path

    backup = create_backup_bundle(trigger="telegram_connect")
    if backup.get("status") != "success":
        return {
            "ok": False,
            "connected": True,
            "bot": probe.get("bot"),
            "error": backup.get("error") or "backup_failed",
            "backup": backup,
        }

    path = resolve_backup_path(str(backup.get("backup_id") or ""))
    if not path or not path.is_file():
        return {
            "ok": False,
            "connected": True,
            "bot": probe.get("bot"),
            "error": "backup_path_missing",
            "backup": backup,
        }

    send = send_backup_to_telegram(path, manifest=backup.get("manifest") or {}, settings=cfg)
    if not send.get("ok"):
        return {
            "ok": False,
            "connected": True,
            "bot": probe.get("bot"),
            "error": send.get("error") or "telegram_send_failed",
            "backup": {
                "backup_id": backup.get("backup_id"),
                "filename": backup.get("filename"),
                "size_bytes": backup.get("size_bytes"),
            },
            "send": send,
        }

    return {
        "ok": True,
        "connected": True,
        "bot": probe.get("bot"),
        "backup": {
            "backup_id": backup.get("backup_id"),
            "filename": backup.get("filename"),
            "size_bytes": backup.get("size_bytes"),
        },
        "send": send,
        "message_id": (send.get("sent") or [{}])[0].get("message_id") if send.get("sent") else None,
    }


def _api_error(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            return redact_telegram_text(body.get("description") or body.get("error") or resp.text[:800])
    except Exception:
        pass
    return redact_telegram_text((resp.text or f"http_{resp.status_code}")[:800])


def send_telegram_message(
    text: str,
    *,
    chat_id: str,
    message_thread_id: int | None = None,
    settings: dict | None = None,
) -> dict:
    """Send a plain text message to one chat (optional forum topic)."""
    tg = telegram_config(settings)
    token = (tg.get("bot_token") or "").strip()
    cid = (chat_id or "").strip()
    if not token or not cid:
        return {"ok": False, "error": "telegram_not_configured"}
    body_text = clip_caption(text, TELEGRAM_TEXT_MAX)
    data: dict[str, Any] = {"chat_id": str(cid), "text": body_text, "disable_web_page_preview": "true"}
    tid = normalize_thread_id(message_thread_id)
    if tid is not None:
        data["message_thread_id"] = str(tid)
    try:
        with _client(tg, timeout=30.0) as client:
            resp = _post_with_transport_retry(
                client,
                _api_url(tg, token, "sendMessage"),
                data=data,
            )
            if resp.status_code >= 400:
                return {"ok": False, "error": _api_error(resp)}
            body = resp.json()
            if not body.get("ok"):
                return {"ok": False, "error": body.get("description") or "sendMessage_failed"}
            return {"ok": True, "message_id": (body.get("result") or {}).get("message_id")}
    except Exception as exc:
        log.error("telegram sendMessage failed: %s", redact_telegram_text(exc))
        return {"ok": False, "error": redact_telegram_text(exc)}


def _send_document_parts(
    *,
    client: httpx.Client,
    token: str,
    chat_id: str,
    message_thread_id: int | None,
    path: Path,
    parts: int,
    max_part: int,
    full_caption: str,
    sha256: str | None = None,
    tg: dict | None = None,
) -> dict:
    sent: list[dict] = []
    with path.open("rb") as fh:
        for idx in range(parts):
            chunk = fh.read(max_part)
            if not chunk:
                break
            part_name = telegram_part_filename(path, idx + 1, parts)
            if parts == 1:
                caption = full_caption
            elif idx == 0:
                sha_line = f"\nSHA256: {sha256}" if sha256 else ""
                caption = clip_caption(f"{full_caption}{sha_line}\n\n({idx + 1}/{parts})")
            else:
                caption = f"{path.name} ({idx + 1}/{parts})"
            mime = mimetypes.guess_type(part_name)[0] or "application/zip"
            files = {"document": (part_name, BytesIO(chunk), mime)}
            data: dict[str, Any] = {
                "chat_id": str(chat_id),
                "caption": caption,
                "disable_content_type_detection": "true",
            }
            tid = normalize_thread_id(message_thread_id)
            if tid is not None:
                data["message_thread_id"] = str(tid)
            try:
                resp = _post_with_transport_retry(
                    client,
                    _api_url(tg or {}, token, "sendDocument"),
                    data=data,
                    files=files,
                )
            except httpx.TransportError as exc:
                return {
                    "ok": False,
                    "error": redact_telegram_text(exc),
                    "sent_parts": len(sent),
                    "total_parts": parts,
                }
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "error": _api_error(resp),
                    "sent_parts": len(sent),
                    "total_parts": parts,
                }
            body = resp.json()
            if not body.get("ok"):
                return {
                    "ok": False,
                    "error": body.get("description") or "sendDocument_failed",
                    "sent_parts": len(sent),
                    "total_parts": parts,
                }
            msg = body.get("result") or {}
            sent.append(
                {
                    "part": idx + 1,
                    "name": part_name,
                    "bytes": len(chunk),
                    "message_id": msg.get("message_id"),
                    "chat_id": str(chat_id),
                    "message_thread_id": tid,
                }
            )
            if parts > 1 and idx + 1 < parts:
                time.sleep(PART_SPACING_SEC)  # stay under Telegram's per-chat rate limit
    return {"ok": True, "sent": sent, "parts": parts}


@contextlib.contextmanager
def _outgoing_file(path: Path, tg: dict):
    """The file that leaves the server: the backup, or a protected copy of it."""
    password = str(tg.get("encrypt_password") or "")
    if not password:
        yield path
        return
    from app.services.backup_crypt import encrypt_copy

    work = Path(tempfile.mkdtemp(prefix="pg-send-", dir=str(WORK_DIR)))
    try:
        yield encrypt_copy(path, password, work / path.name)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def send_backup_to_telegram(
    path: Path,
    *,
    manifest: dict | None = None,
    settings: dict | None = None,
    only_destinations: list[dict] | None = None,
) -> dict:
    """Send a single on-disk zip as a Telegram document to all destinations.

    ``only_destinations`` (retry of a partial delivery) restricts the send to those chats.
    """
    tg = telegram_config(settings)
    token = (tg.get("bot_token") or "").strip()
    destinations = resolve_destinations(tg)
    if only_destinations:
        wanted = {(str(d.get("chat_id")), d.get("message_thread_id")) for d in only_destinations}
        narrowed = [
            d for d in destinations
            if (str(d.get("chat_id")), d.get("message_thread_id")) in wanted
        ]
        if not narrowed:
            # The chats still missing were removed from the settings: nothing is left to
            # deliver. Never fall back to every chat — the others already got this backup.
            return {
                "ok": True,
                "destinations": [],
                "failed_destinations": [],
                "note": "remaining_destinations_removed",
            }
        destinations = narrowed
    if not token or not destinations:
        return {"ok": False, "error": "telegram_not_configured"}
    if not path.is_file():
        return {"ok": False, "error": "file_missing"}
    with _outgoing_file(path, tg) as outgoing:
        return _send_file(outgoing, tg=tg, token=token, destinations=destinations, manifest=manifest)


def _send_file(path: Path, *, tg: dict, token: str, destinations: list[dict], manifest: dict | None) -> dict:
    max_part = int(tg.get("max_part_bytes") or TELEGRAM_BOT_MAX_BYTES)
    max_part = max(1024 * 1024, min(max_part, TELEGRAM_BOT_MAX_BYTES))
    size = path.stat().st_size
    if size <= 0:
        return {"ok": False, "error": "file_empty"}
    parts = max(1, math.ceil(size / max_part))
    counts = (manifest or {}).get("counts") or {}
    base_ctx = {
        "date": (manifest or {}).get("created_at") or "",
        "size": human_size(size),
        "db_type": (manifest or {}).get("db_type") or "",
        "users": counts.get("users") if counts.get("users") is not None else "-",
        "nodes": counts.get("nodes") if counts.get("nodes") is not None else "-",
        "status": "ok",
        "filename": path.name,
        "parts": f"{parts} part(s)" if parts > 1 else "1 part",
    }
    full_caption = clip_caption(format_caption(tg.get("caption_template"), base_ctx))

    all_sent: list[dict] = []
    dest_results: list[dict] = []
    try:
        with _client(tg, timeout=300.0) as client:
            for dest in destinations:
                # Re-open file for each destination (parts read is sequential).
                result = _send_document_parts(
                    client=client,
                    token=token,
                    chat_id=str(dest["chat_id"]),
                    message_thread_id=dest.get("message_thread_id"),
                    path=path,
                    parts=parts,
                    max_part=max_part,
                    full_caption=full_caption,
                    sha256=None if tg.get("encrypt_password") else (manifest or {}).get("sha256"),
                    tg=tg,
                )
                dest_results.append({
                    "chat_id": dest["chat_id"],
                    "message_thread_id": dest.get("message_thread_id"),
                    "ok": bool(result.get("ok")),
                    "error": result.get("error"),
                })
                if result.get("ok"):
                    all_sent.extend(result.get("sent") or [])
                else:
                    # Continue other destinations; report partial failure.
                    log.warning(
                        "telegram send to %s failed: %s",
                        dest.get("chat_id"),
                        result.get("error"),
                    )
        ok_any = any(d.get("ok") for d in dest_results)
        failed_destinations = [
            {"chat_id": d["chat_id"], "message_thread_id": d.get("message_thread_id")}
            for d in dest_results if not d.get("ok")
        ]
        return {
            "ok": ok_any,
            "failed_destinations": failed_destinations if ok_any else [],
            "parts": parts,
            "sent": all_sent,
            "destinations": dest_results,
            "kept_as_single_file": True,
            "path": str(path),
            "error": None if ok_any else (dest_results[0].get("error") if dest_results else "send_failed"),
        }
    except Exception as exc:
        log.error("telegram sendDocument failed: %s", redact_telegram_text(exc))
        return {
            "ok": False,
            "error": redact_telegram_text(exc),
            "sent": all_sent,
            "destinations": dest_results,
            "total_parts": parts,
        }


def maybe_auto_send_backup(
    backup_result: dict,
    *,
    settings: dict | None = None,
) -> dict | None:
    """
    After a successful web-panel (manual) backup, send to Telegram when configured.
    Returns send result dict, or None when skipped.
    """
    if (backup_result or {}).get("status") != "success":
        return None
    trigger = (backup_result or {}).get("trigger") or ""
    if trigger != "manual":
        return None
    cfg = settings or load_settings()
    tg = telegram_config(cfg)
    if not telegram_ready(tg):
        return None
    from app.services.backup_engine import resolve_backup_path

    path = resolve_backup_path(str(backup_result.get("backup_id") or ""))
    if not path:
        return {"ok": False, "error": "backup_path_missing", "skipped": False}
    result = send_backup_to_telegram(
        path,
        manifest=backup_result.get("manifest") or {},
        settings=cfg,
    )
    if not result.get("ok"):
        log.warning("auto telegram send failed: %s", result.get("error"))
    return result


def start_telegram_send_async(
    path: Path,
    *,
    manifest: dict | None = None,
    settings: dict | None = None,
    backup_id: str | None = None,
) -> dict:
    """
    Queue a background Telegram document send and return immediately.

    The panel polls ``get_telegram_job`` so the browser never holds a long HTTP
    upload request (which used to hit the 10s UI abort and look like a connect failure).
    """
    _purge_telegram_jobs()
    job_id = secrets.token_hex(6)
    size = int(path.stat().st_size) if path.is_file() else 0
    job = {
        "job_id": job_id,
        "kind": "send",
        "status": "queued",  # queued | sending | success | error
        "backup_id": backup_id,
        "filename": path.name if path else None,
        "size_bytes": size,
        "error": None,
        "result": None,
        "started_at": time.time(),
        "finished_at": None,
    }
    with _TG_JOBS_LOCK:
        _TG_JOBS[job_id] = job

    cfg = settings
    man = dict(manifest or {})

    def _run() -> None:
        _set_telegram_job(job_id, status="sending")
        try:
            result = send_backup_to_telegram(path, manifest=man, settings=cfg)
            try:
                from app.services.backup_telegram_queue import record_delivery

                record_delivery(path.stem, result)
            except Exception:
                pass
            if result.get("ok"):
                _set_telegram_job(
                    job_id,
                    status="success",
                    result=result,
                    error=None,
                    finished_at=time.time(),
                )
            else:
                _set_telegram_job(
                    job_id,
                    status="error",
                    result=result,
                    error=result.get("error") or "telegram_failed",
                    finished_at=time.time(),
                )
        except Exception as exc:
            log.error("async telegram send crashed: %s", redact_telegram_text(exc))
            _set_telegram_job(
                job_id,
                status="error",
                error=redact_telegram_text(exc) or "telegram_failed",
                finished_at=time.time(),
            )

    threading.Thread(target=_run, daemon=True, name=f"tg-send-{job_id}").start()
    return {
        "job_id": job_id,
        "status": "queued",
        "kind": "send",
        "backup_id": backup_id,
        "filename": path.name if path else None,
        "size_bytes": size,
    }


def start_telegram_test_async(settings: dict | None = None) -> dict:
    """
    Queue connect-test (probe + real backup + sendDocument) as a background job.
    """
    _purge_telegram_jobs()
    job_id = secrets.token_hex(6)
    job = {
        "job_id": job_id,
        "kind": "test",
        "status": "queued",  # queued | probing | backing_up | sending | success | error
        "error": None,
        "result": None,
        "bot": None,
        "backup": None,
        "started_at": time.time(),
        "finished_at": None,
    }
    with _TG_JOBS_LOCK:
        _TG_JOBS[job_id] = job

    cfg = settings

    def _run() -> None:
        try:
            _set_telegram_job(job_id, status="probing")
            probe = probe_telegram_connection(cfg)
            if not probe.get("ok"):
                _set_telegram_job(
                    job_id,
                    status="error",
                    error=probe.get("error") or "telegram_probe_failed",
                    bot=probe.get("bot"),
                    finished_at=time.time(),
                )
                return

            update_settings({"telegram": {"enabled": True}})
            live = load_settings()

            from app.services.backup_engine import create_backup_bundle, resolve_backup_path

            _set_telegram_job(job_id, status="backing_up", bot=probe.get("bot"))
            backup = create_backup_bundle(trigger="telegram_connect")
            if backup.get("status") != "success":
                _set_telegram_job(
                    job_id,
                    status="error",
                    error=backup.get("error") or "backup_failed",
                    bot=probe.get("bot"),
                    backup=backup,
                    finished_at=time.time(),
                )
                return

            path = resolve_backup_path(str(backup.get("backup_id") or ""))
            if not path or not path.is_file():
                _set_telegram_job(
                    job_id,
                    status="error",
                    error="backup_path_missing",
                    bot=probe.get("bot"),
                    backup=backup,
                    finished_at=time.time(),
                )
                return

            backup_pub = {
                "backup_id": backup.get("backup_id"),
                "filename": backup.get("filename"),
                "size_bytes": backup.get("size_bytes"),
            }
            _set_telegram_job(job_id, status="sending", bot=probe.get("bot"), backup=backup_pub)
            send = send_backup_to_telegram(
                path,
                manifest=backup.get("manifest") or {},
                settings=live,
            )
            if not send.get("ok"):
                _set_telegram_job(
                    job_id,
                    status="error",
                    error=send.get("error") or "telegram_send_failed",
                    bot=probe.get("bot"),
                    backup=backup_pub,
                    result={"send": send},
                    finished_at=time.time(),
                )
                return

            _set_telegram_job(
                job_id,
                status="success",
                bot=probe.get("bot"),
                backup=backup_pub,
                result={
                    "ok": True,
                    "connected": True,
                    "bot": probe.get("bot"),
                    "backup": backup_pub,
                    "send": send,
                    "message_id": (send.get("sent") or [{}])[0].get("message_id") if send.get("sent") else None,
                },
                error=None,
                finished_at=time.time(),
            )
        except Exception as exc:
            log.error("async telegram test crashed: %s", redact_telegram_text(exc))
            _set_telegram_job(
                job_id,
                status="error",
                error=redact_telegram_text(exc) or "telegram_test_failed",
                finished_at=time.time(),
            )

    threading.Thread(target=_run, daemon=True, name=f"tg-test-{job_id}").start()
    return {"job_id": job_id, "status": "queued", "kind": "test"}
