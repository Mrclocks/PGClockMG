"""Persistent settings for the backup panel (Telegram, schedule, notify)."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import BACKUP_SETTINGS_FILE, TELEGRAM_BOT_MAX_BYTES

_LOCK = threading.RLock()
log = logging.getLogger("pgclockmg.backup_settings")

# Hours (0.5 = 30 minutes). Stored as interval_hours for backward compatibility.
SCHEDULE_INTERVALS = (0.5, 1, 2, 3, 6, 8, 12, 24)

# Panel timezone choices only (IANA).
SCHEDULE_TIMEZONES = (
    "Asia/Tehran",
    "Europe/Moscow",
    "UTC",
    "Asia/Kabul",
    "Asia/Dubai",
    "Asia/Istanbul",
    "Asia/Baghdad",
    "Asia/Dushanbe",
    "Asia/Tashkent",
    "Asia/Yekaterinburg",
    "Asia/Shanghai",
    "Europe/Berlin",
    "Europe/London",
    "America/New_York",
)

_TIMEZONE_ALIASES = {
    "gmt": "UTC",
    "etc/utc": "UTC",
    "etc/gmt": "UTC",
    "tehran": "Asia/Tehran",
    "iran": "Asia/Tehran",
    "asia/tehran": "Asia/Tehran",
    "moscow": "Europe/Moscow",
    "europe/moscow": "Europe/Moscow",
    "utc": "UTC",
}

DEFAULT_TELEGRAM_CAPTION = (
    "PGClockMG backup\n"
    "Date: {date}\n"
    "Size: {size}\n"
    "DB: {db_type}\n"
    "Users: {users} · Nodes: {nodes}\n"
    "Status: {status}"
)

DEFAULT_SETTINGS: dict[str, Any] = {
    "version": 3,
    "retention_count": 10,
    "retention_days": 0,  # 0 = disabled (count-only)
    "schedule": {
        "enabled": False,
        "interval_hours": 24,
        "timezone": "UTC",
        # Legacy daily clock fields (ignored by the interval scheduler).
        "hour": 3,
        "minute": 0,
        # Optional fixed daily start "HH:MM" (panel timezone); only with the 24h interval.
        "run_at": "",
        # Default on so scheduled backups reach Telegram when the bot is configured.
        "send_telegram": True,
        "notify_on_failure": True,
        "last_success_at": None,
        "last_attempt_at": None,
        # Compat alias — scheduler prefers last_success_at.
        "last_run_at": None,
        "consecutive_failures": 0,
    },
    "telegram": {
        "enabled": False,
        "bot_token": "",
        "chat_id": "",
        "message_thread_id": None,
        "destinations": [],  # [{chat_id, message_thread_id, label}]
        "api_base_url": "",  # optional custom Bot API base (reverse-proxy / Worker)
        "proxy_enabled": False,
        "proxy_type": "socks5",  # socks5 | http
        "proxy_host": "",
        "proxy_port": 1080,
        "proxy_user": "",
        "proxy_password": "",
        "encrypt_password": "",  # set: files leave the server as an AES zip
        "caption_template": DEFAULT_TELEGRAM_CAPTION,
        "max_part_bytes": TELEGRAM_BOT_MAX_BYTES,
    },
    "notify": {
        "webhook_enabled": False,
        "webhook_url": "",
    },
    "integrity": {
        "restore_test": False,  # load every new backup into a throwaway database
    },
    "stream": {
        "default_dest_url": "",
    },
    "last_backup": None,
    "last_error": None,
}


def normalize_interval_hours(value: object) -> float:
    """Return a allowed interval in hours (0.5 = 30 minutes)."""
    try:
        raw = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 24.0
    for allowed in SCHEDULE_INTERVALS:
        if abs(raw - float(allowed)) < 1e-9:
            return float(allowed)
    return 24.0


_RUN_AT_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d(?:\.\d+)?)?$")


def normalize_run_at(value: object) -> str:
    """Fixed daily start ``HH:MM`` (panel timezone) or '' for the rolling interval.

    Some browsers send ``<input type=time>`` as ``HH:MM:SS``; seconds are dropped.
    """
    text = (str(value).strip() if value is not None else "")
    return text[:5] if _RUN_AT_RE.match(text) else ""


def normalize_timezone(value: object) -> str:
    text = (str(value).strip() if value is not None else "") or "UTC"
    mapped = _TIMEZONE_ALIASES.get(text.lower(), text)
    if mapped not in SCHEDULE_TIMEZONES:
        try:
            ZoneInfo(mapped)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            return "UTC"
        # Valid IANA but not in the panel list → pin to UTC.
        return "UTC"
    return mapped


def get_zoneinfo(name: object) -> ZoneInfo:
    return ZoneInfo(normalize_timezone(name))


def parse_last_run_at(raw: object) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_in_timezone(dt: datetime | None, tz_name: object) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(get_zoneinfo(tz_name))
    return local.strftime("%Y-%m-%d %H:%M:%S %Z")


def next_run_after(
    *,
    last_success_at: object,
    interval_hours: object,
    timezone_name: object,
    now: datetime | None = None,
    run_at: object = None,
) -> dict[str, Any]:
    """Compute next due instant for UI (UTC + local labels)."""
    interval = normalize_interval_hours(interval_hours)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    last = parse_last_run_at(last_success_at)
    hhmm = normalize_run_at(run_at)
    if hhmm and float(interval) >= 24.0:
        tz = get_zoneinfo(timezone_name)
        local_now = current.astimezone(tz)
        due_local = local_now.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]), second=0, microsecond=0)
        if due_local.astimezone(timezone.utc) <= (last or datetime.min.replace(tzinfo=timezone.utc)) or due_local < local_now:
            # slot already passed / already served — next one is tomorrow unless a run is owed
            owed = last is None or last < due_local.astimezone(timezone.utc)
            if not (owed and due_local < local_now):
                due_local += timedelta(days=1)
        due = due_local.astimezone(timezone.utc)
        if due < current:
            due = current
    elif last is None:
        due = current
    else:
        due = last + timedelta(hours=float(interval))
        if due < current:
            due = current
    return {
        "at_utc": due.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "at_local": format_in_timezone(due, timezone_name),
        "timezone": normalize_timezone(timezone_name),
        "interval_hours": float(interval),
    }


def normalize_thread_id(value: object) -> int | None:
    if value in (None, "", False):
        return None
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def normalize_retention_days(value: object) -> int:
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(0, min(3650, n))


def normalize_retention_count(value: object) -> int:
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 10
    return max(1, min(100, n))


def normalize_destinations(
    raw: object,
    *,
    primary_chat: str = "",
    primary_thread: object = None,
) -> list[dict]:
    """Build a clean destinations list (max 5)."""
    out: list[dict] = []
    seen: set[tuple[str, int | None]] = set()

    def _add(chat: object, thread: object, label: object = "") -> None:
        cid = (str(chat).strip() if chat is not None else "")
        if not cid:
            return
        tid = normalize_thread_id(thread)
        key = (cid, tid)
        if key in seen:
            return
        seen.add(key)
        item: dict[str, Any] = {"chat_id": cid, "message_thread_id": tid}
        lab = (str(label).strip() if label is not None else "")[:64]
        if lab:
            item["label"] = lab
        out.append(item)

    if primary_chat:
        _add(primary_chat, primary_thread, "primary")

    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            _add(
                item.get("chat_id") or item.get("admin_id"),
                item.get("message_thread_id"),
                item.get("label"),
            )
            if len(out) >= 5:
                break
    return out


def enrich_schedule(sched: dict | None) -> dict:
    """Attach timezone-normalized fields and next-run labels for API/UI."""
    out = dict(sched or {})
    out["timezone"] = normalize_timezone(out.get("timezone"))
    out["interval_hours"] = normalize_interval_hours(out.get("interval_hours"))
    success = out.get("last_success_at") or out.get("last_run_at")
    if out.get("enabled"):
        out["next_run"] = next_run_after(
            last_success_at=success,
            interval_hours=out.get("interval_hours"),
            timezone_name=out.get("timezone"),
            run_at=out.get("run_at"),
        )
    else:
        out["next_run"] = None
    out["last_success_local"] = format_in_timezone(
        parse_last_run_at(success),
        out.get("timezone"),
    )
    return out


def normalize_schedule(patch: dict | None) -> dict:
    """Sanitize a schedule patch from the API/UI (does not wipe runtime stamps)."""
    src = dict(patch or {})
    out: dict[str, Any] = {
        "enabled": bool(src.get("enabled")),
        "interval_hours": normalize_interval_hours(src.get("interval_hours")),
        "timezone": normalize_timezone(src.get("timezone")),
        "send_telegram": bool(src.get("send_telegram")),
        "notify_on_failure": bool(src.get("notify_on_failure", True)),
        "run_at": normalize_run_at(src.get("run_at")),
    }
    for key in ("last_run_at", "last_success_at", "last_attempt_at", "consecutive_failures"):
        if key in src:
            if key == "consecutive_failures":
                try:
                    out[key] = max(0, int(src.get(key) or 0))
                except (TypeError, ValueError):
                    out[key] = 0
            else:
                out[key] = src.get(key)
    return out


def normalize_notify(patch: dict | None) -> dict:
    src = dict(patch or {})
    url = (src.get("webhook_url") or "").strip()
    if len(url) > 2048:
        url = url[:2048]
    return {
        "webhook_enabled": bool(src.get("webhook_enabled")),
        "webhook_url": url,
    }


def normalize_integrity(patch: dict | None) -> dict:
    src = dict(patch or {})
    return {"restore_test": bool(src.get("restore_test"))}


def _atomic_write(path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())  # a power cut must not leave an empty file
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _merge(base: dict, overlay: dict) -> dict:
    out = deepcopy(base)
    for key, val in (overlay or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], val)
        else:
            out[key] = val
    return out


def load_settings() -> dict:
    with _LOCK:
        if not BACKUP_SETTINGS_FILE.is_file():
            data = deepcopy(DEFAULT_SETTINGS)
            _atomic_write(BACKUP_SETTINGS_FILE, data)
            return data
        raw = _read_or_recover()
        merged = _merge(DEFAULT_SETTINGS, raw)
        if raw and (raw.get("version") or 0) < 3:
            # Until version 3 a schedule also sent when only Telegram itself was on.
            merged["version"] = 3
            if merged["telegram"].get("enabled"):
                merged["schedule"]["send_telegram"] = True
            _atomic_write(BACKUP_SETTINGS_FILE, merged)
        return merged


def _read_json(path: Path) -> dict | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _read_or_recover() -> dict:
    """The saved settings; a damaged file is put aside and the previous copy comes back."""
    raw = _read_json(BACKUP_SETTINGS_FILE)
    if raw is not None:
        return raw
    previous = _read_json(_previous_file())
    log.error("backup settings are damaged; %s", "previous copy restored" if previous else "defaults are used")
    aside = BACKUP_SETTINGS_FILE.with_suffix(".damaged")
    try:
        os.replace(BACKUP_SETTINGS_FILE, aside)
    except OSError:
        return previous or {}  # unreadable, not damaged: leave the file alone
    if previous:
        _atomic_write(BACKUP_SETTINGS_FILE, previous)
    return previous or {}


def _previous_file() -> Path:
    return BACKUP_SETTINGS_FILE.with_suffix(".previous")


def update_settings(patch: dict) -> dict:
    with _LOCK:
        current = load_settings()
        merged = _merge(current, patch)
        if merged != current:
            _atomic_write(_previous_file(), current)
        _atomic_write(BACKUP_SETTINGS_FILE, merged)
        return merged


def public_settings(data: dict | None = None) -> dict:
    """Settings safe to return to the browser (secrets masked)."""
    cfg = deepcopy(data or load_settings())
    tg = cfg.get("telegram") or {}
    token = tg.get("bot_token") or ""
    if token:
        tg["bot_token_set"] = True
        tg["bot_token"] = ""
        tg["bot_token_hint"] = (token[:4] + "…" + token[-4:]) if len(token) > 10 else "••••"
    else:
        tg["bot_token_set"] = False
        tg["bot_token_hint"] = ""
    tg["encrypt_password_set"] = bool(tg.pop("encrypt_password", ""))
    proxy_pass = tg.get("proxy_password") or ""
    if proxy_pass:
        tg["proxy_password_set"] = True
        tg["proxy_password"] = ""
    else:
        tg["proxy_password_set"] = False
    chat = (tg.get("chat_id") or tg.get("admin_id") or "").strip()
    tg["chat_id"] = chat
    tg["admin_id"] = chat
    tg["message_thread_id"] = normalize_thread_id(tg.get("message_thread_id"))
    stored_dests = tg.get("destinations") or []
    tg["destinations"] = normalize_destinations(stored_dests)
    primary_key = (chat, tg["message_thread_id"])
    extras = []
    for d in tg["destinations"]:
        key = (d.get("chat_id"), d.get("message_thread_id"))
        if chat and key == primary_key:
            continue
        extras.append(d)
    tg["extra_destinations"] = extras[:4]
    cfg["telegram"] = tg
    sched = cfg.get("schedule") or {}
    sched["timezone"] = normalize_timezone(sched.get("timezone"))
    sched["interval_hours"] = normalize_interval_hours(sched.get("interval_hours"))
    cfg["schedule"] = enrich_schedule(sched)
    cfg["retention_count"] = normalize_retention_count(cfg.get("retention_count"))
    cfg["retention_days"] = normalize_retention_days(cfg.get("retention_days"))
    return cfg
