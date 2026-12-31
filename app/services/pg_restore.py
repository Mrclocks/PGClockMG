"""Smart PasarGuard backup restore (fixes version/password pitfalls)."""

from __future__ import annotations

import asyncio
import contextlib
import time
import gzip
import json
import os
import re
import shutil
import sqlite3
import tempfile
import traceback
from pathlib import Path
from typing import Callable

from app.config import PASARGUARD_DIR, PASARGUARD_ENV, PASARGUARD_DATA, UPLOAD_DIR, WORK_DIR
from app.services import server_extras
from app.services.archive_guard import safe_upload_name
from app.services.command import run_command
from app.services.detect_upload import CUT_OFF, dump_cut_off
from app.services.env_migration import (
    detect_db_type_from_env,
    env_points_to_db,
    extract_env_summary,
    finalize_pasarguard_env_after_restore,
    heal_stale_sqlite_engine_env,
    read_env_var,
    public_env_summary,
)
from app.services.migrators.base import MigrationJob
from app.services.pg_access import get_panel_access_info
from app.services.rollback_point import clear_folder
from app.services.safe_run import run_with_rollback
from app.services.sqlite_files import copy_sqlite
from app.services.prerequisites import is_pasarguard_installed, get_pasarguard_db_type
from app.services.upload import get_upload_path

PASARGUARD_BACKUP_DIR = PASARGUARD_DIR / "backup"
_restore_jobs: dict[str, MigrationJob] = {}
_restore_tasks: set[asyncio.Task] = set()
MAX_FINISHED_RESTORE_JOBS = 20


def _prune_finished_restore_jobs() -> None:
    finished = [j for j in _restore_jobs.values() if j.status in ("success", "error")]
    for job in finished[: max(0, len(finished) - MAX_FINISHED_RESTORE_JOBS)]:
        _restore_jobs.pop(job.job_id, None)
        job.clear_log_callbacks()

SUPPORTED_RESTORE_DBS = frozenset({
    "sqlite", "mysql", "mariadb", "postgresql", "timescaledb",
})


def get_restore_job(job_id: str) -> MigrationJob | None:
    return _restore_jobs.get(job_id)


def get_running_restore_job() -> MigrationJob | None:
    """Return the in-flight restore job if any (pending/running)."""
    for job in _restore_jobs.values():
        if job.status in ("pending", "running"):
            return job
    return None


TRANSFER_SUMMARY_TABLES = (
    "users", "admins", "nodes", "hosts", "inbounds", "groups", "core_configs",
)


def _version_tuple(version: str | None) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", version or "")]
    return tuple(nums) if nums else (0,)


def _current_app_version() -> str:
    try:
        from app.main import APP_VERSION

        return str(APP_VERSION or "0")
    except Exception:
        return "0"


def _app_version_before(minimum: str) -> bool:
    """True when running build is older than ``minimum`` (needs that fix)."""
    return _version_tuple(_current_app_version()) < _version_tuple(minimum)


# "به v4.6.28+ آپدیت" / "Update … to v4.6.28+" / "v2.8.10+ … آپدیت" / "fixed in v2.8.9+".
_UPDATE_TIP_VER_RE = re.compile(
    r"(?:به\s+)?v?(\d+\.\d+(?:\.\d+)?)\+?\s*آپدیت"
    r"|update(?:\s+(?:the\s+)?(?:wizard|pgclockmg))?\s+to\s+v?(\d+\.\d+(?:\.\d+)?)"
    r"|v(\d+\.\d+(?:\.\d+)?)\+[^\n]{0,120}(?:آپدیت|update\s+and(?:\s+retry)?)"
    r"|(?:fixed|اصلاح\s*شد)\s+in\s+v?(\d+\.\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _cause_mentions_obsolete_update(text: str) -> bool:
    """Drop tips that tell the user to update to a version they already have."""
    m = _UPDATE_TIP_VER_RE.search(text or "")
    if not m:
        return False
    need = next((g for g in m.groups() if g), None)
    return bool(need) and not _app_version_before(need)


def _filter_obsolete_version_tips(
    causes_fa: list[str],
    causes_en: list[str],
) -> tuple[list[str], list[str]]:
    """Remove update-to-old-version tips when APP_VERSION already includes the fix."""
    out_fa: list[str] = []
    out_en: list[str] = []
    en_src = causes_en or causes_fa or []
    for i, fa in enumerate(causes_fa or []):
        en = en_src[i] if i < len(en_src) else fa
        if _cause_mentions_obsolete_update(fa) or _cause_mentions_obsolete_update(en):
            continue
        out_fa.append(fa)
        out_en.append(en)
    return out_fa, out_en


class _ErrSig:
    """Technical signals extracted from a restore/convert error payload."""

    __slots__ = (
        "raw",
        "low",
        "mysql_user",
        "mysql_host",
        "pg_role",
        "auth",
        "sasl",
        "fk_constraint",
        "fk_child",
        "fk_parent",
        "fk_key",
        "missing_path",
        "ssl_path",
        "nats_url",
        "nats_localhost",
        "nats",
        "disk_full",
        "docker_daemon",
        "docker_pull",
        "compose",
        "alembic_ssl_false",
        "alembic_timeout_str",
        "alembic_sqlite_url",
        "alembic_revision",
        "alembic",
        "ts_schema_name",
        "ts_catalog_mismatch",
        "ts_restoring",
        "ts_version",
        "conn_host",
        "conn_refused",
        "pgbouncer",
        "oom",
        "datetime_val",
        "dict_param",
        "telegram",
        "node_control",
        "port_map",
        "error_code",
        "sqlite_url",
        "relation_missing",
        "permission_denied",
        "duplicate_key",
        "schema_exists",
        "enospc_context",
        "snippet",
    )

    def __init__(self) -> None:
        for name in self.__slots__:
            setattr(self, name, None if name not in (
                "auth", "sasl", "nats_localhost", "nats", "disk_full",
                "docker_daemon", "docker_pull", "compose", "alembic_ssl_false",
                "alembic_timeout_str", "alembic_sqlite_url", "alembic",
                "ts_schema_name", "ts_catalog_mismatch", "ts_restoring",
                "conn_refused", "pgbouncer", "oom", "dict_param", "telegram",
                "node_control", "sqlite_url", "permission_denied", "duplicate_key",
            ) else False)
        self.raw = ""
        self.low = ""
        self.snippet = ""


def _scan_restore_error_signals(raw: str) -> _ErrSig:
    """Parse concrete technical facts from the error text (most-specific wins later)."""
    s = _ErrSig()
    s.raw = raw or ""
    s.low = s.raw.lower()
    low = s.low

    m = re.search(r"access denied for user ['\"]([^'\"]+)['\"]@['\"]([^'\"]+)['\"]", low)
    if m:
        s.mysql_user, s.mysql_host = m.group(1), m.group(2)
    m = re.search(
        r"password authentication failed for user ['\"]([^'\"]+)['\"]",
        low,
    )
    if m:
        s.pg_role = m.group(1)
    s.sasl = "sasl" in low or "scram" in low
    s.auth = bool(
        s.mysql_user
        or s.pg_role
        or is_auth_failure_text(s.raw)
        or ("password" in low and "auth" in low)
        or "authentication failed" in low
        or "access denied" in low
        or ("role" in low and "does not exist" in low)
    )

    m = re.search(
        r'violates foreign key constraint ["\']([^"\']+)["\']',
        s.raw,
        re.I,
    )
    if m:
        s.fk_constraint = m.group(1)
    m = re.search(
        r'(?:insert or update on table|on table)\s+["\']([^"\']+)["\']',
        s.raw,
        re.I,
    )
    if m:
        s.fk_child = m.group(1)
    m = re.search(
        r'is not present in table\s+["\']([^"\']+)["\']',
        s.raw,
        re.I,
    )
    if m:
        s.fk_parent = m.group(1)
    m = re.search(
        r'Key\s*\(([^)]+)\)\s*=\s*\(([^)]+)\)',
        s.raw,
        re.I,
    )
    if m:
        s.fk_key = f"{m.group(1)}={m.group(2)}"
    # MySQL 1452: FOREIGN KEY (`user_id`) REFERENCES `users`
    m = re.search(
        r"FOREIGN KEY\s*\(`?([^`)]+)`?\)\s*REFERENCES\s*`?([^`\s(]+)`?",
        s.raw,
        re.I,
    )
    if m and not s.fk_parent:
        s.fk_key = s.fk_key or m.group(1)
        s.fk_parent = m.group(2)

    m = re.search(
        r"(?:no such file or directory|not found|missing file)[:\s]+['\"]?([/\w.\-]+)",
        s.raw,
        re.I,
    )
    if m:
        s.missing_path = m.group(1)
    m = re.search(
        r"(?:ssl(?:\s+certificate)?(?:\s+file)?|uvicorn_ssl_[a-z_]+)\s*[=:]?\s*['\"]?([/\w.\-]+\.pem)",
        s.raw,
        re.I,
    )
    if m:
        s.ssl_path = m.group(1)
    elif any(x in low for x in ("/certs/", "fullchain", "key.pem", "uvicorn_ssl")):
        m = re.search(r"([/\w.\-]*(?:certs|fullchain|privkey|key)[/\w.\-]*\.pem)", s.raw, re.I)
        if m:
            s.ssl_path = m.group(1)
    # Treat cert/key mismatch as an SSL signal even without a concrete path.
    if (
        not s.ssl_path
        and any(
            x in low
            for x in (
                "key_values_mismatch",
                "key values mismatch",
                "validate_cert_and_key",
                "load_cert_chain",
            )
        )
    ):
        s.ssl_path = "UVICORN_SSL_CERTFILE/KEYFILE"

    m = re.search(r"nats://[^\s,'\"]+", low)
    if m:
        s.nats_url = m.group(0)
        s.nats_localhost = "localhost" in s.nats_url or "127.0.0.1" in s.nats_url
    s.nats = bool(
        s.nats_url
        or "nats is required" in low
        or ("nats" in low and ("worker" in low or "multi-worker" in low or "uvicorn_workers" in low))
        or "jetstream" in low
    )

    s.disk_full = any(x in low for x in ("no space left", "enospc", "errno 28"))
    if s.disk_full:
        if "pull" in low or "image" in low:
            s.enospc_context = "image_pull"
        elif "compose" in low or ".yml" in low:
            s.enospc_context = "compose_write"
        else:
            s.enospc_context = "disk"

    s.docker_daemon = any(
        x in low
        for x in (
            "cannot connect to the docker daemon",
            "docker daemon",
            "is the docker daemon running",
            "permission denied while trying to connect to the docker",
        )
    )
    s.docker_pull = any(
        x in low for x in ("pull access denied", "could not be pulled", "manifest unknown", "not found: manifest")
    )
    s.compose = "compose" in low or "docker-compose" in low

    s.alembic_ssl_false = "ssl=false" in low or "sslmode=false" in low or (
        "clientconfigurationerror" in low and "ssl" in low
    )
    s.alembic_timeout_str = (
        ("unsupported operand" in low and "float" in low and "str" in low)
        or ("typeerror" in low and "timeout" in low)
        or "timeout=" in low and "str" in low
    )
    s.alembic_sqlite_url = any(
        x in low
        for x in ("sqlite+aiosqlite", "invalid sqlite url", "intermediate sqlite")
    )
    m = re.search(r"\b([0-9a-f]{12})\b", low)
    if m and ("alembic" in low or "revision" in low or "e422" in low):
        s.alembic_revision = m.group(1)
    if "e422f859847f" in low or "refactor sub updated" in low:
        s.alembic_revision = s.alembic_revision or "e422f859847f"
    s.alembic = bool(
        s.alembic_ssl_false
        or s.alembic_timeout_str
        or s.alembic_sqlite_url
        or s.alembic_revision
        or "alembic" in low
        or "upgrade head" in low
    )

    s.ts_schema_name = "schema_name" in low and "chunk" in low
    # Only the real post_restore error line — not any log line mentioning the phrase.
    s.ts_catalog_mismatch = bool(
        re.search(r"catalog version mismatch[^\n]{0,20}expected", low)
    )
    s.ts_restoring = any(
        x in low for x in ("restoring=on", "timescaledb_post_restore", "timescaledb.restoring")
    )
    m = re.search(r"timescale(?:db)?[^0-9]{0,20}(\d+\.\d+(?:\.\d+)?)", low)
    if m:
        s.ts_version = m.group(1)

    m = re.search(
        r"connection refused[^.\n]{0,40}?(?:to\s+)?([a-z0-9_.\-]+(?::\d+)?)",
        low,
    )
    if m:
        s.conn_host = m.group(1)
    s.conn_refused = "connection refused" in low or "could not connect" in low
    s.pgbouncer = "pgbouncer" in low
    s.oom = "oom" in low or "killed" in low and ("memory" in low or "oom" in low)
    m = re.search(r"incorrect datetime value:\s*['\"]([^'\"]+)['\"]", low)
    if m:
        s.datetime_val = m.group(1)
    s.dict_param = "dict can not be used as parameter" in low or "dict cannot be used as parameter" in low
    s.telegram = any(
        x in low for x in ("telegramconflicterror", "telegramconflict", "getupdates", "only one bot instance")
    )
    s.node_control = "controlled by another client" in low
    m = re.search(r"(\d{2,5}):(\d{2,5})", low)
    if m and ("port" in low or "uvicorn" in low or "publish" in low or "listening" in low):
        s.port_map = f"{m.group(1)}:{m.group(2)}"
    m = re.search(r"\b(10\d{2}|12\d{2}|14\d{2}|28\d{2})\b", low)
    if m:
        s.error_code = m.group(1)
    s.sqlite_url = "sqlite:/" in low or "sqlite:///" in low
    m = re.search(r'relation ["\']([^"\']+)["\'] does not exist', s.raw, re.I)
    if m:
        s.relation_missing = m.group(1)
    s.permission_denied = "permission denied" in low and not s.docker_daemon
    from app.services.pasarguard_ops import _is_duplicate_schema_error

    s.schema_exists = _is_duplicate_schema_error(raw)
    s.duplicate_key = not s.schema_exists and (
        "duplicate key" in low or "unique constraint" in low or "1062" in low
    )

    # Short high-signal line for fallback cause text
    for line in s.raw.splitlines():
        t = line.strip()
        if not t or len(t) < 12:
            continue
        tl = t.lower()
        if any(
            x in tl
            for x in (
                "error", "exception", "failed", "denied", "refused", "traceback",
                "violates", "does not exist", "no space", "killed",
            )
        ):
            s.snippet = t[:220]
            break
    if not s.snippet:
        s.snippet = (s.raw.strip().splitlines() or [""])[0][:220]
    return s


def _cause_pair_list() -> tuple[list[str], list[str], Callable[[str, str], None]]:
    fa: list[str] = []
    en: list[str] = []

    def add(fa_s: str, en_s: str) -> None:
        if fa_s and fa_s not in fa:
            fa.append(fa_s)
            en.append(en_s)

    return fa, en, add


def _auth_causes_from_log(
    sig: _ErrSig,
    backup_db: str | None,
    target_db: str | None,
) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    bak = (backup_db or "").lower()
    tgt = (target_db or "").lower()
    mysqlish = bool(sig.mysql_user) or tgt in ("mysql", "mariadb") or (
        "mysql" in sig.low or "mariadb" in sig.low
    ) and tgt not in ("postgresql", "timescaledb")

    if mysqlish:
        if sig.mysql_user:
            add(
                f"لاگ: Access denied برای کاربر `{sig.mysql_user}`"
                + (f"@{sig.mysql_host}" if sig.mysql_host else "")
                + " — رمز/نقش نصب با کانتینر MySQL یکی نیست.",
                f"Log: Access denied for `{sig.mysql_user}`"
                + (f"@{sig.mysql_host}" if sig.mysql_host else "")
                + " — install password/role does not match the MySQL container.",
            )
        if bak == "sqlite":
            add(
                "بکاپ sqlite رمز ندارد — فقط MYSQL_ROOT_PASSWORD / DB_PASSWORD نصب معتبر است.",
                "SQLite backup has no DB password — only install MYSQL_ROOT_PASSWORD / DB_PASSWORD applies.",
            )
        elif bak in ("mysql", "mariadb"):
            add(
                "رمز نصب با volume کانتینر یکی نبود — pre-heal / skip-grant را دوباره بزنید.",
                "Install password did not match container volume — retry pre-heal / skip-grant.",
            )
        else:
            add(
                "برای ورود به MySQL/MariaDB فقط رمز نصب مقصد استفاده می‌شود (نه رمز بکاپ مبدأ).",
                "MySQL/MariaDB target uses the install password only (not the source backup secret).",
            )
        add(
            "MYSQL_ROOT_PASSWORD / DB_PASSWORD را در .env با کانتینر زنده هم‌تراز کنید.",
            "Align MYSQL_ROOT_PASSWORD / DB_PASSWORD in .env with the live container.",
        )
        return fa, en

    if sig.pg_role:
        add(
            f"لاگ: password authentication failed برای نقش `{sig.pg_role}` "
            "— POSTGRES_PASSWORD / SQLALCHEMY_DATABASE_URL با نقش زنده یکی نیست.",
            f"Log: password authentication failed for role `{sig.pg_role}` "
            "— POSTGRES_PASSWORD / SQLALCHEMY_DATABASE_URL does not match the live role.",
        )
    elif sig.sasl:
        add(
            "لاگ احراز هویت Postgres/Timescale: رمز یا روش auth با کانتینر هم‌خوان نیست.",
            "Postgres/Timescale auth log: password or auth method mismatches the container.",
        )
    if bak == "sqlite":
        add(
            "بکاپ sqlite رمز ندارد — ویزارد باید رمز نصب Timescale/Postgres را روی کانتینر heal کند.",
            "SQLite backup has no password — wizard must heal install Timescale/Postgres roles on the container.",
        )
    else:
        add(
            "POSTGRES_PASSWORD نصب/بکاپ با نقش‌های زنده یکی نیست.",
            "Install/backup POSTGRES_PASSWORD does not match live roles.",
        )
    if sig.pgbouncer or "pgbouncer" in sig.low:
        add(
            "PgBouncer احتمالاً کش auth قدیمی دارد — بعد از heal باید recreate شود.",
            "PgBouncer likely has a stale auth cache — recreate it after role heal.",
        )
    elif tgt in ("postgresql", "timescaledb") or bak in ("postgresql", "timescaledb"):
        add(
            "اگر PgBouncer روشن است، بعد از هم‌تراز کردن نقش آن را recreate کنید.",
            "If PgBouncer is enabled, recreate it after aligning roles.",
        )
    return fa, en


def _fk_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    child = sig.fk_child or "جدول فرزند"
    parent = sig.fk_parent or "جدول والد"
    key = sig.fk_key or "کلید خارجی"
    constraint = sig.fk_constraint
    if constraint:
        add(
            f"لاگ FK: `{constraint}` — ردیف یتیم در `{child}` "
            f"({key}) که در `{parent}` نیست.",
            f"FK log: `{constraint}` — orphan row in `{child}` "
            f"({key}) missing from `{parent}`.",
        )
    else:
        add(
            f"دامپ ردیف یتیم دارد: `{child}` به `{parent}` ارجاع می‌دهد ({key}).",
            f"Dump has orphan rows: `{child}` references `{parent}` ({key}).",
        )
    add(
        "ویزارد هنگام ریستور ردیف‌های یتیم را حذف می‌کند — دوباره ریستور کنید.",
        "Wizard deletes orphan rows during restore — retry restore.",
    )
    add(
        "دادهٔ اصلی کاربران/نودها دست‌نخورده می‌ماند؛ فقط یادآورها/لاگ‌های یتیم پاک می‌شوند.",
        "Core users/nodes stay intact; only orphan reminders/logs are removed.",
    )
    return fa, en


def _disk_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    ctx = sig.enospc_context or "disk"
    if ctx == "image_pull":
        add(
            "لاگ ENOSPC هنگام pull ایمیج — چند گیگابایت فضای آزاد لازم است.",
            "ENOSPC during image pull — several GB free disk are required.",
        )
    elif ctx == "compose_write":
        add(
            "لاگ ENOSPC هنگام نوشتن docker-compose — فایل ممکن است خالی/خراب شده باشد.",
            "ENOSPC while writing docker-compose — the file may be empty/corrupt.",
        )
        add(
            "از `.yml.pgclockmg.bak` برگردانید، دیسک را آزاد کنید، دوباره ریستور کنید.",
            "Restore from `.yml.pgclockmg.bak`, free disk, then retry restore.",
        )
        return fa, en
    else:
        add(
            "لاگ: no space left on device — دیسک سرور پر است.",
            "Log: no space left on device — server disk is full.",
        )
    add(
        "دیسک را آزاد کنید (`docker image prune` / لاگ‌ها) و دوباره ریستور کنید.",
        "Free disk (`docker image prune` / logs) and retry restore.",
    )
    return fa, en


def _ssl_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    if "key_values_mismatch" in sig.low or "key values mismatch" in sig.low:
        add(
            "لاگ: KEY_VALUES_MISMATCH — فایل cert و key جفت هم نیستند.",
            "Log: KEY_VALUES_MISMATCH — cert and key files are not a matching pair.",
        )
    elif sig.ssl_path and sig.ssl_path != "UVICORN_SSL_CERTFILE/KEYFILE":
        add(
            f"لاگ: فایل SSL `{sig.ssl_path}` پیدا نشد — مسیر .env با دیسک یکی نیست.",
            f"Log: SSL file `{sig.ssl_path}` missing — .env path does not match disk.",
        )
    else:
        add(
            "گواهی SSL بکاپ به `/var/lib/pasarguard/certs` منتقل یا در .env مپ نشده.",
            "Backup SSL certs were not restored/mapped under `/var/lib/pasarguard/certs`.",
        )
    add(
        "پوشه `certs` باید داخل زیپ بکاپ باشد (نه فقط مسیر در .env).",
        "The backup zip must include the `certs` folder (not only paths in .env).",
    )
    add(
        "اگر بکاپ بدون certs است: دوباره با certs بکاپ بگیرید یا پنل را بدون SSL نصب کنید.",
        "If the backup has no certs: re-backup with certs or install the panel without SSL.",
    )
    return fa, en


def _nats_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    if sig.nats_localhost and sig.nats_url:
        add(
            f"لاگ: `{sig.nats_url}` از داخل کانتینر کار نمی‌کند — باید `nats://nats:4222` باشد.",
            f"Log: `{sig.nats_url}` will not work in-container — use `nats://nats:4222`.",
        )
    elif sig.nats_url:
        add(
            f"لاگ NATS: اتصال به `{sig.nats_url}` شکست خورد — سرویس nats را چک کنید.",
            f"NATS log: connect to `{sig.nats_url}` failed — check the nats service.",
        )
    elif sig.conn_refused and sig.conn_host and "nats" in (sig.conn_host or ""):
        add(
            f"لاگ: connection refused به `{sig.conn_host}` — سرویس nats بالا نیست.",
            f"Log: connection refused to `{sig.conn_host}` — nats service is down.",
        )
    add(
        "با `UVICORN_WORKERS>1` باید `NATS_ENABLED=1` و سرویس `nats` در compose باشد.",
        "With `UVICORN_WORKERS>1` you need `NATS_ENABLED=1` and a `nats` compose service.",
    )
    add(
        "NATS را قبل از پنل بالا بیاورید؛ اگر باز خطا بود `node-worker` / `scheduler` را هم چک کنید.",
        "Start NATS before the panel; also check `node-worker` / `scheduler` if it still fails.",
    )
    return fa, en


def _alembic_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    if sig.alembic_sqlite_url:
        add(
            "لاگ Phase1: URL اسکیوالایت میانی نامعتبر است — نباید host/port پستگرس بگیرد.",
            "Phase1 log: intermediate SQLite URL is invalid — must not get Postgres host/port.",
        )
        if _app_version_before("4.6.21"):
            add(
                "اول PGClockMG را به v4.6.21+ آپدیت کنید (URL اسکیوالایت دیگر خراب نمی‌شود).",
                "Update PGClockMG to v4.6.21+ (SQLite URL is no longer corrupted).",
            )
        add(
            "Compose warning (مثل PGADMIN_EMAIL) نباید به‌عنوان container id استفاده شود.",
            "Compose warnings (e.g. PGADMIN_EMAIL) must not be treated as container ids.",
        )
        return fa, en
    if sig.alembic_timeout_str:
        add(
            "لاگ: `timeout=` به‌صورت رشته در SQLAlchemy URL — asyncpg فقط float می‌پذیرد.",
            "Log: string `timeout=` in SQLAlchemy URL — asyncpg accepts float only.",
        )
        if _app_version_before("4.6.25"):
            add(
                "اول PGClockMG را به v4.6.25+ آپدیت کنید (timeout= از URL آلِمبیک حذف شد).",
                "Update PGClockMG to v4.6.25+ (timeout= removed from alembic URL).",
            )
        return fa, en
    if sig.alembic_ssl_false:
        add(
            "لاگ: `ssl=false` / ClientConfigurationError — برای asyncpg باید `ssl=disable` باشد.",
            "Log: `ssl=false` / ClientConfigurationError — asyncpg needs `ssl=disable`.",
        )
        if _app_version_before("4.6.22"):
            add(
                "اول PGClockMG را به v4.6.22+ آپدیت کنید (ssl=false دیگر پاس داده نمی‌شود).",
                "Update PGClockMG to v4.6.22+ (ssl=false is no longer passed through).",
            )
        add("اگر باز fail شد، لاگ auth/HBA را ببینید.", "If it still fails, check auth/HBA logs.")
        return fa, en
    if sig.alembic_revision and (
        sig.alembic_revision.startswith("e422") or "stuck" in sig.low or "maximum wait" in sig.low
    ):
        add(
            f"لاگ: alembic روی revision `{sig.alembic_revision}` (مثلاً refactor sub_updated_at) hang شده.",
            f"Log: alembic hung on revision `{sig.alembic_revision}` (e.g. refactor sub_updated_at).",
        )
        if _app_version_before("4.6.29"):
            add(
                "اول PGClockMG را به v4.6.29+ آپدیت کنید — e422 با bulk SQL خودکار heal می‌شود.",
                "Update PGClockMG to v4.6.29+ — e422 is auto-healed with bulk SQL.",
            )
        add(
            "همین مهاجرت/ریستور را دوباره بزنید — heal دوباره تلاش می‌کند.",
            "Retry the same migrate/restore — heal will re-attempt.",
        )
        return fa, en
    if sig.auth:
        af, ae = _auth_causes_from_log(sig, None, None)
        fa.extend(af)
        en.extend(ae)
        return fa, en
    if sig.relation_missing:
        add(
            f"لاگ alembic: relation `{sig.relation_missing}` وجود ندارد — اسکیما ناقص یا ترتیب migration غلط است.",
            f"Alembic log: relation `{sig.relation_missing}` does not exist — incomplete schema or bad migration order.",
        )
    if sig.schema_exists:
        add(
            "لاگ: جدول یا ستونی که آپدیت می‌خواهد بسازد از قبل وجود دارد — نسخهٔ پنل بکاپ با پنل این سرور فرق دارد.",
            "Log: a table or column the upgrade wants to create is already there — "
            "the backup comes from another panel version than this server.",
        )
        add(
            "PasarGuard هر دو سرور را به یک نسخه آپدیت کنید، از سرور قدیمی بکاپ تازه بگیرید و دوباره ریستور کنید.",
            "Update PasarGuard on both servers to the same version, take a fresh backup of the old one and restore it.",
        )
        return fa, en
    if sig.duplicate_key:
        add(
            "لاگ: duplicate key / unique constraint هنگام alembic — اسکیما یا دادهٔ قبلی تداخل دارد.",
            "Log: duplicate key / unique constraint during alembic — prior schema/data conflicts.",
        )
    if sig.permission_denied:
        add(
            "لاگ: permission denied در alembic — نقش DB برای DDL کافی نیست.",
            "Log: permission denied in alembic — DB role lacks DDL privileges.",
        )
    add(
        "لاگ را برای خطای اسکیما/auth ببینید — نه فقط وسط Traceback.",
        "Inspect schema/auth errors in the log — not only mid-Traceback noise.",
    )
    if _app_version_before("4.6.26"):
        add(
            "اول PGClockMG را به v4.6.26+ آپدیت کنید "
            "(ریستور بزرگ: skip-at-head / timeout بلند / بدون rotate وسط DDL).",
            "Update PGClockMG to v4.6.26+ "
            "(large restores: skip-at-head / longer timeout / no rotate mid-DDL).",
        )
    else:
        add(
            "روی بکاپ پر از داده: skip-at-head / timeout بلند / بدون rotate وسط DDL لازم است.",
            "Large restores need skip-at-head / longer timeout / no rotate mid-DDL.",
        )
    return fa, en


def _docker_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    if sig.docker_daemon:
        add(
            "لاگ: Docker daemon در دسترس نیست — `systemctl status docker` / دسترسی کاربر را چک کنید.",
            "Log: Docker daemon unavailable — check `systemctl status docker` / user permissions.",
        )
    if sig.docker_pull:
        add(
            "لاگ: pull ایمیج شکست خورد — شبکه، registry، یا نام تگ را چک کنید.",
            "Log: image pull failed — check network, registry, or tag name.",
        )
    if sig.disk_full:
        df, de = _disk_causes_from_log(sig)
        fa.extend(df)
        en.extend(de)
        return fa, en
    if sig.compose and "empty compose" in sig.low:
        add(
            "فایل docker-compose.yml خالی/خراب است — از `.yml.pgclockmg.bak` برگردانید.",
            "docker-compose.yml is empty/corrupt — restore from `.yml.pgclockmg.bak`.",
        )
    if not fa:
        add(
            "مشکل Docker/compose هنگام ریستور — سرویس Docker و کانتینر دیتابیس را چک کنید.",
            "Docker/compose problem during restore — check Docker service and DB container.",
        )
    if sig.snippet and sig.snippet.lower() not in " ".join(fa).lower():
        add(f"پیام لاگ: {sig.snippet}", f"Log line: {sig.snippet}")
    return fa, en


def _missing_file_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    fa, en, add = _cause_pair_list()
    if sig.ssl_path or (sig.missing_path and ("cert" in (sig.missing_path or "") or ".pem" in (sig.missing_path or ""))):
        return _ssl_causes_from_log(sig)
    if sig.missing_path:
        add(
            f"لاگ: فایل `{sig.missing_path}` پیدا نشد.",
            f"Log: file `{sig.missing_path}` was not found.",
        )
        if "db_backup" in sig.missing_path or sig.missing_path.endswith(".sql"):
            add(
                "دامپ SQL داخل بکاپ نیست یا مسیر extract اشتباه است.",
                "SQL dump is missing from the backup or extract path is wrong.",
            )
        elif "sqlite" in sig.missing_path or sig.missing_path.endswith(".db"):
            add(
                "فایل SQLite منبع در بکاپ/مسیر کار پیدا نشد.",
                "Source SQLite file was not found in the backup/work path.",
            )
    else:
        add("بکاپ ناقص است یا مسیر دامپ خراب است.", "Backup is incomplete or dump path is corrupt.")
    add(
        "مسیر `/var/lib/pasarguard` و محتوای zip بکاپ را بررسی کنید.",
        "Inspect `/var/lib/pasarguard` and the backup zip contents.",
    )
    return fa, en


def _panel_boot_failure_causes(raw: str, low: str | None = None) -> tuple[list[str], list[str]]:
    """Most-likely-first causes from technical signals in the panel boot error log."""
    sig = _scan_restore_error_signals(raw)
    fa, en, add = _cause_pair_list()

    if sig.telegram and not (sig.auth or sig.ssl_path or sig.nats or sig.conn_refused):
        # Handled by dedicated branch usually; keep diagnostic here too.
        add(
            "لاگ فقط TelegramConflict/getUpdates است — معمولاً نویز است، نه کرش پنل.",
            "Log is only TelegramConflict/getUpdates — usually noise, not a panel crash.",
        )
    if sig.node_control and not (sig.auth or sig.ssl_path or sig.nats):
        add(
            "لاگ فقط node controlled-by-another-client است — معمولاً نویز session نود است.",
            "Log is only node controlled-by-another-client — usually node-session noise.",
        )

    if sig.auth:
        af, ae = _auth_causes_from_log(sig, None, None)
        for a, b in zip(af, ae):
            add(a, b)
    if sig.sqlite_url:
        add(
            "لاگ هنوز `sqlite:/` دارد — SQLALCHEMY_DATABASE_URL بعد از ریستور به موتور مقصد عوض نشده.",
            "Log still shows `sqlite:/` — SQLALCHEMY_DATABASE_URL was not switched to the target engine.",
        )
    if sig.conn_refused or (sig.conn_host and not sig.nats):
        host = sig.conn_host or "db-host"
        add(
            f"لاگ: اتصال به `{host}` رد شد — هاست/پورت سرویس دیتابیس در compose/.env غلط است.",
            f"Log: connection to `{host}` refused — DB host/port in compose/.env is wrong.",
        )
    if sig.ssl_path or (
        any(x in sig.low for x in ("ssl", "certificate", "uvicorn_ssl"))
        and any(x in sig.low for x in ("not exist", "no such file", "error", "failed"))
    ):
        sf, se = _ssl_causes_from_log(sig)
        # Only the most specific SSL bullets for boot context
        for a, b in list(zip(sf, se))[:2]:
            add(a, b)
    if sig.nats:
        nf, ne = _nats_causes_from_log(sig)
        for a, b in list(zip(nf, ne))[:2]:
            add(a, b)
    if sig.oom:
        add(
            "لاگ OOM/killed — حافظهٔ سرور/کانتینر هنگام boot کافی نبود.",
            "OOM/killed in log — host/container memory was insufficient during boot.",
        )
    if sig.pgbouncer and not sig.auth:
        add(
            "لاگ PgBouncer: کش/کانفیگ auth ممکن است با نقش‌های جدید هم‌خوان نباشد.",
            "PgBouncer log: auth cache/config may not match the new roles.",
        )

    has_signal = bool(fa)
    if not has_signal:
        add(
            "رایج‌ترین علت از روی تجربهٔ ریستور: SQLALCHEMY_DATABASE_URL یا رمز DB با کانتینر یکی نیست.",
            "Most common post-restore cause: SQLALCHEMY_DATABASE_URL or DB password mismatches the container.",
        )
        if "traceback" in sig.low or "application startup failed" in sig.low:
            add(
                "Traceback در لاگ هست — اول خطای ValueError/asyncpg/SSL را پیدا کنید (نه اسپم Telegram/node).",
                "Traceback present — find the ValueError/asyncpg/SSL line first (not Telegram/node spam).",
            )
        add(
            "مسیرهای UVICORN_SSL_* را با فایل‌های واقعی زیر /var/lib/pasarguard/certs چک کنید.",
            "Check UVICORN_SSL_* paths against real files under /var/lib/pasarguard/certs.",
        )
        add(
            "اگر UVICORN_WORKERS>1 است: NATS_ENABLED=1 و سرویس nats باید بالا باشد.",
            "If UVICORN_WORKERS>1: NATS_ENABLED=1 and the nats service must be up.",
        )
    # Do not push a raw English traceback above the ranked diagnosis.
    # Auth/SSL/NATS bullets already quote the relevant log facts.

    add(
        "لاگ واقعی کرش: "
        "docker compose -f /opt/pasarguard/docker-compose.yml logs pasarguard --tail 120",
        "Real crash log: "
        "docker compose -f /opt/pasarguard/docker-compose.yml logs pasarguard --tail 120",
    )
    if sig.port_map and _app_version_before("4.6.28"):
        add(
            f"map پورت `{sig.port_map}`: به v4.6.28+ آپدیت کنید (probe پورت publish‌شده).",
            f"Port map `{sig.port_map}`: update to v4.6.28+ (probe published ports).",
        )
    elif _app_version_before("4.6.28"):
        add(
            "گیر ۹۷٪ روی port 8000: به v4.6.28+ آپدیت کنید (probe پورت publish‌شده / داخل کانتینر).",
            "Stuck at 97% on port 8000: update to v4.6.28+ (probe published / in-container ports).",
        )
    if (sig.telegram or sig.node_control) and _app_version_before("4.6.27"):
        add(
            "اگر فقط نویز Telegram/node می‌بینید، به v4.6.27+ آپدیت کنید.",
            "If you only see Telegram/node noise, update to v4.6.27+.",
        )
    return fa, en


def _generic_causes_from_log(sig: _ErrSig) -> tuple[list[str], list[str]]:
    """Last-resort: still derive ordered causes from whatever signals exist."""
    fa, en, add = _cause_pair_list()
    if sig.auth:
        return _auth_causes_from_log(sig, None, None)
    if sig.fk_constraint or sig.fk_child or sig.fk_parent:
        return _fk_causes_from_log(sig)
    if sig.disk_full:
        return _disk_causes_from_log(sig)
    if sig.nats:
        return _nats_causes_from_log(sig)
    if sig.alembic:
        return _alembic_causes_from_log(sig)
    if sig.ssl_path or ("certificate" in sig.low and "not" in sig.low):
        return _ssl_causes_from_log(sig)
    if sig.docker_daemon or sig.docker_pull:
        return _docker_causes_from_log(sig)
    if sig.missing_path:
        return _missing_file_causes_from_log(sig)
    if sig.dict_param:
        add(
            "لاگ: dict به‌عنوان پارامتر SQL — ستون‌های JSON باید به string تبدیل شوند.",
            "Log: dict used as SQL parameter — JSON columns must be serialized to strings.",
        )
    if sig.datetime_val:
        add(
            f"لاگ datetime: `{sig.datetime_val}` با DATETIME مای‌اسکیوال سازگار نیست (timezone را حذف کنید).",
            f"Datetime log: `{sig.datetime_val}` is incompatible with MySQL DATETIME (strip timezone).",
        )
    if sig.ts_restoring or sig.ts_catalog_mismatch or sig.ts_schema_name:
        add(
            "لاگ Timescale: کاتالوگ/حالت restoring با ایمیج هم‌خوان نیست — ویزارد خودکار ایمیج را هم‌تراز می‌کند؛ اگر نشد، لاگ هم‌ترازسازی (دیسک/pull) را ببینید.",
            "Timescale log: catalog/restoring mode mismatches the image — the wizard auto-aligns the image; if it still failed, check the align log (disk / pull).",
        )
    if sig.snippet:
        add(f"نشانهٔ فنی لاگ: {sig.snippet}", f"Technical log signal: {sig.snippet}")
    if not fa:
        add("جزئیات فنی در لاگ آمده است.", "Technical details are in the log.")
        if sig.raw:
            add(f"پیام: {sig.raw[:240]}", f"Message: {sig.raw[:240]}")
    return fa, en


def build_transfer_summary(counts: dict | None) -> list[dict]:
    """Ordered primary-table counts for the success UI (zeros omitted).

    Only the headline tables (users/admins/nodes/hosts/inbounds/groups/…) are
    shown. Association / usage / leftover tables inflate the grid and confuse
    labels (e.g. exclude_inbounds_association looking like “inbounds”).
    """
    if not isinstance(counts, dict):
        return []
    out: list[dict] = []
    for table in TRANSFER_SUMMARY_TABLES:
        n = counts.get(table)
        if isinstance(n, int) and n > 0:
            out.append({"table": table, "count": n})
    return out


def soft_db_family(a: str | None, b: str | None) -> bool:
    """True when engines are interchangeable for *native* restore (no convert).

    - mysql ↔ mariadb: same wire protocol / dump style
    - postgresql ↔ timescaledb: native restore; Timescale DDL stripped when
      landing on plain PostgreSQL (see strip_for_plain_pg in _restore_postgres)
    """
    if not a or not b:
        return False
    if a == b:
        return True
    if {a, b} <= {"mysql", "mariadb"}:
        return True
    if {a, b} <= {"postgresql", "timescaledb"}:
        return True
    return False


def should_sync_alembic_before_panel_boot(needs_convert: bool) -> bool:
    """Same-engine / soft-family restores must sync alembic while panel is down.

    Convert path already landed schema at head; starting the panel first and then
    running one-shot alembic caused dual migrate on Timescale/PG (panel dies after
    Context, wizard hangs at ~90%).
    """
    return not bool(needs_convert)


def extract_psql_errors(text: str, limit: int = 12) -> str:
    """Pull ERROR/FATAL lines out of noisy psql dump output for user-facing messages."""
    if not text:
        return ""
    lines = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if re.match(r"^(ERROR|FATAL|PANIC):", s, re.I):
            lines.append(s)
        elif lines and re.match(r"^(DETAIL|HINT|CONTEXT):", s, re.I):
            lines.append(s)
    if not lines:
        return (text or "")[-1200:]
    return "\n".join(lines[:limit])


def psql_output_has_sql_error(text: str) -> bool:
    """True when psql stdout contains a real SQL ERROR/FATAL (not just noise).

    Critical for ``ON_ERROR_STOP=0`` retries: psql may exit 0 while the
    transaction aborted and zero rows were committed.
    """
    for ln in (text or "").splitlines():
        if re.match(r"^(ERROR|FATAL|PANIC):", ln.strip(), re.I):
            return True
    return False


# CREATE EXTENSION timescaledb inserts seed rows (install_timestamp, default
# bgw jobs, …). Logical dumps COPY the same PKs and abort with metadata_pkey /
# bgw_job_pkey on builds without the newer upsert trigger. Clear those seeds
# before dump import so COPY can reload catalog data from the backup.
TIMESCALEDB_CATALOG_SEED_CLEAR_SQL = """\
-- PGClockMG: clear extension-seeded Timescale catalog rows before dump COPY
DO $pgclockmg_ts_catalog$
DECLARE
  r regclass;
BEGIN
  FOR r IN
    SELECT (quote_ident(n.nspname) || '.' || quote_ident(c.relname))::regclass
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind = 'r'
      AND n.nspname LIKE '\\_timescaledb%' ESCAPE '\\'
      AND c.relname IN (
        'bgw_job_stat_history',
        'bgw_job_stat',
        'bgw_job',
        'metadata'
      )
    ORDER BY CASE c.relname
      WHEN 'bgw_job_stat_history' THEN 1
      WHEN 'bgw_job_stat' THEN 2
      WHEN 'bgw_job' THEN 3
      WHEN 'metadata' THEN 4
      ELSE 5
    END
  LOOP
    EXECUTE format('DELETE FROM %s', r);
  END LOOP;
END
$pgclockmg_ts_catalog$;
"""


def logs_indicate_timescaledb_catalog_seed_conflict(text: str) -> bool:
    """True when dump import hit extension-seeded catalog PK collisions."""
    low = (text or "").lower()
    if "metadata_pkey" in low:
        return True
    if "duplicate key" in low and "install_timestamp" in low:
        return True
    if "duplicate key" in low and "exported_uuid" in low:
        return True
    if "duplicate key" in low and re.search(r"\bcopy\s+metadata\b", low):
        return True
    if "duplicate key" in low and "bgw_job" in low:
        return True
    return False


def filter_timescaledb_extension_sql(sql: str, *, strip_all: bool = False) -> str:
    """Strip TimescaleDB extension / toolkit DDL that plain PostgreSQL cannot run.

    When restoring a Timescale backup into stock PostgreSQL, set strip_all=True to
    also drop hypertable helpers and any other timescaledb-qualified statements.

    For Timescale→Timescale restores (strip_all=False), prepend catalog seed
    clear so CREATE EXTENSION's install_timestamp does not collide with dump COPY.
    """
    body = "\n".join(
        ln for ln in sql.splitlines() if not _ts_extension_line_dropped(ln, strip_all)
    )
    if strip_all:
        return body
    return TIMESCALEDB_CATALOG_SEED_CLEAR_SQL.rstrip() + "\n" + body


def _ts_extension_line_dropped(ln: str, strip_all: bool) -> bool:
    if re.search(
        r"^\s*(DROP|CREATE)\s+EXTENSION\s+(IF\s+(EXISTS|NOT\s+EXISTS)\s+)?"
        r"timescaledb(_toolkit)?\b",
        ln,
        re.I,
    ):
        return True
    if re.search(r"^\s*COMMENT\s+ON\s+EXTENSION\s+timescaledb", ln, re.I):
        return True
    if strip_all:
        # Internal Timescale schemas / objects
        if re.search(r"_timescaledb_(catalog|internal|config|cache|functions)\b", ln, re.I):
            return True
        if re.search(
            r"timescaledb_(pre|post)_restore\s*\("
            r"|create_hypertable\s*\("
            r"|add_dimension\s*\("
            r"|set_chunk_time_interval\s*\("
            r"|compress_chunk\s*\("
            r"|decompress_chunk\s*\("
            r"|alter_job\s*\("
            r"|add_retention_policy\s*\("
            r"|remove_retention_policy\s*\("
            r"|add_compression_policy\s*\("
            r"|remove_compression_policy\s*\("
            r"|timescaledb\.",
            ln,
            re.I,
        ):
            return True
        # Storage parameters / WITH options referencing timescaledb
        if re.search(r"timescaledb\.", ln, re.I):
            return True
        if re.search(r"\btimescaledb\b", ln, re.I) and re.search(
            r"^\s*(CREATE|ALTER|DROP|SELECT|COMMENT|GRANT|REVOKE|SET)\b", ln, re.I
        ):
            return True
    return False


def iter_filtered_timescaledb_sql_lines(
    src: Path, *, strip_all: bool = False,
):
    """Yield filtered dump lines (no second on-disk twin)."""
    if not strip_all:
        yield TIMESCALEDB_CATALOG_SEED_CLEAR_SQL.rstrip() + "\n"
    with open(src, "r", encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            ln = raw.rstrip("\n").rstrip("\r")
            if _ts_extension_line_dropped(ln, strip_all):
                continue
            yield ln + "\n"


def filter_timescaledb_extension_sql_file(
    src: Path, dest: Path, *, strip_all: bool = False,
) -> Path:
    """Stream `src` into `dest`, dropping the same lines as the in-memory filter."""
    with open(dest, "w", encoding="utf-8") as out:
        for chunk in iter_filtered_timescaledb_sql_lines(src, strip_all=strip_all):
            out.write(chunk)
    return dest


def assert_disk_for_dump_work(
    dump_path: Path | None,
    *,
    twin: bool = False,
    label: str = "dump import",
) -> None:
    """Fail early when free disk cannot hold dump work (+ optional filter twin)."""
    if not dump_path or not Path(dump_path).exists():
        return
    try:
        size = Path(dump_path).stat().st_size
    except OSError:
        return
    need = size * (2 if twin else 1) + (512 * 1024 * 1024)  # +512MiB margin
    free = disk_free_bytes("/var/lib")
    if free < 0:
        free = disk_free_bytes(Path(dump_path).parent)
    if free < 0:
        return
    if free < need:
        need_mib = need // (1024 * 1024)
        free_mib = free // (1024 * 1024)
        raise RuntimeError(
            f"Not enough free disk for {label} "
            f"({free_mib} MiB free; need ≥{need_mib} MiB including "
            f"{'filter twin + ' if twin else ''}margin). Free space and retry."
        )


def filter_globals_sql(sql: str) -> str:
    """Rewrite globals.sql so it is idempotent when roles already exist.

    pg_dumpall emits plain ``CREATE ROLE`` statements that fail with
    *"already exists"* when the cluster was initialised by docker-compose before
    the restore.  We wrap each one in a DO-block that silently swallows
    ``duplicate_object`` so the restore proceeds without errors on a live cluster.

    ``CREATE DATABASE`` is deliberately left alone: PostgreSQL refuses to run it
    inside a DO-block, and globals are applied with ON_ERROR_STOP=0 while the
    manifest loop recreates each database explicitly, so a duplicate is harmless.
    """
    out: list[str] = []
    buf: list[str] = []
    in_stmt = False

    def _flush_role_create(stmt_lines: list[str]) -> None:
        raw = "\n".join(stmt_lines).rstrip(";").strip()
        # Wrap in an anonymous block that ignores duplicate_object
        out.append(
            "DO $pg_restore_idempotent$\n"
            "BEGIN\n"
            f"  {raw};\n"
            "EXCEPTION WHEN duplicate_object OR duplicate_database THEN\n"
            "  NULL;\n"
            "END\n"
            "$pg_restore_idempotent$;"
        )

    for ln in sql.splitlines():
        stripped = ln.strip()
        # Detect start of a CREATE ROLE / CREATE DATABASE statement
        if not in_stmt and re.match(r"CREATE\s+ROLE\b", stripped, re.I):
            in_stmt = True
            buf = [ln]
            if stripped.endswith(";"):
                _flush_role_create(buf)
                buf = []
                in_stmt = False
            continue
        if in_stmt:
            buf.append(ln)
            if stripped.endswith(";"):
                _flush_role_create(buf)
                buf = []
                in_stmt = False
            continue
        out.append(ln)

    # Flush any unterminated statement
    if buf:
        _flush_role_create(buf)

    return "\n".join(out)


def _sql_literal(value: str) -> str:
    return "'" + (value or "").replace("'", "''") + "'"


_PG_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$-]{0,62}$")


def safe_pg_identifier(name: str | None, *, what: str = "identifier") -> str:
    """Validate a PostgreSQL identifier that came from backup metadata."""
    cleaned = (name or "").strip().strip('"')
    if not _PG_IDENT_RE.match(cleaned):
        raise RuntimeError(f"Unsafe {what} in backup manifest: {name!r}")
    return cleaned


# TimescaleDB 2.29.0 replaced chunk.schema_name/table_name with relid.
# Restoring a pre-2.29 dump into 2.29+ fails with:
#   ERROR: column "schema_name" of relation "chunk" does not exist
TS_LAST_SCHEMA_NAME_CHUNK = "2.28.3"
TS_FIRST_RELID_CHUNK = "2.29.0"

# Catalog columns/tables that exist only from a given TimescaleDB version onward, so a
# dump listing one of them cannot be loaded into an older extension. The chunk catalog
# swap is a two-sided boundary (see catalog era above); these are one-sided floors,
# which is what makes a NEWER backup fail on an OLDER server, e.g.
#   ERROR: column "schema_change_timestamp" of relation "continuous_agg" does not exist
#   ERROR: relation "_timescaledb_catalog.chunk_column_stats" does not exist
# Both maps are read off timescale/timescaledb sql/pre_install/tables.sql per release tag.
TS_CATALOG_COLUMN_FLOORS: dict[tuple[str, str], str] = {
    ("chunk", "creation_time"): "2.13.0",
    ("compression_chunk_size", "numrows_frozen_immediately"): "2.13.0",
    ("compression_settings", "compress_relid"): "2.19.0",
    ("compression_settings", "index"): "2.22.0",
    ("continuous_agg", "schema_change_timestamp"): "2.28.0",
    ("dimension_slice", "chunk_id"): "2.28.0",
    ("chunk", "relid"): TS_FIRST_RELID_CHUNK,
}

TS_CATALOG_TABLE_FLOORS: dict[str, str] = {
    "continuous_aggs_watermark": "2.11.0",
    "compression_settings": "2.14.0",
    "chunk_column_stats": "2.16.0",
    "continuous_aggs_materialization_ranges": "2.22.0",
    "chunk_rewrite": "2.24.0",
    "bgw_job": "2.25.0",
    "continuous_aggs_jobs_refresh_ranges": "2.26.3",
    "continuous_aggs_tenant_tracking": TS_FIRST_RELID_CHUNK,
    "hypertable_cagg_settings": TS_FIRST_RELID_CHUNK,
}

# Tables owned by the timescaledb extension. A missing column on one of them is version
# skew; the same error on an application table is a real schema problem.
TS_CATALOG_RELATIONS = frozenset({
    "chunk",
    "chunk_column_stats",
    "chunk_constraint",
    "chunk_index",
    "compression_chunk_size",
    "compression_settings",
    "continuous_agg",
    "continuous_aggs_bucket_function",
    "continuous_aggs_hypertable_invalidation_log",
    "continuous_aggs_invalidation_threshold",
    "continuous_aggs_materialization_invalidation_log",
    "continuous_aggs_materialization_ranges",
    "continuous_aggs_watermark",
    "dimension",
    "dimension_slice",
    "hypertable",
    "hypertable_compression",
})

_TS_COPY_HEADER_RE = re.compile(
    r"COPY\s+(_timescaledb_catalog\.)?\"?(\w+)\"?\s*\(([^)]*)\)\s+FROM\s+stdin",
    re.I,
)
_TS_MISSING_COLUMN_RE = re.compile(
    r"column\s+\"?(\w+)\"?\s+of\s+relation\s+\"?(\w+)\"?\s+does\s+not\s+exist",
    re.I,
)
_TS_MISSING_RELATION_RE = re.compile(
    r"relation\s+\"?_timescaledb_catalog\.(\w+)\"?\s+does\s+not\s+exist",
    re.I,
)


def parse_timescale_wanted(versions: list[str] | None) -> str | None:
    """Pick a concrete TimescaleDB version like 2.28.1 from backup metadata."""
    if not versions:
        return None
    # Prefer dotted semver (ignore empty / "latest")
    scored = []
    for v in versions:
        v = (v or "").strip()
        if re.match(r"^\d+\.\d+(\.\d+)?$", v):
            scored.append(v)
    if scored:
        return max(scored, key=_ts_sort_key)
    return versions[0].strip() or None


def _ts_sort_key(ver: str) -> tuple:
    return (_ts_version_tuple(ver) or (-1, -1, -1), ver)


def sort_ts_versions(versions) -> list[str]:
    """Deduplicate and order Timescale versions numerically, not lexicographically."""
    return sorted({(v or "").strip() for v in versions if (v or "").strip()}, key=_ts_sort_key)


def _ts_version_tuple(ver: str | None) -> tuple[int, ...] | None:
    """Parse dotted Timescale version into a comparable tuple."""
    if not ver:
        return None
    m = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", (ver or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def ts_version_ge(a: str | None, b: str | None) -> bool:
    ta, tb = _ts_version_tuple(a), _ts_version_tuple(b)
    if ta is None or tb is None:
        return False
    return ta >= tb


def ts_version_lt(a: str | None, b: str | None) -> bool:
    ta, tb = _ts_version_tuple(a), _ts_version_tuple(b)
    if ta is None or tb is None:
        return False
    return ta < tb


def _max_ts_version(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    return b if ts_version_lt(a, b) else a


def detect_ts_mismatch_from_text(text: str) -> tuple[str, str] | None:
    """Parse official restore error: backup version X vs server Y."""
    if not text:
        return None
    m = re.search(
        r"backup version[:\s]+([0-9.]+).*?(?:server|target).*?version[:\s]+([0-9.]+)",
        text,
        re.I | re.S,
    )
    if m:
        return m.group(1), m.group(2)
    m2 = re.search(
        r"TimescaleDB version mismatch.*?([0-9.]+).*?([0-9.]+)",
        text,
        re.I | re.S,
    )
    if m2:
        return m2.group(1), m2.group(2)
    return None


def is_ts_catalog_mismatch_error(text: str) -> bool:
    """True when psql failed because Timescale catalog columns don't match the dump era.

    Classic case after TimescaleDB 2.29.0: dump COPY lists schema_name/table_name on
    _timescaledb_catalog.chunk, but the live extension only has relid.
    """
    if not text:
        return False
    low = text.lower()
    catalog_cols = (
        "schema_name",
        "table_name",
        "relid",
        "compressed_chunk_id",
        "compression_state",
        "compressed_hypertable_id",
    )
    if "of relation \"chunk\"" in low or "of relation 'chunk'" in low:
        if any(c in low for c in catalog_cols) and (
            "does not exist" in low or "undefined_column" in low
        ):
            return True
    if "of relation \"hypertable\"" in low or "of relation 'hypertable'" in low:
        if any(c in low for c in ("compression_state", "compressed_hypertable_id", "status")) and (
            "does not exist" in low or "undefined_column" in low
        ):
            return True
    # COPY column list / INSERT target mismatches against Timescale catalogs
    if "_timescaledb_catalog" in low and "does not exist" in low and any(
        c in low for c in catalog_cols
    ):
        return True
    # Any timescaledb-owned catalog table, which also covers the reverse skew of a
    # newer backup on an older server (continuous_agg.schema_change_timestamp, 2.28.0).
    if any(
        m.group(2).lower() in TS_CATALOG_RELATIONS
        for m in _TS_MISSING_COLUMN_RE.finditer(text)
    ):
        return True
    # A catalog table the dump has and this extension does not (chunk_column_stats…)
    if _TS_MISSING_RELATION_RE.search(text):
        return True
    return False


def detect_dump_chunk_catalog_era(sql_text: str) -> str | None:
    """Return 'schema_name' (pre-2.29) or 'relid' (2.29+) from dump COPY headers."""
    if not sql_text:
        return None
    # COPY [_timescaledb_catalog.]chunk (col, ...) FROM stdin;
    for m in re.finditer(
        r"COPY\s+(?:_timescaledb_catalog\.)?chunk\s*\(([^)]+)\)\s+FROM\s+stdin",
        sql_text,
        re.I,
    ):
        cols = {c.strip().strip('"').lower() for c in m.group(1).split(",")}
        if "schema_name" in cols or "table_name" in cols:
            return "schema_name"
        if "relid" in cols:
            return "relid"
    # Fallback: bare column mentions next to catalog.chunk in dump
    if re.search(
        r"_timescaledb_catalog\.chunk[^\n]{0,200}\bschema_name\b",
        sql_text,
        re.I,
    ):
        return "schema_name"
    if re.search(
        r"_timescaledb_catalog\.chunk[^\n]{0,200}\brelid\b",
        sql_text,
        re.I,
    ):
        return "relid"
    return None


def _ts_floor_for_copy_header(table: str, cols_blob: str, *, qualified: bool) -> str | None:
    """Version floor implied by one `COPY <catalog table> (cols…)` header.

    Table-level floors need the _timescaledb_catalog schema in the dump so generic
    names (bgw_job, dimension) can never be read off an application table.
    """
    table = (table or "").strip().strip('"').lower()
    cols = {c.strip().strip('"').lower() for c in (cols_blob or "").split(",")}
    floor: str | None = None
    if qualified:
        floor = TS_CATALOG_TABLE_FLOORS.get(table)
    for (marker_table, marker_col), version in TS_CATALOG_COLUMN_FLOORS.items():
        if marker_table == table and marker_col in cols:
            floor = _max_ts_version(floor, version)
    return floor


def detect_dump_ts_catalog_floor(sql_text: str) -> str | None:
    """Lowest TimescaleDB version whose catalog can accept this dump text."""
    if not sql_text:
        return None
    floor: str | None = None
    for m in _TS_COPY_HEADER_RE.finditer(sql_text):
        floor = _max_ts_version(
            floor,
            _ts_floor_for_copy_header(m.group(2), m.group(3), qualified=bool(m.group(1))),
        )
    return floor


def ts_floor_from_error_text(text: str) -> str | None:
    """Version floor implied by a psql missing column/relation error."""
    if not text:
        return None
    floor: str | None = None
    for m in _TS_MISSING_COLUMN_RE.finditer(text):
        floor = _max_ts_version(
            floor,
            TS_CATALOG_COLUMN_FLOORS.get((m.group(2).lower(), m.group(1).lower())),
        )
    for m in _TS_MISSING_RELATION_RE.finditer(text):
        floor = _max_ts_version(floor, TS_CATALOG_TABLE_FLOORS.get(m.group(1).lower()))
    return floor


def ts_pin_for_floor(min_ver: str, catalog_era: str | None = None) -> str:
    """Image version that satisfies a dump's floor without crossing the 2.29 boundary."""
    if ts_version_lt(min_ver, TS_FIRST_RELID_CHUNK) and catalog_era != "relid":
        return TS_LAST_SCHEMA_NAME_CHUNK
    return min_ver


def _backup_dump_files(root: Path, *, max_files: int = 8) -> list[Path]:
    """Dump SQL files in a backup, both official and third-party layouts."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path | None) -> None:
        if path is None:
            return
        path = Path(path)
        if not path.is_file():
            return
        if path.name.lower().endswith(".gz"):
            path = _ensure_plain_sql(path)
        key = path.resolve() if path.exists() else path
        if key in seen:
            return
        seen.add(key)
        candidates.append(path)

    _add(root / "db_backup.sql")
    pg = root / "pg_dump"
    if pg.is_dir():
        for p in sorted(pg.glob("*.sql")):
            _add(p)
    art = discover_backup_artifacts(root)
    _add(art.get("dump_path"))
    if art.get("layout") == "multi" and art.get("dump_path"):
        pg_dir = Path(art["dump_path"]).parent
        if pg_dir.is_dir():
            for p in sorted(pg_dir.glob("*.sql")):
                _add(p)
    return candidates[:max_files]


def _scan_file_ts_catalog_floor(path: Path) -> str | None:
    """Stream a dump line by line, reading only its COPY headers.

    pg_dump always writes the column list on the same line as COPY, so this stays
    cheap on multi-gigabyte dumps and never buffers a whole file.
    """
    floor: str | None = None
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line[:5].upper() != "COPY " and line.lstrip()[:5].upper() != "COPY ":
                    continue
                floor = _max_ts_version(floor, detect_dump_ts_catalog_floor(line))
    except OSError:
        return floor
    return floor


def detect_backup_ts_catalog_floor(root: Path) -> str | None:
    """Lowest TimescaleDB version that can accept the dumps inside a backup."""
    floor: str | None = None
    for path in _backup_dump_files(root):
        floor = _max_ts_version(floor, _scan_file_ts_catalog_floor(path))
    return floor


def _iter_backup_sql_texts(root: Path, *, max_files: int = 8, max_bytes: int = 1_200_000) -> list[str]:
    """Read a bounded set of dump SQL texts from a backup root.

    For large single dumps, also sample the file tail — Timescale catalog COPY
    statements often appear late in pg_dump output.
    """
    texts: list[str] = []
    candidates = _backup_dump_files(root, max_files=max_files)
    for path in candidates[:max_files]:
        try:
            size = path.stat().st_size
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                head = fh.read(max_bytes)
                texts.append(head)
                if size > max_bytes:
                    # Tail sample for late catalog COPY blocks
                    fh.seek(max(0, size - max_bytes))
                    tail = fh.read(max_bytes)
                    if tail and tail != head:
                        texts.append(tail)
        except OSError:
            continue
    return texts


def detect_backup_chunk_catalog_era(root: Path) -> str | None:
    """Scan backup dumps for Timescale chunk catalog era."""
    candidates = _backup_dump_files(root, max_files=8)
    for path in candidates[:8]:
        era = _scan_file_chunk_catalog_era(path)
        if era:
            return era
        # Fallback samples if streaming missed oddly wrapped SQL
        try:
            size = path.stat().st_size
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                era = detect_dump_chunk_catalog_era(fh.read(1_200_000))
                if era:
                    return era
                if size > 1_200_000:
                    fh.seek(max(0, size - 1_200_000))
                    era = detect_dump_chunk_catalog_era(fh.read(1_200_000))
                    if era:
                        return era
        except OSError:
            continue
    return None


def _scan_file_chunk_catalog_era(path: Path) -> str | None:
    """Stream-scan a dump for COPY _timescaledb_catalog.chunk (...) headers."""
    copy_start = re.compile(
        r"COPY\s+(?:_timescaledb_catalog\.)?chunk\s*\(",
        re.I,
    )
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            buf = ""
            while True:
                piece = fh.read(256_000)
                if not piece:
                    break
                buf = (buf[-500:] + piece) if buf else piece
                m = copy_start.search(buf)
                if not m:
                    continue
                rest = buf[m.end() - 1:]  # from '('
                while ")" not in rest:
                    more = fh.read(64_000)
                    if not more:
                        break
                    rest += more
                end = rest.find(")")
                if end < 0:
                    continue
                cols_blob = rest[1:end]
                cols = {c.strip().strip('"').lower() for c in cols_blob.split(",")}
                if "schema_name" in cols or "table_name" in cols:
                    return "schema_name"
                if "relid" in cols:
                    return "relid"
    except OSError:
        return None
    return None


def _parse_compose_ts_versions(root: Path) -> list[str]:
    """Read timescale/timescaledb:X.Y.Z image pins from backup compose files."""
    versions: list[str] = []
    for name in (
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    ):
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in re.finditer(
            r"timescale/timescaledb:(\d+\.\d+(?:\.\d+)?)",
            text,
            re.I,
        ):
            versions.append(m.group(1))
    return versions


def _parse_sql_ts_versions(sql_text: str) -> list[str]:
    """Best-effort Timescale version strings embedded in dump SQL / comments."""
    if not sql_text:
        return []
    found: list[str] = []
    patterns = (
        r"timescaledb[_ -]?version[:\s\"]+(\d+\.\d+(?:\.\d+)?)",
        r"backup version[:\s]+(\d+\.\d+(?:\.\d+)?)",
        r"timescale/timescaledb:(\d+\.\d+(?:\.\d+)?)",
        r"extension[:\s]+timescaledb[^\n]{0,80}?(\d+\.\d+\.\d+)",
    )
    for pat in patterns:
        for m in re.finditer(pat, sql_text, re.I):
            found.append(m.group(1))
    return found


def infer_ts_version_from_catalog_era(era: str | None) -> str | None:
    """Map dump catalog fingerprint to a concrete Docker-taggable Timescale version."""
    if era == "schema_name":
        return TS_LAST_SCHEMA_NAME_CHUNK
    if era == "relid":
        return TS_FIRST_RELID_CHUNK
    return None


def resolve_wanted_ts_for_live(
    wanted: str | None,
    *,
    live_ver: str | None,
    catalog_era: str | None,
    min_ver: str | None = None,
) -> str | None:
    """Choose Timescale image version that can accept this dump on the live server.

    Prefer an explicit backup version. When missing, use catalog-era inference so
    pre-2.29 dumps (schema_name on chunk) are not restored into latest-pg17 (2.29+).

    ``min_ver`` is the dump's catalog floor (see detect_backup_ts_catalog_floor). It
    only changes the outcome when the era/version logic alone would leave the live
    extension too old to read the dump.
    """
    base = _resolve_wanted_ts_by_era(wanted, live_ver=live_ver, catalog_era=catalog_era)
    if not min_ver:
        return base
    if base:
        return base if not ts_version_lt(base, min_ver) else ts_pin_for_floor(min_ver, catalog_era)
    if not live_ver or ts_version_lt(live_ver, min_ver):
        return ts_pin_for_floor(min_ver, catalog_era)
    return None


def _resolve_wanted_ts_by_era(
    wanted: str | None,
    *,
    live_ver: str | None,
    catalog_era: str | None,
) -> str | None:
    if catalog_era == "schema_name":
        # Dump COPY lists schema_name — cannot land on TimescaleDB 2.29+
        if not live_ver or ts_version_ge(live_ver, TS_FIRST_RELID_CHUNK):
            if wanted and ts_version_lt(wanted, TS_FIRST_RELID_CHUNK):
                return wanted
            return TS_LAST_SCHEMA_NAME_CHUNK
        # Live already pre-2.29 and catalog-compatible
        if wanted and wanted != live_ver:
            return wanted
        return None
    if catalog_era == "relid":
        if not live_ver or ts_version_lt(live_ver, TS_FIRST_RELID_CHUNK):
            if wanted and ts_version_ge(wanted, TS_FIRST_RELID_CHUNK):
                return wanted
            return TS_FIRST_RELID_CHUNK
        if wanted and wanted != live_ver:
            return wanted
        return None
    if wanted and live_ver and wanted != live_ver:
        return wanted
    if wanted and not live_ver:
        return wanted
    return None


def wanted_ts_for_restore_retry(out: str, analysis: dict) -> str | None:
    """Pick Timescale version to align to after a failed dump restore attempt."""
    mismatch = detect_ts_mismatch_from_text(out or "")
    if mismatch and mismatch[0]:
        return mismatch[0]
    era = analysis.get("timescaledb_chunk_catalog")
    # The failing column itself names the version the dump needs; the analysis floor
    # covers dumps whose error text is less specific.
    floor = ts_floor_from_error_text(out or "") or analysis.get("timescaledb_min_version")
    wanted = parse_timescale_wanted(analysis.get("timescaledb_versions"))
    if wanted:
        if era == "schema_name" and ts_version_ge(wanted, TS_FIRST_RELID_CHUNK):
            return TS_LAST_SCHEMA_NAME_CHUNK
        if floor and ts_version_lt(wanted, floor):
            return ts_pin_for_floor(floor, era)
        return wanted
    if floor:
        return ts_pin_for_floor(floor, era)
    if is_ts_catalog_mismatch_error(out or ""):
        if not era:
            low = (out or "").lower()
            if "schema_name" in low or "table_name" in low or "compressed_chunk_id" in low:
                era = "schema_name"
            elif "relid" in low:
                era = "relid"
        return infer_ts_version_from_catalog_era(era) or TS_LAST_SCHEMA_NAME_CHUNK
    return None


def collect_backup_ts_versions(root: Path) -> list[str]:
    """Gather explicit Timescale versions from manifest, compose, and dump SQL.

    Catalog fingerprints (schema_name vs relid) are tracked separately via
    detect_backup_chunk_catalog_era() — they must not be injected as fake
    semver pins that force unnecessary image realigns on already-compatible hosts.
    """
    versions = list(_parse_manifest_ts_versions(root))
    versions.extend(_parse_compose_ts_versions(root))
    for text in _iter_backup_sql_texts(root):
        versions.extend(_parse_sql_ts_versions(text))
    out: list[str] = []
    seen: set[str] = set()
    for v in versions:
        v = (v or "").strip()
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def is_auth_failure_text(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(
        s in low
        for s in (
            "sasl authentication failed",
            "password authentication failed",
            "access denied for user",
            "protocolviolationerror",
            "authentication failed",
        )
    )


def _zip_allow_large(zip_path: Path) -> bool:
    """True for local BACKUP_DIR archives or zip layouts that look like panel backups.

    Upload staging dirs are not blindly trusted — only recognized panel-backup
    member layouts raise the large-entry ceilings.
    """
    try:
        from app.config import BACKUP_DIR
        from app.services.archive_guard import looks_like_panel_backup_zip

        resolved = zip_path.resolve()
        try:
            resolved.relative_to(Path(BACKUP_DIR).resolve())
            return True
        except (ValueError, OSError):
            pass
        return looks_like_panel_backup_zip(resolved)
    except Exception:
        pass
    return False


def _unpack_backup(path: Path, dest: Path) -> None:
    """A zip or tar.gz, or the database file alone (also gzipped), laid out like a backup."""
    from app.services.archive_guard import is_tar_or_zip, safe_extract_archive

    if not is_tar_or_zip(path):
        plain = dest / "database"
        with path.open("rb") as raw:
            packed = raw.read(2) == b"\x1f\x8b"
        with (gzip.open if packed else open)(path, "rb") as src, plain.open("wb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        plain.rename(dest / ("db.sqlite3" if _is_sqlite_file(plain) else "db_backup.sql"))
        return
    safe_extract_archive(path, dest, allow_large=_zip_allow_large(path))


def _find_env(root: Path) -> Path | None:
    for p in [root / ".env", *root.rglob(".env")]:
        if p.is_file() and p.name == ".env":
            return p
    return None


def _official_dump_here(path: Path) -> bool:
    return (
        (path / "db_backup.sql").is_file()
        or (path / "pg_dump" / "manifest.tsv").is_file()
        or (path / "db.sqlite3").is_file()
    )


def _find_backup_root(extracted: Path) -> Path:
    """Prefer official co-located .env+dump; otherwise the extract top.

    Third-party bots zip /opt/pasarguard + /var/lib/pasarguard, so .env and the
    dump live in different folders. Searching only next to .env misses them.
    """
    env = _find_env(extracted)
    if env and _official_dump_here(env.parent):
        return env.parent
    for cand in [extracted, *extracted.iterdir()]:
        if cand.is_dir() and _official_dump_here(cand):
            return cand
    return extracted


_SKIP_BACKUP_DIR_NAMES = frozenset({
    ".git", "node_modules", "__pycache__", "proc", "sys", "dev",
})
_SKIP_SQL_NAMES = frozenset({
    "globals.sql", "roles.sql",
    "db_backup_filtered.sql", "db_backup_pg_plain.sql",
})
_PANEL_SQL_HINTS = (
    "alembic_version",
    "users_groups_association",
    "inbounds_groups_association",
    "core_configs",
    "create table users",
    "create table `users`",
    'create table "users"',
    "insert into users",
    "insert into `users`",
    "copy public.users",
    "create table hosts",
    "create table nodes",
    "create table admins",
    "create table inbounds",
)


def _backup_rel_parts(path: Path, root: Path) -> tuple[str, ...]:
    try:
        return path.relative_to(root).parts
    except ValueError:
        return path.parts


def _is_sqlite_file(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(16).startswith(b"SQLite format 3")
    except OSError:
        return False


def _open_sql_text(path: Path):
    """Text-mode reader for .sql or .sql.gz dumps."""
    name = path.name.lower()
    if name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="ignore")
    return open(path, "r", encoding="utf-8", errors="ignore")


def _read_sql_head(path: Path, max_bytes: int = 96_000) -> str:
    try:
        with _open_sql_text(path) as fh:
            return fh.read(max_bytes)
    except OSError:
        return ""


def _ensure_plain_sql(path: Path) -> Path:
    """Decompress .sql.gz next to the archive so mysql/psql can read it."""
    name = path.name.lower()
    if not name.endswith(".gz"):
        return path
    dest_name = path.name[: -3] if name.endswith(".gz") else path.name
    if not dest_name.lower().endswith(".sql"):
        dest_name = dest_name + ".sql"
    dest = path.parent / dest_name
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    with gzip.open(path, "rb") as src, open(dest, "wb") as out:
        shutil.copyfileobj(src, out)
    return dest


def _sniff_sql_dump(path: Path) -> tuple[int, str | None]:
    """Score a file as a DB dump and guess engine. (0, None) = not a dump."""
    name = path.name.lower()
    if name in _SKIP_SQL_NAMES:
        return 0, None
    if not (name.endswith(".sql") or name.endswith(".sql.gz") or name.endswith(".sql.gzip")):
        return 0, None
    head = _read_sql_head(path)
    if not head or not head.strip():
        return 0, None
    low = head.lower()
    score = 0
    engine: str | None = None
    if "timescaledb" in low:
        engine = "timescaledb"
        score += 8
    elif "-- postgresql database dump" in low or "copy public." in low or "set statement_timeout" in low:
        engine = "postgresql"
        score += 6
    elif (
        "-- mariadb dump" in low
        or "mariadb dump" in low
        or "mariadb-dump" in low
        or "engine=aria" in low
        or "uca1400" in low
        or "sandbox mode" in low
    ):
        engine = "mariadb"
        score += 6
    elif "-- mysql dump" in low or "engine=innodb" in low or "lock tables" in low or "/*!40101" in low:
        engine = "mysql"
        score += 6
    elif "create table" in low or "insert into" in low or re.search(r"^\s*copy\s+", low, re.M):
        score += 2
        if "`" in head:
            engine = "mysql"
        elif "copy " in low:
            engine = "postgresql"
    if score <= 0:
        return 0, None
    for hint in _PANEL_SQL_HINTS:
        if hint in low:
            score += 3
    if name == "db_backup.sql":
        score += 10
    elif any(tok in name for tok in ("dump", "backup", "pasarguard", "marzban", "database")):
        score += 4
    return score, engine


def _sqlite_panel_score(path: Path) -> int:
    if not _is_sqlite_file(path):
        return 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
    except Exception:
        return 1
    score = 1
    for table in ("users", "hosts", "nodes", "alembic_version", "admins", "inbounds", "groups"):
        if table in tables:
            score += 3
    # 3x-ui dumps belong on the migrator, not PasarGuard restore
    if "client_traffics" in tables and "users" not in tables:
        score -= 6
    return score


def _has_raw_mysql_datadir(root: Path) -> bool:
    for p in root.rglob("ibdata1"):
        if p.is_file() and not _path_skipped_dir(p, root):
            return True
    return False


def _path_skipped_dir(path: Path, root: Path) -> bool:
    return any(part in _SKIP_BACKUP_DIR_NAMES for part in _backup_rel_parts(path, root)[:-1])


def _pick_pg_dump_app_file(pg_dir: Path) -> Path | None:
    manifest = pg_dir / "manifest.tsv"
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split("\t")
            if len(parts) < 4:
                continue
            name = safe_upload_name(parts[3])
            if name.lower() in _SKIP_SQL_NAMES:
                continue
            cand = pg_dir / name
            if cand.is_file():
                return cand
    sqls = sorted(
        p for p in pg_dir.glob("*.sql")
        if p.is_file() and p.name.lower() not in _SKIP_SQL_NAMES
    )
    return sqls[0] if sqls else None


def discover_backup_artifacts(root: Path, *, env_db: str | None = None) -> dict:
    """Locate a dump/sqlite in official PasarGuard zips *or* third-party layouts."""
    result: dict = {
        "layout": "none",
        "dump_path": None,
        "sqlite_path": None,
        "dump_engine": None,
        "has_raw_mysql_datadir": False,
    }
    env_db = (env_db or "").strip().lower() or None
    server_env = env_db in ("mysql", "mariadb", "postgresql", "timescaledb")

    def _set_multi(pg_dir: Path) -> dict:
        result["layout"] = "multi"
        result["dump_path"] = _pick_pg_dump_app_file(pg_dir)
        result["dump_engine"] = env_db if env_db in ("postgresql", "timescaledb") else "postgresql"
        if result["dump_path"]:
            sniffed = _sniff_sql_dump(result["dump_path"])[1]
            if sniffed:
                result["dump_engine"] = sniffed
        return result

    def _set_single(path: Path, engine: str | None) -> dict:
        result["layout"] = "single"
        result["dump_path"] = path
        result["dump_engine"] = engine or env_db
        return result

    def _set_sqlite(path: Path) -> dict:
        result["layout"] = "sqlite_file"
        result["sqlite_path"] = path
        result["dump_engine"] = "sqlite"
        return result

    # --- official names at this root ---
    if (root / "pg_dump" / "manifest.tsv").is_file():
        return _set_multi(root / "pg_dump")
    official_sql = root / "db_backup.sql"
    if official_sql.is_file():
        return _set_single(official_sql, _sniff_sql_dump(official_sql)[1])
    official_sqlite = root / "db.sqlite3"
    if official_sqlite.is_file() and _is_sqlite_file(official_sqlite) and not server_env:
        return _set_sqlite(official_sqlite)

    # --- nested official names (wrapper folder / var/lib tree) ---
    for man in root.rglob("manifest.tsv"):
        if _path_skipped_dir(man, root):
            continue
        if man.parent.name == "pg_dump" and man.is_file():
            return _set_multi(man.parent)
    for sql in root.rglob("db_backup.sql"):
        if sql.is_file() and not _path_skipped_dir(sql, root):
            return _set_single(sql, _sniff_sql_dump(sql)[1])

    sql_candidates: list[tuple[int, Path, str | None]] = []
    sqlite_candidates: list[tuple[int, Path]] = []
    for path in root.rglob("*"):
        if not path.is_file() or _path_skipped_dir(path, root):
            continue
        name = path.name.lower()
        if name.endswith(".sql") or name.endswith(".sql.gz") or name.endswith(".sql.gzip"):
            score, engine = _sniff_sql_dump(path)
            if score > 0:
                sql_candidates.append((score, path, engine))
            continue
        if name.endswith((".sqlite3", ".sqlite", ".db")) or name == "db.sqlite3":
            score = _sqlite_panel_score(path)
            if score > 0:
                sqlite_candidates.append((score, path))

    if sql_candidates:
        if len(sql_candidates) > 1:
            # Same-shaped dumps (old + new copies, per-DB files): prefer one that
            # actually holds users, then the newest, before the shortest path.
            from app.services.sql_dump_counts import scan_sql_dump_file

            def _has_users(p: Path) -> int:
                try:
                    if p.name.lower().endswith((".gz", ".gzip")):
                        return 0
                    n = (scan_sql_dump_file(p, ("users",)).get("counts") or {}).get("users")
                    return int(bool(n))
                except Exception:
                    return 0

            sql_candidates.sort(
                key=lambda x: (-x[0], -_has_users(x[1]), -x[1].stat().st_mtime, len(str(x[1])))
            )
        else:
            sql_candidates.sort(key=lambda x: (-x[0], len(str(x[1]))))
        _score, path, engine = sql_candidates[0]
        return _set_single(path, engine)

    # Leftover sqlite next to a MySQL/PG .env is not the dump — bots zip /var/lib
    # without running mysqldump. Only accept sqlite when the backup is (or looks) sqlite.
    def _sqlite_has_users(p: Path) -> int:
        try:
            conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            try:
                return int(bool(conn.execute('SELECT COUNT(*) FROM "users"').fetchone()[0]))
            finally:
                conn.close()
        except Exception:
            return 0

    sqlite_candidates.sort(
        key=lambda x: (-x[0], -_sqlite_has_users(x[1]), -x[1].stat().st_mtime, len(str(x[1])))
    )
    if sqlite_candidates and not server_env:
        best_score, best_path = sqlite_candidates[0]
        if best_score >= 1:
            return _set_sqlite(best_path)
    elif sqlite_candidates and server_env:
        # Keep the path for a clearer error; do not treat it as the dump.
        result["sqlite_path"] = sqlite_candidates[0][1]

    result["has_raw_mysql_datadir"] = _has_raw_mysql_datadir(root)
    return result


def resolve_backup_sql_dump(root: Path, *, env_db: str | None = None) -> Path | None:
    art = discover_backup_artifacts(root, env_db=env_db)
    path = art.get("dump_path")
    if not path:
        return None
    return _ensure_plain_sql(Path(path))


def resolve_backup_sqlite(root: Path, *, env_db: str | None = None) -> Path | None:
    art = discover_backup_artifacts(root, env_db=env_db)
    path = art.get("sqlite_path")
    return Path(path) if path else None


def _parse_manifest_ts_versions(root: Path) -> list[str]:
    versions = []
    with contextlib.suppress(OSError, ValueError, AttributeError):
        ours = json.loads((root / "pgclockmg-manifest.json").read_text(encoding="utf-8"))
        versions.append(ours.get("versions", {}).get("timescaledb"))
    with contextlib.suppress(OSError):
        for line in (root / "pg_dump" / "manifest.tsv").read_text(encoding="utf-8", errors="ignore").splitlines():
            versions.append((line.split("\t") + [""] * 5)[4].strip())
    return [v for v in versions if v]


def analyze_pasarguard_backup(upload_id: str | None = None, path: str | Path | None = None) -> dict:
    """Inspect uploaded PasarGuard backup zip."""
    if path:
        zip_path = Path(path)
    elif upload_id:
        p = get_upload_path(upload_id)
        if not p:
            raise FileNotFoundError("Upload not found")
        zip_path = Path(p)
        if zip_path.is_dir():
            # find first zip inside
            zips = list(zip_path.rglob("*.zip"))
            if not zips:
                raise FileNotFoundError("No zip in upload")
            zip_path = zips[0]
    else:
        raise ValueError("upload_id or path required")

    if not zip_path.exists():
        raise FileNotFoundError(str(zip_path))

    tmp = Path(tempfile.mkdtemp(prefix="pg-backup-analyze-", dir=str(WORK_DIR)))
    try:
        _unpack_backup(zip_path, tmp)
        # Search the whole extract. Third-party bots nest .env under opt/pasarguard
        # and the dump at the zip root (or the reverse).
        env_path = _find_env(tmp)
        env_text = env_path.read_text(encoding="utf-8", errors="ignore") if env_path else ""
        # Backup .env must NOT use live compose (that would mislabel every PG backup as Timescale)
        db_type = detect_db_type_from_env(env_text, prefer_compose=False) if env_text else None
        summary = extract_env_summary(env_text) if env_text else None

        # Prefer PGClockBackup manifest when present (db_type + live panel counts)
        manifest_meta: dict = {}
        for cand in (tmp / "pgclockmg-manifest.json", tmp / "manifest.json"):
            if cand.is_file():
                try:
                    manifest_meta = json.loads(cand.read_text(encoding="utf-8"))
                except Exception:
                    manifest_meta = {}
                break
        if isinstance(manifest_meta.get("db_type"), str) and manifest_meta["db_type"].strip():
            man_db = manifest_meta["db_type"].strip().lower()
            if man_db in ("sqlite", "postgresql", "timescaledb", "mysql", "mariadb"):
                if not db_type or (db_type == "postgresql" and man_db == "timescaledb"):
                    db_type = man_db
                elif db_type != man_db and not soft_db_family(db_type, man_db):
                    # Manifest is authoritative for PGClockBackup bundles
                    if manifest_meta.get("format") == "pgclockmg-full-bundle":
                        db_type = man_db

        artifacts = discover_backup_artifacts(tmp, env_db=db_type)
        layout = artifacts["layout"]
        if not db_type:
            db_type = artifacts.get("dump_engine")
        elif db_type == "postgresql" and artifacts.get("dump_engine") == "timescaledb":
            db_type = "timescaledb"

        ts_versions = sort_ts_versions(collect_backup_ts_versions(tmp))
        chunk_catalog_era = detect_backup_chunk_catalog_era(tmp)
        ts_min_version = detect_backup_ts_catalog_floor(tmp)
        # Official Timescale backups keep postgresql+asyncpg URL — use manifest / dump hints
        if db_type in (None, "postgresql"):
            if ts_versions or chunk_catalog_era or ts_min_version:
                db_type = "timescaledb"
            elif _backup_sql_mentions_timescale(tmp):
                db_type = "timescaledb"

        table_counts = _estimate_backup_table_counts(tmp, layout)
        man_counts = manifest_meta.get("counts") if isinstance(manifest_meta, dict) else None
        if isinstance(man_counts, dict):
            for k, v in man_counts.items():
                if isinstance(v, int) and v > 0 and (k not in table_counts or table_counts.get(k, 0) < v):
                    table_counts[k] = v
        installed = is_pasarguard_installed()
        # Do not mutate live .env during analyze (GET). Restore heals stale stamps on start.
        installed_db = get_pasarguard_db_type() if installed else None

        warnings: list[dict] = []
        ok = True
        if not env_path:
            if layout != "none" and db_type:
                warnings.append({
                    "en": "Backup has no .env — live panel settings are kept; only the database is restored.",
                    "fa": "بکاپ فاقد .env است — تنظیمات پنل نصب‌شده می‌ماند؛ فقط دیتابیس ریستور می‌شود.",
                    "ru": "В бэкапе нет .env — настройки панели сохранятся; восстановится только БД.",
                })
            else:
                ok = False
                warnings.append({
                    "en": "Backup is missing .env — cannot detect database type",
                    "fa": "بکاپ فاقد .env است — نوع دیتابیس مشخص نیست",
                    "ru": "В бэкапе нет .env — тип БД неизвестен",
                })
        if not installed:
            ok = False
            warnings.append({
                "en": "PasarGuard is not installed on this server",
                "fa": "PasarGuard روی این سرور نصب نیست",
                "ru": "PasarGuard не установлен",
            })
        if artifacts.get("dump_path") and dump_cut_off(Path(artifacts["dump_path"])):
            ok = False
            warnings.append(CUT_OFF)
        experimental_db_change = False
        convert_blocked = False
        if db_type and installed_db and db_type != installed_db:
            from app.panels import can_convert_databases

            if soft_db_family(db_type, installed_db):
                warnings.append({
                    "en": f"Related engines (backup={db_type}, installed={installed_db}) — restore continues automatically.",
                    "fa": f"موتورهای هم‌خانواده (بکاپ={db_type}، نصب={installed_db}) — ریستور خودکار ادامه می‌یابد.",
                    "ru": f"Смежные СУБД (backup={db_type}, installed={installed_db}) — восстановление продолжится.",
                })
            elif not can_convert_databases(db_type, installed_db):
                convert_blocked = True
                ok = False
                warnings.append({
                    "en": f"Conversion {db_type} → {installed_db} is not supported.",
                    "fa": f"تبدیل {db_type} به {installed_db} پشتیبانی نمی‌شود.",
                    "ru": f"Конвертация {db_type} → {installed_db} не поддерживается.",
                })
            else:
                experimental_db_change = True
                warnings.append({
                    "en": f"Database differs (backup={db_type}, installed={installed_db}). Auto-convert will run on restore.",
                    "fa": f"نوع دیتابیس فرق دارد (بکاپ={db_type}، نصب={installed_db}). موقع ریستور خودش تبدیل می‌شود.",
                    "ru": f"Тип БД отличается (backup={db_type}, installed={installed_db}). При восстановлении будет автоконвертация.",
                })

        if layout == "none":
            ok = False
            if artifacts.get("has_raw_mysql_datadir"):
                warnings.append({
                    "en": "Zip has a raw MySQL data directory, not an SQL dump. The backup script must run mysqldump.",
                    "fa": "این زیپ پوشه خام MySQL دارد، نه دامپ SQL. اسکریپت بکاپ باید mysqldump بگیرد.",
                    "ru": "В zip сырой каталог MySQL, а не SQL-дамп. Скрипт должен делать mysqldump.",
                })
            else:
                warnings.append({
                    "en": "No database dump in the zip. A .sql dump or sqlite file is required (any filename).",
                    "fa": "دامپ دیتابیس داخل بکاپ پیدا نشد. یک فایل .sql یا sqlite لازم است (اسم فایل مهم نیست).",
                    "ru": "В архиве нет дампа БД. Нужен файл .sql или sqlite (имя файла не важно).",
                })

        if ts_versions:
            warnings.append({
                "en": f"Backup TimescaleDB: {', '.join(ts_versions)}. Wizard auto-aligns the image before restore.",
                "fa": f"نسخه TimescaleDB بکاپ: {', '.join(ts_versions)}. قبل از ریستور ایمیج سرور هم‌تراز می‌شود.",
                "ru": f"TimescaleDB в бэкапе: {', '.join(ts_versions)}. Образ будет выровнен автоматически.",
            })
        elif chunk_catalog_era == "schema_name":
            warnings.append({
                "en": (
                    f"Backup uses pre-2.29 Timescale chunk catalog (schema_name). "
                    f"Wizard will pin image to {TS_LAST_SCHEMA_NAME_CHUNK} before restore."
                ),
                "fa": (
                    f"بکاپ کاتالوگ قدیمی Timescale (schema_name قبل از 2.29) دارد. "
                    f"قبل از ریستور ایمیج روی {TS_LAST_SCHEMA_NAME_CHUNK} پین می‌شود."
                ),
                "ru": (
                    f"Бэкап со старым каталогом Timescale (schema_name до 2.29). "
                    f"Образ будет закреплён на {TS_LAST_SCHEMA_NAME_CHUNK}."
                ),
            })
        elif ts_min_version:
            pin = ts_pin_for_floor(ts_min_version, chunk_catalog_era)
            warnings.append({
                "en": (
                    f"Backup catalog needs TimescaleDB {ts_min_version} or newer. "
                    f"Wizard pins the image to {pin} before restore if the server is older."
                ),
                "fa": (
                    f"کاتالوگ بکاپ به TimescaleDB {ts_min_version} یا بالاتر نیاز دارد. "
                    f"اگر سرور قدیمی‌تر باشد، قبل از ریستور ایمیج روی {pin} پین می‌شود."
                ),
                "ru": (
                    f"Каталог бэкапа требует TimescaleDB {ts_min_version} или новее. "
                    f"Если сервер старее, образ будет закреплён на {pin}."
                ),
            })

        # table_counts kept for server-side verify only — not shown in the wizard UI

        # SQLite backups have no server password — do not seed vault candidates.
        if upload_id and env_text and (db_type or "").lower() != "sqlite":
            from app.services import secret_vault
            from app.services.env_migration import extract_env_password_candidates

            cands = extract_env_password_candidates(env_text, db_type)
            if cands:
                secret_vault.put_candidates(
                    secret_vault.upload_scope(upload_id), cands, db_type=db_type,
                )

        return {
            "ok": ok,
            "filename": zip_path.name,
            "size": zip_path.stat().st_size,
            "backup_db": db_type,
            "installed_db": installed_db,
            "db_match": (db_type == installed_db) if (db_type and installed_db) else None,
            "soft_match": soft_db_family(db_type, installed_db) if (db_type and installed_db) else None,
            "experimental_db_change": experimental_db_change,
            "convert_blocked": convert_blocked,
            "supported_target_dbs": sorted(SUPPORTED_RESTORE_DBS),
            "layout": layout,
            "dump_name": (
                Path(artifacts["dump_path"]).name if artifacts.get("dump_path")
                else (Path(artifacts["sqlite_path"]).name if artifacts.get("sqlite_path") else None)
            ),
            "timescaledb_versions": ts_versions,
            "timescaledb_chunk_catalog": chunk_catalog_era,
            "timescaledb_min_version": ts_min_version,
            "table_counts": table_counts,
            "env_summary": public_env_summary(summary),
            "has_env": bool(env_path),
            "warnings": warnings,
            "zip_path": str(zip_path),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def start_pasarguard_restore(params: dict) -> MigrationJob:
    from app.services.panel_job_lock import (
        acquire_panel_busy,
        ensure_panel_idle,
        release_panel_busy,
    )

    if not is_pasarguard_installed():
        raise ValueError("PasarGuard is not installed")
    upload_id = params.get("upload_id")
    if not upload_id:
        raise ValueError("upload_id required")
    analysis = await asyncio.to_thread(analyze_pasarguard_backup, upload_id=upload_id)
    if not analysis.get("ok") and not params.get("force"):
        msgs = [w.get("en") for w in analysis.get("warnings") or [] if w.get("en")]
        raise ValueError("; ".join(msgs) or "Backup validation failed")

    # Destination is always the DB already installed on this PasarGuard panel
    target_db = (analysis.get("installed_db") or params.get("target_db") or analysis.get("backup_db") or "").strip()
    backup_db = analysis.get("backup_db")
    if target_db and target_db not in SUPPORTED_RESTORE_DBS:
        raise ValueError(f"Unsupported target database: {target_db}")
    stronger = bool(params.get("stronger_heal"))
    params = {
        **params,
        "target_db": target_db or backup_db,
        # Auto-convert when backup engine ≠ installed engine (no UI confirmation)
        "accept_experimental": True,
        # Soft-skip broken user rows on convert so one bad row does not abort Change-DB.
        "skip_bad_user_rows": True if stronger else bool(params.get("skip_bad_user_rows", True)),
        "stronger_heal": stronger,
    }

    ensure_panel_idle()

    _prune_finished_restore_jobs()
    job = MigrationJob()
    _restore_jobs[job.job_id] = job

    try:
        acquire_panel_busy(kind="restore", job_id=job.job_id)
    except Exception:
        _restore_jobs.pop(job.job_id, None)
        raise

    async def _guarded_restore() -> None:
        try:
            job.status = "running"
            await _run_restore(job, params, analysis)
        except Exception as exc:
            if job.status not in ("success", "error"):
                job.status = "error"
                job.message = str(exc)
                job.log(f"ERROR: {exc}")
                job.result = {"error": str(exc)}
        finally:
            release_panel_busy(job_id=job.job_id)

    task = asyncio.create_task(_guarded_restore())
    _restore_tasks.add(task)
    task.add_done_callback(_restore_tasks.discard)
    return job


async def _run_restore(job: MigrationJob, params: dict, analysis: dict) -> None:
    job.status = "running"
    try:
        async def _attempt(stronger: bool) -> dict:
            run_params = {**params, "stronger_heal": True, "skip_bad_user_rows": True} if stronger else dict(params)
            return await _restore_backup(job, run_params, dict(analysis))

        job.result = await run_with_rollback(
            job, kind="restore", attempt=_attempt,
            allow_without_rollback=bool(params.get("allow_without_rollback")),
        )
        job.status = "success"
        job.set_progress(100, "Restore completed")
    except Exception as e:
        explain = getattr(e, "explain", None)
        if not isinstance(explain, dict):
            explain = explain_restore_error(
                e,
                analysis.get("backup_db"),
                params.get("target_db") or analysis.get("installed_db"),
            )
        job.status = "error"
        job.message = explain.get("fa") or explain.get("en") or str(e)
        job.log(f"ERROR: {explain.get('detail') or e}")
        job.log(traceback.format_exc())
        job.result = {
            "error": str(e), "error_explain": explain,
            "rollback": getattr(job, "rollback", None),
        }


# Large mysqldump / pg_dump imports can run for hours on busy panels.
DUMP_IMPORT_TIMEOUT_SEC = 4 * 3600
DUMP_IMPORT_HEARTBEAT_SEC = 60


async def _communicate_with_timeout(
    job: MigrationJob,
    proc: asyncio.subprocess.Process,
    *,
    timeout: int = DUMP_IMPORT_TIMEOUT_SEC,
    heartbeat_sec: int = DUMP_IMPORT_HEARTBEAT_SEC,
    label: str = "dump import",
    stdin_data: bytes | None = None,
) -> tuple[int, str]:
    """Wait for subprocess with heartbeat logs; kill on timeout."""
    import os
    import signal
    import time

    started = time.monotonic()

    async def _wait() -> tuple[bytes, bytes | None]:
        return await proc.communicate(input=stdin_data)

    task = asyncio.create_task(_wait())
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=heartbeat_sec)
            if done:
                out_b, _err = task.result()
                return int(proc.returncode or 0), (out_b or b"").decode(
                    "utf-8", errors="replace"
                )
            elapsed = int(time.monotonic() - started)
            if elapsed >= timeout:
                break
            job.log(f"{label} still running… {elapsed}s / {timeout}s")
        # Timed out
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            await asyncio.wait_for(task, timeout=5)
        except Exception:
            pass
        job.log(f"{label} timed out after {timeout}s — killed")
        return -1, f"{label} timed out after {timeout}s — killed"
    except Exception:
        if not task.done():
            task.cancel()
        raise


async def _run(
    job: MigrationJob,
    cmd: list[str],
    cwd: str | None = None,
    timeout: int = 600,
    *,
    quiet: bool = False,
) -> tuple[bool, str]:
    """Run argv for a job; long alembic revisions also move the progress text."""
    def on_line(text: str) -> None:
        low = text.lower()
        if quiet or not ("running upgrade" in low or "running stamp" in low):
            return
        short = text.strip()
        job.set_progress(
            max(getattr(job, "progress", 0) or 0, 93),
            short if len(short) <= 120 else short[:117] + "…",
        )

    return await run_command(
        cmd, log=job.log, cwd=cwd, timeout=timeout, quiet=quiet, on_line=on_line,
    )


class _RestoreMini:
    """Lightweight migrator shim for restore-time PasarGuard ops."""

    def __init__(self, job: MigrationJob, params: dict):
        self.job = job
        self.params = params

    async def _run_cmd(self, cmd, cwd=None, timeout=600, *, quiet: bool = False):
        return await _run(self.job, cmd, cwd=cwd, timeout=timeout, quiet=quiet)


def _read_current_env() -> str:
    return PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore") if PASARGUARD_ENV.exists() else ""


def _set_env_var(text: str, key: str, value: str | None) -> str:
    """Set KEY=value and remove any duplicate prior assignments of KEY."""
    from app.services.env_migration import _set_env_var_simple

    return _set_env_var_simple(text, key, value)


async def _compose(job: MigrationJob, *args: str, timeout: int = 300) -> tuple[bool, str]:
    return await _run(job, _compose_argv(*args), cwd=str(PASARGUARD_DIR), timeout=timeout)


def _compose_argv(*args: str) -> list[str]:
    """docker compose with active compose file prefix (main + multi overlay when present)."""
    from app.services.pasarguard_ops import compose_file_prefix

    return ["docker", "compose", *compose_file_prefix(), *args]


def _compose_has_service(name: str) -> bool:
    from app.services.multiworker_stack import compose_has_service

    return compose_has_service(name)


async def _compose_up_services(job: MigrationJob, *services: str, timeout: int = 300) -> tuple[bool, str]:
    """Start only services that exist in docker-compose.yml (skips missing pgbouncer etc.)."""
    existing = [s for s in services if s and _compose_has_service(s)]
    if not existing:
        return True, ""
    return await _compose(job, "up", "-d", *existing, timeout=timeout)


def _mysql_client_bins(db_type: str, svc: str | None = None) -> list[str]:
    """Client binaries to try (MariaDB images often ship `mariadb`, MySQL ships `mysql`)."""
    name = f"{svc or ''} {db_type or ''}".lower()
    if "maria" in name:
        return ["mariadb", "mysql"]
    if "mysql" in name:
        return ["mysql", "mariadb"]
    return ["mysql", "mariadb"]


async def _detect_db_container(job: MigrationJob, db_type: str) -> str | None:
    ok, out = await _run(
        job,
        _compose_argv("ps", "--services"),
        cwd=str(PASARGUARD_DIR),
        timeout=30,
    )
    services = set((out or "").split())
    candidates = {
        "timescaledb": ["timescaledb", "postgresql", "postgres"],
        "postgresql": ["postgresql", "postgres", "timescaledb"],
        "mysql": ["mysql", "mariadb"],
        "mariadb": ["mariadb", "mysql"],
    }.get(db_type, [])
    for c in candidates:
        if c in services:
            return c
    # fallback: container name from docker ps
    ok2, out2 = await _run(job, ["docker", "ps", "--format", "{{.Names}}"], timeout=20)
    for line in (out2 or "").splitlines():
        name = line.strip()
        for c in candidates:
            if c in name.lower():
                return name
    # Do not invent a service name that is not running — callers must fail clearly
    return None


async def _read_timescaledb_version(job: MigrationJob, container: str, password: str, user: str = "postgres") -> str | None:
    ok, out = await _run(
        job,
        _compose_argv(
            "exec", "-T",
            "-e", f"PGPASSWORD={password}", container,
            "psql", "-U", user, "-d", "postgres", "-At",
            "-c", "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb';",
        ),
        cwd=str(PASARGUARD_DIR),
        timeout=30,
    )
    if not ok:
        return None
    ver = (out or "").strip().splitlines()
    return ver[-1].strip() if ver else None


async def _wait_for_postgres_ready(
    job: MigrationJob,
    svc: str,
    password: str,
    user: str = "postgres",
    timeout: int = 120,
) -> bool:
    """Poll until PostgreSQL inside `svc` accepts connections, up to `timeout` seconds."""
    deadline = asyncio.get_event_loop().time() + timeout
    attempt = 0
    while asyncio.get_event_loop().time() < deadline:
        attempt += 1
        proc = await asyncio.create_subprocess_exec(
            *_compose_argv(
                "exec", "-T",
                "-e", f"PGPASSWORD={password}",
                svc, "psql", "-U", user, "-d", "postgres", "-c", "SELECT 1;",
            ),
            cwd=str(PASARGUARD_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_b, _ = await proc.communicate()
        if proc.returncode == 0:
            job.log(f"PostgreSQL ready after {attempt} probe(s)")
            return True
        out_txt = (out_b or b"").decode("utf-8", errors="replace").strip()
        # Stop retrying on auth failures (wrong password) — no point waiting
        if "password authentication failed" in out_txt.lower() or "role" in out_txt.lower() and "does not exist" in out_txt.lower():
            job.log(f"PostgreSQL auth error during readiness probe: {out_txt[:200]}")
            return False
        wait = min(4, deadline - asyncio.get_event_loop().time())
        if wait > 0:
            await asyncio.sleep(wait)
    job.log(f"PostgreSQL did not become ready within {timeout}s")
    return False


async def _return_to_own_timescale(job: MigrationJob, user: str, password: str, database: str) -> None:
    """After a restore with the backup's TimescaleDB: update to the version the server had.

    Only upward, with TimescaleDB's own update script. When anything fails the restored
    version stays; the data is complete in both.
    """
    tag, job.timescale_own_tag = getattr(job, "timescale_own_tag", None), None
    compose = PASARGUARD_DIR / "docker-compose.yml"
    text = compose.read_text(encoding="utf-8", errors="ignore")
    now = re.search(r"image:\s*timescale/timescaledb:([^\s\"']+)", text)
    if not tag or not now or now.group(1) == tag:
        return
    mini = _RestoreMini(job, {})

    async def sql(query: str, timeout: int = 60) -> tuple[bool, str]:
        # A session of its own per statement: the update must be its first command.
        ok, out = await mini._run_cmd(
            ["docker", "compose", "exec", "-T", "-e", f"PGPASSWORD={password}", "timescaledb", "psql", "-X",
             "-v", "ON_ERROR_STOP=1", "-U", user, "-d", database, "-tAc", query],
            cwd=str(PASARGUARD_DIR), timeout=timeout, quiet=True)
        return ok, (out or "").strip()

    async def start(new_text: str) -> bool:
        atomic_write_text(compose, new_text)
        ok, _ = await _compose_up_services(job, "timescaledb", timeout=300)
        for _ in range(60):
            if ok and (await sql("SELECT 1"))[0]:
                return True
            await asyncio.sleep(1)
        return False

    version_sql = "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'"
    ok, restored = await sql(version_sql)
    if not ok or not re.fullmatch(r"[\d.]+", restored):
        return
    folder = "/usr/local/share/postgresql/extension"
    ok, out = await mini._run_cmd(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", f"timescale/timescaledb:{tag}", "-c",
         f"v=$(sed -n \"s/^default_version *= *'\\(.*\\)'/\\1/p\" {folder}/timescaledb.control); "
         f"[ -f {folder}/timescaledb--{restored}--$v.sql ] && echo update:$v"], timeout=300, quiet=True)
    found = re.search(r"update:([\d.]+)", out or "")
    if not found or _version_tuple(found.group(1)) <= _version_tuple(restored):
        job.log(f"TimescaleDB stays at {restored}: {tag} cannot update it")
        return
    job.log(f"Updating the restored TimescaleDB {restored} → {found.group(1)} (image {tag})")
    own_text = text.replace(now.group(0), now.group(0).replace(now.group(1), tag), 1)
    try:
        if await start(own_text):
            ok, out = await sql("ALTER EXTENSION timescaledb UPDATE", timeout=600)
            after = (await sql(version_sql))[1]
            if ok and after == found.group(1):
                job.log(f"TimescaleDB is at {after} again, the version this server had")
                return
            job.log(f"TimescaleDB update did not pass: {out[-300:]}")
    except Exception as exc:
        job.log(f"TimescaleDB update did not pass: {exc}")
    if not await start(text):
        raise RuntimeError("TimescaleDB did not come back after the version update")
    job.log(f"TimescaleDB stays at {restored}")


async def _align_timescaledb_image(job: MigrationJob, wanted: str, *, wipe_data: bool = True) -> None:
    """Pin compose timescaledb image to backup version and optionally recreate volume.

    Matches official PasarGuard guidance:
      image: timescale/timescaledb:{backup_version}-pgXX
      rm -rf /var/lib/postgresql/pasarguard

    NEVER call with wipe_data=True after a successful dump restore — that empties the panel.

    Compose mutations are atomic and always reverted on pull/ENOSPC failure so we
    never leave an empty docker-compose.yml (which breaks every later compose exec).
    """
    compose = PASARGUARD_DIR / "docker-compose.yml"
    wanted = parse_timescale_wanted([wanted]) or wanted
    if not compose.exists() or not wanted:
        return
    if not re.match(r"^\d+\.\d+(\.\d+)?$", wanted):
        job.log(f"Ignoring unusable TimescaleDB version from backup: {wanted!r}")
        return
    text = compose.read_text(encoding="utf-8", errors="ignore")
    if not _compose_looks_usable(text):
        raise RuntimeError(
            f"docker-compose.yml is empty or unusable at {compose} — "
            "refusing Timescale image align (restore compose from backup first)"
        )
    m = re.search(r"timescale/timescaledb:([^\s\"']+)", text)
    current_tag = m.group(1) if m else "latest-pg17"
    pg_suf = "pg17"
    m2 = re.search(r"(pg\d+)", current_tag)
    if m2:
        pg_suf = m2.group(1)
    new_tag = f"{wanted}-{pg_suf}"
    if current_tag == new_tag:
        job.log(f"TimescaleDB image already pinned to {new_tag}")
        return

    free = disk_free_bytes("/var/lib")
    if free >= 0 and free < _TS_PULL_MIN_FREE_BYTES:
        need_mib = _TS_PULL_MIN_FREE_BYTES // (1024 * 1024)
        free_mib = free // (1024 * 1024)
        if not wipe_data:
            # Optional post-restore retag — do not abort a healthy panel just
            # because a multi-GB image pull cannot run. Emergency GUC clear /
            # already-restored data remain usable.
            job.log(
                f"Skipping Timescale image align to {new_tag}: only {free_mib} MiB "
                f"free (need ≥{need_mib} MiB) and wipe_data=False"
            )
            return
        raise RuntimeError(
            f"Not enough free disk to pull TimescaleDB {new_tag} "
            f"({free_mib} MiB free; need ≥{need_mib} MiB). "
            "Free disk space or skip image align and clear timescaledb.restoring manually."
        )

    job.log(f"Aligning TimescaleDB image: {current_tag} → {new_tag}")
    if wipe_data and not getattr(job, "timescale_own_tag", None):
        job.timescale_own_tag = current_tag  # the restore goes back to it
    new_text = re.sub(
        r"(image:\s*timescale/timescaledb:)[^\s\"']+",
        rf"\g<1>{new_tag}",
        text,
        count=1,
    )
    bak = compose.with_suffix(".yml.pgclockmg.bak")
    try:
        atomic_write_text(bak, text)
        atomic_write_text(compose, new_text)
    except OSError as e:
        restore_text_file(compose, text)
        raise RuntimeError(
            f"Could not update docker-compose.yml for Timescale align ({e}). "
            "Compose left unchanged."
        ) from e

    def _revert_compose(reason: str) -> None:
        if restore_text_file(compose, text):
            job.log(f"Reverted timescaledb image tag to {current_tag} ({reason})")
        else:
            job.log(
                f"CRITICAL: could not revert docker-compose.yml after {reason} — "
                f"restore from {bak} if the file is empty"
            )

    job.set_progress(25, "Pulling TimescaleDB image...")
    # Pull the exact image first so `compose up` never silently uses a stale cached layer
    ok_pull, out_pull = await _compose(job, "pull", "timescaledb", timeout=600)
    pull_blob = out_pull or ""
    if (not ok_pull) or is_enospc_text(pull_blob):
        _revert_compose("image pull failed" + (" / ENOSPC" if is_enospc_text(pull_blob) else ""))
        if wipe_data:
            raise RuntimeError(
                f"TimescaleDB image {new_tag} could not be pulled — "
                f"restore stopped before touching the database:\n{pull_blob[-800:]}"
            )
        job.log(
            f"TimescaleDB image {new_tag} pull failed (compose tag reverted); "
            "continuing without image align because wipe_data=False:\n"
            f"{pull_blob[-400:]}"
        )
        return

    job.set_progress(28, "Recreating TimescaleDB with matching version...")
    from app.services.multiworker_stack import stop_panel_stack

    await stop_panel_stack(job)
    stop_svcs = ["timescaledb"]
    if _compose_has_service("pgbouncer"):
        stop_svcs.append("pgbouncer")
    await _compose(job, "stop", *stop_svcs, timeout=120)
    data_dir = Path("/var/lib/postgresql/pasarguard")
    if wipe_data and data_dir.exists():
        job.log(f"Resetting DB data directory {data_dir} for version alignment")
        clear_folder(data_dir)
    elif not wipe_data:
        job.log("Timescale image tag updated without wiping data volume")
    ok, out = await _compose_up_services(job, "timescaledb", "pgbouncer", timeout=300)
    if not ok:
        _revert_compose("compose up failed")
        raise RuntimeError(f"Failed to recreate TimescaleDB:\n{out[-2000:]}")

    # Wait for PostgreSQL to be ready instead of a fixed sleep
    cur_env = _read_current_env()
    from app.services.db_auth import build_postgres_auth_attempts

    container_env = await _read_pg_container_init_env(job, "timescaledb")
    pw = (
        read_env_var(cur_env, "POSTGRES_PASSWORD")
        or read_env_var(cur_env, "DB_PASSWORD")
        or container_env.get("POSTGRES_PASSWORD")
        or ""
    )
    pg_user = (
        read_env_var(cur_env, "POSTGRES_USER")
        or read_env_var(cur_env, "DB_USER")
        or container_env.get("POSTGRES_USER")
        or "pasarguard"
    )
    ready = False
    ready_user = pg_user
    for auth_user, auth_pwd in build_postgres_auth_attempts(
        cur_env,
        preferred_user=pg_user,
        preferred_password=pw,
        container_user=container_env.get("POSTGRES_USER"),
        container_password=container_env.get("POSTGRES_PASSWORD"),
        include_trust=True,
    ):
        if auth_pwd is None:
            ok_t, out_t = await _psql_in_db_container(
                job, "timescaledb",
                user=auth_user,
                password=None,
                database="postgres",
                sql="SELECT 1;",
                timeout=15,
            )
            if _psql_exec_succeeded(ok_t, out_t):
                ready = True
                ready_user = auth_user
                break
            continue
        if await _wait_for_postgres_ready(job, "timescaledb", auth_pwd, user=auth_user, timeout=40):
            ready = True
            ready_user = auth_user
            pw = auth_pwd
            break
    if not ready:
        _revert_compose("DB not ready after align")
        raise RuntimeError("TimescaleDB container did not become ready after image alignment")

    # Verify extension version
    live = await _read_timescaledb_version(job, "timescaledb", pw or "x", user=ready_user)
    if not live and ready_user != pg_user:
        live = await _read_timescaledb_version(job, "timescaledb", pw or "x", user=pg_user)
    if live and live != wanted:
        job.log(f"Warning: live TimescaleDB={live} after align (wanted {wanted}) — continuing")
    else:
        job.log(f"TimescaleDB ready (version probe: {live or 'n/a'})")


def live_database_identity(env: str) -> tuple[str | None, str | None]:
    """User and database name of the installed panel.

    The panel connects with its URL, so that decides; the DB_* keys only fill the gaps.
    ``root`` is an administrator, never the panel's own user (see ``mysql_app_user``).
    """
    from app.services.env_migration import parse_sqlalchemy_url

    url = read_env_var(env, "SQLALCHEMY_DATABASE_URL") or ""
    parsed = parse_sqlalchemy_url(url) if url and "sqlite" not in url.lower() else {}
    user = parsed.get("user")
    if not user or user.lower() == "root":
        user = read_env_var(env, "DB_USER") or user
    return user, parsed.get("database") or read_env_var(env, "DB_NAME")


def mysql_same_engine_panel_password(
    *,
    install_root: str | None = None,
    install_app: str | None = None,
    install_url: str | None = None,
    backup_root: str | None = None,
    backup_app: str | None = None,
) -> str:
    """Canonical MySQL/MariaDB password for same-engine restore → panel .env.

    App dumps almost never rewrite ``mysql.user``. ``_restore_mysql`` already
    pre-heals the live volume to the **install** secret before import. Writing the
    backup password into ``.env`` afterward (without a proven TCP login) is what
    produces ``Access denied for user 'pasarguard'@'127.0.0.1'`` on panel boot.

    Prefer install secrets; keep backup only as last resort when install has none.
    """
    for cand in (
        install_root,
        install_app,
        install_url,
        backup_root,
        backup_app,
    ):
        if cand:
            return cand
    return ""


async def _probe_mysql_tcp_login(
    job: MigrationJob,
    svc: str,
    *,
    user: str,
    password: str,
    db_name: str,
    db_type: str = "mysql",
) -> bool:
    """Prove panel-style TCP auth (``user@127.0.0.1``), not Unix-socket ``@localhost``.

    PasarGuard SQLAlchemy uses TCP to 127.0.0.1; socket probes can pass while the
    TCP grant/password for ``@'127.0.0.1'`` is still wrong.
    """
    if not password or not svc or not user:
        return False
    for bin_name in _mysql_client_bins(db_type, svc):
        for db_arg in (db_name, ""):
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"MYSQL_PWD={password}",
                svc, bin_name,
                "-h", "127.0.0.1",
                "-u", user,
                "-N", "-e", "SELECT 1",
            ]
            if db_arg:
                cmd.append(db_arg)
            ok, out = await _run(
                job, cmd, cwd=str(PASARGUARD_DIR), timeout=25, quiet=True,
            )
            if ok and "1" in (out or ""):
                return True
    return False


async def _ensure_mysql_panel_login(
    job: MigrationJob,
    svc: str,
    password: str,
    *,
    app_user: str,
    db_type: str = "mysql",
    db_name: str = "pasarguard",
    auth_passwords: list[str] | None = None,
) -> bool:
    """Sync MySQL roles to ``password`` and require TCP login as the panel app user."""
    if not password or not svc:
        return False
    synced = await _sync_mysql_passwords(
        job,
        svc,
        password,
        user=app_user or "pasarguard",
        db_type=db_type,
        db_name=db_name or "pasarguard",
        auth_passwords=auth_passwords,
        allow_skip_grant_recovery=True,
    )
    if not synced:
        job.log("MySQL panel-login ensure: role sync did not confirm")
        return False
    user = (app_user or "pasarguard").strip() or "pasarguard"
    if await _probe_mysql_tcp_login(
        job, svc, user=user, password=password,
        db_name=db_name or "pasarguard", db_type=db_type,
    ):
        job.log(
            f"MySQL panel login OK — {user}@127.0.0.1 TCP accepts panel password"
        )
        return True
    # One more skip-grant pass then re-probe (covers partial ALTER / missing host row).
    job.log(
        f"MySQL panel login: {user}@127.0.0.1 TCP still denied after sync — "
        "re-running skip-grant heal…"
    )
    synced2 = await _sync_mysql_passwords(
        job,
        svc,
        password,
        user=user,
        db_type=db_type,
        db_name=db_name or "pasarguard",
        auth_passwords=auth_passwords,
        allow_skip_grant_recovery=True,
    )
    if synced2 and await _probe_mysql_tcp_login(
        job, svc, user=user, password=password,
        db_name=db_name or "pasarguard", db_type=db_type,
    ):
        job.log(
            f"MySQL panel login OK after re-heal — {user}@127.0.0.1 TCP accepts password"
        )
        return True
    job.log(
        f"MySQL panel login FAILED — {user}@127.0.0.1 still Access denied "
        "with the password that will be written into .env"
    )
    return False


async def _sync_mysql_passwords(
    job: MigrationJob,
    svc: str,
    password: str,
    user: str = "root",
    db_type: str = "mysql",
    db_name: str = "pasarguard",
    auth_passwords: list[str] | None = None,
    *,
    allow_skip_grant_recovery: bool = True,
) -> bool:
    """Align MySQL/MariaDB root (and app user) passwords to the value we keep in .env.

    Tries every known root password candidate first (env + extras). Only if root is
    unreachable does it use temporary ``--skip-grant-tables`` recovery on the same
    data volume — never wipes MySQL data.
    """
    if not password or not svc:
        return False

    from app.services.db_auth import (
        build_mysql_role_password_sql,
        mysql_sync_auth_candidates,
        recover_mysql_passwords_via_skip_grants,
    )

    env_now = _read_current_env()
    if user and user != "root":
        app_user = user
    else:
        # Still align the panel app role even when caller syncs as root.
        app_user = (
            read_env_var(env_now, "DB_USER")
            or read_env_var(env_now, "MYSQL_USER")
            or "pasarguard"
        )

    sql = build_mysql_role_password_sql(
        password, app_user=app_user, db_name=db_name or "pasarguard",
    )
    auth_pwds = mysql_sync_auth_candidates(
        password,
        *(auth_passwords or []),
        env_text=env_now,
    )
    job.log(
        f"Syncing MySQL passwords on {svc} (app user={app_user}, "
        f"auth candidates={len(auth_pwds)})..."
    )
    last_out = ""
    for bin_name in _mysql_client_bins(db_type, svc):
        for auth_pwd in auth_pwds:
            ok, out = await _run(
                job,
                [
                    "docker", "compose", "exec", "-T",
                    "-e", f"MYSQL_PWD={auth_pwd}",
                    svc, bin_name, "-u", "root",
                    "-e", sql,
                ],
                cwd=str(PASARGUARD_DIR),
                timeout=60,
            )
            if ok:
                job.log(f"Synced MySQL passwords on {svc} ({bin_name})")
                return True
            last_out = out or last_out
        # Retry without assuming current password (fresh container / empty root)
        ok2, out2 = await _run(
            job,
            [
                "docker", "compose", "exec", "-T",
                svc, bin_name, "-u", "root",
                "-e", sql,
            ],
            cwd=str(PASARGUARD_DIR),
            timeout=60,
        )
        if ok2:
            job.log(f"Synced MySQL passwords on {svc} ({bin_name}, no-password retry)")
            return True
        last_out = out2 or last_out
    job.log(f"MySQL password sync note: {(last_out or '')[-300:]}")

    if not allow_skip_grant_recovery:
        return False

    async def _run_list(cmd, cwd=None, timeout=600):
        return await _run(job, cmd, cwd=cwd, timeout=timeout)

    return await recover_mysql_passwords_via_skip_grants(
        _run_list,
        service=svc,
        password=password,
        app_user=app_user,
        db_type=db_type,
        db_name=db_name or "pasarguard",
        compose_cwd=str(PASARGUARD_DIR),
        log=job.log,
    )


def parse_ts_post_restore_catalog_mismatch(text: str) -> tuple[str, str] | None:
    """Parse ``catalog version mismatch, expected "X" seen "Y"`` from post_restore."""
    m = re.search(
        r'catalog version mismatch,\s*expected\s+"([^"]+)"\s+seen\s+"([^"]+)"',
        text or "",
        re.I,
    )
    if not m:
        return None
    return m.group(1).strip(), m.group(2).strip()


def is_enospc_text(text: str) -> bool:
    low = (text or "").lower()
    return (
        "no space left on device" in low
        or "errno 28" in low
        or "[errno 28]" in low
        or "enospc" in low
    )


def disk_free_bytes(path: str | Path) -> int:
    try:
        return int(shutil.disk_usage(str(path)).free)
    except OSError:
        return -1


# Docker image pulls for Timescale layers routinely need multiple GB free.
_TS_PULL_MIN_FREE_BYTES = 3 * 1024 * 1024 * 1024


def assert_convert_prerequisites(
    *,
    backup_db: str,
    target_db: str,
    install_pwd: str,
    env_text: str | None = None,
) -> None:
    """Fail fast before sqlite→server / cross-DB convert with actionable tips."""
    if target_db == "sqlite":
        return
    if not (install_pwd or "").strip():
        if (backup_db or "").lower() == "sqlite":
            raise RuntimeError(
                f"Cannot convert sqlite → {target_db}: install database password "
                "is missing (POSTGRES_PASSWORD / MYSQL_ROOT_PASSWORD / DB_PASSWORD). "
                "Set the install secret in /opt/pasarguard/.env and retry — "
                "sqlite backups have no server password."
            )
        raise RuntimeError(
            f"Cannot convert {backup_db} → {target_db}: no install/target "
            "database password resolved. Align .env secrets with the live container."
        )
    # Soft hint only — container start happens next; empty URL is a common footgun.
    if env_text and target_db in ("postgresql", "timescaledb"):
        from app.services.env_migration import read_env_var as _rev

        url = (_rev(env_text, "SQLALCHEMY_DATABASE_URL") or "").lower()
        if url and "sqlite" in url:
            raise RuntimeError(
                f"Install .env still points SQLALCHEMY_DATABASE_URL at sqlite while "
                f"converting to {target_db}. Fix the install URL/engine before convert."
            )


def atomic_write_text(path: Path, content: str) -> None:
    """Write file atomically so a full disk never leaves an empty compose/env."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def restore_text_file(path: Path, content: str, *, label: str = "file") -> bool:
    """Best-effort restore of a text file after a failed mutation."""
    try:
        atomic_write_text(path, content)
        return True
    except OSError:
        # Last ditch: try non-atomic write so we at least put bytes back.
        try:
            path.write_text(content, encoding="utf-8")
            return True
        except OSError:
            return False


async def _read_pg_container_init_env(
    job: MigrationJob,
    svc: str,
) -> dict[str, str]:
    """Read POSTGRES_* from the running DB container (image init source of truth)."""
    out: dict[str, str] = {}
    for key in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"):
        ok, raw = await _run(
            job,
            _compose_argv("exec", "-T", svc, "printenv", key),
            cwd=str(PASARGUARD_DIR),
            timeout=15,
            quiet=True,
        )
        if not ok:
            continue
        val = (raw or "").strip().splitlines()
        if val and val[-1].strip():
            out[key] = val[-1].strip()
    return out


async def _read_mysql_container_init_env(
    job: MigrationJob,
    svc: str,
) -> dict[str, str]:
    """Read MYSQL_*/MARIADB_* from the running DB container (init source of truth)."""
    out: dict[str, str] = {}
    keys = (
        "MYSQL_ROOT_PASSWORD", "MYSQL_PASSWORD", "MYSQL_USER", "MYSQL_DATABASE",
        "MARIADB_ROOT_PASSWORD", "MARIADB_PASSWORD", "MARIADB_USER", "MARIADB_DATABASE",
        "DB_USER", "DB_PASSWORD", "DB_NAME",
    )
    for key in keys:
        ok, raw = await _run(
            job,
            _compose_argv("exec", "-T", svc, "printenv", key),
            cwd=str(PASARGUARD_DIR),
            timeout=15,
            quiet=True,
        )
        if not ok:
            continue
        val = (raw or "").strip().splitlines()
        if val and val[-1].strip():
            out[key] = val[-1].strip()
    return out


async def _resolve_mysql_client_bins(
    job: MigrationJob,
    svc: str,
    db_type: str,
) -> list[str]:
    """Prefer client binaries that actually exist in the live container."""
    preferred = _mysql_client_bins(db_type, svc)
    available: list[str] = []
    for bin_name in preferred:
        ok, _out = await _run(
            job,
            _compose_argv(
                "exec", "-T", svc, "sh", "-c",
                f"command -v {bin_name} >/dev/null 2>&1",
            ),
            cwd=str(PASARGUARD_DIR),
            timeout=15,
            quiet=True,
        )
        if ok:
            available.append(bin_name)
    return available or preferred


def _psql_exec_succeeded(ok: bool, out: str) -> bool:
    """Treat connection success with FATAL/ERROR lines as failure."""
    if not ok:
        return False
    low = (out or "").lower()
    if "fatal:" in low:
        return False
    # Ignore NOTICE; real SQL failures are ERROR:
    for line in (out or "").splitlines():
        s = line.strip().lower()
        if s.startswith("error:"):
            return False
    return True


def _compose_looks_usable(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    return "services:" in t.lower() or bool(re.search(r"^\s*\w+\s*:", t, re.M))


async def _resolve_running_db_container_id(job: MigrationJob, svc: str) -> str | None:
    """Find a running container id/name when ``docker compose exec`` is unusable."""
    from app.services.pasarguard_ops import _active_compose_paths, extract_docker_container_id

    paths = _active_compose_paths()
    if paths:
        ok, out = await _run(
            job,
            _compose_argv("ps", "-q", svc),
            cwd=str(PASARGUARD_DIR),
            timeout=20,
            quiet=True,
        )
        cid = extract_docker_container_id(out or "") if ok else ""
        if cid:
            return cid
    # Fallback: match running container names.
    ok2, out2 = await _run(
        job,
        ["docker", "ps", "--format", "{{.ID}} {{.Names}}"],
        timeout=20,
        quiet=True,
    )
    if not ok2:
        return None
    svc_l = (svc or "").lower()
    for line in (out2 or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        cid, name = parts[0], parts[1].lower()
        # docker ps --format {{.ID}} is already a short hex id
        if not extract_docker_container_id(cid):
            continue
        if svc_l and svc_l in name:
            return cid
        if "timescaledb" in name or "postgres" in name:
            if svc_l in ("timescaledb", "postgresql", "postgres"):
                return cid
    return None


async def _psql_in_db_container(
    job: MigrationJob,
    svc: str,
    *,
    user: str,
    password: str | None,
    database: str,
    sql: str,
    timeout: int = 30,
) -> tuple[bool, str]:
    """Run psql inside the DB container; fall back to ``docker exec`` if compose is broken."""
    cmd = _compose_argv("exec", "-T")
    if password is not None:
        cmd.extend(["-e", f"PGPASSWORD={password}"])
    cmd.extend(
        [
            svc, "psql", "-U", user, "-d", database,
            "-v", "ON_ERROR_STOP=0", "-At", "-c", sql,
        ]
    )
    ok, out = await _run(job, cmd, cwd=str(PASARGUARD_DIR), timeout=timeout, quiet=True)
    if ok or not _compose_exec_unusable(out or ""):
        return ok, out

    cid = await _resolve_running_db_container_id(job, svc)
    if not cid:
        return ok, out
    job.log(f"docker compose exec unusable — falling back to docker exec {cid[:12]}…")
    cmd2 = ["docker", "exec", "-i"]
    if password is not None:
        cmd2.extend(["-e", f"PGPASSWORD={password}"])
    cmd2.extend(
        [
            cid, "psql", "-U", user, "-d", database,
            "-v", "ON_ERROR_STOP=0", "-At", "-c", sql,
        ]
    )
    return await _run(job, cmd2, timeout=timeout, quiet=True)


def _compose_exec_unusable(text: str) -> bool:
    low = (text or "").lower()
    return (
        "empty compose file" in low
        or "no configuration file provided" in low
        or "compose.yaml" in low and "not found" in low
        or "no such service" in low
        or "cannot find" in low and "compose" in low
    )


async def _sync_pg_role_passwords(
    job: MigrationJob,
    svc: str,
    password: str,
    user: str,
    db_name: str,
) -> None:
    """Force DB roles to match live .env — fixes SASL auth after globals.sql restore."""
    if not password:
        return

    from app.services.db_auth import (
        build_postgres_auth_attempts,
        postgres_role_candidates,
        summarize_pg_auth_errors,
    )

    env_now = _read_current_env()
    container_env = await _read_pg_container_init_env(job, svc)
    roles = postgres_role_candidates(
        env_now,
        user,
        db_name,
        container_user=container_env.get("POSTGRES_USER"),
        include_postgres_fallback=True,
    )
    auth_attempts = build_postgres_auth_attempts(
        env_now,
        preferred_user=user,
        preferred_password=password,
        extra_users=(db_name, container_env.get("POSTGRES_USER")),
        container_user=container_env.get("POSTGRES_USER"),
        container_password=container_env.get("POSTGRES_PASSWORD"),
        include_trust=True,
    )
    # Prefer an admin session that can ALTER ROLE (try app DB then postgres).
    admin_dbs = []
    for d in (db_name, container_env.get("POSTGRES_DB"), "pasarguard", "postgres"):
        if d and d not in admin_dbs:
            admin_dbs.append(d)

    lit = _sql_literal(password)
    sync_errors: list[tuple[str, str]] = []
    synced_any = False
    failed_roles: list[str] = []
    for role in roles:
        sql = f'ALTER ROLE "{role}" WITH PASSWORD {lit};'
        synced = absent = False
        for auth_user, auth_pwd in auth_attempts:
            for admin_db in admin_dbs:
                ok, out = await _psql_in_db_container(
                    job, svc,
                    user=auth_user,
                    password=auth_pwd,
                    database=admin_db,
                    sql=sql,
                    timeout=30,
                )
                if _psql_exec_succeeded(ok, out):
                    job.log(f"Synced password for role {role} (as {auth_user})")
                    synced = True
                    synced_any = True
                    break
                # Logged in, but there is no such role (PasarGuard only makes DB_USER).
                absent = bool(re.search(rf'ERROR:\s+role "{re.escape(role)}" does not exist', out or ""))
                if absent:
                    break
                err = extract_psql_errors(out or "")[:240] or (out or "")[-240:]
                if err:
                    sync_errors.append((auth_user, err))
            if synced or absent:
                break
        if not synced and not absent:
            failed_roles.append(role)
            job.log(
                f"Could not sync password for role {role}: "
                f"{summarize_pg_auth_errors(sync_errors[-6:]) or 'all auth attempts failed'}"
            )

    if failed_roles or not synced_any:
        from app.services.db_auth import force_align_postgres_password

        class _TrustMini:
            def __init__(self, j: MigrationJob):
                self.job = j

            async def _run_cmd(self, cmd, cwd=None, timeout=600, *, quiet: bool = False):
                return await _run(self.job, cmd, cwd=cwd, timeout=timeout, quiet=quiet)

        job.log(
            "Falling back to PostgreSQL password auto-heal "
            f"(trust then single-user) for {len(failed_roles) or len(roles)} role(s)..."
        )
        recovered = await force_align_postgres_password(
            _TrustMini(job),
            svc,
            env_now,
            password=password,
            admin_users=[u for u, _ in auth_attempts] or roles,
        )
        if recovered:
            job.log("Password auto-heal aligned roles to .env password")
            try:
                from app.services.db_auth import refresh_pgbouncer_if_stale

                class _PgbMini:
                    def __init__(self, j: MigrationJob):
                        self.job = j

                    async def _run_cmd(self, cmd, cwd=None, timeout=600, *, quiet: bool = False):
                        return await _run(self.job, cmd, cwd=cwd, timeout=timeout, quiet=quiet)

                eng = "timescaledb" if "timescale" in (svc or "").lower() else "postgresql"
                await refresh_pgbouncer_if_stale(
                    _PgbMini(job),
                    eng,
                    env_text=env_now,
                    password=password,
                    force=True,
                )
            except Exception as pgb_exc:
                job.log(f"PgBouncer refresh after role sync note: {pgb_exc}")
        else:
            job.log("Password auto-heal could not align all roles")
    else:
        # Sync succeeded without trust fallback — still force-refresh PgBouncer so
        # panel :6432 cannot keep a stale SCRAM cache after convert/restore.
        try:
            from app.services.db_auth import refresh_pgbouncer_if_stale

            class _PgbMini2:
                def __init__(self, j: MigrationJob):
                    self.job = j

                async def _run_cmd(self, cmd, cwd=None, timeout=600, *, quiet: bool = False):
                    return await _run(self.job, cmd, cwd=cwd, timeout=timeout, quiet=quiet)

            eng = "timescaledb" if "timescale" in (svc or "").lower() else "postgresql"
            await refresh_pgbouncer_if_stale(
                _PgbMini2(job),
                eng,
                env_text=env_now,
                password=password,
                force=True,
            )
        except Exception as pgb_exc:
            job.log(f"PgBouncer refresh after role sync note: {pgb_exc}")
    # PgBouncer recreate also happens after finalize when credentials in .env are canonical.


async def _ensure_timescaledb_not_in_restore_mode(
    job: MigrationJob,
    password: str,
    user: str,
    db_name: str,
    *,
    from_convert: bool = False,
) -> None:
    """Guard against TimescaleDB being stuck in restore mode before panel start.

    ``from_convert``: data arrived via cross-DB INSERT copy (e.g. mysql→timescaledb),
    so ``timescaledb_pre_restore()`` was never called on the live DB. There is
    nothing to "post restore" unless the GUC is positively on — an inconclusive
    probe must not become a fatal error. The extension version is still realigned.

    If timescaledb_pre_restore() was called but post_restore() was never
    confirmed, the extension keeps the DB in maintenance mode and PasarGuard
    silently crashes on every connect attempt — producing a restart loop with
    no visible error in panel logs (often stops right after alembic Context).

    Strategy:
    1. Auth via .env + container POSTGRES_* + local socket trust (not only postgres).
    2. Clear restore mode on the app DB and every other connectable DB that is on.
    3. ``timescaledb_post_restore()`` (twice — known Timescale GUC quirk).
    4. On catalog version mismatch: align image to the dump catalog version (no wipe).
    5. Emergency ``ALTER DATABASE … RESET/SET timescaledb.restoring`` + session SET.
    6. Re-verify on a fresh connection; only hard-fail if still on.
    """
    from app.services.db_auth import (
        build_postgres_auth_attempts,
        summarize_pg_auth_errors,
    )

    svc = await _detect_db_container(job, "timescaledb") or await _detect_db_container(job, "postgresql")
    if not svc:
        return

    check_sql = "SELECT current_setting('timescaledb.restoring', true);"
    post_sql = "SELECT timescaledb_post_restore();"
    # Emergency clear mirrors what post_restore does for the GUC when the function
    # itself cannot run (permission / catalog check) — enough to stop panel death.
    emergency_sql = (
        "DO $ts$ DECLARE db text := current_database(); BEGIN "
        "EXECUTE format('ALTER DATABASE %I RESET timescaledb.restoring', db); "
        "EXECUTE format('ALTER DATABASE %I SET timescaledb.restoring = %L', db, 'off'); "
        "EXCEPTION WHEN OTHERS THEN "
        "EXECUTE format('ALTER DATABASE %I SET timescaledb.restoring = %L', db, 'off'); "
        "END $ts$; "
        "SET timescaledb.restoring TO off;"
    )
    grant_sql_tmpl = 'ALTER ROLE "{role}" WITH SUPERUSER;'

    dbn = (db_name or "").strip() or "pasarguard"
    env_now = _read_current_env()
    container_env = await _read_pg_container_init_env(job, svc)
    auth_attempts = build_postgres_auth_attempts(
        env_now,
        preferred_user=user,
        preferred_password=password,
        extra_users=(dbn, container_env.get("POSTGRES_USER")),
        container_user=container_env.get("POSTGRES_USER"),
        container_password=container_env.get("POSTGRES_PASSWORD"),
        include_trust=True,
    )
    if not auth_attempts:
        auth_attempts = [(user or "pasarguard", password or None)]

    async def _try(
        sql: str,
        auth_user: str,
        auth_pwd: str | None,
        database: str,
        *,
        timeout: int = 20,
    ) -> tuple[bool, str]:
        ok, out = await _psql_in_db_container(
            job, svc,
            user=auth_user,
            password=auth_pwd,
            database=database,
            sql=sql,
            timeout=timeout,
        )
        return _psql_exec_succeeded(ok, out), out

    async def _find_auth_for_db(database: str) -> tuple[tuple[str, str | None] | None, str, list[tuple[str, str]]]:
        errors: list[tuple[str, str]] = []
        restoring_val = ""
        for auth_user, auth_pwd in auth_attempts:
            ok, out = await _try(check_sql, auth_user, auth_pwd, database, timeout=20)
            if not ok:
                err = extract_psql_errors(out or "")[:240] or (out or "")[-240:]
                if err:
                    errors.append((auth_user, err))
                continue
            val = (out or "").strip().splitlines()
            restoring_val = val[-1].strip().lower() if val else ""
            return (auth_user, auth_pwd), restoring_val, errors
        return None, restoring_val, errors

    async def _list_databases(seed_auth: tuple[str, str | None] | None) -> list[str]:
        dbs = [dbn]
        order = list(auth_attempts)
        if seed_auth is not None:
            order = [seed_auth] + [a for a in auth_attempts if a != seed_auth]
        list_sql = (
            "SELECT datname FROM pg_database "
            "WHERE datallowconn AND NOT datistemplate ORDER BY 1;"
        )
        for auth_user, auth_pwd in order:
            for probe_db in (dbn, "postgres", container_env.get("POSTGRES_DB") or "pasarguard"):
                if not probe_db:
                    continue
                ok, out = await _try(list_sql, auth_user, auth_pwd, probe_db, timeout=20)
                if not ok:
                    continue
                found = []
                for line in (out or "").splitlines():
                    name = line.strip()
                    if name and re.match(r"^[A-Za-z_][A-Za-z0-9_$]*$", name):
                        found.append(name)
                if found:
                    # App DB first, then the rest.
                    ordered = [dbn] + [d for d in found if d != dbn]
                    return list(dict.fromkeys(ordered))
        return dbs

    async def _promote_superuser(working: tuple[str, str | None], database: str) -> None:
        role = working[0]
        sql = grant_sql_tmpl.format(role=role.replace('"', '""'))
        for auth_user, auth_pwd in auth_attempts:
            ok, _out = await _try(sql, auth_user, auth_pwd, database, timeout=20)
            if ok:
                job.log(f"Granted SUPERUSER to role {role} (as {auth_user}) for post_restore")
                return

    async def _run_post_restore(
        database: str,
        attempts: list[tuple[str, str | None]],
    ) -> tuple[bool, tuple[str, str | None] | None, list[tuple[str, str]], str | None]:
        """Returns cleared, working_auth, errors, catalog_seen_version."""
        errors: list[tuple[str, str]] = []
        catalog_seen: str | None = None
        # Bound the whole call: with many role/password attempts a locked DB would
        # otherwise cost 45 s per attempt, per call (minutes in total).
        deadline = time.monotonic() + 120
        for auth_user, auth_pwd in attempts:
            if time.monotonic() >= deadline:
                errors.append((auth_user, "post_restore attempts stopped: 120 s budget exhausted"))
                break
            ok, out = await _try(post_sql, auth_user, auth_pwd, database, timeout=45)
            if ok:
                job.log(f"TimescaleDB restore mode cleared successfully on {database} (as {auth_user})")
                return True, (auth_user, auth_pwd), errors, catalog_seen
            err = extract_psql_errors(out or "")[:400] or (out or "")[-400:]
            if err:
                errors.append((auth_user, err))
            mismatch = parse_ts_post_restore_catalog_mismatch(out or "")
            if mismatch:
                # Align to the catalog version stored in the restored dump ("seen").
                # A version mismatch is role-independent: other roles would fail
                # identically, so stop instead of burning time on them.
                catalog_seen = mismatch[1]
                break
        return False, None, errors, catalog_seen

    async def _emergency_clear(
        database: str,
        attempts: list[tuple[str, str | None]],
    ) -> tuple[bool, tuple[str, str | None] | None, list[tuple[str, str]]]:
        errors: list[tuple[str, str]] = []
        for auth_user, auth_pwd in attempts:
            ok, out = await _try(emergency_sql, auth_user, auth_pwd, database, timeout=30)
            if ok:
                job.log(f"Emergency cleared timescaledb.restoring on {database} (as {auth_user})")
                return True, (auth_user, auth_pwd), errors
            err = extract_psql_errors(out or "")[:240] or (out or "")[-240:]
            if err:
                errors.append((auth_user, err))
        return False, None, errors

    async def _confirm_off(
        database: str,
        preferred: tuple[str, str | None] | None,
    ) -> tuple[bool, str]:
        order = list(auth_attempts)
        if preferred is not None:
            order = [preferred] + [a for a in auth_attempts if a != preferred]
        for auth_user, auth_pwd in order:
            ok, out = await _try(check_sql, auth_user, auth_pwd, database, timeout=20)
            if not ok:
                continue
            val = (out or "").strip().splitlines()
            after = val[-1].strip().lower() if val else ""
            return True, after
        return False, ""

    ext_ver_sql = (
        "SELECT COALESCE((SELECT extversion FROM pg_extension WHERE extname='timescaledb'),'') "
        "|| '|' || COALESCE((SELECT default_version FROM pg_available_extensions "
        "WHERE name='timescaledb'),'');"
    )

    async def _heal_extension(
        database: str,
        attempts: list[tuple[str, str | None]],
        *,
        restart: bool = False,
    ) -> bool:
        """Realign the installed extension with the image library (no data wipe).

        Returns True when something was changed (caller should retry post_restore).
        ``restart`` reloads the preloaded library after an image/tag change.
        """
        if restart:
            ok_r, out_r = await _compose(job, "restart", svc, timeout=180)
            if not ok_r:
                job.log(f"Timescale container restart failed: {(out_r or '')[-200:]}")
                return False
            job.log("Restarted TimescaleDB container to reload the extension library")
            for _ in range(30):
                for auth_user, auth_pwd in attempts:
                    ok_p, _out = await _try(check_sql, auth_user, auth_pwd, database, timeout=20)
                    if ok_p:
                        return True
                await asyncio.sleep(2)
            return True

        installed = available = ""
        for auth_user, auth_pwd in attempts:
            ok_v, out_v = await _try(ext_ver_sql, auth_user, auth_pwd, database, timeout=20)
            if not ok_v:
                continue
            lines = (out_v or "").strip().splitlines()
            parts = lines[-1].strip().split("|") if lines else []
            if len(parts) == 2:
                installed, available = parts[0].strip(), parts[1].strip()
                break
        if available and not installed:
            job.log(f"timescaledb extension missing on {database} — creating {available}")
            sql = "CREATE EXTENSION IF NOT EXISTS timescaledb;"
        elif installed and available and installed != available:
            job.log(
                f"timescaledb extension on {database} is {installed} but image ships "
                f"{available} — running ALTER EXTENSION UPDATE"
            )
            sql = "ALTER EXTENSION timescaledb UPDATE;"
        else:
            return False
        for auth_user, auth_pwd in attempts:
            ok_u, out_u = await _try(sql, auth_user, auth_pwd, database, timeout=60)
            if ok_u:
                return True
            err = extract_psql_errors(out_u or "")[:240] or (out_u or "")[-240:]
            if err:
                job.log(f"timescaledb extension realign note ({auth_user}): {err}")
        return False

    async def _clear_one_database(database: str) -> None:
        working, restoring, check_errors = await _find_auth_for_db(database)
        if from_convert and restoring != "on":
            job.log(
                f"TimescaleDB restore mode on {database}: {restoring or 'inconclusive'} — "
                "cross-DB convert never entered restore mode, skipping post_restore"
            )
            if working is not None:
                ordered = [working] + [a for a in auth_attempts if a != working]
                await _heal_extension(database, ordered)
            else:
                # GUC unreadable (auth/probe failed): cannot prove it is off, so
                # force it off best-effort — never fatal on the convert path.
                emerg_ok, _auth, _errs = await _emergency_clear(database, list(auth_attempts))
                if not emerg_ok:
                    job.log(
                        f"restore-mode state on {database} could not be verified or cleared "
                        "(convert path) — continuing"
                    )
            return
        need_post = restoring == "on" or working is None
        if not need_post:
            job.log(f"TimescaleDB restore mode on {database}: {restoring or 'off/n/a'} — OK")
            return

        if restoring == "on":
            job.log(f"TimescaleDB {database} is still in restore mode — clearing now")
        else:
            job.log(
                f"TimescaleDB restore-mode check inconclusive on {database} — "
                "forcing post_restore / emergency clear"
            )
            if check_errors:
                job.log(f"restore-mode check notes ({database}):\n{summarize_pg_auth_errors(check_errors)}")

        attempts = list(auth_attempts)
        if working is not None:
            attempts = [working] + [a for a in auth_attempts if a != working]
            # Reading the GUC does not require SUPERUSER; post_restore does.
            await _promote_superuser(working, database)

        cleared, used_auth, post_errors, catalog_seen = await _run_post_restore(database, attempts)

        # Known Timescale quirk: first post_restore may leave GUC visible as on.
        if cleared:
            ok_c, after = await _confirm_off(database, used_auth)
            if ok_c and after == "on":
                job.log(f"timescaledb.restoring still on in {database} after first post_restore — retrying")
                cleared2, used_auth2, post_errors2, catalog_seen2 = await _run_post_restore(database, attempts)
                catalog_seen = catalog_seen or catalog_seen2
                post_errors.extend(post_errors2)
                if cleared2:
                    used_auth = used_auth2 or used_auth
                    cleared = True
                else:
                    cleared = False

        if not cleared and catalog_seen:
            # Cheapest fix first: ALTER EXTENSION UPDATE, then reload the library by
            # restarting the container. No image pull, no data wipe.
            for restart in (False, True):
                if not await _heal_extension(database, attempts, restart=restart):
                    continue
                cleared, used_auth, post_errors2, _ = await _run_post_restore(database, attempts)
                post_errors.extend(post_errors2)
                if cleared:
                    job.log(f"post_restore succeeded on {database} after extension realign")
                    break

        if not cleared:
            # post_restore failed. Unblock the panel first (GUC clear needs no image
            # pull), then ALWAYS try to pin the image to the dump's Timescale version
            # automatically — whether or not the error text parsed as a catalog
            # mismatch, and whether or not the emergency clear worked.
            if catalog_seen:
                job.log(
                    f"timescaledb_post_restore catalog mismatch on {database} "
                    f"(dump catalog {catalog_seen}) — emergency-clearing restoring GUC first"
                )
            emerg_ok, emerg_auth, emerg_errors = await _emergency_clear(database, attempts)
            post_errors.extend(emerg_errors)
            if emerg_ok:
                cleared = True
                used_auth = emerg_auth or used_auth

            target_ver = parse_timescale_wanted([catalog_seen]) if catalog_seen else None
            if not target_ver:
                # Error text did not name the version: the restored catalog's
                # extversion is the dump's version. Only realign when the image's
                # library really differs — otherwise (e.g. a permission error) a
                # multi-GB pull and compose retag would change nothing useful.
                for auth_user, auth_pwd in attempts:
                    ok_v, out_v = await _try(ext_ver_sql, auth_user, auth_pwd, database, timeout=20)
                    if not ok_v:
                        continue
                    lines = (out_v or "").strip().splitlines()
                    parts = lines[-1].strip().split("|") if lines else []
                    if len(parts) == 2 and re.match(r"^\d+\.\d+(\.\d+)?$", parts[0].strip()):
                        if parts[1].strip() != parts[0].strip():
                            target_ver = parts[0].strip()
                        else:
                            job.log(
                                f"Image library already matches dump version {parts[0].strip()} — "
                                "failure is not a version mismatch, skipping image align"
                            )
                        break
            if target_ver:
                free_now = disk_free_bytes("/var/lib")
                if 0 <= free_now < _TS_PULL_MIN_FREE_BYTES:
                    disk_note = (
                        f"Not enough disk to pull TimescaleDB {target_ver}: "
                        f"{free_now // (1024 * 1024)} MiB free under /var/lib, need ≥ "
                        f"{_TS_PULL_MIN_FREE_BYTES // (1024 * 1024)} MiB — free space "
                        "(e.g. `docker system prune`) and retry."
                    )
                    job.log(disk_note)
                    post_errors.append(("disk", disk_note))
                    target_ver = None
            if target_ver:
                job.log(
                    f"Auto-aligning TimescaleDB image to dump version {target_ver} "
                    "(no data wipe)"
                )
                try:
                    await _align_timescaledb_image(job, target_ver, wipe_data=False)
                except Exception as e:
                    job.log(f"Timescale image auto-align failed (continuing): {e}")
                else:
                    ok2, used2, post_errors2, _ = await _run_post_restore(database, attempts)
                    post_errors.extend(post_errors2)
                    if ok2:
                        cleared, used_auth = True, used2 or used_auth
                        ok_c, after = await _confirm_off(database, used_auth)
                        if ok_c and after == "on":
                            await _run_post_restore(database, attempts)
            else:
                job.log(
                    f"No TimescaleDB image/dump version mismatch found on {database} — "
                    "image auto-align skipped"
                )

        if not cleared:
            emerg_ok, emerg_auth, emerg_errors = await _emergency_clear(database, attempts)
            post_errors.extend(emerg_errors)
            if emerg_ok:
                cleared = True
                used_auth = emerg_auth or used_auth
                # Best-effort: still call post_restore once workers can start.
                await _run_post_restore(database, attempts)

        if not cleared:
            disk_errs = [e for e in post_errors if e[0] == "disk"]
            post_errors = [e for e in post_errors if e[0] != "disk"]
            detail = summarize_pg_auth_errors(post_errors or check_errors) or "all clear attempts failed"
            if disk_errs:
                detail = disk_errs[0][1] + "\n" + detail
            tried = ", ".join(dict.fromkeys(u for u, _ in attempts))
            if restoring == "on" or working is None:
                raise RuntimeError(
                    "TimescaleDB is stuck in restoring=on and timescaledb_post_restore() failed.\n"
                    f"Database: {database}\n"
                    f"Tried roles: {tried}\n"
                    f"{detail}\n"
                    "PasarGuard would crash silently after alembic Context — refusing to continue."
                )
            job.log(f"timescaledb_post_restore warning on {database}: {detail}")
            return

        ok_c, after = await _confirm_off(database, used_auth)
        if ok_c and after == "on":
            # Last resort emergency if post claimed success but DB setting remains.
            emerg_ok, emerg_auth, _ = await _emergency_clear(database, attempts)
            if emerg_ok:
                ok_c, after = await _confirm_off(database, emerg_auth or used_auth)
            if ok_c and after == "on":
                raise RuntimeError(
                    "TimescaleDB timescaledb.restoring is still on after post_restore — "
                    f"database={database}. Panel would die silently. Refusing to mark restore as success."
                )
        if ok_c:
            job.log(f"TimescaleDB restore mode confirmed clear on {database} ({after or 'off/n/a'})")
        else:
            job.log(
                f"TimescaleDB clear on {database} succeeded; could not re-confirm GUC (auth) — continuing"
            )

    seed_auth, seed_restoring, _ = await _find_auth_for_db(dbn)
    databases = await _list_databases(seed_auth)
    # If the app DB is on, always clear it; also clear any other DB still on.
    targets: list[str] = []
    for database in databases:
        if database == dbn:
            targets.append(database)
            continue
        _auth, restoring, _errs = await _find_auth_for_db(database)
        if restoring == "on":
            targets.append(database)
    if not targets:
        targets = [dbn]

    if seed_restoring != "on" and seed_auth is not None and targets == [dbn]:
        # Fast path already confirmed off above in _clear_one when we call it —
        # still invoke for consistent logging.
        pass

    for database in targets:
        await _clear_one_database(database)


async def _prepare_panel_boot_after_finalize(
    job: MigrationJob,
    mini: _RestoreMini,
    final_engine: str,
    verify_pass: str,
    verify_user: str,
    verify_db: str,
    *,
    from_convert: bool = False,
) -> tuple[str, str, str]:
    """Prevent panel startup failures: sync DB, PgBouncer, Timescale GUC, NATS."""
    from app.services.db_auth import (
        refresh_pgbouncer_if_stale,
        resolve_live_admin_connection,
        sync_postgres_roles_to_app_password,
    )
    from app.services.env_migration import parse_sqlalchemy_url, read_env_var
    from app.services.multiworker_stack import (
        align_nats_env_for_compose,
        detect_multiworker_stack,
        ensure_nats_ready,
    )

    env_now = _read_current_env()
    url = read_env_var(env_now, "SQLALCHEMY_DATABASE_URL") or ""
    parsed = parse_sqlalchemy_url(url, env_now) if url else {}

    verify_user = (
        read_env_var(env_now, "DB_USER")
        or read_env_var(env_now, "POSTGRES_USER")
        or parsed.get("user")
        or verify_user
    )
    verify_pass = (
        read_env_var(env_now, "POSTGRES_PASSWORD")
        or read_env_var(env_now, "DB_PASSWORD")
        or parsed.get("password")
        or verify_pass
    )
    verify_db = (
        read_env_var(env_now, "DB_NAME")
        or parsed.get("database")
        or verify_db
    )

    if final_engine in ("postgresql", "timescaledb") and verify_pass:
        job.log(
            "Preparing PostgreSQL/Timescale for panel boot "
            f"(user={verify_user}, db={verify_db})..."
        )
        try:
            admin = await resolve_live_admin_connection(mini, final_engine, env_text=env_now)
        except RuntimeError as probe_err:
            from app.services.db_auth import force_align_postgres_password
            from app.services.pasarguard_ops import resolve_db_service

            job.log(
                f"Live admin probe: {probe_err} — "
                "auto-healing install password onto live roles before panel boot"
            )
            svc = resolve_db_service(final_engine) or "timescaledb"
            recovered = await force_align_postgres_password(
                mini,
                svc,
                env_now,
                password=verify_pass,
                admin_users=[verify_user, "postgres"],
            )
            if recovered:
                try:
                    admin = await resolve_live_admin_connection(
                        mini, final_engine, env_text=env_now,
                    )
                except RuntimeError:
                    admin = {
                        "user": verify_user,
                        "password": verify_pass,
                        "database": verify_db,
                    }
            else:
                job.log("Password auto-heal unavailable — syncing with finalized password")
                admin = {
                    "user": verify_user,
                    "password": verify_pass,
                    "database": verify_db,
                }
        synced = await sync_postgres_roles_to_app_password(
            mini,
            final_engine,
            admin,
            env_text=env_now,
            password=verify_pass,
        )
        if not synced:
            job.log("PostgreSQL role sync note: no roles updated (may already match)")
        await refresh_pgbouncer_if_stale(
            mini,
            final_engine,
            env_text=env_now,
            user=verify_user,
            password=verify_pass,
            database=verify_db,
            force=True,
        )
        await _ensure_timescaledb_not_in_restore_mode(
            job, verify_pass, verify_user, verify_db,
            from_convert=from_convert,
        )
    elif final_engine in ("mysql", "mariadb") and verify_pass:
        svc = await _detect_db_container(job, final_engine)
        if svc:
            # Keep sync-only here (convert + same-engine). Same-engine already
            # proved TCP earlier; convert must not gain a new hard-fail gate.
            await _sync_mysql_passwords(
                job,
                svc,
                verify_pass,
                user=verify_user,
                db_type=final_engine,
                db_name=verify_db,
            )

    stack = detect_multiworker_stack(env_now)
    if stack.get("uses_nats") or int(stack.get("uvicorn_workers") or 1) > 1:
        aligned = align_nats_env_for_compose(env_now)
        if aligned != env_now:
            PASARGUARD_ENV.write_text(aligned, encoding="utf-8")
            env_now = aligned
            job.log("Re-aligned NATS settings in .env before panel boot")
            stack = detect_multiworker_stack(env_now)
    if stack.get("uses_nats"):
        await ensure_nats_ready(job, force_recreate=False, required=True)

    return verify_pass, verify_user, verify_db


async def _maybe_cross_db_after_restore(
    job: MigrationJob,
    params: dict,
    backup_db: str,
    target_db: str,
    password: str,
    user: str,
    db_name: str,
    source_path: str | None = None,
    *,
    install_env_snapshot: str | None = None,
) -> tuple[str, dict, dict]:
    """Convert restored backup engine → installed PasarGuard DB (auto)."""
    if not target_db or backup_db == target_db or soft_db_family(backup_db, target_db):
        return target_db or backup_db, {}, {}

    job.set_progress(85, f"Converting {backup_db} → {target_db}…")
    job.log(f"Auto DB convert: {backup_db} → {target_db}")

    # Silence compose ${PGADMIN_*} interpolation warnings before any
    # ``docker compose ps -q`` (those warnings previously poisoned container ids).
    try:
        from app.services.env_migration import silence_compose_pgadmin_warnings

        if silence_compose_pgadmin_warnings(install_env=install_env_snapshot):
            job.log("Filled missing PGADMIN_EMAIL/PASSWORD defaults (compose noise)")
    except Exception as e:
        job.log(f"PGADMIN defaults note: {e}")

    # Resolve source path for two-phase engine
    path = source_path
    if not path:
        if backup_db == "sqlite":
            path = str(PASARGUARD_DATA / "db.sqlite3")
        else:
            path = ""
    if backup_db == "sqlite" and (not path or not Path(path).exists()):
        path = str(PASARGUARD_DATA / "db.sqlite3")
    if not path or not Path(path).exists():
        raise RuntimeError(
            f"Cannot convert {backup_db} → {target_db}: source file missing ({path or 'n/a'})"
        )

    try:
        from app.services.native_migration.cross_db import run_cross_db_migration
        from app.services.db_auth import migration_params_from_connection

        class _Mini:
            def __init__(self, j, p):
                self.job = j
                self.params = p
                self.copy_stats = {}
                self.copy_report = {}

            async def _run_cmd(self, cmd, cwd=None, timeout=600, *, quiet: bool = False):
                if isinstance(cmd, str):
                    proc = await asyncio.create_subprocess_shell(
                        cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        cwd=cwd,
                        start_new_session=True,
                    )
                    out_b, _ = await proc.communicate()
                    out = (out_b or b"").decode("utf-8", errors="replace")
                    return proc.returncode == 0, out
                ok, out = await _run(
                    self.job, cmd, cwd=cwd, timeout=timeout, quiet=quiet
                )
                return ok, out or ""

        # Prefer install .env for target auth — merged backup .env often still has
        # Timescale/Postgres secrets and incomplete MYSQL_* until finalize.
        # SQLite backups have NO server password — never resolve target auth from
        # the post-merge live .env (backup-base); use install snapshot only.
        from app.services.db_auth import (
            ensure_target_auth_ready,
            install_auth_env_for_convert,
            install_server_password,
        )

        env_text = install_auth_env_for_convert(
            backup_db=backup_db,
            target_db=target_db,
            install_env_snapshot=install_env_snapshot,
            live_env=_read_current_env(),
        )
        install_pwd = (
            password
            or install_server_password(env_text, target_db)
            or install_server_password(install_env_snapshot, target_db)
            or ""
        )
        assert_convert_prerequisites(
            backup_db=backup_db,
            target_db=target_db,
            install_pwd=install_pwd,
            env_text=env_text or install_env_snapshot,
        )
        if backup_db == "sqlite":
            job.log(
                f"Source is sqlite (no DB password) — authenticating {target_db} "
                "with install credentials / container init only"
            )
        svc: str | None = None
        if target_db != "sqlite":
            svc = "timescaledb" if target_db == "timescaledb" else await _detect_db_container(job, target_db)
            if svc:
                # MySQL/MariaDB installs have no pgbouncer — only start services that exist
                extras = ("pgbouncer",) if target_db in ("postgresql", "timescaledb") else ()
                await _compose_up_services(job, svc, *extras, timeout=300)
                await asyncio.sleep(5)
            probe_mini = _Mini(job, {"target_db": target_db, "_auto_db_credentials": True})

            try:
                admin = await ensure_target_auth_ready(
                    probe_mini,
                    target_db,
                    env_text=env_text,
                    password=install_pwd or None,
                )
            except RuntimeError as probe_err:
                # Non-sqlite: live merged .env may have updated secrets.
                # Sqlite: never fall back to live (backup has no password) —
                # retry once more with install snapshot + explicit install password.
                if backup_db == "sqlite":
                    job.log(
                        f"Install auth failed for sqlite→{target_db} ({probe_err}) — "
                        "retrying install credentials + container trust/skip-grant heal"
                    )
                    retry_env = install_auth_env_for_convert(
                        backup_db=backup_db,
                        target_db=target_db,
                        install_env_snapshot=install_env_snapshot or env_text,
                        live_env=None,
                    )
                    admin = await ensure_target_auth_ready(
                        probe_mini,
                        target_db,
                        env_text=retry_env,
                        password=install_pwd or None,
                    )
                elif install_env_snapshot:
                    job.log(
                        f"Install-snapshot auth failed ({probe_err}) — "
                        "retrying with live .env + full heal"
                    )
                    admin = await ensure_target_auth_ready(
                        probe_mini,
                        target_db,
                        env_text=_read_current_env(),
                        password=install_pwd or None,
                    )
                else:
                    raise
            # Keep legacy sync helpers as a second pass for container-init secrets
            # that ensure_target_auth_ready already covered — no-op when already aligned.
            sync_pwd = admin.get("password") or install_pwd or ""
            if target_db in ("postgresql", "timescaledb"):
                await _sync_pg_role_passwords(
                    job,
                    svc or "timescaledb",
                    sync_pwd,
                    admin.get("user") or "postgres",
                    db_name or "pasarguard",
                )
            elif target_db in ("mysql", "mariadb") and svc:
                await _sync_mysql_passwords(
                    job,
                    svc,
                    sync_pwd,
                    user=admin.get("user") or "root",
                    db_type=target_db,
                    db_name=db_name or "pasarguard",
                )
            mig_params = migration_params_from_connection(backup_db, target_db, admin)
        else:
            mig_params: dict = {
                "source_db": backup_db,
                "target_db": target_db,
                "target_db_user": user,
                "target_db_password": password,
                "target_db_name": db_name or "pasarguard",
            }

        mig_params["_auto_db_credentials"] = True
        # Restore convert normally must not soft-skip incomplete users/templates —
        # partial copy after DROP SCHEMA leaves an empty/broken panel.
        # stronger_heal (explicit retry) allows skip-bad + aggressive usage shrink.
        stronger = bool(params.get("stronger_heal"))
        mig_params["skip_bad_user_rows"] = bool(stronger)
        mig_params["stronger_heal"] = stronger
        mini = _Mini(job, mig_params)
        try:
            await run_cross_db_migration(mini, path, backup_db, target_db)
        except Exception as copy_err:
            # One automatic auth heal + retry (SASL / Access denied mid-convert).
            if (
                target_db == "sqlite"
                or mig_params.get("_auth_healed_once")
                or not is_auth_failure_text(str(copy_err))
            ):
                raise
            job.log(
                "Convert hit database authentication failure — auto-healing "
                "credentials and retrying convert once..."
            )
            mig_params["_auth_healed_once"] = True
            heal_env = install_auth_env_for_convert(
                backup_db=backup_db,
                target_db=target_db,
                install_env_snapshot=install_env_snapshot,
                live_env=None if backup_db == "sqlite" else _read_current_env(),
            )
            heal_mini = _Mini(job, {"target_db": target_db, "_auto_db_credentials": True})
            heal_pwd = (
                install_pwd
                or password
                or install_server_password(heal_env, target_db)
                or ""
            )
            admin = await ensure_target_auth_ready(
                heal_mini,
                target_db,
                env_text=heal_env,
                password=heal_pwd or None,
            )
            if target_db in ("postgresql", "timescaledb"):
                heal_svc = svc or (
                    "timescaledb" if target_db == "timescaledb"
                    else await _detect_db_container(job, target_db)
                )
                if heal_svc:
                    await _sync_pg_role_passwords(
                        job,
                        heal_svc,
                        admin.get("password") or heal_pwd or "",
                        admin.get("user") or "postgres",
                        db_name or "pasarguard",
                    )
            elif target_db in ("mysql", "mariadb"):
                heal_svc = svc or await _detect_db_container(job, target_db)
                if heal_svc:
                    await _sync_mysql_passwords(
                        job,
                        heal_svc,
                        admin.get("password") or heal_pwd or "",
                        user=admin.get("user") or "root",
                        db_type=target_db,
                        db_name=db_name or "pasarguard",
                    )
            mig_params = migration_params_from_connection(backup_db, target_db, admin)
            mig_params["_auto_db_credentials"] = True
            mig_params["_auth_healed_once"] = True
            mig_params["skip_bad_user_rows"] = bool(stronger)
            mig_params["stronger_heal"] = stronger
            mini = _Mini(job, mig_params)
            await run_cross_db_migration(mini, path, backup_db, target_db)
        stats = getattr(mini, "copy_stats", None) or {}
        report = getattr(mini, "copy_report", None) or {}
        # Remember credentials that actually worked during convert
        if target_db != "sqlite":
            report["live_admin"] = {
                "user": mig_params.get("target_db_user"),
                "password": mig_params.get("target_db_password"),
                "database": mig_params.get("target_db_name") or db_name or "pasarguard",
            }
        job.result = {**(job.result or {}), "copy_stats": stats, "copy_report": report}
        job.log(f"DB convert finished: now {target_db}")
        return target_db, stats, report
    except Exception as e:
        job.log(f"DB convert failed — target schema may have been reset; "
                f"retry restore. Underlying: {e}")
        _rollback_env_after_failed_convert(job, install_env_snapshot, target_db)
        explain = explain_restore_error(e, backup_db, target_db)
        err = RuntimeError(explain.get("en") or str(e))
        err.explain = explain  # type: ignore[attr-defined]
        raise err from e


def _rollback_env_after_failed_convert(
    job: MigrationJob,
    install_env_snapshot: str | None,
    target_db: str | None = None,
) -> None:
    """Restore install .env so a failed convert cannot leave the panel on sqlite."""
    text = (install_env_snapshot or "").strip()
    if not text:
        bak = PASARGUARD_ENV.with_suffix(".env.bak-before-restore")
        if bak.is_file():
            try:
                text = bak.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                text = ""
    if not text:
        job.log("Convert failed — no install .env snapshot available to roll back")
        return

    tgt = (target_db or "").strip().lower()
    if tgt in ("mysql", "mariadb", "postgresql", "timescaledb"):
        text = _set_env_var(text, "PASARGUARD_DB_ENGINE", tgt)
        healed, _ = heal_stale_sqlite_engine_env(text)
        text = healed

    try:
        if PASARGUARD_ENV.exists():
            shutil.copy2(
                PASARGUARD_ENV,
                PASARGUARD_ENV.with_suffix(".env.bak-failed-convert"),
            )
        PASARGUARD_ENV.write_text(text, encoding="utf-8")
        job.log(
            "Rolled back .env to install engine"
            + (f" ({tgt})" if tgt else "")
            + " after failed convert"
        )
    except OSError as exc:
        job.log(f"Failed to roll back .env after convert error: {exc}")
        return

    # Quarantine intermediate sqlite so the panel cannot silently fall back to it
    if tgt and tgt != "sqlite":
        sqlite_path = PASARGUARD_DATA / "db.sqlite3"
        if sqlite_path.exists():
            bak_sqlite = PASARGUARD_DATA / f"db.sqlite3.failed-convert-{job.job_id}.bak"
            try:
                if bak_sqlite.exists():
                    bak_sqlite.unlink()
                shutil.move(str(sqlite_path), str(bak_sqlite))
                job.log(f"Quarantined intermediate SQLite → {bak_sqlite.name}")
            except OSError as exc:
                job.log(f"Could not quarantine sqlite after failed convert: {exc}")


def explain_restore_error(exc: Exception, backup_db: str | None = None, target_db: str | None = None) -> dict:
    """Human-readable multilingual restore/convert error.

    Causes are derived from technical signals in the error log, ordered
    most-likely → least-likely so an operator can diagnose from the list alone.
    """
    raw = str(exc) or exc.__class__.__name__
    low = raw.lower()
    sig = _scan_restore_error_signals(raw)
    fa = "ریستور یا تبدیل دیتابیس ناموفق بود."
    en = "Restore or database conversion failed."
    ru = "Восстановление или конвертация БД не удалась."
    causes_fa: list[str] = []
    causes_en: list[str] = []

    def _causes(fa_list: list[str], en_list: list[str] | None = None) -> None:
        nonlocal causes_fa, causes_en
        causes_fa = list(fa_list or [])
        causes_en = list(en_list or fa_list or [])

    tgt = (target_db or "").lower()
    bak = (backup_db or "").lower()

    if low.startswith("nothing was changed: a rollback point"):
        room = re.search(r"need (\d+) MB, free (\d+) MB", raw)
        fa = "کاری شروع نشد و پنل دست‌نخورده است: نقطهٔ بازگشت ساخته نشد."
        en = "Nothing was started and the panel is untouched: no return point could be made."
        ru = "Ничего не начато, панель не тронута: не удалось создать точку возврата."
        if room:
            fa = f"فضای دیسک کم است؛ کاری شروع نشد و پنل دست‌نخورده است. {room[1]} مگابایت لازم است، {room[2]} مگابایت خالی است."
            en = f"Not enough disk space; nothing was started and the panel is untouched. {room[1]} MB are needed, {room[2]} MB are free."
            ru = f"Мало места на диске; ничего не начато, панель не тронута. Нужно {room[1]} МБ, свободно {room[2]} МБ."
            _causes(
                ["بکاپ‌های قدیمی را حذف کنید یا با دستور docker image prune ایمیج‌های بی‌استفاده را پاک کنید و دوباره شروع کنید."],
                ["Delete old backups, or remove unused images with docker image prune, then start again."],
            )
        else:
            _causes([raw.split("undone.", 1)[-1].strip()])
    elif "from a newer pasarguard" in low:
        fa = "این بکاپ از پاسارگارد جدیدتری نسبت به پنل نصب‌شده گرفته شده است."
        en = "This backup was made by a newer PasarGuard than the installed one."
        ru = "Этот бэкап сделан более новой версией PasarGuard, чем установленная."
        _causes(
            ["اول پنل پاسارگارد این سرور را آپدیت کنید (pasarguard update) و بعد ریستور را دوباره شروع کنید."],
            ["Update PasarGuard on this server first (pasarguard update), then start the restore again."],
        )
    elif "error in your sql syntax" in low or "invalid input syntax for type" in low or "unterminated" in low:
        fa = "فایل بکاپ خراب یا ناقص است و دیتابیس آن را قبول نکرد."
        en = "The backup file is damaged or incomplete; the database refused it."
        ru = "Файл бэкапа повреждён или неполный; база его не приняла."
        where = next((x.strip()[:240] for x in raw.splitlines() if "ERROR" in x), sig.snippet)
        _causes(
            [f"محل خرابی: {where}",
             "یک بکاپ دیگر را امتحان کنید، یا از پنل قبلی دوباره بکاپ بگیرید."],
            [f"Where it broke: {where}",
             "Try another backup, or make a new one on the old panel."],
        )
    elif "missing 1 required positional argument" in low or (
        "source_path" in low and "required" in low
    ):
        fa = "خطای داخلی تبدیل دیتابیس (پارامتر مسیر منبع)."
        en = "Internal DB conversion error (source path)."
        _causes(
            [
                f"نشانهٔ لاگ: {sig.snippet}" if sig.snippet else "پارامتر source_path به مبدّل پاس نشده.",
                "ویزارد را به آخرین نسخه آپدیت کنید و دوباره ریستور کنید.",
            ],
            [
                f"Log signal: {sig.snippet}" if sig.snippet else "source_path was not passed to the converter.",
                "Update the wizard to the latest version and retry restore.",
            ],
        )
    elif "unsupported cross-db" in low:
        fa = f"تبدیل {backup_db} به {target_db} پشتیبانی نمی‌شود."
        en = f"Conversion {backup_db} → {target_db} is not supported."
        _causes(
            [
                f"ترکیب موتور `{bak or '?'}` → `{tgt or '?'}` در لاگ unsupported است.",
                "این ترکیب قابل تبدیل خودکار نیست — مقصد/مبدأ سازگار انتخاب کنید.",
            ],
            [
                f"Engine pair `{bak or '?'}` → `{tgt or '?'}` is unsupported in the log.",
                "This combination cannot be auto-converted — pick a supported pair.",
            ],
        )
    elif sig.auth or is_auth_failure_text(raw) or ("password" in low and "auth" in low):
        mysqlish = bool(sig.mysql_user) or tgt in ("mysql", "mariadb") or (
            "access denied for user" in low
            or "mysql/mariadb authentication" in low
            or "mysql restore failed" in low
        )
        if mysqlish:
            fa = "احراز هویت MySQL/MariaDB شکست خورد (Access denied)."
            en = "MySQL/MariaDB authentication failed (Access denied)."
            ru = "Ошибка аутентификации MySQL/MariaDB (Access denied)."
        elif tgt in ("postgresql", "timescaledb") or bak in ("postgresql", "timescaledb") or sig.pg_role or sig.sasl:
            fa = "احراز هویت PostgreSQL/TimescaleDB شکست خورد."
            en = "PostgreSQL/TimescaleDB authentication failed."
            ru = "Ошибка аутентификации PostgreSQL/TimescaleDB."
        else:
            fa = "احراز هویت دیتابیس شکست خورد."
            en = "Database authentication failed."
        _causes(*_auth_causes_from_log(sig, backup_db, target_db))
    elif "character varying(32)" in low or "stringdatarighttruncation" in low:
        fa = "خطای ثبت نسخه alembic بعد از کپی داده (نسخه نامعتبر)."
        en = "Alembic version stamp failed after data copy (invalid revision string)."
        stamp_fa = [
            "لاگ: مقدار revision از حد character varying(32) بلندتر است — خروجی docker با نسخه alembic قاطی شده.",
            "اسکیمای target با alembic upgrade head ساخته می‌شود؛ stamp دستی لازم نیست.",
        ]
        stamp_en = [
            "Log: revision exceeds character varying(32) — docker output mixed into alembic version.",
            "Target schema is created via alembic upgrade head; manual stamp is not needed.",
        ]
        if _app_version_before("2.3.5"):
            stamp_fa.insert(0, "به v2.3.5+ آپدیت کنید — قاطی شدن خروجی compose با revision اصلاح شد.")
            stamp_en.insert(0, "Update to v2.3.5+ — compose output no longer contaminates the revision.")
        _causes(stamp_fa, stamp_en)
    elif sig.disk_full:
        fa = "فضای دیسک سرور پر است (دانلود ایمیج یا نوشتن فایل شکست خورد)."
        en = "Server disk is full (image pull or file write failed)."
        ru = "На диске сервера закончилось место."
        _causes(*_disk_causes_from_log(sig))
    elif "empty compose file" in low:
        fa = "فایل docker-compose.yml خالی یا خراب شده است."
        en = "docker-compose.yml is empty or unusable."
        ru = "Файл docker-compose.yml пуст или повреждён."
        _causes(*_docker_causes_from_log(sig))
    elif "failed alembic upgrade head" in low and "--- staging container" in low:
        # Throwaway staging DB (Phase 1). Its appended container logs may carry
        # Timescale post_restore / catalog lines that were tolerated — the alembic
        # failure is the real error, so classify it before the Timescale branches.
        fa = "آپدیت اسکیمای دیتابیس میانی (staging) با alembic شکست خورد (Phase 1)."
        en = "Intermediate staging DB schema upgrade via alembic failed (Phase 1)."
        ru = "Обновление схемы промежуточной БД (staging) через alembic не удалось (Phase 1)."
        _causes(*_alembic_causes_from_log(sig))
    elif sig.ts_catalog_mismatch and "timescale" in low:
        fa = "نسخه کاتالوگ TimescaleDB بکاپ با ایمیج در حال اجرا یکی نیست (post_restore)."
        en = "TimescaleDB catalog version in the dump does not match the running image (post_restore)."
        ru = "Версия каталога TimescaleDB в дампе не совпадает с образом (post_restore)."
        ver = sig.ts_version
        ts_fa = [
            "لاگ: catalog version mismatch"
            + (f" (نسخهٔ دیده‌شده {ver})" if ver else "")
            + " — ایمیج باید با کاتالوگ دامپ هم‌تراز شود.",
            "ویزارد ایمیج را بدون wipe دیتا هم‌تراز می‌کند و دوباره post_restore می‌زند.",
            "اگر باز خطا بود، تگ timescaledb در docker-compose.yml را با نسخه بکاپ یکی کنید.",
        ]
        ts_en = [
            "Log: catalog version mismatch"
            + (f" (seen {ver})" if ver else "")
            + " — image must match the dump catalog.",
            "Wizard realigns the image without wiping data and retries post_restore.",
            "If it still fails, pin timescaledb in docker-compose.yml to the backup version.",
        ]
        _causes(ts_fa, ts_en)
    elif sig.ts_restoring:
        fa = "TimescaleDB در حالت ریستور گیر کرده و post_restore موفق نشد."
        en = "TimescaleDB is stuck in restore mode and post_restore failed."
        ru = "TimescaleDB застрял в режиме restore и post_restore не удался."
        roles_fa = []
        roles_en = []
        if "role" in low and "does not exist" in low:
            roles_fa.append(
                "لاگ: نقش موردنیاز وجود ندارد — سوپریوزر واقعی معمولاً POSTGRES_USER / DB_USER است نه حتماً postgres."
            )
            roles_en.append(
                "Log: required role missing — real superuser is usually POSTGRES_USER / DB_USER, not necessarily postgres."
            )
        if sig.ts_catalog_mismatch:
            roles_fa.append(
                "لاگ همزمان catalog mismatch دارد — ویزارد ایمیج را خودکار هم‌تراز می‌کند؛ شکست یعنی احتمالاً pull ایمیج (دیسک/شبکه) ناموفق بوده است."
            )
            roles_en.append(
                "Log also shows catalog mismatch — the wizard auto-aligns the image; a failure here usually means the image pull (disk/network) failed."
            )
        roles_fa.extend([
            "ویزارد در نهایت GUC restoring را اضطراری خاموش می‌کند اگر post_restore شکست بخورد.",
            "لاگ را برای Tried roles / Database: / catalog version mismatch ببینید.",
        ])
        roles_en.extend([
            "Wizard force-clears the restoring GUC if post_restore fails.",
            "Check logs for Tried roles / Database: / catalog version mismatch.",
        ])
        _causes(roles_fa, roles_en)
    elif "timescale" in low and "version" in low and not sig.ts_schema_name:
        fa = "نسخه TimescaleDB بکاپ با سرور هم‌خوان نیست."
        en = "TimescaleDB version mismatch between backup and server."
        ver = sig.ts_version
        _causes(
            [
                "لاگ به نسخه Timescale"
                + (f" `{ver}`" if ver else "")
                + " اشاره دارد — ایمیج سرور را با دامپ هم‌تراز کنید.",
                "دوباره ریستور کنید یا لاگ کامل pin/align را ببینید.",
            ],
            [
                "Log mentions Timescale version"
                + (f" `{ver}`" if ver else "")
                + " — realign the server image to the dump.",
                "Retry restore or inspect the full pin/align log.",
            ],
        )
    elif is_ts_catalog_mismatch_error(raw) or sig.ts_schema_name:
        fa = "کاتالوگ TimescaleDB بکاپ با نسخه نصب‌شده سازگار نیست (مثلاً schema_name در chunk)."
        en = "TimescaleDB catalog in the backup does not match the installed extension (e.g. chunk.schema_name)."
        needs_ver = ts_floor_from_error_text(raw)
        if needs_ver:
            pin = ts_pin_for_floor(needs_ver)
            fa = f"بکاپ از TimescaleDB جدیدتری گرفته شده — کاتالوگ آن به نسخه {needs_ver} یا بالاتر نیاز دارد."
            en = (
                f"Backup catalog needs TimescaleDB {needs_ver} or newer — "
                f"the installed extension is older."
            )
            ru = f"Каталог бэкапа требует TimescaleDB {needs_ver} или новее — установленная версия старее."
            ts_fa = [
                f"از روی لاگ: کف نسخه `{needs_ver}` — ایمیج را روی `{pin}` پین کنید.",
                f"دستی: در docker-compose.yml ایمیج timescaledb را `{pin}-pgXX` بگذارید، volume را پاک کنید و ریستور را تکرار کنید.",
            ]
            ts_en = [
                f"From log: version floor `{needs_ver}` — pin the image to `{pin}`.",
                f"Manual: set timescaledb image to `{pin}-pgXX` in docker-compose.yml, wipe volume, restore again.",
            ]
            if _app_version_before("4.5.0"):
                ts_fa.insert(1, "ویزارد جدید این حالت را تشخیص می‌دهد — آپدیت کنید و دوباره ریستور کنید.")
                ts_en.insert(1, "Newer wizard detects this — update and retry restore.")
            else:
                ts_fa.insert(1, "دوباره ریستور کنید — ویزارد باید ایمیج را قبل از ریستور هم‌تراز کند.")
                ts_en.insert(1, "Retry restore — wizard should realign the image first.")
            _causes(ts_fa, ts_en)
        else:
            ts_fa = [
                f"لاگ: ستون schema_name در chunk نیست — بکاپ قدیمی به ایمیج `{TS_LAST_SCHEMA_NAME_CHUNK}` نیاز دارد.",
                f"اگر باز خطا داد، timescaledb را روی `{TS_LAST_SCHEMA_NAME_CHUNK}-pgXX` پین و volume را پاک کنید.",
            ]
            ts_en = [
                f"Log: chunk.schema_name missing — older dumps need image `{TS_LAST_SCHEMA_NAME_CHUNK}`.",
                f"If it still fails, pin timescaledb to `{TS_LAST_SCHEMA_NAME_CHUNK}-pgXX` and wipe the volume.",
            ]
            if _app_version_before("4.5.0"):
                ts_fa.insert(1, "ویزارد در نسخه جدید اثر انگشت دامپ را تشخیص می‌دهد — آپدیت و دوباره ریستور کنید.")
                ts_en.insert(1, "Newer wizard fingerprints the dump — update and retry.")
            else:
                ts_fa.insert(1, "دوباره ریستور کنید — ویزارد اثر انگشت دامپ را تشخیص و ایمیج را هم‌تراز می‌کند.")
                ts_en.insert(1, "Retry restore — wizard fingerprints the dump and realigns the image.")
            _causes(ts_fa, ts_en)
    elif (
        "certificate files were not restored" in low
        or "certs restore failed" in low
        or sig.ssl_path
        or ("ssl certificate file" in low and "does not exist" in low)
    ) and not ("alembic" in low and sig.alembic_ssl_false):
        fa = "گواهی SSL بکاپ به /var/lib/pasarguard/certs منتقل نشد یا در .env مپ نشد."
        en = "Backup SSL certs were not restored/mapped under /var/lib/pasarguard/certs."
        _causes(*_ssl_causes_from_log(sig))
    elif sig.dict_param:
        fa = "مقدار JSON از Postgres به‌صورت dict به MariaDB/MySQL پاس شد."
        en = "PostgreSQL JSON/JSONB dict was passed raw to MySQL/MariaDB (invalid bind param)."
        dict_fa = [
            "لاگ: dict به‌عنوان پارامتر SQL — ستون‌های permissions / proxy_settings / config را به JSON string تبدیل کنید.",
        ]
        dict_en = [
            "Log: dict used as SQL parameter — serialize permissions / proxy_settings / config to JSON strings.",
        ]
        if _app_version_before("2.8.10"):
            dict_fa.append("در v2.8.10+ serialize می‌شود — آپدیت و دوباره ریستور کنید.")
            dict_en.append("v2.8.10+ serializes these — update and retry.")
        else:
            dict_fa.append("دوباره ریستور کنید — ویزارد باید dict/list را برای MySQL serialize کند.")
            dict_en.append("Retry restore — wizard should serialize dict/list for MySQL.")
        _causes(dict_fa, dict_en)
    elif sig.datetime_val or ("incorrect datetime value" in low) or (
        "1292" in low and "datetime" in low
    ):
        fa = "فرمت تاریخ/زمان Postgres با ستون DATETIME در MySQL/MariaDB سازگار نبود."
        en = "PostgreSQL timestamptz value is incompatible with MySQL/MariaDB DATETIME."
        sample = sig.datetime_val or "+00:00"
        dt_fa = [f"لاگ datetime: `{sample}` — timezone را قبل از insert به DATETIME حذف کنید."]
        dt_en = [f"Datetime log: `{sample}` — strip timezone before inserting into DATETIME."]
        if _app_version_before("2.8.9"):
            dt_fa.append("در v2.8.9+ اصلاح شد — آپدیت ویزارد و دوباره ریستور/تبدیل کنید.")
            dt_en.append("Fixed in v2.8.9+ — update the wizard and retry restore/convert.")
        else:
            dt_fa.append("دوباره ریستور/تبدیل کنید — حذف timezone باید خودکار باشد.")
            dt_en.append("Retry restore/convert — timezone stripping should be automatic.")
        _causes(dt_fa, dt_en)
    elif "migration incomplete" in low:
        fa = "بخشی از داده‌ها کپی نشد (کاربر/هاست/گروه/نود ناقص)."
        en = "Incomplete data copy (users/hosts/groups/nodes)."
        table_hint = ""
        m = re.search(r"(?:table|جدول)\s+[`'\"]?(\w+)", raw, re.I)
        if m:
            table_hint = m.group(1)
        _causes(
            [
                (
                    f"لاگ: کپی جدول `{table_hint}` ناقص است."
                    if table_hint
                    else "لاگ: migration incomplete — کپی users/hosts/groups/nodes کامل نشده."
                ),
                "لاگ Row skip را برای جدول مشکل‌دار ببینید.",
            ],
            [
                (
                    f"Log: incomplete copy for table `{table_hint}`."
                    if table_hint
                    else "Log: migration incomplete — users/hosts/groups/nodes copy did not finish."
                ),
                "Check Row skip logs for the failing table.",
            ],
        )
    elif "restore verification failed" in low or "data incomplete" in low or "panel database is empty" in low:
        fa = "داده به موتور مقصد منتقل نشده (موفقیت کاذب قطع شد)."
        en = "Data was not transferred into the target database (false success blocked)."
        ver_fa = []
        ver_en = []
        if "panel database is empty" in low:
            ver_fa.append("لاگ: panel database is empty — دامپ اعمال نشده یا volume بعد از ریستور پاک شده.")
            ver_en.append("Log: panel database is empty — dump was not applied or volume was wiped after restore.")
        if "verified" in low or "expected" in low:
            ver_fa.append("لاگ Verified/expected counts را با تعداد کاربران/هاست بکاپ مقایسه کنید.")
            ver_en.append("Compare Verified/expected counts in the log with backup users/hosts.")
        ver_fa.append("اگر بکاپ کاربر/هاست دارد، پنل خالی دیگر SUCCESS نمی‌شود.")
        ver_en.append("Backups with users/hosts never report SUCCESS on an empty panel.")
        if not ver_fa:
            ver_fa = ["دامپ خالی/ناموفق بود یا داده به مقصد نرسید."]
            ver_en = ["Dump was empty/failed or data never reached the target."]
        _causes(ver_fa, ver_en)
    elif "pasarguard container is not running" in low:
        fa = "کانتینر PasarGuard بالا نیامد (ری‌استارت یا کرش)."
        en = "PasarGuard container is not running (crash/restart loop)."
        _causes(*_panel_boot_failure_causes(raw))
    elif "application startup failed" in low:
        fa = "پنل بعد از ریستور در مرحله startup کرش کرد (Application startup failed)."
        en = "Panel crashed during application startup after restore."
        ru = "Панель упала на этапе application startup после restore."
        _causes(*_panel_boot_failure_causes(raw))
    elif sig.nats and (
        "nats is required" in low
        or "multi-worker" in low
        or ("traceback" in low and "worker" in low)
        or sig.nats_localhost
    ):
        fa = "پنل multi-worker بدون NATS سالم بالا نیامد."
        en = "Multi-worker panel failed because NATS was not ready or NATS_URL was wrong."
        _causes(*_nats_causes_from_log(sig))
    elif (
        "failed alembic upgrade head" in low
        or "failed to sync alembic" in low
        or (
            "alembic" in low
            and ("upgrade" in low or "sync" in low)
            and ("error" in low or "failed" in low)
        )
    ):
        if sig.alembic_sqlite_url:
            fa = "آپدیت اسکیمای میانی SQLite با alembic شکست خورد (Phase 1)."
            en = "Intermediate SQLite schema upgrade via alembic failed (Phase 1)."
        elif sig.alembic_timeout_str:
            fa = "اتصال alembic به Timescale به‌خاطر timeout رشته‌ای در URL شکست خورد."
            en = "Alembic→Timescale connect crashed: string timeout= in SQLAlchemy URL."
        else:
            fa = "ساخت اسکیمای مقصد با alembic شکست خورد (Phase 2)."
            en = "Target schema create via alembic upgrade head failed (Phase 2)."
        _causes(*_alembic_causes_from_log(sig))
    elif "pasarguard failed to start" in low or "did not reach ready state" in low:
        fa = "پنل PasarGuard بعد از ریستور بالا نیامد."
        en = "PasarGuard panel did not start after restore."
        if sig.node_control or "failed to connect node" in low or "stats from node" in low:
            fa = "پنل بالا آمد ولی لاگ نود (controlled by another client) به‌اشتباه به‌عنوان خطای ریستور نشان داده شد."
            en = "Panel was up; node 'controlled by another client' log noise was mistaken for a restore failure."
            node_fa = [
                "از روی لاگ: نود هنوز توسط پنل/کلاینت دیگری کنترل می‌شود — فقط یک کنترلر نگه دارید.",
                "پنل HTTP معمولاً سالم است؛ اگر داشبورد باز می‌شود ریستور در عمل موفق بوده.",
            ]
            node_en = [
                "From log: node still controlled by another panel/client — keep a single controller.",
                "Panel HTTP is usually healthy; if the dashboard opens, restore effectively succeeded.",
            ]
            if _app_version_before("4.6.27"):
                node_fa.insert(0, "اول PGClockMG را به v4.6.27+ آپدیت کنید — این نویز دیگر ریستور را fail نمی‌کند")
                node_en.insert(0, "Update PGClockMG to v4.6.27+ — this log noise no longer fails restore")
            _causes(node_fa, node_en)
        elif sig.telegram:
            fa = "پنل بالا آمد ولی لاگ تلگرام (Conflict) به‌اشتباه به‌عنوان خطای ریستور نشان داده شد."
            en = "Panel was up; TelegramConflictError log noise was mistaken for a restore failure."
            tg_fa = [
                "از روی لاگ: چند instance با یک bot token getUpdates می‌زنند — ربات را فقط یک‌جا نگه دارید.",
                "پنل HTTP معمولاً سالم است؛ اگر داشبورد باز می‌شود ریستور در عمل موفق بوده.",
            ]
            tg_en = [
                "From log: multiple instances poll getUpdates with the same bot token — keep the bot in one place.",
                "Panel HTTP is usually healthy; if the dashboard opens, restore effectively succeeded.",
            ]
            if _app_version_before("4.6.17"):
                tg_fa.insert(0, "اول PGClockMG را به v4.6.17+ آپدیت کنید — این نویز دیگر ریستور را fail نمی‌کند")
                tg_en.insert(0, "Update PGClockMG to v4.6.17+ — this log noise no longer fails restore")
            _causes(tg_fa, tg_en)
        elif (
            "panel port" in low
            or "not accepting connections" in low
            or "not listening" in low
            or "uvicorn_port may be unpublished" in low
            or sig.port_map
        ):
            fa = "پنل بالا آمد ولی health روی پورت host گیر کرد (مثلاً compose روی 2087:8000)."
            en = "Panel was up; health hung probing host UVICORN_PORT (e.g. compose 2087:8000)."
            pm = sig.port_map or "host:container"
            port_fa = [
                f"از روی لاگ/compose: map پورت `{pm}` — health باید پورت publish‌شدهٔ host را بزند.",
                "Application startup complete یعنی پنل داخل compose بالاست؛ UVICORN_PORT را با publish چک کنید.",
            ]
            port_en = [
                f"From log/compose: port map `{pm}` — health must probe the published host port.",
                "Application startup complete means the panel is up inside compose; check UVICORN_PORT vs publish.",
            ]
            if _app_version_before("4.6.28"):
                port_fa.insert(0, "اول PGClockMG را به v4.6.28+ آپدیت کنید — probe روی پورت publish‌شده / داخل کانتینر")
                port_en.insert(0, "Update PGClockMG to v4.6.28+ — probe published / in-container ports")
            _causes(port_fa, port_en)
        else:
            _causes(*_panel_boot_failure_causes(raw))
    elif (
        "appears stuck on the same revision" in low
        or "exceeded maximum wait" in low
        or "e422f859847f" in low
        or "refactor sub updated" in low
        or (sig.alembic_revision and "stuck" in low)
    ):
        fa = "Alembic روی revision سنگین گیر کرد (مثلاً refactor sub_updated_at)."
        en = "Alembic hung on a heavy revision (e.g. refactor sub_updated_at)."
        _causes(*_alembic_causes_from_log(sig))
    elif (
        "hosts ensure failed" in low
        or ("still 0 rows after reload" in low and "host" in low)
        or ("dump had" in low and "expected" in low and "hosts" in low)
    ):
        fa = "هاست‌های اشتراک بعد از ریستور به دیتابیس زنده برنگشتند."
        en = "Subscription hosts did not land in the live database after restore."
        ru = "Hosts подписок не восстановились в живую БД после restore."
        dump_n = ""
        m_dump = re.search(r"dump had\s+(\d+)", raw, re.I)
        if m_dump:
            dump_n = m_dump.group(1)
        hosts_fa = [
            (
                f"لاگ: دامپ {dump_n} ردیف hosts داشت ولی جدول زنده بعد از reload صفر ماند."
                if dump_n
                else "لاگ: Hosts ensure — دامپ hosts داشت ولی جدول زنده صفر ماند."
            ),
            "معمولاً INSERT به‌خاطر inbound_tag / تفاوت اسکیما / FK رد می‌شود؛ جزئیات ERROR همان جاب را ببینید.",
            "Users/inbounds alone کافی نیست — بدون hosts ریستور موفق حساب نمی‌شود.",
        ]
        hosts_en = [
            (
                f"Log: dump had {dump_n} hosts rows but live table stayed 0 after reload."
                if dump_n
                else "Log: Hosts ensure — dump had hosts but live table stayed empty."
            ),
            "Usually INSERT fails on inbound_tag / schema drift / FK — check ERROR lines in the same job log.",
            "Users/inbounds alone are not enough — restore requires hosts rows.",
        ]
        # Surface embedded SQL error snippet when present after the banner.
        err_snip = ""
        for marker in ("ERROR:", "FATAL:", "DETAIL:"):
            idx = raw.find(marker)
            if idx >= 0:
                err_snip = raw[idx : idx + 240].strip()
                break
        if err_snip:
            hosts_fa.insert(1, f"نشانهٔ SQL: {err_snip}")
            hosts_en.insert(1, f"SQL signal: {err_snip}")
        _causes(hosts_fa, hosts_en)
    elif (
        sig.fk_constraint
        or sig.fk_child
        or sig.fk_parent
        or "violates foreign key" in low
        or "foreign key constraint" in low
        or "is not present in table" in low
        or ("1452" in low and "foreign key" in low)
    ):
        fa = "دامپ بکاپ ردیف یتیم دارد (ارجاع به کاربر/نود حذف‌شده)."
        en = "Backup dump has orphan rows (references to deleted users/nodes)."
        ru = "В дампе есть осиротевшие строки (ссылки на удалённых пользователей/ноды)."
        _causes(*_fk_causes_from_log(sig))
    elif "cannot stage" in low and ("timescaledb" in low or "postgresql" in low):
        fa = "دامپ Timescale/PostgreSQL برای تبدیل استیج نشد (سرویس مبدأ روی سرور نیست)."
        en = "Could not stage Timescale/PostgreSQL dump for conversion (source engine not running)."
        st_fa = [
            "لاگ: cannot stage — برای تبدیل به MySQL/MariaDB دامپ باید در کانتینر موقت Timescale لود شود.",
            "دسترسی Docker برای pull ایمیج timescale/timescaledb لازم است.",
        ]
        st_en = [
            "Log: cannot stage — targeting MySQL/MariaDB requires loading the dump into a temporary Timescale container.",
            "Docker access is required to pull timescale/timescaledb.",
        ]
        if _app_version_before("2.6.3"):
            st_fa.insert(1, "در v2.6.3+ استیج موقت اضافه شد — آپدیت کنید و دوباره ریستور کنید.")
            st_en.insert(1, "v2.6.3+ added ephemeral staging — update and retry.")
        else:
            st_fa.insert(1, "دوباره ریستور کنید — استیج موقت Timescale باید خودکار بالا بیاید.")
            st_en.insert(1, "Retry restore — ephemeral Timescale staging should start automatically.")
        if sig.docker_daemon or sig.docker_pull or sig.disk_full:
            extra_fa, extra_en = _docker_causes_from_log(sig)
            st_fa.extend(extra_fa[:2])
            st_en.extend(extra_en[:2])
        _causes(st_fa, st_en)
    elif sig.missing_path or (
        ("no such file" in low or "not found" in low)
        and not sig.docker_pull
        and "manifest" not in low
    ):
        fa = "فایل دامپ یا دیتابیس منبع پیدا نشد."
        en = "Source dump/database file was not found."
        _causes(*_missing_file_causes_from_log(sig))
    elif sig.docker_daemon or sig.docker_pull or "docker" in low or "compose" in low:
        fa = "مشکل در Docker / docker compose هنگام ریستور."
        en = "Docker / compose problem during restore."
        _causes(*_docker_causes_from_log(sig))
    else:
        _causes(*_generic_causes_from_log(sig))

    if backup_db and target_db and backup_db != target_db:
        fa += f" (بکاپ={backup_db} → نصب={target_db})"
        en += f" (backup={backup_db} → installed={target_db})"

    if not causes_en and causes_fa:
        causes_en = list(causes_fa)
    causes_fa, causes_en = _filter_obsolete_version_tips(causes_fa, causes_en)
    if not causes_fa:
        causes_fa, causes_en = _generic_causes_from_log(sig)
        causes_fa, causes_en = _filter_obsolete_version_tips(causes_fa, causes_en)
    detail = raw
    if causes_fa and (
        "sasl" in low
        or "scram" in low
        or "authentication failed" in low
        or "access denied" in low
    ):
        detail = f"{en}\n{raw[:400]}"
    return {
        "en": en,
        "fa": fa,
        "ru": ru,
        "causes_fa": causes_fa,
        "causes_en": causes_en,
        "causes_ru": causes_en,
        "detail": detail,
    }


async def _finalize_env_after_restore(
    job: MigrationJob,
    install_env_snapshot: str,
    final_db: str,
    password: str | None,
    user: str | None,
    db_name: str | None,
) -> None:
    """Write finalized .env: backup panel settings + target DB URL + remapped SSL."""
    from app.services.env_migration import (
        align_ssl_env_to_disk,
        ssl_cert_files_exist,
    )

    text = (
        PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
        if PASARGUARD_ENV.exists()
        else install_env_snapshot
    )
    backup_wanted_ssl = bool(read_env_var(text, "UVICORN_SSL_CERTFILE"))
    finalized = finalize_pasarguard_env_after_restore(
        text,
        final_db,
        password,
        install_env_snapshot,
        db_user=user,
        db_name=db_name,
    )
    # Second pass after certs are on disk
    finalized = align_ssl_env_to_disk(finalized)
    from app.services.multiworker_stack import align_nats_env_for_compose, detect_multiworker_stack

    pre_stack = detect_multiworker_stack(finalized)
    finalized = align_nats_env_for_compose(finalized)
    post_stack = detect_multiworker_stack(finalized)
    if post_stack["uses_nats"]:
        nats_url = read_env_var(finalized, "NATS_URL") or "?"
        job.log(
            f"Multi-worker NATS: enabled (workers={post_stack['uvicorn_workers']}, "
            f"NATS_URL={nats_url})"
        )
    elif pre_stack["has_nats_service"] and not post_stack["uses_nats"]:
        job.log("NATS service in compose but disabled in .env — leaving single-worker boot path")

    if not env_points_to_db(finalized, final_db):
        raise RuntimeError(
            f".env SQLALCHEMY_DATABASE_URL does not match final engine {final_db}"
        )
    if PASARGUARD_ENV.exists():
        shutil.copy2(PASARGUARD_ENV, PASARGUARD_ENV.with_suffix(".env.bak-before-finalize"))
    PASARGUARD_ENV.write_text(finalized, encoding="utf-8")
    url = read_env_var(finalized, "SQLALCHEMY_DATABASE_URL") or ""
    cert = read_env_var(finalized, "UVICORN_SSL_CERTFILE")
    key = read_env_var(finalized, "UVICORN_SSL_KEYFILE")
    ssl_ok = ssl_cert_files_exist(cert, key)
    from app.services.env_migration import _sqlalchemy_url_line_pattern
    import re as _re
    url_n = len(_re.findall(_sqlalchemy_url_line_pattern(), finalized))
    job.log(
        f"Finalized .env for {final_db} "
        f"(URL driver: {url.split('://')[0] if '://' in url else '?'}, "
        f"SQLALCHEMY lines={url_n}, "
        f"SSL={'ok ' + str(cert) if ssl_ok else 'disabled/missing'})"
    )
    if url_n != 1:
        raise RuntimeError(
            f".env must contain exactly 1 SQLALCHEMY_DATABASE_URL after finalize, found {url_n}"
        )
    if backup_wanted_ssl and not ssl_ok:
        raise RuntimeError(
            "Backup .env requires SSL but certificate files were not restored to "
            "/var/lib/pasarguard/certs/. Include certs/ in the backup zip and retry."
        )


def _relocate_sqlite_after_convert(job: MigrationJob) -> None:
    """Prevent PasarGuard from falling back to local SQLite after server DB convert."""
    sqlite_path = PASARGUARD_DATA / "db.sqlite3"
    if not sqlite_path.exists():
        return
    bak = PASARGUARD_DATA / f"db.sqlite3.pre-convert-{job.job_id}.bak"
    if bak.exists():
        bak.unlink()
    shutil.move(str(sqlite_path), str(bak))
    job.log(f"Moved SQLite aside → {bak.name} (panel uses server DB)")


def _count_sqlite_table(path: Path, table: str) -> int:
    if not path.exists():
        return 0
    try:
        conn = sqlite3.connect(str(path))
        try:
            row = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


def _snapshot_sqlite_counts(path: Path) -> dict[str, int]:
    from app.services.native_migration.copy_core import VERIFY_TABLES

    out: dict[str, int] = {}
    for table in VERIFY_TABLES:
        n = _count_sqlite_table(path, table)
        if n > 0:
            out[table] = n
    return out


def _backup_sql_mentions_timescale(root: Path) -> bool:
    for path in _backup_dump_files(root)[:8]:
        try:
            head = _read_sql_head(path, 200_000)
        except Exception:
            continue
        if re.search(r"timescaledb", head, re.I):
            return True
    return False


def _estimate_sql_table_counts(sql_text: str) -> dict[str, int]:
    """Best-effort row estimates from pg_dump / mysqldump text."""
    from app.services.sql_dump_counts import RESTORE_COUNT_TABLES, estimate_sql_dump_counts_from_text

    raw = estimate_sql_dump_counts_from_text(sql_text, tables=RESTORE_COUNT_TABLES)
    return {k: v for k, v in raw.items() if isinstance(v, int) and v > 0}


def _estimate_backup_table_counts(root: Path, layout: str | None = None) -> dict[str, int]:
    """Estimate critical table row counts from backup files before restore."""
    from app.services.sql_dump_counts import RESTORE_COUNT_TABLES, scan_sql_dump_file

    art = discover_backup_artifacts(root)
    sqlite_src = art.get("sqlite_path")
    if layout == "sqlite_file" or sqlite_src:
        src = Path(sqlite_src) if sqlite_src else root / "db.sqlite3"
        if not src.exists():
            found = list(root.rglob("db.sqlite3"))
            src = found[0] if found else None
        if src and src.exists():
            return _snapshot_sqlite_counts(src)

    paths = _backup_dump_files(root, max_files=8)
    merged: dict[str, int] = {}
    for path in paths:
        try:
            meta = scan_sql_dump_file(path, tables=RESTORE_COUNT_TABLES)
        except Exception:
            continue
        counts = meta.get("counts") or {}
        for k, v in counts.items():
            if isinstance(v, int) and v > 0:
                merged[k] = merged.get(k, 0) + v
    return merged


async def _count_pg_table(
    job: MigrationJob,
    svc: str,
    password: str,
    user: str,
    db_name: str,
    table: str,
) -> int:
    safe = "".join(c for c in table if c.isalnum() or c == "_")
    if safe != table:
        return -1
    cwd = str(PASARGUARD_DIR)
    cmd = [
        "docker", "compose", "exec", "-T",
        "-e", f"PGPASSWORD={password}",
        svc, "psql", "-t", "-A", "-U", user, "-d", db_name,
        "-c", f'SELECT COUNT(*) FROM "{safe}";',
    ]
    ok, out = await _run(job, cmd, cwd=cwd, timeout=60)
    # Fallback: named container when compose cwd/project is confused
    if not ok or "no configuration file" in (out or "").lower():
        ok2, names = await _run(
            job, ["docker", "ps", "--format", "{{.Names}}"], timeout=20,
        )
        container = None
        for line in (names or "").splitlines():
            n = line.strip()
            if svc in n.lower() or (svc == "timescaledb" and "timescale" in n.lower()):
                container = n
                break
        if container:
            cmd2 = [
                "docker", "exec", "-e", f"PGPASSWORD={password}",
                container, "psql", "-t", "-A", "-U", user, "-d", db_name,
                "-c", f'SELECT COUNT(*) FROM "{safe}";',
            ]
            ok, out = await _run(job, cmd2, timeout=60)
    if not ok:
        return -1
    for line in (out or "").splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return -1


async def _recover_hosts_if_missing(
    job: MigrationJob,
    db_type: str,
    password: str,
    user: str,
    db_name: str,
    dump: Path | None,
    *,
    expected_hosts: int = 0,
    dump_candidates: list[Path] | None = None,
    only_if_empty: bool = False,
) -> int:
    """Always reload hosts from dump after alembic when live count is short.

    Hosts data is stripped from the dump during import and re-applied here via
    convert_value + INSERT against the live schema — the only reliable path for
    same-engine restores (avoids mid-COPY abort / alembic wipe / column drift).

    Strategy:
    1. Strict bulk INSERT (single transaction).
    2. If still empty: per-row INSERT retry so one bad row cannot zero everything.
    3. Hard-fail only when live hosts stay 0 while the dump had rows.
    4. Partial reload (e.g. 11/12) warns and continues — verify treats hosts soft
       when at least one row landed.
    """
    if db_type not in ("postgresql", "timescaledb"):
        return -1

    from app.services.hosts_dump_sanitize import (
        build_hosts_insert_sql,
        build_hosts_per_row_insert_sql,
        extract_hosts_rows_from_pg_dump,
        find_hosts_dump,
    )
    from app.services.marzban_preboot_heal import (
        orphan_casefold_match_sql,
        orphan_repoint_sql,
        ORPHAN_CASEFOLD_SPECS,
        ORPHAN_REPOINT_SPECS,
    )

    candidates: list[Path] = []
    for p in list(dump_candidates or []) + ([dump] if dump else []):
        if p and Path(p).exists() and Path(p) not in candidates:
            candidates.append(Path(p))

    hosts_dump = find_hosts_dump(candidates)
    if not hosts_dump:
        if expected_hosts > 0:
            job.log(
                f"Hosts ensure: expected≥{expected_hosts} but no hosts data found "
                f"in {len(candidates)} dump candidate(s)"
            )
        return -1

    try:
        _src_cols, rows = extract_hosts_rows_from_pg_dump(hosts_dump)
    except Exception as exc:
        job.log(f"Hosts ensure: failed to parse dump {hosts_dump.name}: {exc}")
        return -1

    dump_rows = len(rows)
    if dump_rows <= 0:
        if expected_hosts > 0:
            job.log(f"Hosts ensure: dump {hosts_dump.name} parsed 0 hosts rows")
        return -1

    want = max(int(expected_hosts or 0), dump_rows)
    svc = await _detect_db_container(job, db_type)
    if not svc:
        for cand in ("timescaledb", "postgresql"):
            probed = await _detect_db_container(job, cand)
            if probed:
                svc = probed
                break
    if not svc:
        svc = "timescaledb" if db_type == "timescaledb" else "postgresql"

    actual = await _count_pg_table(job, svc, password, user, db_name, "hosts")
    if actual < 0:
        job.log("Hosts ensure skipped — could not COUNT hosts")
        return -1
    # Always reload when empty; also when short vs dump (alembic may leave a few).
    if actual >= want or (only_if_empty and actual > 0):
        job.log(f"Hosts ensure: live={actual} already ≥ want={want} — OK")
        return actual

    # Live column list
    ok_cols, out_cols = await _psql_in_db_container(
        job, svc,
        user=user, password=password, database=db_name,
        sql=(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='hosts' "
            "ORDER BY ordinal_position;"
        ),
        timeout=30,
    )
    target_columns: list[str] = []
    if ok_cols:
        for line in (out_cols or "").splitlines():
            name = line.strip()
            if name and name.lower() != "column_name":
                target_columns.append(name)
    if not target_columns:
        # Fallback: use dump columns
        target_columns = list(_src_cols) if _src_cols else list(rows[0].keys())

    # Live inbound tags for retarget before insert
    ok_tags, out_tags = await _psql_in_db_container(
        job, svc,
        user=user, password=password, database=db_name,
        sql="SELECT tag FROM public.inbounds WHERE tag IS NOT NULL ORDER BY tag;",
        timeout=30,
    )
    inbound_tags: list[str] = []
    if ok_tags:
        for line in (out_tags or "").splitlines():
            t = line.strip()
            if t and t.lower() != "tag":
                inbound_tags.append(t)
    if not inbound_tags:
        job.log(
            "Hosts ensure: WARNING — 0 live inbound tags "
            f"(ok={ok_tags}); INSERT may fail FK on inbound_tag"
        )
    else:
        job.log(f"Hosts ensure: {len(inbound_tags)} live inbound tag(s) for retarget")

    sql = build_hosts_insert_sql(rows, target_columns, inbound_tags=inbound_tags)
    if not sql:
        job.log("Hosts ensure: could not build INSERT SQL")
        return actual

    # Casefold heal only AFTER rows land (append post-COMMIT). Arbitrary
    # repoint stays disabled for hosts (ORPHAN_REPOINT_SPECS is empty).
    heal_bits: list[str] = []
    for child, child_col, parent, parent_col in (*ORPHAN_CASEFOLD_SPECS, *ORPHAN_REPOINT_SPECS):
        if child != "hosts":
            continue
        heal_bits.append(orphan_casefold_match_sql(child, child_col, parent, parent_col) + ";")
        if (child, child_col, parent, parent_col) in ORPHAN_REPOINT_SPECS:
            heal_bits.append(orphan_repoint_sql(child, child_col, parent, parent_col) + ";")
    if heal_bits:
        sql = sql.rstrip() + "\n" + "\n".join(heal_bits) + "\n"

    job.log(
        f"Hosts ensure: live={actual}, dump={dump_rows} from {hosts_dump.name}, "
        f"expected≥{want} — INSERT {dump_rows} sanitized row(s) "
        f"({len(target_columns)} live columns)…"
    )

    last_insert_error = ""

    async def _run_hosts_sql(script: str, *, on_error_stop: bool) -> tuple[int, str]:
        tmp = Path(f"/tmp/pgclockmg-hosts-ensure-{db_name}.sql")
        try:
            tmp.write_text(script, encoding="utf-8")
            stop = "ON_ERROR_STOP=1" if on_error_stop else "ON_ERROR_STOP=0"
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={password}",
                svc, "psql", "-v", stop, "-U", user, "-d", db_name,
            ]
            with open(tmp, "rb") as sql_fh:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(PASARGUARD_DIR),
                    stdin=sql_fh,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                out_b, _ = await proc.communicate()
            out = (out_b or b"").decode("utf-8", errors="replace")
            return int(proc.returncode or 0), out
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except TypeError:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
            except OSError:
                pass

    # 1) Strict bulk — success path for healthy dumps (unchanged semantics).
    rc, out = await _run_hosts_sql(sql, on_error_stop=True)
    if rc != 0 or psql_output_has_sql_error(out):
        last_insert_error = (extract_psql_errors(out) or out or "")[:600]
        job.log(
            "Hosts ensure strict INSERT failed"
            + (" (SQL ERROR in output)" if psql_output_has_sql_error(out) else "")
            + ":\n"
            + (last_insert_error or "(no psql output)")
        )

    reloaded = await _count_pg_table(job, svc, password, user, db_name, "hosts")
    if reloaded < 0:
        reloaded = actual

    # 2) If still empty, per-row retry (only when empty — never wipe a partial live set).
    if reloaded <= 0 and want > 0:
        per_row = build_hosts_per_row_insert_sql(
            rows, target_columns, inbound_tags=inbound_tags,
        )
        if per_row:
            if heal_bits:
                per_row = per_row.rstrip() + "\n" + "\n".join(heal_bits) + "\n"
            job.log(
                f"Hosts ensure: retrying per-row INSERT ({dump_rows} statement(s)) "
                "so one bad row cannot abort all…"
            )
            rc2, out2 = await _run_hosts_sql(per_row, on_error_stop=False)
            # ON_ERROR_STOP=0 often exits 0 even when statements failed — trust ERROR lines.
            if rc2 != 0 or psql_output_has_sql_error(out2):
                detail2 = (extract_psql_errors(out2) or out2 or "")[:600]
                last_insert_error = detail2 or last_insert_error
                job.log(
                    "Hosts ensure per-row INSERT had SQL errors "
                    f"(exit={rc2}, has_error={psql_output_has_sql_error(out2)}):\n"
                    + (detail2 or "(no psql output)")
                )
            elif rc2 == 0 and not psql_output_has_sql_error(out2):
                job.log("Hosts ensure per-row INSERT finished without SQL ERROR lines")
            reloaded = await _count_pg_table(job, svc, password, user, db_name, "hosts")
            if reloaded < 0:
                reloaded = 0

    if reloaded < 0:
        reloaded = actual

    job.log(f"Hosts ensure complete: {reloaded} row(s) (wanted ≥{want})")
    if want > 0 and reloaded <= 0:
        detail = last_insert_error.strip()
        msg = (
            f"Hosts ensure failed — still 0 rows after reload from {hosts_dump.name} "
            f"(dump had {dump_rows}, expected ≥{want}). "
            "Users/inbounds alone are not a successful restore."
        )
        if detail:
            msg += f"\nLast INSERT error:\n{detail}"
        raise RuntimeError(msg)
    if want > 0 and reloaded < want:
        job.log(
            f"Hosts ensure WARNING: partial reload {reloaded}/{want} from "
            f"{hosts_dump.name} — continuing (hosts soft-ok when >0)"
        )
    return reloaded


async def _verify_restored_data(
    job: MigrationJob,
    final_db: str,
    password: str,
    user: str,
    db_name: str,
    expected: dict[str, int] | int | None,
    *,
    require_any_data: bool = False,
) -> dict[str, int]:
    """Fail restore if critical tables lost rows — never soft-skip when data was expected."""
    from app.services.native_migration.copy_core import VERIFY_TABLES, STRICT_COMPLETE_TABLES

    if isinstance(expected, int):
        expected = {"users": expected} if expected > 0 else {}
    expected = {k: v for k, v in (expected or {}).items() if isinstance(v, int) and v > 0}

    actual: dict[str, int] = {}
    tables_to_check = list(dict.fromkeys(list(expected.keys()) + list(VERIFY_TABLES)))

    if final_db == "sqlite":
        path = PASARGUARD_DATA / "db.sqlite3"
        for table in tables_to_check:
            actual[table] = _count_sqlite_table(path, table)
    elif final_db in ("postgresql", "timescaledb"):
        svc = await _detect_db_container(job, final_db)
        if not svc:
            svc = "timescaledb" if final_db == "timescaledb" else "postgresql"
        # Probe which service actually answers (try install user, then live_admin)
        probed = None
        candidates_svc = [svc, "timescaledb", "postgresql"] if final_db in ("postgresql", "timescaledb") else [svc]
        pwd_tries = [password]
        # If install password fails, try common env aliases already tried via caller
        for cand in candidates_svc:
            if not cand:
                continue
            for pwd in pwd_tries:
                n = await _count_pg_table(job, cand, pwd, user, db_name, "users")
                if n >= 0:
                    probed = cand
                    password = pwd
                    actual["users"] = n
                    break
            if probed:
                break
        if not probed:
            raise RuntimeError(
                f"Could not verify restored data — DB service for {final_db} is not reachable "
                f"(compose cwd / auth). Tried user={user}."
            )
        for table in tables_to_check:
            if table == "users" and "users" in actual:
                continue
            n = await _count_pg_table(job, probed, password, user, db_name, table)
            if n >= 0:
                actual[table] = n
            elif table in expected:
                raise RuntimeError(
                    f"Could not COUNT {table} after restore — verification failed hard."
                )
    elif final_db in ("mysql", "mariadb"):
        svc = await _detect_db_container(job, final_db)
        if not svc:
            raise RuntimeError(
                f"Could not verify restored data — {final_db} container missing."
            )
        client_bins = _mysql_client_bins(final_db, svc)
        for table in tables_to_check:
            safe = "".join(c for c in table if c.isalnum() or c == "_")
            if safe != table:
                continue
            counted = False
            for mysql_cmd in client_bins:
                cmd = [
                    "docker", "compose", "exec", "-T",
                    "-e", f"MYSQL_PWD={password}",
                    svc, mysql_cmd, "-N", "-u", user, db_name,
                    "-e", f"SELECT COUNT(*) FROM `{safe}`;",
                ]
                ok, out = await _run(job, cmd, cwd=str(PASARGUARD_DIR), timeout=60)
                if ok:
                    for line in (out or "").splitlines():
                        if line.strip().isdigit():
                            actual[table] = int(line.strip())
                            counted = True
                            break
                if counted:
                    break
            if not counted and table in expected:
                raise RuntimeError(
                    f"Could not COUNT {table} after restore — verification failed hard."
                )
    else:
        raise RuntimeError(f"Unsupported final_db for verification: {final_db}")

    gaps = []
    soft_gaps = []
    # settings row counts often drift across PasarGuard versions (many KV rows →
    # one JSON blob) and mysqldump INSERT estimators over-count parentheses in
    # JSON values. Do not fail restore on settings alone when data is present.
    # hosts: after strip+reload, a partial landing (e.g. 11/12) is better than
    # failing the whole restore — hard-fail only when hosts stay 0 (handled in
    # _recover_hosts_if_missing). Soft-ok when at least one host row exists.
    soft_tables = frozenset({"settings", "hosts"})
    for table, want in expected.items():
        got = actual.get(table, -1)
        if got < 0:
            gaps.append(f"{table}: unreadable/{want}")
        elif got < want:
            msg = f"{table}: {got}/{want}"
            if table in soft_tables and got > 0:
                soft_gaps.append(msg)
                job.log(f"Verified {table}: {got} rows (expected ≥{want}, soft OK)")
            else:
                gaps.append(msg)
        else:
            job.log(f"Verified {table}: {got} rows (expected ≥{want})")

    if soft_gaps:
        job.log(
            "Soft verify note (non-fatal): " + "; ".join(soft_gaps)
        )

    # Even without precise dump estimates: refuse empty critical panel after restore
    critical = [t for t in STRICT_COMPLETE_TABLES if t in ("users", "hosts", "groups", "nodes", "admins", "inbounds")]
    critical_total = sum(actual.get(t, 0) for t in critical)
    expected_total = sum(expected.get(t, 0) for t in critical)
    if expected_total > 0 and critical_total == 0:
        gaps.append(f"critical_tables: 0 rows but backup estimated {expected_total}")
    if require_any_data and expected_total > 0 and critical_total == 0:
        gaps.append("panel data empty after restore")

    if gaps:
        raise RuntimeError(
            "Restore verification failed — data incomplete after convert/restore:\n"
            + "\n".join(gaps)
            + "\nUsers/hosts/groups/nodes/inbounds/admins must transfer. "
            "Env/certs alone are not a successful restore."
        )

    if not expected and require_any_data:
        job.log(
            "Warning: no backup row estimates; live counts: "
            + (", ".join(f"{k}={v}" for k, v in actual.items() if v > 0) or "all empty")
        )
        if critical_total == 0:
            raise RuntimeError(
                "Restore verification failed — panel database is empty after restore "
                "(users/hosts/groups/nodes all 0). Env/certs transfer is not enough."
            )

    return {k: v for k, v in actual.items() if v >= 0}


def _env_completeness_checklist(job: MigrationJob, final_db: str, backup_env: str) -> dict:
    """Log that panel env (port, subscription, telegram) survived change-DB."""
    text = _read_current_env()
    keys = [
        "SQLALCHEMY_DATABASE_URL",
        "UVICORN_PORT",
        "UVICORN_HOST",
        "UVICORN_SSL_CERTFILE",
        "UVICORN_SSL_KEYFILE",
        "SUBSCRIPTION_URL_PREFIX",
        "SUBSCRIPTION_PATH",
        "TELEGRAM_API_TOKEN",
        "TELEGRAM_ADMIN_ID",
        "XRAY_JSON",
        "SUDO_USERNAME",
    ]
    report: dict[str, str] = {}
    for key in keys:
        val = read_env_var(text, key)
        bak = read_env_var(backup_env, key)
        if key == "SQLALCHEMY_DATABASE_URL":
            ok = env_points_to_db(text, final_db)
            report[key] = "ok" if ok else "WRONG_ENGINE"
            job.log(f"Env check {key}: {'matches ' + final_db if ok else 'MISMATCH'}")
            continue
        if key.startswith("UVICORN_SSL_"):
            if bak and not val:
                report[key] = "MISSING_SSL"
                job.log(f"Env check {key}: missing (backup had SSL)")
            elif val:
                report[key] = "ok"
                job.log(f"Env check {key}: {val}")
            else:
                report[key] = "empty"
            continue
        if bak and not val:
            report[key] = "MISSING"
            job.log(f"Env check {key}: missing (was in backup)")
        elif val:
            report[key] = "ok"
            job.log(f"Env check {key}: present")
        else:
            report[key] = "empty"
    missing = [k for k, v in report.items() if v in ("MISSING", "WRONG_ENGINE", "MISSING_SSL")]
    if "SQLALCHEMY_DATABASE_URL" in missing:
        raise RuntimeError(
            f".env SQLALCHEMY_DATABASE_URL does not match final engine {final_db}"
        )
    if any(v == "MISSING_SSL" for v in report.values()):
        raise RuntimeError(
            "Backup SSL settings were not mapped into .env — certs restore failed."
        )
    return report


async def _restore_backup(job: MigrationJob, params: dict, analysis: dict) -> dict:
    upload_id = params["upload_id"]
    zip_path = Path(analysis["zip_path"])
    if not zip_path.exists():
        p = get_upload_path(upload_id)
        zip_path = Path(p) if p else zip_path
        if zip_path.is_dir():
            zips = list(zip_path.rglob("*.zip"))
            zip_path = zips[0] if zips else zip_path

    job.set_progress(5, "Extracting backup...")
    # Honor wizard options chosen before restore starts.
    disable_nodes = bool(params.get("disable_nodes_after_restore"))
    stronger_heal = bool(params.get("stronger_heal"))
    # Stronger heal retry always skips bad user rows.
    skip_bad = True if stronger_heal else bool(params.get("skip_bad_user_rows", True))
    params["skip_bad_user_rows"] = skip_bad
    params["stronger_heal"] = stronger_heal
    job.log(
        f"Restore options: disable_nodes_after_restore={disable_nodes}, "
        f"skip_bad_user_rows={skip_bad}, stronger_heal={stronger_heal} "
        f"(passwords/versions heal automatically)"
    )
    work = Path(tempfile.mkdtemp(prefix="pg-restore-work-", dir=str(UPLOAD_DIR)))
    try:
        _unpack_backup(zip_path, work)
        root = work
        current_env = _read_current_env()
        # Failed sqlite→server converts can leave PASARGUARD_DB_ENGINE=sqlite while
        # compose still runs Timescale/MySQL. Heal before we decide installed_db.
        healed_env, healed_to = heal_stale_sqlite_engine_env(current_env)
        if healed_to and healed_env != current_env:
            try:
                if PASARGUARD_ENV.exists():
                    shutil.copy2(
                        PASARGUARD_ENV,
                        PASARGUARD_ENV.with_suffix(".env.bak-before-heal"),
                    )
                PASARGUARD_ENV.write_text(healed_env, encoding="utf-8")
                job.log(
                    f"Healed stale sqlite engine stamp/URL → {healed_to} "
                    "(compose still has a server DB)"
                )
            except OSError as exc:
                job.log(f"Could not write healed .env: {exc}")
            current_env = healed_env
        install_env_snapshot = current_env
        backup_env_path = _find_env(work)
        if backup_env_path:
            backup_env = backup_env_path.read_text(encoding="utf-8", errors="ignore")
        else:
            job.log("Backup has no .env — keeping live panel settings")
            backup_env = current_env
        # Prefer analyze() result (timescale manifest override); never trust live compose for backup label
        backup_db = analysis.get("backup_db") or detect_db_type_from_env(backup_env, prefer_compose=False)
        _picked_db = await _ask_restore_source_if_ambiguous(job, work, analysis, backup_db)
        if _picked_db:
            backup_db = _picked_db
        dump_path = resolve_backup_sql_dump(work, env_db=backup_db)
        if dump_path:
            try:
                rel = dump_path.relative_to(work)
            except ValueError:
                rel = dump_path.name
            job.log(f"Using dump file: {rel}")
        installed_db = detect_db_type_from_env(current_env) or get_pasarguard_db_type()

        from app.services.newer_backup import refuse_newer_backup

        from_sqlite = backup_db == "sqlite" or analysis.get("layout") == "sqlite_file"
        newest = resolve_backup_sqlite(work, env_db=backup_db) if from_sqlite else dump_path
        if newest:
            await refuse_newer_backup(_RestoreMini(job, {"target_db": "sqlite"}), newest)

        job.log(f"Backup DB={backup_db}, installed DB={installed_db}, layout={analysis.get('layout')}")

        # Preserve CURRENT live credentials (password mismatch fix)
        cur_url = read_env_var(current_env, "SQLALCHEMY_DATABASE_URL")
        cur_db_pass = read_env_var(current_env, "DB_PASSWORD")
        cur_mysql_root = read_env_var(current_env, "MYSQL_ROOT_PASSWORD")
        cur_user, cur_name = live_database_identity(current_env)
        from app.services.db_auth import install_server_password
        from app.services.env_migration import parse_sqlalchemy_url

        cur_url_pwd = (
            parse_sqlalchemy_url(cur_url, current_env).get("password")
            if cur_url and "sqlite" not in cur_url.lower()
            else None
        )
        # Include URL password — many Timescale installs only store the secret
        # inside SQLALCHEMY_DATABASE_URL (sqlite backups never provide one).
        cur_pg_pass = (
            read_env_var(current_env, "POSTGRES_PASSWORD")
            or cur_db_pass
            or cur_url_pwd
            or ""
        )
        job.add_secret(cur_db_pass, cur_mysql_root, cur_pg_pass, cur_url_pwd)

        # Stage archive into official backup dir for traceability
        PASARGUARD_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        staged = PASARGUARD_BACKUP_DIR / f"pgclockmg_restore_{job.job_id}.zip"
        shutil.copy2(zip_path, staged)
        job.log(f"Staged backup at {staged}")

        # Baseline expectations from backup files (before any wipe/convert)
        expected_counts: dict[str, int] = dict(analysis.get("table_counts") or {})
        if not expected_counts:
            expected_counts = _estimate_backup_table_counts(root, analysis.get("layout"))
        if expected_counts:
            job.log(
                "Backup expected counts: "
                + ", ".join(f"{k}={v}" for k, v in list(expected_counts.items())[:10])
            )
        else:
            job.log("Backup expected counts: unavailable — will require non-empty panel after restore")

        # TimescaleDB version alignment ONLY when restoring into a live PG-family engine.
        # Hard convert (timescale → mysql) must not run psql against the mysql container.
        ts_versions = analysis.get("timescaledb_versions") or []
        wanted_ts = parse_timescale_wanted(ts_versions)
        catalog_era = analysis.get("timescaledb_chunk_catalog")
        if not catalog_era and backup_db in ("timescaledb", "postgresql"):
            catalog_era = detect_backup_chunk_catalog_era(root)
            if catalog_era:
                analysis["timescaledb_chunk_catalog"] = catalog_era
                job.log(f"Detected Timescale chunk catalog era from dump: {catalog_era}")
        ts_min_version = analysis.get("timescaledb_min_version")
        if not ts_min_version and backup_db in ("timescaledb", "postgresql"):
            ts_min_version = detect_backup_ts_catalog_floor(root)
            if ts_min_version:
                analysis["timescaledb_min_version"] = ts_min_version
        if ts_min_version:
            job.log(f"Backup catalog requires TimescaleDB >= {ts_min_version}")
        if installed_db in ("timescaledb", "postgresql"):
            container = await _detect_db_container(job, installed_db)
            live_ver = None
            if container:
                live_ver = await _read_timescaledb_version(
                    job, container,
                    cur_pg_pass or "",
                    user=cur_user or "postgres",
                )
            # Single-layout dumps often lack manifest versions — infer from chunk catalog era
            # so pre-2.29 backups are not restored into timescale/timescaledb:latest (2.29+).
            align_to = resolve_wanted_ts_for_live(
                wanted_ts, live_ver=live_ver, catalog_era=catalog_era,
                # Plain PostgreSQL installs have no timescaledb image to pin — that
                # path strips Timescale DDL from the dump instead.
                min_ver=ts_min_version if installed_db == "timescaledb" else None,
            )
            if align_to and live_ver and live_ver != align_to:
                job.log(
                    f"TimescaleDB mismatch: live={live_ver} backup={align_to}"
                    + (f" (catalog={catalog_era})" if catalog_era else "")
                    + (f" (min={ts_min_version})" if ts_min_version else "")
                )
                await _align_timescaledb_image(job, align_to, wipe_data=True)
            elif align_to and not live_ver and installed_db == "timescaledb":
                job.log(
                    f"Could not probe live TimescaleDB — pinning image to backup version {align_to}"
                )
                await _align_timescaledb_image(job, align_to, wipe_data=True)
            elif (
                catalog_era == "schema_name"
                and live_ver
                and ts_version_ge(live_ver, TS_FIRST_RELID_CHUNK)
                and not align_to
            ):
                # Defensive: fingerprint says old dump, live is 2.29+
                job.log(
                    f"TimescaleDB catalog era mismatch: dump has schema_name, live={live_ver} — "
                    f"pinning to {TS_LAST_SCHEMA_NAME_CHUNK}"
                )
                await _align_timescaledb_image(job, TS_LAST_SCHEMA_NAME_CHUNK, wipe_data=True)

        # Destination = installed panel DB. Soft-family (mysql↔mariadb, pg↔timescale) needs no convert.
        target_db = installed_db or params.get("target_db") or backup_db
        from app.panels import can_convert_databases
        if (
            backup_db and target_db
            and backup_db != target_db
            and not soft_db_family(backup_db, target_db)
            and not can_convert_databases(backup_db, target_db)
        ):
            raise RuntimeError(
                f"Unsupported cross-DB conversion: {backup_db} → {target_db}."
            )
        needs_convert = bool(
            backup_db and target_db
            and backup_db != target_db
            and not soft_db_family(backup_db, target_db)
        )
        if needs_convert:
            job.log(f"DB mismatch — will auto-convert {backup_db} → {target_db}")

        # Backup passwords (PG same-engine may prefer these; MySQL same-engine is install-first).
        bak_db_pass = read_env_var(backup_env, "DB_PASSWORD")
        bak_mysql_root = read_env_var(backup_env, "MYSQL_ROOT_PASSWORD")
        bak_pg_pass = read_env_var(backup_env, "POSTGRES_PASSWORD") or bak_db_pass
        bak_user = read_env_var(backup_env, "DB_USER") or read_env_var(backup_env, "POSTGRES_USER")
        bak_name = read_env_var(backup_env, "DB_NAME") or read_env_var(backup_env, "POSTGRES_DB")
        bak_url = read_env_var(backup_env, "SQLALCHEMY_DATABASE_URL")
        job.add_secret(bak_db_pass, bak_mysql_root, bak_pg_pass)

        job.set_progress(40, "Restoring database...")
        from app.services.multiworker_stack import require_panel_stopped

        await require_panel_stopped(job)

        restore_engine = backup_db
        if backup_db == "sqlite" or analysis.get("layout") == "sqlite_file":
            restore_engine = "sqlite"
            await _restore_sqlite(job, root)
            expected_counts = _snapshot_sqlite_counts(PASARGUARD_DATA / "db.sqlite3") or expected_counts
            if expected_counts:
                job.log(
                    "Backup SQLite counts: "
                    + ", ".join(f"{k}={v}" for k, v in expected_counts.items())
                )
        elif backup_db in ("mysql", "mariadb"):
            if needs_convert:
                dump = dump_path
                if not dump or not dump.exists():
                    raise RuntimeError("SQL dump missing — cannot convert without dump")
                job.log(
                    f"Hard convert path: skip native {backup_db} container restore; "
                    f"will import dump → {target_db}"
                )
            else:
                # Soft family / same engine: always restore into the INSTALLED service
                restore_into = installed_db if soft_db_family(backup_db, installed_db) else backup_db
                await _restore_mysql(
                    job, root, restore_into or backup_db, current_env, backup_env,
                    dump=dump_path,
                )
                # Keep the install secret that pre-heal already applied to the live
                # volume. App dumps rarely rewrite mysql.user — flipping .env to the
                # backup password here is what caused Access denied @127.0.0.1.
                sync_pass = mysql_same_engine_panel_password(
                    install_root=cur_mysql_root,
                    install_app=cur_db_pass,
                    install_url=cur_url_pwd,
                    backup_root=bak_mysql_root,
                    backup_app=bak_db_pass,
                )
                svc = await _detect_db_container(job, restore_into or installed_db or backup_db)
                app_user = cur_user or bak_user or "pasarguard"
                dbn = cur_name or bak_name or "pasarguard"
                eng = restore_into or installed_db or backup_db
                if svc and sync_pass:
                    ok_login = await _ensure_mysql_panel_login(
                        job, svc, sync_pass,
                        app_user=app_user,
                        db_type=eng,
                        db_name=dbn,
                        auth_passwords=[
                            p for p in (
                                cur_mysql_root, cur_db_pass, cur_url_pwd,
                                bak_mysql_root, bak_db_pass,
                            ) if p
                        ],
                    )
                    if not ok_login:
                        raise RuntimeError(
                            "MySQL same-engine restore: could not prove panel login as "
                            f"{app_user}@127.0.0.1 after password heal. "
                            "Check MYSQL_ROOT_PASSWORD / DB_PASSWORD on the live install."
                        )
        elif backup_db in ("postgresql", "timescaledb"):
            if needs_convert:
                dump = dump_path
                if not dump or not dump.exists():
                    if analysis.get("layout") != "multi":
                        raise RuntimeError("PostgreSQL dump missing — cannot convert without dump")
                job.log(
                    f"Hard convert path: skip native {backup_db} restore into foreign engine; "
                    f"will import dump → {target_db}"
                )
            else:
                # Soft family / same engine: always restore into the INSTALLED service
                restore_into = installed_db if soft_db_family(backup_db, installed_db) else backup_db
                await _restore_postgres(
                    job, root, restore_into or backup_db, current_env, backup_env, analysis,
                    dump=dump_path,
                )
                svc = await _detect_db_container(job, restore_into or installed_db or backup_db)
                # Backup preferred (globals may restore old roles); else install.
                sync_pass = bak_pg_pass or bak_db_pass or cur_pg_pass or cur_db_pass or ""
                if svc and sync_pass:
                    await _sync_pg_role_passwords(
                        job, svc, sync_pass,
                        cur_user or bak_user or "postgres",
                        cur_name or bak_name or "pasarguard",
                    )
        else:
            raise RuntimeError(f"Unsupported backup database: {backup_db}")

        if not restore_engine:
            raise RuntimeError(f"Unsupported backup database: {backup_db}")

        job.set_progress(75, "Merging configuration...")
        if needs_convert:
            # Hard convert into already-installed target — keep install credentials +
            # install SQLALCHEMY URL / engine stamp so a failed convert cannot leave
            # the panel on the backup's sqlite stamp forever.
            # SQLite backups have no password — always stamp install server secrets.
            install_pwd = (
                install_server_password(current_env, target_db or installed_db or "")
                or cur_pg_pass
                or cur_mysql_root
                or cur_db_pass
                or ""
            )
            preserve = {
                "DB_PASSWORD": install_pwd or cur_db_pass,
                "DB_USER": cur_user,
                "DB_NAME": cur_name,
                "PASARGUARD_DB_ENGINE": target_db or installed_db or "",
            }
            if (target_db or "") in ("mysql", "mariadb"):
                preserve["MYSQL_ROOT_PASSWORD"] = (
                    cur_mysql_root or install_pwd or cur_db_pass
                )
            elif (target_db or "") in ("postgresql", "timescaledb"):
                preserve["POSTGRES_PASSWORD"] = install_pwd or cur_pg_pass or cur_db_pass
            if cur_url and "sqlite" not in cur_url.lower():
                preserve["SQLALCHEMY_DATABASE_URL"] = cur_url
            job.log(
                f"Hard-convert merge: keeping install DB URL/stamp "
                f"({preserve.get('PASARGUARD_DB_ENGINE') or target_db})"
                + (
                    " — sqlite source has no password; install Timescale/MySQL secret kept"
                    if (backup_db or "") == "sqlite"
                    else ""
                )
            )
        else:
            # Same / soft-family engine: password in .env must match live roles.
            family_eng = (target_db or backup_db or "").lower()
            if family_eng in ("mysql", "mariadb"):
                # Install-first (matches pre-heal + TCP login prove above).
                same_pass = mysql_same_engine_panel_password(
                    install_root=cur_mysql_root,
                    install_app=cur_db_pass,
                    install_url=cur_url_pwd,
                    backup_root=bak_mysql_root,
                    backup_app=bak_db_pass,
                )
                same_root = same_pass
                same_pg = ""
                used_install_secret = bool(
                    same_pass and same_pass in (
                        cur_mysql_root, cur_db_pass, cur_url_pwd,
                    )
                )
            elif family_eng in ("postgresql", "timescaledb"):
                # PG globals.sql can restore backup role secrets — prefer backup.
                same_pass = (
                    bak_pg_pass or bak_db_pass
                    or cur_pg_pass or cur_db_pass or ""
                )
                same_root = ""
                same_pg = same_pass
                used_install_secret = not bool(bak_pg_pass or bak_db_pass)
            else:
                same_pass = bak_db_pass or bak_pg_pass or bak_mysql_root or ""
                same_root = bak_mysql_root or same_pass or ""
                same_pg = bak_pg_pass or bak_db_pass or same_pass or ""
                used_install_secret = not bool(
                    bak_db_pass or bak_pg_pass or bak_mysql_root
                )
            if not same_pass and (backup_db or "") != "sqlite" and (target_db or "") != "sqlite":
                raise RuntimeError(
                    "Same-engine restore needs a database password in the backup or "
                    "install .env (DB_PASSWORD / POSTGRES_PASSWORD / MYSQL_ROOT_PASSWORD)."
                )
            preserve = {
                "DB_PASSWORD": same_pass,
                # The server keeps the names it was installed with: the containers and the
                # panel URL use them, and the backup was restored into that database.
                "DB_USER": cur_user or bak_user,
                "DB_NAME": cur_name or bak_name,
            }
            if family_eng in ("mysql", "mariadb"):
                preserve["MYSQL_ROOT_PASSWORD"] = same_root
            elif family_eng in ("postgresql", "timescaledb"):
                preserve["POSTGRES_PASSWORD"] = same_pg
            job.log(
                "Same-engine restore: writing "
                + ("install" if used_install_secret else "backup")
                + " DB password into live .env "
                "(keeps panel auth aligned with restored roles)"
            )
            # Keep install URL host/port layout; password matches live roles (install for MySQL).
            if cur_url and same_pass:
                from app.services.env_migration import _replace_sqlalchemy_password
                preserve["SQLALCHEMY_DATABASE_URL"] = _replace_sqlalchemy_password(cur_url, same_pass)
            elif cur_url:
                preserve["SQLALCHEMY_DATABASE_URL"] = cur_url
            elif bak_url:
                preserve["SQLALCHEMY_DATABASE_URL"] = bak_url

        await _merge_env_after_restore(
            job, backup_env, install_env_snapshot,
            preserve=preserve,
            target_db=target_db or backup_db,
        )

        await _restore_data_files(job, root)

        # Source path for cross-DB convert (must exist before workdir cleanup)
        convert_source: str | None = None
        if restore_engine == "sqlite" or analysis.get("layout") == "sqlite_file":
            convert_source = str(PASARGUARD_DATA / "db.sqlite3")
        else:
            dump = dump_path or resolve_backup_sql_dump(root, env_db=backup_db)
            if dump and dump.exists():
                convert_source = str(dump)
            elif analysis.get("layout") == "multi":
                # Prefer the application DB dump (skip globals.sql which has roles only)
                manifest = root / "pg_dump" / "manifest.tsv"
                candidates: list[Path] = []
                if manifest.exists():
                    for line in manifest.read_text(encoding="utf-8", errors="ignore").splitlines():
                        parts = line.split("\t")
                        if len(parts) >= 4:
                            cand = root / "pg_dump" / safe_upload_name(parts[3])
                            if cand.exists():
                                candidates.append(cand)
                if not candidates and (root / "pg_dump").is_dir():
                    candidates = sorted((root / "pg_dump").glob("*.sql"))
                for cand in candidates:
                    if cand.name.lower() in ("globals.sql", "roles.sql"):
                        continue
                    convert_source = str(cand)
                    break
                if not convert_source and candidates:
                    convert_source = str(candidates[0])
                if convert_source:
                    job.log(f"Hard convert source dump: {Path(convert_source).name}")

        final_db = restore_engine
        copy_stats: dict = {}
        copy_report: dict = {}
        if target_db and restore_engine != target_db and not soft_db_family(restore_engine, target_db):
            # Engine-aware install password — never prefer leftover MYSQL_* on a
            # Timescale install (or POSTGRES_* on MySQL) during convert auth heal.
            # SQLite source never contributes a password.
            if (target_db or "") in ("mysql", "mariadb"):
                convert_pass = (
                    install_server_password(install_env_snapshot, target_db)
                    or cur_mysql_root or cur_db_pass or ""
                )
            elif (target_db or "") in ("postgresql", "timescaledb"):
                convert_pass = (
                    install_server_password(install_env_snapshot, target_db)
                    or cur_pg_pass or cur_db_pass or ""
                )
            else:
                convert_pass = cur_db_pass or cur_pg_pass or cur_mysql_root or ""
            convert_user = cur_user or (
                "root" if (target_db or "") in ("mysql", "mariadb") else "pasarguard"
            )
            final_db, copy_stats, copy_report = await _maybe_cross_db_after_restore(
                job, params, restore_engine, target_db,
                convert_pass,
                convert_user,
                cur_name or "pasarguard",
                source_path=convert_source,
                install_env_snapshot=install_env_snapshot,
            )
            src_from_copy = (copy_report or {}).get("source_counts") or {}
            if src_from_copy:
                from app.services.native_migration.copy_core import VERIFY_TABLES

                expected_counts = {
                    k: v
                    for k, v in src_from_copy.items()
                    if isinstance(v, int) and v > 0 and k in VERIFY_TABLES
                }
            soft_gaps = (copy_report or {}).get("soft_incomplete") or []
            if soft_gaps:
                job.log(
                    "Non-critical tables partially skipped (orphans/history OK): "
                    + ", ".join(
                        f"{i['table']} {i['copied']}/{i['source']}" for i in soft_gaps[:8]
                    )
                )
            if copy_report.get("has_gaps"):
                crit = copy_report.get("critical_incomplete") or copy_report.get("incomplete") or []
                raise RuntimeError(
                    "Migration incomplete — critical tables were not fully copied:\n"
                    + ", ".join(
                        f"{i.get('table')} {i.get('copied')}/{i.get('source')}" for i in crit
                    )
                )
        elif target_db and soft_db_family(restore_engine, target_db):
            final_db = target_db

        # Convert path must never leave the panel on an intermediate/backup engine
        if needs_convert:
            landed = final_db or ""
            want = installed_db or target_db or ""
            if not landed or (landed == "sqlite" and want != "sqlite") or (
                want
                and landed != want
                and not soft_db_family(landed, want)
            ):
                _rollback_env_after_failed_convert(job, install_env_snapshot, want or target_db)
                raise RuntimeError(
                    f"Cross-DB convert did not land on installed engine {want or '?'}; "
                    f"got {landed or 'n/a'}. Install .env was restored."
                )

        # After convert / same-engine: credentials must match what we wrote into .env
        final_engine_pre = final_db or target_db or restore_engine or backup_db
        if not final_engine_pre:
            raise RuntimeError(
                "Could not determine the target database engine after restore"
            )
        live_admin = (copy_report or {}).get("live_admin") or {}
        if needs_convert:
            verify_user = cur_user or live_admin.get("user") or "pasarguard"
            verify_db = cur_name or live_admin.get("database") or "pasarguard"
            if (final_engine_pre or "") in ("mysql", "mariadb"):
                verify_pass = (
                    cur_mysql_root or cur_db_pass or live_admin.get("password") or ""
                )
                # Prefer convert's live admin (usually root) — never leave
                # verify_user=pasarguard with root password.
                if live_admin.get("user"):
                    verify_user = live_admin["user"]
                elif not verify_user or verify_user == "pasarguard":
                    verify_user = "root"
            else:
                # Prefer POSTGRES_PASSWORD (cur_pg_pass already falls back to DB_PASSWORD)
                verify_pass = (
                    live_admin.get("password") or cur_pg_pass or ""
                )
                if live_admin.get("user"):
                    verify_user = live_admin["user"]
        else:
            verify_user = cur_user or bak_user or live_admin.get("user") or "pasarguard"
            verify_db = cur_name or bak_name or live_admin.get("database") or "pasarguard"
            if (final_engine_pre or "") in ("mysql", "mariadb"):
                # Must match pre-heal + post-import TCP prove + .env merge (install-first).
                # Preferring backup here used to re-ALTER roles to the dump secret and
                # leave pasarguard@127.0.0.1 Access denied on panel boot.
                verify_pass = (
                    mysql_same_engine_panel_password(
                        install_root=cur_mysql_root,
                        install_app=cur_db_pass,
                        install_url=cur_url_pwd,
                        backup_root=bak_mysql_root,
                        backup_app=bak_db_pass,
                    )
                    or live_admin.get("password")
                    or ""
                )
            else:
                verify_pass = (
                    bak_db_pass or bak_pg_pass or bak_mysql_root
                    or live_admin.get("password") or ""
                )
        if (
            final_engine_pre in ("postgresql", "timescaledb")
            and verify_pass
        ):
            svc = await _detect_db_container(job, final_engine_pre)
            if svc:
                job.log(
                    f"Aligning DB roles to {'install' if needs_convert else 'backup'} password "
                    f"(user={verify_user}) so .env and Timescale/Postgres match"
                )
                await _sync_pg_role_passwords(
                    job, svc, verify_pass, verify_user, verify_db,
                )
        elif final_engine_pre in ("mysql", "mariadb") and verify_pass:
            svc = await _detect_db_container(job, final_engine_pre)
            if svc:
                auth_pwds = [
                    p for p in (
                        cur_mysql_root, cur_db_pass, cur_url_pwd,
                        bak_mysql_root, bak_db_pass,
                        live_admin.get("password"),
                    ) if p
                ]
                if needs_convert:
                    # Convert already uses install secrets — keep prior sync path.
                    job.log(
                        f"Aligning MySQL roles to install password "
                        f"(user={verify_user})"
                    )
                    await _sync_mysql_passwords(
                        job, svc, verify_pass,
                        user=verify_user or "pasarguard",
                        db_type=final_engine_pre,
                        db_name=verify_db or "pasarguard",
                        auth_passwords=auth_pwds,
                    )
                else:
                    # Same-engine: prove pasarguard@127.0.0.1 before finalize/boot.
                    job.log(
                        f"Aligning MySQL roles to install password "
                        f"(user={verify_user}) with TCP panel-login prove"
                    )
                    ok_align = await _ensure_mysql_panel_login(
                        job, svc, verify_pass,
                        app_user=verify_user or "pasarguard",
                        db_type=final_engine_pre,
                        db_name=verify_db or "pasarguard",
                        auth_passwords=auth_pwds,
                    )
                    if not ok_align:
                        raise RuntimeError(
                            "MySQL same-engine restore: panel TCP login still fails as "
                            f"{verify_user}@127.0.0.1 after role align. "
                            "Check MYSQL_ROOT_PASSWORD / DB_PASSWORD on the live install."
                        )

        job.set_progress(88, "Finalizing .env for target database...")
        await _finalize_env_after_restore(
            job,
            install_env_snapshot,
            final_engine_pre,
            verify_pass,
            verify_user,
            verify_db,
        )
        _env_completeness_checklist(
            job,
            final_engine_pre,
            backup_env,
        )

        if final_db and final_db != "sqlite" and (needs_convert or restore_engine == "sqlite"):
            _relocate_sqlite_after_convert(job)

        job.set_progress(90, "Starting PasarGuard...")
        final_engine = final_db or installed_db or backup_db or final_engine_pre
        mini_params: dict = {
            "target_db": final_engine,
            "target_db_password": verify_pass,
            "target_db_user": verify_user,
            "target_db_name": verify_db,
            "target_db_host": "127.0.0.1",
            "_auto_db_credentials": True,
        }
        if final_engine in ("postgresql", "timescaledb"):
            mini_params["_resolved_target_conn"] = {
                "user": verify_user,
                "password": verify_pass,
                "database": verify_db,
                "host": "127.0.0.1",
                "port": "5432",
                "db_type": final_engine,
            }
        mini = _RestoreMini(job, mini_params)
        if final_engine == "timescaledb":
            await _return_to_own_timescale(job, verify_user, verify_pass, verify_db)

        verify_pass, verify_user, verify_db = await _prepare_panel_boot_after_finalize(
            job,
            mini,
            final_engine,
            verify_pass,
            verify_user,
            verify_db,
            from_convert=needs_convert,
        )
        mini.params["target_db_password"] = verify_pass
        mini.params["target_db_user"] = verify_user
        mini.params["target_db_name"] = verify_db
        if final_engine in ("postgresql", "timescaledb"):
            mini.params["_resolved_target_conn"] = {
                "user": verify_user,
                "password": verify_pass,
                "database": verify_db,
                "host": "127.0.0.1",
                "port": "5432",
                "db_type": final_engine,
            }

        async def reload_hosts(*, only_if_empty: bool = False) -> None:
            if final_engine not in ("postgresql", "timescaledb"):
                return
            hosts_dump = dump_path
            if (not hosts_dump or not hosts_dump.exists()) and convert_source:
                cand = Path(convert_source)
                if cand.exists() and (
                    cand.suffix.lower() == ".sql"
                    or cand.name.lower().endswith(".sql.gz")
                ):
                    hosts_dump = cand
            if not hosts_dump or not hosts_dump.exists():
                hosts_dump = resolve_backup_sql_dump(root, env_db=backup_db)
            if hosts_dump and hosts_dump.exists():
                hosts_dump = _ensure_plain_sql(hosts_dump)
            candidates = list(_backup_dump_files(root, max_files=8))
            if hosts_dump and hosts_dump not in candidates:
                candidates.insert(0, hosts_dump)
            await _recover_hosts_if_missing(
                job,
                final_engine,
                verify_pass,
                verify_user,
                verify_db,
                hosts_dump,
                expected_hosts=int(expected_counts.get("hosts") or 0),
                dump_candidates=candidates,
                only_if_empty=only_if_empty,
            )

        hosts_ready = False
        # Same-engine / soft-family: run one-shot alembic WHILE the panel is down.
        # Starting the panel first caused dual alembic (all-in-one + one-shot) on
        # the same DB — Timescale/PG restores hung or the panel vanished mid-Context.
        # Convert path already aligned schema to head — skip re-sync there.
        if should_sync_alembic_before_panel_boot(needs_convert):
            job.log("Stopping panel stack before one-shot alembic sync (avoid dual migrate)…")
            from app.services.multiworker_stack import stop_panel_stack

            await stop_panel_stack(job)
            from app.services.native_migration.schema_upgrade import DROPS_NOISE
            from app.services.pasarguard_ops import _revision_known_to_pasarguard

            if final_engine in ("postgresql", "timescaledb") and await _revision_known_to_pasarguard(
                mini, DROPS_NOISE,
            ):
                # This panel's upgrade rewrites settings of the hosts, so they have to be there.
                await reload_hosts()
                hosts_ready = True
            try:
                from app.services.pasarguard_ops import sync_alembic_for_startup

                await sync_alembic_for_startup(mini, final_engine, data_filled=True)
            except Exception as e:
                low = str(e).lower()
                if "already at head" in low:
                    job.log(f"Alembic sync note: {e}")
                else:
                    raise
            if final_engine in ("timescaledb", "postgresql"):
                await _ensure_timescaledb_not_in_restore_mode(
                    job, verify_pass, verify_user, verify_db,
                )
        else:
            job.log("Skipping full alembic re-sync after convert (schema already at head)")

        # Force recreate so panel picks up finalized .env (DB URL / SSL / NATS).
        # Multi-worker stacks need NATS ready before panel workers boot.
        from app.services.multiworker_stack import start_panel_stack

        from app.services.pasarguard_ops import (
            build_panel_boot_warning,
            is_panel_config_boot_failure,
        )

        from app.services.core_certs import repair_core_certs

        await repair_core_certs(mini)
        panel_boot_warning: dict | None = None
        ok, out = await start_panel_stack(job, force_recreate=True)
        if not ok:
            job.log(f"compose recreate warning: {out[-1500:]}")
            mismatch = detect_ts_mismatch_from_text(out)
            if mismatch:
                job.log(
                    f"Timescale mismatch noted ({mismatch[0]} vs {mismatch[1]}) — "
                    "retag only, no data wipe after restore"
                )
                await _align_timescaledb_image(job, mismatch[0], wipe_data=False)
                ok, out = await start_panel_stack(job, force_recreate=True)
            if not ok:
                start_blob = (out or "")[-2000:]
                if is_panel_config_boot_failure(start_blob):
                    # Do not abort before data verify — SSL/panel-config crash
                    # is a success+warning once rows are confirmed.
                    panel_boot_warning = build_panel_boot_warning(start_blob)
                    job.log(
                        "WARNING: panel force-recreate failed due to panel config "
                        "(e.g. SSL); continuing to verify restored data…"
                    )
                else:
                    raise RuntimeError(
                        "PasarGuard failed to start after restore (force-recreate):\n"
                        f"{start_blob}"
                    )
        from app.services.multiworker_stack import detect_multiworker_stack

        boot_wait = 20 if detect_multiworker_stack().get("orchestrate") else 8
        await asyncio.sleep(boot_wait)

        # Re-read password from finalized .env in case finalize adjusted it
        env_now = _read_current_env()
        if final_engine in ("mysql", "mariadb"):
            verify_pass = (
                read_env_var(env_now, "DB_PASSWORD")
                or read_env_var(env_now, "MYSQL_ROOT_PASSWORD")
                or read_env_var(env_now, "MYSQL_PASSWORD")
                or verify_pass
            )
        else:
            verify_pass = (
                read_env_var(env_now, "POSTGRES_PASSWORD")
                or read_env_var(env_now, "DB_PASSWORD")
                or verify_pass
            )
        verify_user = read_env_var(env_now, "DB_USER") or verify_user
        verify_db = read_env_var(env_now, "DB_NAME") or verify_db

        # Hosts are stripped from the dump during import and re-applied here
        # after alembic against the live schema (convert_value + INSERT).
        await reload_hosts(only_if_empty=hosts_ready)

        verified = await _verify_restored_data(
            job,
            final_engine,
            verify_pass,
            verify_user,
            verify_db,
            expected_counts,
            # Always require panel data when we cannot estimate backup rows
            # (matches the log line above) — env/certs alone are not success.
            require_any_data=True,
        )

        if params.get("disable_nodes_after_restore"):
            await _disable_nodes_after_restore(
                job, final_engine, verify_pass, verify_user, verify_db,
            )

        from app.services.pasarguard_ops import verify_pasarguard_healthy

        try:
            await verify_pasarguard_healthy(mini)
            # Panel recovered after a soft start warning (e.g. brief SSL probe noise).
            panel_boot_warning = None
        except Exception as e:
            # Data already verified above — panel SSL/config crash is a warning.
            if is_panel_config_boot_failure(e):
                panel_boot_warning = build_panel_boot_warning(e)
                job.log(
                    "WARNING: restored data verified, but PasarGuard panel did not "
                    f"become healthy ({panel_boot_warning.get('kind')}): "
                    f"{panel_boot_warning.get('en')}"
                )
            else:
                raise

        # Old subscription links (pg-redirect) — reinstall + enable automatically.
        redirect_restore: dict = {}
        try:
            from app.services.redirect_ops import restore_pg_redirect_from_backup, retire_links_of_other_users

            job.set_progress(97, "Restoring old subscription links (pg-redirect)...")
            redirect_restore = await restore_pg_redirect_from_backup(mini, root, work)
            if not redirect_restore.get("present"):
                redirect_restore = await retire_links_of_other_users(mini)
        except Exception as e:  # never fail a verified restore here
            job.log(f"pg-redirect restore note: {e}")

        access = get_panel_access_info()
        if redirect_restore.get("present"):
            access["redirect_restore"] = redirect_restore
        access["nodes_disabled"] = bool(params.get("disable_nodes_after_restore"))
        access["restored"] = True
        access["backup_db"] = backup_db
        access["final_db"] = final_db
        access["staged_backup"] = str(staged)
        access["auto_db_convert"] = bool(
            backup_db and final_db and backup_db != final_db and not soft_db_family(backup_db, final_db)
        )
        access["copy_stats"] = copy_stats or verified
        access["copy_report"] = copy_report
        from app.services.native_migration.schema_upgrade import warnings as upgrade_warnings

        try:
            nodes = await asyncio.to_thread(
                server_extras.restore_nodes, root, job.log, start=not params.get("disable_nodes_after_restore"),
            )
        except (OSError, ValueError) as exc:  # never fail a verified restore here
            job.log(f"Node restore note: {exc}")
            nodes = {}
        extras = server_extras.messages(getattr(job, "compose_not_used", []), nodes)
        warned = upgrade_warnings(job, _read_current_env())
        access["warnings"] = {
            lang: [*warned.get(lang, []), *extras.get(lang, [])] for lang in {*warned, *extras}
        }
        access["verified_counts"] = verified
        access["transfer_summary"] = build_transfer_summary(verified or copy_stats)
        if panel_boot_warning:
            access["panel_boot_warning"] = panel_boot_warning
            access["panel_healthy"] = False
        else:
            access["panel_healthy"] = True
        return access
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def _disable_nodes_after_restore(
    job: MigrationJob,
    db_type: str,
    password: str,
    user: str,
    db_name: str,
) -> None:
    """Set all nodes to disabled state after restore so the operator can enable them manually.

    PasarGuard uses a ``status`` TEXT column on the ``nodes`` table.
    Known status values: 'healthy', 'unhealthy', 'disabled'.
    We set every non-disabled node to 'disabled'.
    """
    job.log("Disabling all nodes as requested (nodes_disabled_after_restore)...")

    if db_type in ("postgresql", "timescaledb"):
        svc = await _detect_db_container(job, db_type)
        if not svc:
            job.log("Could not detect DB container — skipping node disable")
            return
        sql = "UPDATE nodes SET status = 'disabled' WHERE status != 'disabled';"
        ok, out = await _run(
            job,
            [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={password}",
                svc, "psql", "-U", user, "-d", db_name,
                "-v", "ON_ERROR_STOP=0", "-c", sql,
            ],
            cwd=str(PASARGUARD_DIR),
            timeout=30,
        )
        if ok:
            job.log("All nodes set to disabled (PostgreSQL/TimescaleDB)")
        else:
            job.log(f"Node disable warning: {(out or '')[-300:]}")

    elif db_type in ("mysql", "mariadb"):
        svc = await _detect_db_container(job, db_type)
        if not svc:
            job.log("Could not detect DB container — skipping node disable")
            return
        sql = "UPDATE nodes SET status = 'disabled' WHERE status != 'disabled';"
        last_out = ""
        for bin_name in _mysql_client_bins(db_type, svc):
            ok, out = await _run(
                job,
                [
                    "docker", "compose", "exec", "-T",
                    "-e", f"MYSQL_PWD={password}",
                    svc, bin_name, "-u", user,
                    "-D", db_name, "-e", sql,
                ],
                cwd=str(PASARGUARD_DIR),
                timeout=30,
            )
            if ok:
                job.log(f"All nodes set to disabled (MySQL/MariaDB via {bin_name})")
                return
            last_out = out or last_out
        job.log(f"Node disable warning: {last_out[-300:]}")

    elif db_type == "sqlite":
        sqlite_path = PASARGUARD_DATA / "db.sqlite3"
        if not sqlite_path.exists():
            job.log("SQLite file not found — skipping node disable")
            return
        try:
            import sqlite3 as _sqlite3
            conn = _sqlite3.connect(str(sqlite_path))
            cur = conn.cursor()
            cur.execute("UPDATE nodes SET status = 'disabled' WHERE status != 'disabled'")
            updated = cur.rowcount
            conn.commit()
            conn.close()
            job.log(f"All nodes set to disabled (SQLite, {updated} rows updated)")
        except Exception as e:
            job.log(f"Node disable warning (SQLite): {e}")

    else:
        job.log(f"Node disable skipped — unsupported db_type: {db_type}")


async def _ask_restore_source_if_ambiguous(
    job: MigrationJob, work: Path, analysis: dict, backup_db: str | None,
) -> str | None:
    """Backup holds a SQLite file AND a SQL dump with different user counts → ask.

    Applies the answer by removing the unchosen source from ``work`` and
    re-running artifact discovery. Returns the new ``backup_db`` or ``None``
    when nothing was ambiguous.
    """
    from app.services.sql_dump_counts import scan_sql_dump_file

    sqlites: list[tuple[int, Path]] = []
    dumps: list[tuple[int, Path, str | None]] = []
    for path in work.rglob("*"):
        if not path.is_file() or _path_skipped_dir(path, work):
            continue
        name = path.name.lower()
        try:
            if name.endswith((".sql", ".sql.gz", ".sql.gzip")):
                if name.endswith((".gz", ".gzip")) or _sniff_sql_dump(path)[0] <= 0:
                    continue
                n = (scan_sql_dump_file(path, ("users",)).get("counts") or {}).get("users")
                dumps.append((int(n or 0), path, _sniff_sql_dump(path)[1]))
            elif name.endswith((".sqlite3", ".sqlite", ".db")) and _sqlite_panel_score(path) > 0:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                try:
                    n = conn.execute('SELECT COUNT(*) FROM "users"').fetchone()[0]
                finally:
                    conn.close()
                sqlites.append((int(n or 0), path))
        except Exception:
            continue
    if not sqlites or not dumps:
        return None
    sq_users, _sq_path = max(sqlites, key=lambda x: x[0])
    sql_users, _sql_path, sql_engine = max(dumps, key=lambda x: x[0])
    if sq_users <= 0 or sql_users <= 0 or sq_users == sql_users:
        return None
    if backup_db in ("mysql", "mariadb", "postgresql", "timescaledb"):
        sql_engine = backup_db
    sql_engine = sql_engine or "mysql"
    default = "sqlite" if backup_db == "sqlite" else sql_engine
    chosen = await job.ask_choice(
        "backup_source",
        {
            "fa": "بکاپ شامل دو دیتابیس با تعداد کاربر متفاوت است. کدام بازگردانی شود؟",
            "en": "The backup contains two databases with different user counts. Which one should be restored?",
            "ru": "В бэкапе две базы с разным числом пользователей. Какую восстановить?",
        },
        [
            {
                "value": "sqlite", "users": sq_users,
                "label": {
                    "fa": f"فایل SQLite — {sq_users} کاربر",
                    "en": f"SQLite file — {sq_users} users",
                    "ru": f"Файл SQLite — {sq_users} польз.",
                },
            },
            {
                "value": sql_engine, "users": sql_users,
                "label": {
                    "fa": f"دامپ SQL ({sql_engine}) — {sql_users} کاربر",
                    "en": f"SQL dump ({sql_engine}) — {sql_users} users",
                    "ru": f"SQL-дамп ({sql_engine}) — {sql_users} польз.",
                },
            },
        ],
        default,
    )
    drop = [p for _n, p in sqlites] if chosen != "sqlite" else [p for _n, p, _e in dumps]
    for p in drop:
        try:
            p.unlink()
        except OSError:
            pass
    if chosen == "sqlite":
        # Multi-file Timescale layout is detected via its manifest — remove it too.
        for man in work.rglob("manifest.tsv"):
            if man.parent.name == "pg_dump":
                try:
                    man.unlink()
                except OSError:
                    pass
    art = discover_backup_artifacts(work, env_db=chosen)
    analysis["layout"] = art["layout"]
    analysis["table_counts"] = {}
    new_db = "sqlite" if chosen == "sqlite" else chosen
    job.log(f"Restoring from {'SQLite file' if chosen == 'sqlite' else 'SQL dump'} "
            f"(layout={art['layout']}, backup DB={new_db})")
    return new_db


async def _restore_sqlite(job: MigrationJob, root: Path) -> None:
    src = resolve_backup_sqlite(root, env_db="sqlite")
    if not src or not src.exists():
        src = root / "db.sqlite3"
        if not src.exists():
            found = list(root.rglob("db.sqlite3"))
            src = found[0] if found else None
    if not src or not src.exists():
        raise RuntimeError("SQLite database not found in backup")
    PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
    dest = PASARGUARD_DATA / "db.sqlite3"
    copy_sqlite(src, dest)
    job.log(f"SQLite restored from {src.name} → {dest}")


def build_mysql_restore_auth_attempts(
    current_env: str,
    backup_env: str,
    *,
    extra_passwords: list[str] | tuple[str, ...] | None = None,
    container_env: dict[str, str] | None = None,
) -> tuple[list[tuple[str, str, str | None]], str, str]:
    """Auth attempts for piping a dump into the *live* MySQL/MariaDB container.

    Connection credentials must match the running container. Preference order:
    install .env → container init env → backup .env → extras.
    Returns ``(attempts, db_name, heal_password)`` where heal_password is the
    install/canonical secret used for automatic skip-grant realignment.
    """
    from app.services.db_auth import mysql_admin_users, mysql_password_candidates

    def _uniq(values: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for v in values:
            if not v or v in seen:
                continue
            seen.add(v)
            out.append(v)
        return out

    cenv = container_env or {}
    db_name = (
        read_env_var(current_env, "DB_NAME")
        or read_env_var(current_env, "MYSQL_DATABASE")
        or cenv.get("MYSQL_DATABASE")
        or cenv.get("MARIADB_DATABASE")
        or cenv.get("DB_NAME")
        or read_env_var(backup_env, "DB_NAME")
        or read_env_var(backup_env, "MYSQL_DATABASE")
        or "pasarguard"
    )
    install_pwds = mysql_password_candidates(current_env)
    container_pwds = _uniq([
        cenv.get("MYSQL_ROOT_PASSWORD") or "",
        cenv.get("MARIADB_ROOT_PASSWORD") or "",
        cenv.get("MYSQL_PASSWORD") or "",
        cenv.get("MARIADB_PASSWORD") or "",
        cenv.get("DB_PASSWORD") or "",
    ])
    backup_pwds = mysql_password_candidates(backup_env)
    extra = [p for p in (extra_passwords or []) if p]
    # Live container first, then container init, then backup, then extras.
    passwords = _uniq([*install_pwds, *container_pwds, *backup_pwds, *extra])
    users = _uniq(
        [
            "root",
            *mysql_admin_users(current_env),
            cenv.get("MYSQL_USER") or "",
            cenv.get("MARIADB_USER") or "",
            *mysql_admin_users(backup_env),
            read_env_var(current_env, "DB_USER") or "",
            read_env_var(backup_env, "DB_USER") or "",
        ]
    )
    attempts: list[tuple[str, str, str | None]] = []
    seen: set[tuple[str, str, str | None]] = set()

    def _add(user: str, pwd: str, db: str | None) -> None:
        key = (user, pwd, db)
        if key in seen:
            return
        seen.add(key)
        attempts.append(key)

    # Prefer root@install — that is what docker-entrypoint initialized.
    for pwd in passwords:
        _add("root", pwd, None)
        _add("root", pwd, db_name)
    for user in users:
        if user == "root":
            continue
        for pwd in passwords:
            _add(user, pwd, db_name)
            _add(user, pwd, None)

    heal_password = (
        (install_pwds[0] if install_pwds else "")
        or (container_pwds[0] if container_pwds else "")
        or (backup_pwds[0] if backup_pwds else "")
        or (passwords[0] if passwords else "")
    )
    return attempts, db_name, heal_password



async def _restore_mysql(
    job: MigrationJob,
    root: Path,
    db_type: str,
    current_env: str,
    backup_env: str,
    dump: Path | None = None,
) -> None:
    dump = dump or resolve_backup_sql_dump(root, env_db=db_type)
    if not dump or not dump.exists():
        raise RuntimeError("SQL dump missing")
    svc = await _detect_db_container(job, db_type)
    if not svc:
        raise RuntimeError("MySQL/MariaDB container not found")

    await _compose(job, "up", "-d", svc, timeout=180)
    await asyncio.sleep(5)

    container_env = await _read_mysql_container_init_env(job, svc)
    attempts, db_name, heal_password = build_mysql_restore_auth_attempts(
        current_env,
        backup_env,
        container_env=container_env,
    )
    live_user, live_name = live_database_identity(current_env)
    db_name = live_name or db_name
    app_user = (
        live_user
        or read_env_var(current_env, "DB_USER")
        or read_env_var(current_env, "MYSQL_USER")
        or container_env.get("MYSQL_USER")
        or container_env.get("MARIADB_USER")
        or read_env_var(backup_env, "DB_USER")
        or read_env_var(backup_env, "MYSQL_USER")
        or "pasarguard"
    )
    client_bins = await _resolve_mysql_client_bins(job, svc, db_type)
    job.log(
        f"MySQL restore auth matrix: {len(attempts)} attempt(s), "
        f"db={db_name}, clients={','.join(client_bins)}, "
        f"auto-heal target=install secret"
    )

    # Proactive auth heal: align live volume to install password BEFORE import so
    # the user never hits ERROR 1045 when .env drifted from the container.
    if heal_password:
        auth_pwds = list(dict.fromkeys(
            p for (_u, p, _d) in attempts if p
        ))
        job.log(
            "Pre-healing MySQL root/app passwords to install secret "
            "(automatic — no manual password entry)..."
        )
        healed = await _sync_mysql_passwords(
            job,
            svc,
            heal_password,
            user=app_user,
            db_type=db_type,
            db_name=db_name,
            auth_passwords=auth_pwds,
            allow_skip_grant_recovery=True,
        )
        if healed:
            job.log("MySQL pre-heal OK — dump import will use install password")
            # Put healed credential first so import succeeds on attempt #1.
            priority = [
                ("root", heal_password, db_name),
                (app_user, heal_password, db_name),
            ]
            seen_att = set(priority)
            attempts = priority + [a for a in attempts if a not in seen_att]
        else:
            job.log(
                "MySQL pre-heal could not confirm yet — will try full password "
                "matrix then skip-grant recovery if Access denied"
            )

    # Everything in the dump has to land in the panel's own database, whatever it was
    # called on the old server. MariaDB allows the same foreign key name in several
    # tables, MySQL does not.
    from app.services.native_migration.sql_staging import (
        mysql_create_db_sql,
        write_mysql_dump_for_staging,
    )

    import_dump, adjusted = write_mysql_dump_for_staging(
        dump, db_name, unique_fk_names="maria" not in f"{svc} {db_type}".lower(),
    )
    if adjusted:
        job.log(f"Adapted {adjusted} line(s) of the dump to this server (database `{db_name}`)")

    last_err = ""
    best_err = ""
    saw_access_denied = False
    from app.services.marzban_preboot_heal import (
        orphan_delete_sql,
        ORPHAN_DELETE_SPECS,
        ORPHAN_NULL_SPECS,
        write_orphan_tolerant_mysql_dump,
    )

    wrapped_dump = import_dump.parent / f".{import_dump.name}.orphan-tolerant.sql"
    try:
        write_orphan_tolerant_mysql_dump(import_dump, wrapped_dump)
        pipe_dump = wrapped_dump
    except OSError as exc:
        job.log(f"MySQL orphan-tolerant wrap skipped ({exc}) — importing dump as-is")
        pipe_dump = import_dump

    async def _heal_mysql_orphans_after_restore(
        *, mysql_cmd: str, user: str, pwd: str, db: str | None,
    ) -> None:
        """Best-effort delete of dangling FK child rows after dump import."""
        target_db = db or db_name
        if not target_db:
            return
        deleted = 0
        for child, child_col, parent, parent_col in ORPHAN_DELETE_SPECS:
            sql = orphan_delete_sql(child, child_col, parent, parent_col) + ";"
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"MYSQL_PWD={pwd}", svc, mysql_cmd, "-u", user, target_db,
                "-e", sql,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PASARGUARD_DIR),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out_b, _ = await proc.communicate()
            if proc.returncode == 0:
                # mysql CLI does not always print rowcounts; treat success as soft progress
                deleted += 1
        # Subscription hosts: retarget inbound_tag — never DELETE (hosts:0/N verify).
        from app.services.marzban_preboot_heal import (
            ORPHAN_CASEFOLD_SPECS,
            ORPHAN_REPOINT_SPECS,
            orphan_casefold_match_sql,
            orphan_null_sql,
            orphan_repoint_sql,
        )

        for child, child_col, parent, parent_col in (*ORPHAN_CASEFOLD_SPECS, *ORPHAN_REPOINT_SPECS):
            sqls = [orphan_casefold_match_sql(child, child_col, parent, parent_col) + ";"]
            if (child, child_col, parent, parent_col) in ORPHAN_REPOINT_SPECS:
                sqls.append(orphan_repoint_sql(child, child_col, parent, parent_col) + ";")
            for sql in sqls:
                cmd = [
                    "docker", "compose", "exec", "-T",
                    "-e", f"MYSQL_PWD={pwd}", svc, mysql_cmd, "-u", user, target_db,
                    "-e", sql,
                ]
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(PASARGUARD_DIR),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                await proc.communicate()

        # NULL-style specs: attempt UPDATE; if it fails (NOT NULL), DELETE instead.
        for child, child_col, parent, parent_col in ORPHAN_NULL_SPECS:
            sql = orphan_null_sql(child, child_col, parent, parent_col) + ";"
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"MYSQL_PWD={pwd}", svc, mysql_cmd, "-u", user, target_db,
                "-e", sql,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PASARGUARD_DIR),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            await proc.communicate()
            if proc.returncode != 0:
                sql = orphan_delete_sql(child, child_col, parent, parent_col) + ";"
                cmd[-1] = sql
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(PASARGUARD_DIR),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                await proc.communicate()
        if deleted:
            job.log(
                f"Orphan FK heal after MySQL dump import: scanned {deleted} child "
                "table spec(s) (reminders / usages / associations)"
            )
        else:
            job.log("Orphan FK heal after MySQL dump import: no matching child tables")

    def note_failure(out: str) -> None:
        nonlocal last_err, best_err, saw_access_denied
        last_err = out[-1500:]
        job.log(f"Attempt failed: {last_err[:300]}")
        low = out.lower()
        if "access denied" in low or "error 1045" in low:
            saw_access_denied = True
            best_err = last_err
        elif "error " in low or not best_err:
            best_err = last_err

    async def _try_import_attempts(
        attempt_list: list[tuple[str, str, str | None]],
    ) -> bool:
        db = db_name
        for user, pwd in dict.fromkeys((u, p) for u, p, _db in attempt_list):
            for mysql_cmd in client_bins:
                client = [
                    "docker", "compose", "exec", "-T",
                    "-e", f"MYSQL_PWD={pwd}", svc, mysql_cmd, "-u", user,
                ]
                job.log(f"Trying MySQL restore as {user}/{db} ({mysql_cmd})")
                # Start from an empty database, as the PostgreSQL restore does. Tables of the
                # installed (newer) panel that the backup does not have would otherwise stay
                # and stop the schema upgrade with "already exists".
                ok_empty, out = await _run(
                    job, [*client, "-e", mysql_create_db_sql(db, drop_first=True)],
                    cwd=str(PASARGUARD_DIR), timeout=300, quiet=True,
                )
                if not ok_empty:
                    note_failure(out or "")
                    continue
                cmd = [*client, db]
                with open(pipe_dump, "rb") as dump_fh:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        cwd=str(PASARGUARD_DIR),
                        stdin=dump_fh,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        start_new_session=True,
                    )
                    rc, out = await _communicate_with_timeout(
                        job, proc, label=f"MySQL restore ({mysql_cmd} as {user})",
                    )
                if rc == 0:
                    job.log("MySQL/MariaDB dump restored")
                    try:
                        await _heal_mysql_orphans_after_restore(
                            mysql_cmd=mysql_cmd, user=user, pwd=pwd, db=db,
                        )
                    except Exception as heal_exc:
                        job.log(f"MySQL orphan FK heal note: {heal_exc}")
                    return True
                note_failure(out)
        return False

    try:
        if await _try_import_attempts(attempts):
            return

        # Root locked out / .env drifted from the volume — heal then retry once.
        if saw_access_denied and heal_password:
            from app.services.db_auth import recover_mysql_passwords_via_skip_grants

            async def _run_list(cmd, cwd=None, timeout=600):
                return await _run(job, cmd, cwd=cwd, timeout=timeout)

            recovered = await recover_mysql_passwords_via_skip_grants(
                _run_list,
                service=svc,
                password=heal_password,
                app_user=app_user,
                db_type=db_type,
                db_name=db_name,
                compose_cwd=str(PASARGUARD_DIR),
                log=job.log,
            )
            if recovered:
                job.log(
                    "MySQL skip-grant recovery applied — retrying dump import "
                    "with healed install password..."
                )
                await _compose(job, "up", "-d", svc, timeout=180)
                await asyncio.sleep(3)
                retry = [
                    ("root", heal_password, db_name),
                    (app_user, heal_password, db_name),
                ]
                if await _try_import_attempts(retry):
                    return
    finally:
        try:
            if import_dump != dump:
                import_dump.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            if wrapped_dump.exists():
                wrapped_dump.unlink()
        except OSError:
            pass

    raise RuntimeError(
        f"MySQL restore failed after password attempts:\n{best_err or last_err}"
    )



async def _restore_postgres(
    job: MigrationJob,
    root: Path,
    db_type: str,
    current_env: str,
    backup_env: str,
    analysis: dict,
    dump: Path | None = None,
) -> None:
    """Restore PG/Timescale dump into the live installed service (db_type = restore-into engine)."""
    svc = await _detect_db_container(job, db_type)
    if not svc:
        # Fallbacks: timescaledb installs often still answer as timescaledb service
        for cand in ("timescaledb", "postgresql"):
            probed = await _detect_db_container(job, cand)
            if probed:
                svc = probed
                break
    if not svc:
        svc = "timescaledb" if db_type == "timescaledb" else "postgresql"
    job.log(f"PostgreSQL restore into service `{svc}` (engine={db_type})")
    await _compose_up_services(job, svc, "pgbouncer", timeout=180)

    from app.services.db_auth import (
        build_postgres_auth_attempts,
        force_align_postgres_password,
        postgres_password_candidates,
        resolve_engine_password,
    )

    # Install first (live container), then backup — matches resolve_engine_password.
    password = resolve_engine_password(
        db_type, current_env, backup_env,
    )
    live_user, live_name = live_database_identity(current_env)
    user = (
        live_user
        or read_env_var(current_env, "POSTGRES_USER")
        or read_env_var(backup_env, "DB_USER")
        or read_env_var(backup_env, "POSTGRES_USER")
        or "pasarguard"
    )
    db_name = (
        live_name
        or read_env_var(current_env, "POSTGRES_DB")
        or read_env_var(backup_env, "DB_NAME")
        or read_env_var(backup_env, "POSTGRES_DB")
        or "pasarguard"
    )

    if not password:
        raise RuntimeError("No database password available for PostgreSQL restore")

    # Collect all candidate passwords and pick whichever the live container accepts.
    # After a fresh wipe the container initialises with POSTGRES_PASSWORD from compose env;
    # that value may differ from DB_PASSWORD. Also try container POSTGRES_* and socket trust.
    container_env = await _read_pg_container_init_env(job, svc)
    password_candidates = list(dict.fromkeys(filter(None, [
        password,
        container_env.get("POSTGRES_PASSWORD"),
        *postgres_password_candidates(current_env),
        *postgres_password_candidates(backup_env),
    ])))
    auth_attempts = build_postgres_auth_attempts(
        current_env or backup_env,
        preferred_user=user,
        preferred_password=password,
        extra_users=(
            read_env_var(backup_env, "DB_USER"),
            read_env_var(backup_env, "POSTGRES_USER"),
            db_name,
            container_env.get("POSTGRES_USER"),
        ),
        extra_passwords=tuple(password_candidates),
        container_user=container_env.get("POSTGRES_USER"),
        container_password=container_env.get("POSTGRES_PASSWORD"),
        include_trust=True,
    )

    effective_password = password
    effective_user = user
    pg_ready = False
    saw_trust_only = False
    for auth_user, auth_pwd in auth_attempts:
        # Readiness helper requires a password string; for trust attempts use ""
        # and also try a direct socket SELECT without PGPASSWORD below.
        if auth_pwd is None:
            ok_trust, out_trust = await _psql_in_db_container(
                job, svc,
                user=auth_user,
                password=None,
                database="postgres",
                sql="SELECT 1;",
                timeout=20,
            )
            if _psql_exec_succeeded(ok_trust, out_trust):
                effective_user = auth_user
                # Keep a real password for later PGPASSWORD-based dump pipes
                effective_password = (
                    password
                    or container_env.get("POSTGRES_PASSWORD")
                    or next((p for p in password_candidates if p), "")
                )
                pg_ready = True
                saw_trust_only = True
                job.log(f"PostgreSQL ready via local trust as {auth_user}")
                break
            continue
        if await _wait_for_postgres_ready(job, svc, auth_pwd, user=auth_user, timeout=45):
            effective_password = auth_pwd
            effective_user = auth_user
            pg_ready = True
            if auth_pwd != password or auth_user != user:
                job.log(
                    f"PostgreSQL accepted auth with user={auth_user} "
                    f"(credentials differ from current .env) — adjusting for restore"
                )
            break

    if not pg_ready:
        raise RuntimeError(f"PostgreSQL service `{svc}` did not become ready before restore")

    # Use the verified credentials for the rest of this restore session
    password = effective_password
    user = effective_user

    # MySQL-style pre-heal: when only local trust works (or install secret must
    # win), force-align roles BEFORE dump import so SCRAM/PgBouncer match.
    if saw_trust_only and password:
        job.log(
            "Pre-healing PostgreSQL roles to install/resolved password "
            "before dump import (trust-only readiness)..."
        )
        try:
            class _Mini:
                def __init__(self, j):
                    self.job = j

                async def _run_cmd(self, cmd, cwd=None, timeout=600, *, quiet: bool = False):
                    return await _run(self.job, cmd, cwd=cwd, timeout=timeout, quiet=quiet)

            healed = await force_align_postgres_password(
                _Mini(job),
                svc,
                current_env or backup_env or "",
                password=password,
                admin_users=[
                    u for u in (
                        user,
                        "postgres",
                        container_env.get("POSTGRES_USER") or "",
                    ) if u
                ],
            )
            if healed:
                job.log("PostgreSQL pre-heal OK — dump import will use aligned password")
            else:
                job.log("PostgreSQL pre-heal could not confirm — continuing with probed auth")
        except Exception as heal_exc:
            job.log(f"PostgreSQL pre-heal note: {heal_exc}")

    async def psql(
        sql: str,
        db: str = "postgres",
        use_file: Path | None = None,
        *,
        on_error_stop: bool = True,
    ) -> tuple[bool, str]:
        stop = "ON_ERROR_STOP=1" if on_error_stop else "ON_ERROR_STOP=0"
        cmd = [
            "docker", "compose", "exec", "-T",
            "-e", f"PGPASSWORD={password}",
            svc, "psql", "-v", stop, "-U", user, "-d", db,
        ]
        if use_file:
            with open(use_file, "rb") as sql_fh:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(PASARGUARD_DIR),
                    stdin=sql_fh,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
                rc, out = await _communicate_with_timeout(
                    job, proc, label=f"psql import → {db}",
                )
            return rc == 0, out
        proc = await asyncio.create_subprocess_exec(
            *cmd, "-c", sql,
            cwd=str(PASARGUARD_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        rc, out = await _communicate_with_timeout(
            job, proc, timeout=600, heartbeat_sec=120, label=f"psql -c → {db}",
        )
        return rc == 0, out

    async def verify_app_tables(dbn: str) -> tuple[bool, str]:
        """After tolerant dump import, require core PasarGuard tables to exist."""
        ok, out = await psql(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE' "
            "AND table_name IN ('users','admins','hosts','inbounds','nodes','groups');",
            db=dbn,
        )
        if not ok:
            return False, out
        n = 0
        for line in (out or "").splitlines():
            if line.strip().isdigit():
                n = int(line.strip())
                break
        return n >= 3, f"core_tables={n}"

    async def restore_dump_file(dbn: str, path: Path, *, tolerant: bool) -> tuple[bool, str]:
        """Import a plain-SQL dump with orphan-FK tolerance, then heal leftovers.

        Dirty PasarGuard dumps may reference deleted users (e.g. notification_reminders).
        FK deferral requires a superuser session; we probe for one (container
        POSTGRES_USER / postgres / current) and import with a *strict*
        ``session_replication_role=replica`` wrap. Soft DO/NOTICE wraps are only
        a last resort — they previously let non-superuser imports continue and
        abort mid-COPY before orphan heal could run.
        """
        from app.services.marzban_preboot_heal import (
            logs_indicate_orphan_fk,
            write_orphan_tolerant_pg_dump,
        )
        from app.services.hosts_dump_sanitize import strip_hosts_copy_data_from_pg_dump

        # Permanent hosts path: strip hosts DATA from the dump before import
        # (DDL kept). Rows are re-applied after alembic via convert_value+INSERT
        # so a bad COPY hosts row can never leave hosts:0 while other tables OK.
        import_path = path
        hosts_stripped = path.parent / f".{path.name}.hosts-data-stripped.sql"
        try:
            stripped_n = strip_hosts_copy_data_from_pg_dump(path, hosts_stripped)
            if stripped_n > 0:
                job.log(
                    f"Deferred {stripped_n} hosts row(s) — stripped from dump "
                    "import; will reload after alembic against live schema"
                )
                import_path = hosts_stripped
            else:
                try:
                    hosts_stripped.unlink(missing_ok=True)
                except TypeError:
                    if hosts_stripped.exists():
                        hosts_stripped.unlink()
                except OSError:
                    pass
        except OSError as exc:
            job.log(f"Hosts dump strip skipped ({exc}) — importing original dump")
            import_path = path

        wrapped = import_path.parent / f".{import_path.name}.orphan-tolerant.sql"
        ok, out = False, ""

        async def _import_wrapped(*, pg_user: str, pg_password: str) -> tuple[bool, str]:
            stop = "ON_ERROR_STOP=1" if not tolerant else "ON_ERROR_STOP=0"
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={pg_password}",
                svc, "psql", "-v", stop, "-U", pg_user, "-d", dbn,
            ]
            with open(wrapped, "rb") as sql_fh:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(PASARGUARD_DIR),
                    stdin=sql_fh,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
                rc, out = await _communicate_with_timeout(
                    job, proc, label=f"PostgreSQL dump import → {dbn}",
                )
            return rc == 0, out

        async def _role_is_superuser(pg_user: str, pg_password: str) -> bool:
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={pg_password}",
                svc, "psql", "-v", "ON_ERROR_STOP=1", "-U", pg_user, "-d", "postgres",
                "-tAc", "SELECT current_setting('is_superuser')",
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PASARGUARD_DIR),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out_b, _ = await proc.communicate()
            text = (out_b or b"").decode("utf-8", errors="replace")
            if proc.returncode != 0:
                return False
            return "on" in text.lower()

        async def _resolve_import_role() -> tuple[str, str, bool]:
            """Return (user, password, is_superuser) for dump import."""
            cu = (container_env.get("POSTGRES_USER") or "").strip()
            cp = container_env.get("POSTGRES_PASSWORD") or password
            candidates: list[tuple[str, str]] = []
            if cu and cp:
                candidates.append((cu, cp))
            if cp:
                candidates.append(("postgres", cp))
            candidates.append((user, password))
            if cu and password and password != cp:
                candidates.append((cu, password))
            candidates.append(("postgres", password))
            seen: set[tuple[str, str]] = set()
            for u, p in candidates:
                if not u or not p or (u, p) in seen:
                    continue
                seen.add((u, p))
                try:
                    if await _role_is_superuser(u, p):
                        return u, p, True
                except Exception:
                    continue
            return user, password, False

        import_user, import_password, is_super = await _resolve_import_role()
        if is_super:
            if import_user != user:
                job.log(
                    f"Dump import as superuser `{import_user}` "
                    f"(SET ROLE {user} for object ownership; FK checks deferred)"
                )
            else:
                job.log(
                    f"Dump import as superuser `{import_user}` "
                    "(FK checks deferred via session_replication_role=replica)"
                )
        else:
            job.log(
                f"Dump import as `{import_user}` without confirmed superuser — "
                "orphan FK deferral may fail; will escalate if needed"
            )

        try:
            write_orphan_tolerant_pg_dump(
                import_path,
                wrapped,
                strict=is_super,
                set_role=(user if is_super and import_user != user else None),
            )
            ok, out = await _import_wrapped(
                pg_user=import_user, pg_password=import_password,
            )

            # Escalate: orphan FK means deferral did not apply. Probe every
            # remaining superuser candidate (including postgres) and retry.
            if (
                not ok
                and not tolerant
                and logs_indicate_orphan_fk(out or "")
            ):
                cu = (container_env.get("POSTGRES_USER") or "").strip()
                cp = container_env.get("POSTGRES_PASSWORD") or password
                retry_roles: list[tuple[str, str]] = []
                for u, p in (
                    (cu, cp),
                    ("postgres", cp),
                    ("postgres", password),
                    (cu, password),
                ):
                    if not u or not p:
                        continue
                    if (u, p) == (import_user, import_password):
                        continue
                    if (u, p) not in retry_roles:
                        retry_roles.append((u, p))
                for su, sp in retry_roles:
                    try:
                        if not await _role_is_superuser(su, sp):
                            continue
                    except Exception:
                        continue
                    job.log(
                        f"Orphan FK during dump import — retrying as superuser `{su}` "
                        "with strict FK deferral…"
                    )
                    write_orphan_tolerant_pg_dump(
                        import_path,
                        wrapped,
                        strict=True,
                        set_role=(user if su != user else None),
                    )
                    ok2, out2 = await _import_wrapped(pg_user=su, pg_password=sp)
                    if ok2:
                        ok, out = ok2, out2
                        is_super = True
                        break
                    out = (out or "") + "\n" + (out2 or "")

                # Last resort: no usable superuser — strip disposable soft child
                # COPY payloads (reminders/hwids/next_plans only). Never strip
                # users_groups_association / exclude_inbounds — those are required
                # for a usable panel and by restore verification.
                if not ok and logs_indicate_orphan_fk(out or ""):
                    from app.services.marzban_preboot_heal import (
                        strip_soft_orphan_copy_data_from_pg_dump,
                    )

                    stripped = import_path.parent / f".{import_path.name}.orphan-data-stripped.sql"
                    try:
                        stats = strip_soft_orphan_copy_data_from_pg_dump(import_path, stripped)
                        if stats:
                            job.log(
                                "No usable superuser for FK deferral — stripping "
                                "disposable soft-table DATA (not user↔group links) "
                                f"and retrying (skipped rows: {stats})"
                            )
                            write_orphan_tolerant_pg_dump(
                                stripped, wrapped, strict=False, set_role=None,
                            )
                            ok3, out3 = await _import_wrapped(
                                pg_user=user, pg_password=password,
                            )
                            if ok3:
                                ok, out = ok3, out3
                            else:
                                out = (out or "") + "\n" + (out3 or "")
                        else:
                            job.log(
                                "Orphan FK persists but dump has no soft COPY payloads "
                                "to strip — cannot auto-heal further"
                            )
                    finally:
                        try:
                            stripped.unlink(missing_ok=True)
                        except TypeError:
                            try:
                                if stripped.exists():
                                    stripped.unlink()
                            except OSError:
                                pass
                        except OSError:
                            pass
        finally:
            try:
                wrapped.unlink(missing_ok=True)
            except TypeError:
                try:
                    if wrapped.exists():
                        wrapped.unlink()
                except OSError:
                    pass
            except OSError:
                pass
            if import_path != path:
                try:
                    hosts_stripped.unlink(missing_ok=True)
                except TypeError:
                    try:
                        if hosts_stripped.exists():
                            hosts_stripped.unlink()
                    except OSError:
                        pass
                except OSError:
                    pass

        if tolerant:
            verified, detail = await verify_app_tables(dbn)
            if verified:
                errs = extract_psql_errors(out)
                if errs:
                    job.log(f"Dump import had non-fatal errors (ignored):\n{errs[:600]}")
                job.log(f"Verified app schema after tolerant restore ({detail})")
                await _heal_pg_orphans_after_restore(dbn)
                return True, out
            return False, (
                f"Tolerant restore did not create core tables ({detail}).\n"
                f"{extract_psql_errors(out)}"
            )
        if not ok:
            return False, extract_psql_errors(out) or out
        await _heal_pg_orphans_after_restore(dbn)
        return True, out

    async def _heal_pg_orphans_after_restore(dbn: str) -> None:
        from app.services.marzban_preboot_heal import orphan_cleanup_sql_script

        script = orphan_cleanup_sql_script()
        tmp = Path(f"/tmp/pgclockmg-orphan-heal-{dbn}.sql")
        try:
            tmp.write_text(script, encoding="utf-8")
            ok, out = await psql("", db=dbn, use_file=tmp, on_error_stop=False)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except TypeError:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
            except OSError:
                pass
        # Prefer counting DELETE lines from psql notice/output when present.
        deleted_hint = 0
        for line in (out or "").splitlines():
            s = line.strip()
            if s.upper().startswith("DELETE "):
                try:
                    deleted_hint += int(s.split()[-1])
                except ValueError:
                    pass
        if deleted_hint:
            job.log(
                f"Orphan FK heal after dump import on `{dbn}`: removed {deleted_hint} "
                "dangling soft child row(s); hosts inbound_tag mismatches are retargeted "
                "(not deleted)"
            )
        elif ok:
            job.log(f"Orphan FK heal after dump import on `{dbn}`: no dangling rows")
        else:
            job.log(
                f"Orphan FK heal note on `{dbn}`: "
                f"{(extract_psql_errors(out) or out or '')[:400]}"
            )

    layout = analysis.get("layout")
    manifest = root / "pg_dump" / "manifest.tsv"
    restored_any = False
    backup_has_ts = (
        bool(analysis.get("timescaledb_versions"))
        or (analysis.get("backup_db") == "timescaledb")
        or (analysis.get("db_type") == "timescaledb")
    )
    # Only use Timescale restore helpers if the TARGET service actually has the extension.
    # Soft-family timescaledb→postgresql must strip TS DDL — plain PG has no timescaledb.
    target_has_ts = False
    if db_type == "timescaledb" or (svc or "").lower() == "timescaledb":
        target_has_ts = True
    else:
        probed = await _read_timescaledb_version(job, svc, password, user=user)
        target_has_ts = bool(probed)
    use_timescale = target_has_ts
    strip_for_plain_pg = backup_has_ts and not target_has_ts
    if strip_for_plain_pg:
        job.log(
            "Backup is TimescaleDB but target is plain PostgreSQL — "
            "stripping timescaledb extension DDL and restoring as PostgreSQL"
        )

    if layout == "multi" and manifest.exists():
        globals_sql = root / "pg_dump" / "globals.sql"
        if globals_sql.exists():
            job.log("Restoring globals...")
            # Globals often include extension bits — never hard-fail the whole restore on them
            gtext = globals_sql.read_text(encoding="utf-8", errors="ignore")
            # Make CREATE ROLE idempotent so "role already exists" never aborts the restore
            gtext = filter_globals_sql(gtext)
            if strip_for_plain_pg:
                gtext = filter_timescaledb_extension_sql(gtext, strip_all=True)
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={password}",
                svc, "psql", "-v", "ON_ERROR_STOP=0", "-U", user, "-d", "postgres",
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PASARGUARD_DIR),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            await proc.communicate(input=gtext.encode("utf-8"))

        rows = [
            parts for line in manifest.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(parts := line.split("\t")) >= 4
        ]
        names = [r[0] for r in rows if r[3].lower() not in ("globals.sql", "roles.sql")]
        # The panel's database may have had another name on the old server.
        panel_db = live_database_identity(backup_env)[1]
        if panel_db not in names and len(names) == 1:
            panel_db = names[0]
        for dbn, owner, has_ts, filename, *_rest in rows:
            if dbn == panel_db and db_name not in names:
                dbn = db_name
            filename = safe_upload_name(filename)
            dump_path = root / "pg_dump" / filename
            if not dump_path.exists():
                raise RuntimeError(f"Missing dump file in backup: pg_dump/{filename}")
            # Skip role-only / globals-style dumps that aren't the app DB
            if filename.lower() in ("globals.sql", "roles.sql"):
                continue
            dbn = safe_pg_identifier(dbn, what="database name")
            owner_q = safe_pg_identifier(owner or user, what="database owner")
            job.log(f"Restoring database {dbn}...")
            await psql(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = {_sql_literal(dbn)} AND pid <> pg_backend_pid();"
            )
            await psql(f'DROP DATABASE IF EXISTS "{dbn}";')
            ok, out = await psql(f'CREATE DATABASE "{dbn}" OWNER "{owner_q}";')
            if not ok:
                raise RuntimeError(f"CREATE DATABASE {dbn} failed:\n{out[-1000:]}")

            dump_wants_ts = (has_ts == "1") or backup_has_ts
            filtered: Path | None = None
            restore_file = dump_path
            assert_disk_for_dump_work(
                dump_path,
                twin=bool(dump_wants_ts),
                label=f"PostgreSQL restore {dbn}",
            )

            if use_timescale and dump_wants_ts:
                ok_ext, out_ext = await psql(
                    "CREATE EXTENSION IF NOT EXISTS timescaledb;", db=dbn,
                )
                if not ok_ext:
                    raise RuntimeError(
                        f"Target cannot create timescaledb extension:\n"
                        f"{extract_psql_errors(out_ext)}"
                    )
                await psql("SELECT timescaledb_pre_restore();", db=dbn)
                await psql(TIMESCALEDB_CATALOG_SEED_CLEAR_SQL, db=dbn)
                filtered = filter_timescaledb_extension_sql_file(
                    dump_path, dump_path.with_suffix(dump_path.suffix + ".filtered"),
                )
                restore_file = filtered
                ok, out = await restore_dump_file(dbn, restore_file, tolerant=False)
                if (
                    not ok
                    and logs_indicate_timescaledb_catalog_seed_conflict(out or "")
                ):
                    job.log(
                        "Timescale catalog seed conflict during dump import — "
                        "recreating database and retrying with cleared seeds…"
                    )
                    await psql(f'DROP DATABASE IF EXISTS "{dbn}";')
                    ok_re, out_re = await psql(
                        f'CREATE DATABASE "{dbn}" OWNER "{owner_q}";'
                    )
                    if not ok_re:
                        raise RuntimeError(
                            f"CREATE DATABASE {dbn} failed on catalog-seed retry:\n"
                            f"{out_re[-1000:]}"
                        )
                    await psql(
                        "CREATE EXTENSION IF NOT EXISTS timescaledb;", db=dbn,
                    )
                    await psql("SELECT timescaledb_pre_restore();", db=dbn)
                    await psql(TIMESCALEDB_CATALOG_SEED_CLEAR_SQL, db=dbn)
                    filtered = filter_timescaledb_extension_sql_file(
                        dump_path,
                        dump_path.with_suffix(dump_path.suffix + ".filtered"),
                    )
                    restore_file = filtered
                    ok, out = await restore_dump_file(
                        dbn, restore_file, tolerant=False,
                    )
                ok_post, out_post = await psql("SELECT timescaledb_post_restore();", db=dbn)
                if not ok_post:
                    job.log(f"timescaledb_post_restore warning: {extract_psql_errors(out_post)[:300]}")
                    # Retry once — extension may need a moment after dump load
                    await asyncio.sleep(3)
                    await psql("SELECT timescaledb_post_restore();", db=dbn)
            elif dump_wants_ts and not use_timescale:
                # Timescale backup → plain PostgreSQL (fallback if convert path not used)
                filtered = filter_timescaledb_extension_sql_file(
                    dump_path, dump_path.with_suffix(dump_path.suffix + ".pg-plain"),
                    strip_all=True,
                )
                restore_file = filtered
                ok, out = await restore_dump_file(dbn, restore_file, tolerant=True)
            else:
                ok, out = await restore_dump_file(dbn, dump_path, tolerant=False)

            if filtered and filtered.exists():
                try:
                    filtered.unlink()
                except OSError:
                    pass

            if not ok:
                # Align BEFORE retry — only when target actually has Timescale
                mismatch = detect_ts_mismatch_from_text(out)
                catalog_err = is_ts_catalog_mismatch_error(out or "")
                if use_timescale and (
                    mismatch
                    or catalog_err
                    or ("timescaledb" in (out or "").lower() and "version" in (out or "").lower())
                ):
                    wanted = wanted_ts_for_restore_retry(out or "", analysis) or ""
                    if wanted:
                        job.log(f"Timescale restore error — aligning to {wanted} and retrying {dbn}")
                        # _align_timescaledb_image already starts the container and
                        # waits for readiness — no extra sleep or compose up needed
                        await _align_timescaledb_image(job, wanted, wipe_data=True)
                        await psql(f'DROP DATABASE IF EXISTS "{dbn}";')
                        ok2, out2 = await psql(f'CREATE DATABASE "{dbn}" OWNER "{owner_q}";')
                        if not ok2:
                            raise RuntimeError(
                                f"CREATE DATABASE {dbn} failed after image align:\n{out2[-1000:]}"
                            )
                        await psql("CREATE EXTENSION IF NOT EXISTS timescaledb;", db=dbn)
                        await psql("SELECT timescaledb_pre_restore();", db=dbn)
                        await psql(TIMESCALEDB_CATALOG_SEED_CLEAR_SQL, db=dbn)
                        filtered2 = filter_timescaledb_extension_sql_file(
                            dump_path, dump_path.with_suffix(dump_path.suffix + ".filtered"),
                        )
                        ok, out = await restore_dump_file(dbn, filtered2, tolerant=False)
                        ok_post2, out_post2 = await psql("SELECT timescaledb_post_restore();", db=dbn)
                        if not ok_post2:
                            job.log(f"timescaledb_post_restore (retry) warning: {extract_psql_errors(out_post2)[:300]}")
                            await asyncio.sleep(3)
                            await psql("SELECT timescaledb_post_restore();", db=dbn)
                if not ok and dump_wants_ts and not use_timescale:
                    job.log("Retrying Timescale→PG dump with tolerant import...")
                    filtered3 = filter_timescaledb_extension_sql_file(
                        dump_path, dump_path.with_suffix(dump_path.suffix + ".pg-plain-retry"),
                        strip_all=True,
                    )
                    ok, out = await restore_dump_file(dbn, filtered3, tolerant=True)
                if not ok:
                    raise RuntimeError(
                        f"Failed restoring {dbn}:\n{extract_psql_errors(out)}"
                    )
            restored_any = True
            job.log(f"Database {dbn} restored")
        if not restored_any:
            raise RuntimeError("Multi-dump restore finished with zero databases restored")
        return

    # Legacy / third-party single dump
    dump = dump or resolve_backup_sql_dump(root, env_db=analysis.get("backup_db") or db_type)
    if not dump or not dump.exists():
        raise RuntimeError("SQL dump missing")

    # PGClockBackup ships globals.sql at zip root (beside db_backup.sql).
    # Apply roles best-effort before the app dump — same idea as multi-layout.
    root_globals = root / "globals.sql"
    if root_globals.is_file():
        job.log("Restoring root globals.sql (roles)…")
        gtext = filter_globals_sql(
            root_globals.read_text(encoding="utf-8", errors="ignore")
        )
        if strip_for_plain_pg:
            gtext = filter_timescaledb_extension_sql(gtext, strip_all=True)
        cmd = [
            "docker", "compose", "exec", "-T",
            "-e", f"PGPASSWORD={password}",
            svc, "psql", "-v", "ON_ERROR_STOP=0", "-U", user, "-d", "postgres",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(PASARGUARD_DIR),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        await proc.communicate(input=gtext.encode("utf-8"))

    await psql(
        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{db_name}' AND pid <> pg_backend_pid();"
    )
    await psql(f'DROP DATABASE IF EXISTS "{db_name}";')
    ok, out = await psql(f'CREATE DATABASE "{db_name}" OWNER "{user}";')
    if not ok:
        raise RuntimeError(f"CREATE DATABASE failed: {out[-1000:]}")
    if use_timescale and (backup_has_ts or db_type == "timescaledb"):
        ok_ext, out_ext = await psql("CREATE EXTENSION IF NOT EXISTS timescaledb;", db=db_name)
        if not ok_ext:
            raise RuntimeError(
                f"Target cannot create timescaledb extension:\n{extract_psql_errors(out_ext)}"
            )
        await psql("SELECT timescaledb_pre_restore();", db=db_name)
        await psql(TIMESCALEDB_CATALOG_SEED_CLEAR_SQL, db=db_name)
        filtered = filter_timescaledb_extension_sql_file(
            dump, root / "db_backup_filtered.sql",
        )
        ok, out = await restore_dump_file(db_name, filtered, tolerant=False)
        if (
            not ok
            and logs_indicate_timescaledb_catalog_seed_conflict(out or "")
        ):
            job.log(
                "Timescale catalog seed conflict during single-dump import — "
                "recreating database and retrying with cleared seeds…"
            )
            await psql(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{db_name}' AND pid <> pg_backend_pid();"
            )
            await psql(f'DROP DATABASE IF EXISTS "{db_name}";')
            ok_re, out_re = await psql(f'CREATE DATABASE "{db_name}" OWNER "{user}";')
            if not ok_re:
                raise RuntimeError(
                    f"CREATE DATABASE failed on catalog-seed retry:\n{out_re[-1000:]}"
                )
            await psql("CREATE EXTENSION IF NOT EXISTS timescaledb;", db=db_name)
            await psql("SELECT timescaledb_pre_restore();", db=db_name)
            await psql(TIMESCALEDB_CATALOG_SEED_CLEAR_SQL, db=db_name)
            filter_timescaledb_extension_sql_file(dump, filtered)
            ok, out = await restore_dump_file(db_name, filtered, tolerant=False)
        if not ok:
            wanted = wanted_ts_for_restore_retry(out or "", analysis) or ""
            if not wanted and is_ts_catalog_mismatch_error(out or ""):
                era = (
                    analysis.get("timescaledb_chunk_catalog")
                    or detect_backup_chunk_catalog_era(root)
                )
                wanted = infer_ts_version_from_catalog_era(era) or TS_LAST_SCHEMA_NAME_CHUNK
            if wanted:
                job.log(
                    f"Timescale single-dump restore error — aligning to {wanted} and retrying"
                )
                await _align_timescaledb_image(job, wanted, wipe_data=True)
                await psql(
                    f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    f"WHERE datname = '{db_name}' AND pid <> pg_backend_pid();"
                )
                await psql(f'DROP DATABASE IF EXISTS "{db_name}";')
                ok_db, out_db = await psql(f'CREATE DATABASE "{db_name}" OWNER "{user}";')
                if not ok_db:
                    raise RuntimeError(
                        f"CREATE DATABASE failed after image align:\n{out_db[-1000:]}"
                    )
                await psql("CREATE EXTENSION IF NOT EXISTS timescaledb;", db=db_name)
                await psql("SELECT timescaledb_pre_restore();", db=db_name)
                await psql(TIMESCALEDB_CATALOG_SEED_CLEAR_SQL, db=db_name)
                filter_timescaledb_extension_sql_file(dump, filtered)
                ok, out = await restore_dump_file(db_name, filtered, tolerant=False)
        ok_post_s, out_post_s = await psql("SELECT timescaledb_post_restore();", db=db_name)
        if not ok_post_s:
            job.log(f"timescaledb_post_restore (single) warning: {extract_psql_errors(out_post_s)[:300]}")
            await asyncio.sleep(3)
            await psql("SELECT timescaledb_post_restore();", db=db_name)
    elif backup_has_ts and not use_timescale:
        filtered = filter_timescaledb_extension_sql_file(
            dump, root / "db_backup_pg_plain.sql", strip_all=True,
        )
        ok, out = await restore_dump_file(db_name, filtered, tolerant=True)
    else:
        ok, out = await restore_dump_file(db_name, dump, tolerant=False)
    if not ok:
        raise RuntimeError(f"PostgreSQL dump restore failed:\n{extract_psql_errors(out)}")
    job.log(f"PostgreSQL dump restored into {db_name}")
    return


async def _merge_env_after_restore(
    job: MigrationJob,
    backup_env: str,
    current_env: str,
    preserve: dict,
    *,
    target_db: str | None = None,
) -> None:
    """Write backup .env (panel settings) but keep live DB credentials.

    App settings from backup win (ports, telegram, subscription) — this is the
    previous panel. Install only fills missing keys and provides DB auth.
    """
    from app.services.env_migration import (
        _set_sqlalchemy_url,
        _sqlalchemy_url_line_pattern,
        _unset_env_var,
    )
    import re as _re

    text = backup_env
    # Only fill panel listen settings if backup omitted them
    for key in ("UVICORN_PORT", "UVICORN_HOST", "UVICORN_ROOT_PATH", "DASHBOARD_PATH", "ALLOWED_ORIGINS"):
        if read_env_var(text, key):
            continue
        cur = read_env_var(current_env, key)
        if cur is not None:
            text = _set_env_var(text, key, cur)

    for key, val in preserve.items():
        if not val:
            continue
        if key == "SQLALCHEMY_DATABASE_URL":
            continue  # handled below — must collapse duplicates
        text = _set_env_var(text, key, val)

    db_pass = preserve.get("DB_PASSWORD") or preserve.get("POSTGRES_PASSWORD") or preserve.get(
        "MYSQL_ROOT_PASSWORD"
    )
    if db_pass:
        text = _set_env_var(text, "DB_PASSWORD", db_pass)
        # Only mirror into engine-specific secret keys that belong on the target
        tgt = (target_db or "").lower()
        if tgt in ("postgresql", "timescaledb") and (
            "POSTGRES_PASSWORD" in preserve
            or "POSTGRES_PASSWORD" in current_env
            or read_env_var(current_env, "POSTGRES_PASSWORD")
        ):
            text = _set_env_var(text, "POSTGRES_PASSWORD", db_pass)
        if tgt in ("mysql", "mariadb") and (
            "MYSQL_ROOT_PASSWORD" in preserve
            or read_env_var(current_env, "MYSQL_ROOT_PASSWORD")
        ):
            text = _set_env_var(text, "MYSQL_ROOT_PASSWORD", db_pass)

    # Strip foreign-engine secrets left over from a Timescale/Postgres backup
    # when converting into MySQL/MariaDB (and the reverse).
    tgt = (target_db or "").lower()
    if tgt in ("mysql", "mariadb"):
        for key in (
            "POSTGRES_PASSWORD",
            "POSTGRES_USER",
            "POSTGRES_DB",
            "POSTGRES_HOST",
            "POSTGRES_PORT",
        ):
            text = _unset_env_var(text, key)
    elif tgt in ("postgresql", "timescaledb"):
        for key in (
            "MYSQL_ROOT_PASSWORD",
            "MYSQL_PASSWORD",
            "MYSQL_USER",
            "MYSQL_DATABASE",
            "MYSQL_HOST",
            "MYSQL_PORT",
        ):
            text = _unset_env_var(text, key)

    # Always normalize SQLALCHEMY to a single line. Backup .env files sometimes
    # contain the same sqlite URL 2–3 times; docker last-wins would ignore a later
    # finalize that only rewrote the first line.
    preserved_url = preserve.get("SQLALCHEMY_DATABASE_URL")
    if preserved_url:
        text = _set_sqlalchemy_url(text, str(preserved_url))
    else:
        # Hard convert path: strip backup engine URLs; finalize writes the target URL.
        text = _re.sub(_sqlalchemy_url_line_pattern(), "", text)
        text = _re.sub(r"\n{3,}", "\n\n", text)

    # Stamp destination engine early so a mid-convert crash cannot leave
    # PASARGUARD_DB_ENGINE=sqlite from the backup .env.
    if tgt in ("sqlite", "mysql", "mariadb", "postgresql", "timescaledb"):
        text = _set_env_var(text, "PASARGUARD_DB_ENGINE", tgt)
    elif preserve.get("PASARGUARD_DB_ENGINE"):
        text = _set_env_var(text, "PASARGUARD_DB_ENGINE", str(preserve["PASARGUARD_DB_ENGINE"]))

    if PASARGUARD_ENV.exists():
        shutil.copy2(PASARGUARD_ENV, PASARGUARD_ENV.with_suffix(".env.bak-before-restore"))
    PASARGUARD_ENV.write_text(text, encoding="utf-8")
    n = len(_re.findall(_sqlalchemy_url_line_pattern(), text))
    job.log(
        "Merged .env (backup app settings; "
        f"SQLALCHEMY lines={n}; DB URL finalized after convert)"
    )


def _copy_tree_replace(src: Path, dest: Path) -> int:
    """Replace dest with src tree; return number of files copied."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest)
    return sum(1 for p in dest.rglob("*") if p.is_file())


def _find_named_dir(root: Path, name: str) -> Path | None:
    """Find a directory named `name` that looks like real content (not empty)."""
    preferred = [
        root / name,
        root / "var" / "lib" / "pasarguard" / name,
        root / "var" / "lib" / "marzban" / name,
        root / "opt" / "pasarguard" / name,
        root / "opt" / "marzban" / name,
    ]
    for p in preferred:
        if p.is_dir() and any(p.rglob("*")):
            return p
    for p in root.rglob(name):
        if p.is_dir() and any(f.is_file() for f in p.rglob("*")):
            # Prefer dirs that contain pem/json over empty shells
            return p
    return None


async def _restore_data_files(job: MigrationJob, root: Path) -> None:
    """
    Replace panel assets from backup onto this server.

    Critical: certs/templates/xray go under /var/lib/pasarguard (not /opt/pasarguard),
    because .env SSL paths are /var/lib/pasarguard/certs/...
    """
    PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
    restored: list[str] = []

    # --- certs → /var/lib/pasarguard/certs (full replace) ---
    certs_src = _find_named_dir(root, "certs")
    if certs_src:
        n = _copy_tree_replace(certs_src, PASARGUARD_DATA / "certs")
        job.log(f"Restored certs/ → /var/lib/pasarguard/certs/ ({n} files)")
        restored.append(f"certs:{n}")
    else:
        # Loose pem files anywhere in backup
        pems = [p for p in root.rglob("*.pem") if p.is_file()]
        if pems:
            dest = PASARGUARD_DATA / "certs" / "imported"
            dest.mkdir(parents=True, exist_ok=True)
            for p in pems:  # keep folders: every domain has its own fullchain.pem
                target = dest / p.relative_to(root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, target)
            job.log(f"Restored {len(pems)} loose .pem files → certs/imported/")
            restored.append(f"pem:{len(pems)}")
        else:
            job.log("No certs/ found in backup")

    # --- templates → /var/lib/pasarguard/templates ---
    templates_src = _find_named_dir(root, "templates")
    if templates_src:
        n = _copy_tree_replace(templates_src, PASARGUARD_DATA / "templates")
        job.log(f"Restored templates/ → /var/lib/pasarguard/templates/ ({n} files)")
        restored.append(f"templates:{n}")
        v2ray = PASARGUARD_DATA / "templates" / "v2ray"
        xray = PASARGUARD_DATA / "templates" / "xray"
        if v2ray.exists() and not xray.exists():
            v2ray.rename(xray)
            job.log("Renamed templates/v2ray → templates/xray")

    # --- xray_config.json ---
    xray_src = None
    for cand in (
        root / "xray_config.json",
        root / "var" / "lib" / "pasarguard" / "xray_config.json",
        root / "var" / "lib" / "marzban" / "xray_config.json",
    ):
        if cand.is_file():
            xray_src = cand
            break
    if not xray_src:
        found = list(root.rglob("xray_config.json"))
        xray_src = found[0] if found else None
    if xray_src:
        dest = PASARGUARD_DATA / "xray_config.json"
        text = xray_src.read_text(encoding="utf-8", errors="ignore")
        text = text.replace("/var/lib/marzban", "/var/lib/pasarguard").replace("/opt/marzban", "/opt/pasarguard")
        dest.write_text(text, encoding="utf-8")
        job.log("Restored xray_config.json → /var/lib/pasarguard/")
        restored.append("xray_config")

    # --- full var/lib/pasarguard tree (except db.sqlite3) ---
    for data_src in (
        root / "var" / "lib" / "pasarguard",
        root / "var" / "lib" / "marzban",
    ):
        if not data_src.is_dir():
            continue
        for item in data_src.iterdir():
            if item.name in ("db.sqlite3", "certs", "templates", "xray_config.json"):
                continue  # already handled / skip sqlite
            dest = PASARGUARD_DATA / item.name
            try:
                if item.is_dir():
                    n = _copy_tree_replace(item, dest)
                    job.log(f"Restored data/{item.name}/ ({n} files)")
                else:
                    shutil.copy2(item, dest)
                    job.log(f"Restored data/{item.name}")
                restored.append(item.name)
            except Exception as e:
                job.log(f"Skip data {item.name}: {e}")

    # --- other top-level assets into /opt/pasarguard (not certs/templates) ---
    skip_names = {
        ".env", "db_backup.sql", "db_backup_filtered.sql", "db.sqlite3",
        "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
        "pg_dump", "certs", "templates", "var", "opt", "xray_config.json",
        *server_extras.COMPOSE_EXTRAS, server_extras.NODES,  # each has its own restore step
        "pg-redirect",  # restored as a service, never copied into /opt/pasarguard
    }
    for item in root.iterdir():
        if item.name in skip_names or item.name.startswith("pasarguard_"):
            continue
        if item.name.endswith(".sql") or item.name.endswith(".filtered"):
            continue
        if item.suffix.lower() in {".gz", ".db", ".sqlite", ".sqlite3"}:
            continue
        # Never put certs under /opt — already handled
        if item.name.lower() in ("fullchain.pem", "privkey.pem", "cert.pem", "key.pem"):
            dest = PASARGUARD_DATA / "certs" / "imported"
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest / item.name)
            continue
        dest = PASARGUARD_DIR / item.name
        try:
            if item.is_dir():
                if dest.exists():
                    for sub in item.rglob("*"):
                        if sub.is_file():
                            rel = sub.relative_to(item)
                            target = dest / rel
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(sub, target)
                else:
                    shutil.copytree(item, dest)
            elif item.is_file():
                shutil.copy2(item, dest)
        except Exception as e:
            job.log(f"Skip copying {item.name}: {e}")

    job.compose_not_used = await asyncio.to_thread(server_extras.restore_compose_extras, root, job.log)

    cert_count = sum(1 for p in (PASARGUARD_DATA / "certs").rglob("*") if p.is_file()) if (PASARGUARD_DATA / "certs").exists() else 0
    job.log(
        f"App/data files restored — certs_on_disk={cert_count}, items={', '.join(restored) or 'none'}"
    )
