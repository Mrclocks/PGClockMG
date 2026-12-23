"""PG-Migrator FastAPI application."""

import asyncio
import re
import shutil
import socket
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, HTTPException, Request, Form
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.models import (
    BackupCleanupRequest, DatabaseSwitchRequest, MigrationRequest, PasarguardRestoreRequest, UnlockRequest,
)
from app.panels import (
    PANELS, DATABASE_TYPES, SUBSCRIPTION_LABELS, PASARGUARD_INSTALL_DBS,
    PASARGUARD_INSTALL_COMMANDS, DOCS_INSTALL_URL, DOCS_NODE_URL, PANEL_GITHUB_URL,
    OWNER_TEMP_KEY_CMD, SSH_TUNNEL_CMD, can_convert_databases,
)
from app.services.prerequisites import check_prerequisites, get_recommended_target_dbs, get_system_status
from app.services.orchestrator import start_migration, get_job, MigrationAlreadyRunning
from app.services.panel_job_lock import PanelJobAlreadyRunning
from app.services.db_credentials import fill_known_connections
from app.services.validation import validate_migration
from app.services.upload import save_upload, get_upload_path, get_upload_analysis
from app.services.upload_bundle import (
    init_bundle, save_bundle_slot, get_bundle_status, prepare_bundle_workspace, bundle_has_upload,
)
from app.services.upload_requirements import get_upload_requirements
from app.services.archive_guard import (
    MAX_UPLOAD_BYTES, MAX_OVERRIDE_UPLOAD_BYTES, MAX_ZIP_ENTRY_BYTES, MAX_ZIP_FILES, MAX_ZIP_RATIO,
    MAX_ZIP_TOTAL_BYTES, MAX_OVERRIDE_ZIP_ENTRY_BYTES, MAX_OVERRIDE_ZIP_TOTAL_BYTES,
    allowed_upload_bytes, looks_like_panel_backup_zip, preferred_temp_dir,
    resolve_allow_large_for_zip, safe_upload_name, is_archive_filename, sniff_archive_kind, zip_entry_limit_bytes, zip_total_limit_bytes,
)
from app.services.pg_access import get_panel_access_info
from app.services.pg_restore import (
    analyze_pasarguard_backup, start_pasarguard_restore, get_restore_job,
)
from app.services.self_uninstall import uninstall_preview, schedule_self_uninstall
from app.services.auth import (
    COOKIE_NAME, COOKIE_MAX_AGE, ensure_token, token_matches,
    login_is_throttled, record_login_failure, clear_login_failures,
)
from app.config import WEB_PORT

APP_VERSION = "5.2.0"


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Create .access_token on boot so install/login recovery always has a file.
    ensure_token()
    from app.services.safe_run import recover_on_start

    recovery = asyncio.create_task(recover_on_start())
    yield
    recovery.cancel()


app = FastAPI(
    title="PGClockMG",
    version=APP_VERSION,
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

PUBLIC_PATHS = frozenset({"/login", "/favicon.ico"})

# JS/CSS/fonts must load even when the auth cookie is missing/expired.
# Otherwise the browser executes the HTML login page as JavaScript → blank UI
# (empty labels/buttons). HTML shells under /static stay protected.
_STATIC_ASSET_SUFFIXES = (
    ".js",
    ".css",
    ".map",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".ico",
)


def _is_public_path(path: str) -> bool:
    if path in PUBLIC_PATHS:
        return True
    # One-time stream tokens authenticate receive/status themselves (no login cookie).
    if path.startswith("/api/stream/receive/") or path.startswith("/api/stream/status/"):
        return True
    if path.startswith("/static/"):
        lower = path.lower()
        return lower.endswith(_STATIC_ASSET_SUFFIXES)
    return False

_LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PGClockMG</title>
<script>try{if(localStorage.getItem('pgclockmg-theme')==='light')document.documentElement.dataset.theme='light'}catch(e){}</script>
<style>
 :root{color-scheme:dark;--bg:#09090b;--card:#111114;--fg:#fafafa;--muted:#a1a1aa;--line:rgba(255,255,255,.16);
       --box:rgba(255,255,255,.05);--brand:#fb923c;--soft:rgba(249,115,22,.14);--err:#fca5a5}
 :root[data-theme=light]{color-scheme:light;--bg:#f5f5f7;--card:#fff;--fg:#18181b;--muted:#52525b;--line:rgba(0,0,0,.15);
       --box:rgba(0,0,0,.04);--brand:#c2410c;--soft:rgba(249,115,22,.11);--err:#b91c1c}
 body{background:var(--bg);color:var(--fg);font-family:system-ui,-apple-system,Segoe UI,sans-serif;
      display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
 .card{background:var(--card);border:1px solid var(--line);padding:32px;border-radius:22px;width:min(92vw,420px);
       box-shadow:0 18px 40px rgba(0,0,0,.18)}
 h1{margin:0 0 6px;font-size:1.25rem}
 p{margin:0 0 18px;color:var(--muted);font-size:.9rem;line-height:1.6}
 input{width:100%%;padding:11px 16px;border-radius:999px;border:1px solid var(--line);
       background:var(--box);color:var(--fg);font-size:1rem;box-sizing:border-box}
 button{width:100%%;margin-top:12px;padding:11px;border:1.5px solid var(--brand);border-radius:999px;
        background:var(--soft);color:var(--brand);font-weight:600;font-size:1rem;cursor:pointer}
 code{background:var(--box);overflow-wrap:anywhere;padding:2px 6px;border-radius:5px;font-size:.82rem}
 .err{color:var(--err);font-size:.85rem;margin-bottom:12px}
</style></head><body>
<form class="card" method="get" action="/login">
 <h1>PGClockMG</h1>
 %(error)s
 <p>Open the URL printed at the end of install<br>
    (<code>http://IP:PORT/?token=...</code>).<br><br>
    Or paste the token here. Recovery on the server:<br>
    <code>cat %(token_file)s</code></p>
 <input name="token" type="password" autofocus autocomplete="off" placeholder="access token">
 <button type="submit">Open wizard</button>
</form></body></html>
"""


def _login_page(error: bool = False) -> str:
    from app.services.auth import token_path

    ensure_token()
    return _LOGIN_PAGE % {
        "error": '<div class="err">Invalid token.</div>' if error else "",
        "token_file": token_path(),
    }


@app.middleware("http")
async def require_access_token(request: Request, call_next):
    path = request.url.path
    if _is_public_path(path):
        return await call_next(request)

    from_query = request.query_params.get("token")
    supplied = (
        request.cookies.get(COOKIE_NAME)
        or request.headers.get("X-Auth-Token")
        or from_query
    )
    if not token_matches(supplied):
        if path.startswith("/api/") or path.startswith("/ws/"):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        return HTMLResponse(_login_page(), status_code=401)

    response = await call_next(request)
    if from_query and token_matches(from_query):
        response.set_cookie(
            COOKIE_NAME, from_query, httponly=True, samesite="lax",
            path="/", max_age=COOKIE_MAX_AGE,
        )
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/login")
async def login(request: Request, token: str = ""):
    client_key = (request.client.host if request.client else None) or "unknown"
    if login_is_throttled(client_key):
        return HTMLResponse(_login_page(error=True), status_code=429)
    if not token_matches(token):
        if token:
            record_login_failure(client_key)
        return HTMLResponse(_login_page(error=bool(token)), status_code=401)
    clear_login_failures(client_key)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax",
        path="/", max_age=COOKIE_MAX_AGE,
    )
    return response


def _server_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _active_job() -> dict | None:
    """The job running now, so a reloaded page can go back to watching it."""
    from app.services.db_switch import get_running_switch_job
    from app.services.orchestrator import get_running_migration_job
    from app.services.pg_restore import get_running_restore_job

    for kind, find in (
        ("migrate", get_running_migration_job), ("restore", get_running_restore_job),
        ("database", get_running_switch_job),
    ):
        job = find()
        if job:
            return {"kind": kind, "job_id": job.job_id, "panel": getattr(job, "source_panel", None)}
    return None


def _installed_panels() -> list[dict]:
    """Other panels on this server; their data can be read without an upload."""
    from app.services.panel_import import IMPORTERS
    from app.services.panel_import.live import is_installed, live_sqlite
    from app.services.prerequisites import get_marzban_db_type, is_marzban_installed

    found = [
        {"id": p, "engine": "sqlite" if p != "hiddify" and live_sqlite(p) else PANELS[p].supported_source_dbs[-1]}
        for p in IMPORTERS if is_installed(p)
    ]
    if is_marzban_installed():
        found.insert(0, {"id": "marzban", "engine": get_marzban_db_type() or "sqlite"})
    return found


@app.get("/api/info")
async def api_info():
    from app.services.panel_job_lock import incomplete_operation_status

    active = _active_job()
    return {
        "version": APP_VERSION,
        "server_ip": _server_ip(),
        "web_port": WEB_PORT,
        "panels": [p.model_dump() for p in PANELS.values()],
        "database_types": DATABASE_TYPES,
        "pasarguard_install_dbs": PASARGUARD_INSTALL_DBS,
        "pasarguard_install_guide": {
            "docs_url": DOCS_INSTALL_URL,
            "github_url": PANEL_GITHUB_URL,
            "node_url": DOCS_NODE_URL,
            "owner_temp_key_cmd": OWNER_TEMP_KEY_CMD,
            "ssh_tunnel_cmd": SSH_TUNNEL_CMD,
            "commands": PASARGUARD_INSTALL_COMMANDS,
        },
        "subscription_labels": SUBSCRIPTION_LABELS,
        "system": get_system_status(),
        "panel_access": get_panel_access_info(),
        "incomplete_operation": None if active else incomplete_operation_status(),
        "active_job": active,
        "installed_panels": _installed_panels(),
        "upload_limits": {
            "max_upload_bytes": MAX_UPLOAD_BYTES,
            "max_override_upload_bytes": MAX_OVERRIDE_UPLOAD_BYTES,
            "max_zip_entry_bytes": MAX_ZIP_ENTRY_BYTES,
            "max_zip_total_bytes": MAX_ZIP_TOTAL_BYTES,
            "max_override_zip_entry_bytes": MAX_OVERRIDE_ZIP_ENTRY_BYTES,
            "max_override_zip_total_bytes": MAX_OVERRIDE_ZIP_TOTAL_BYTES,
            "effective_large_zip_entry_bytes": zip_entry_limit_bytes(True),
            "effective_large_zip_total_bytes": zip_total_limit_bytes(True),
            "max_zip_files": MAX_ZIP_FILES,
            "max_zip_ratio": MAX_ZIP_RATIO,
        },
        "convert_rules": {
            "sqlite_to_any": True,
            "non_sqlite_to_sqlite": True,
            "cross_engine": True,
        },
    }



@app.get("/api/credentials/candidates")
async def api_credential_candidates(scope: str):
    """Scoped autofill: return plaintext password candidates for one vault scope.

    Broad endpoints (``/api/info``) stay scrubbed. This route is authenticated and
    limited to a single scope such as ``live:pasarguard``, ``live:marzban``,
    ``upload:<id>``, or ``bundle:<id>``.
    """
    from app.services import secret_vault

    scope = (scope or "").strip()
    allowed_prefixes = ("live:", "upload:", "bundle:")
    if not scope or not scope.startswith(allowed_prefixes) or "/" in scope or ".." in scope:
        raise HTTPException(400, "invalid_scope")
    if scope.startswith("live:") and scope not in (secret_vault.LIVE_PASARGUARD, secret_vault.LIVE_MARZBAN):
        raise HTTPException(400, "invalid_scope")
    cands = secret_vault.get_candidates(scope)
    return {
        "scope": scope,
        "candidates": cands,
        "primary": secret_vault.get_primary(scope),
        "server_held": bool(secret_vault.get_primary(scope)),
    }


@app.get("/api/pasarguard/status")
async def api_pasarguard_status():
    return get_panel_access_info()


@app.get("/api/convert-check")
async def api_convert_check(source_db: str, target_db: str):
    ok = can_convert_databases(source_db, target_db)
    return {
        "ok": ok,
        "source_db": source_db,
        "target_db": target_db,
        "reason": None if ok else (
            "Cannot convert non-SQLite databases to SQLite. Install PasarGuard with the target engine, then restore."
            if target_db == "sqlite" and source_db != "sqlite"
            else "Unsupported conversion"
        ),
    }


@app.get("/api/pasarguard/restore/analyze/{upload_id}")
def api_pasarguard_restore_analyze(upload_id: str):
    try:
        return analyze_pasarguard_backup(upload_id=upload_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/pasarguard/cleanup/analyze/{upload_id}")
def api_backup_cleanup_analyze(upload_id: str):
    """What a cleanup would remove from this backup. Never blocks the restore."""
    from app.services.backup_cleanup import analyze_cleanup, cleanup_enabled
    from app.services.upload import get_upload_path

    if not cleanup_enabled():
        return {"available": False, "reason": "disabled", "rules": [], "default_rule_ids": []}

    path = get_upload_path(upload_id)
    if not path:
        raise HTTPException(404, "Upload not found")
    try:
        return analyze_cleanup(path)
    except Exception as e:
        # The wizard treats this as "no cleanup offered" and carries on.
        return {"available": False, "reason": str(e), "rules": [], "default_rule_ids": []}


@app.post("/api/pasarguard/cleanup")
async def api_backup_cleanup(req: BackupCleanupRequest):
    """Write a cleaned copy of an upload and return it as a new upload_id.

    On any problem the original upload_id comes back with applied=False, so the
    caller can always go straight to restore.
    """
    from app.services.backup_cleanup import clean_upload

    return await run_in_threadpool(clean_upload, req.upload_id, req.rule_ids)


@app.post("/api/pasarguard/restore")
async def api_pasarguard_restore(req: PasarguardRestoreRequest):
    if not req.confirmed:
        raise HTTPException(400, "Confirmation required")
    try:
        job = await start_pasarguard_restore(req.model_dump())
    except PanelJobAlreadyRunning as e:
        kind_fa = "مهاجرت" if getattr(e, "kind", "") == "migrate" else "ریستور"
        raise HTTPException(
            409,
            {
                "en": str(e),
                "fa": (
                    f"یک {kind_fa} در حال اجرا است (job={e.job.job_id}، "
                    f"{e.job.progress}٪). تا پایان صبر کنید."
                ),
                "ru": str(e),
                "job_id": e.job.job_id,
                "progress": e.job.progress,
                "kind": getattr(e, "kind", "restore"),
            },
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"job_id": job.job_id, "status": job.status}


def _log_window(job, since: int, limit: int) -> dict:
    """Logs from `since` onward, capped at `limit`, plus offsets for the next poll."""
    total = len(job.logs)
    start = max(0, total - limit) if since < 0 else min(since, total)
    if total - start > limit:
        start = total - limit
    return {
        "logs": job.logs[start:],
        "log_start": start,
        "log_total": total,
    }


@app.get("/api/pasarguard/restore/{job_id}")
async def api_pasarguard_restore_status(job_id: str, since: int = -1):
    job = get_restore_job(job_id)
    if not job:
        raise HTTPException(404, "Restore job not found")
    return {
        "job_id": job.job_id,
        "status": job.status,
        "progress": job.progress,
        "message": job.message,
        **_log_window(job, since, 2000),
        "result": job.public_result(),
        "pending_choice": _public_choice(job),
    }


@app.get("/api/pasarguard/database")
async def api_database_status():
    from app.services.db_switch import switch_status

    return await asyncio.to_thread(switch_status)


@app.post("/api/pasarguard/database")
async def api_database_switch(req: DatabaseSwitchRequest):
    from app.services.db_switch import SwitchRefused, start_switch

    if not req.confirmed:
        raise HTTPException(400, "Confirm the change first")
    try:
        job = await start_switch(req.target_db, admin_gui=req.admin_gui)
    except SwitchRefused as exc:
        raise HTTPException(400, str(exc)) from exc
    except PanelJobAlreadyRunning as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"job_id": job.job_id, "status": job.status}


@app.get("/api/pasarguard/database/{job_id}")
async def api_database_job(job_id: str, since: int = -1):
    from app.services.db_switch import get_switch_job

    job = get_switch_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return {
        "job_id": job.job_id, "status": job.status, "progress": job.progress,
        "message": job.message, **_log_window(job, since, 2000),
        "result": job.public_result(), "pending_choice": None,
    }


@app.post("/api/pasarguard/restore/{job_id}/choice")
async def api_pasarguard_restore_choice(job_id: str, body: dict):
    job = get_restore_job(job_id)
    if not job:
        raise HTTPException(404, "Restore job not found")
    if not job.answer_choice(str(body.get("key") or ""), str(body.get("value") or "")):
        raise HTTPException(409, "No matching question is pending")
    return {"ok": True}


_STATIC_VER_RE = re.compile(r'(/static/[^"\'\s?]+\?v=)[^"\'\s&>]+')


def _render_html_with_version(path: Path) -> HTMLResponse:
    body = _STATIC_VER_RE.sub(rf"\g<1>{APP_VERSION}", path.read_text(encoding="utf-8"))
    return HTMLResponse(
        body,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/", response_class=HTMLResponse)
async def index():
    return _render_html_with_version(STATIC_DIR / "index.html")


@app.get("/api/panels")
async def api_panels():
    return [p.model_dump() for p in PANELS.values()]


@app.get("/api/system-check")
async def api_system_check():
    return get_system_status()


@app.get("/api/redirect-defaults")
async def api_redirect_defaults():
    """Defaults for 3x-ui / Hiddify redirect destination form."""
    from app.services.subscription_prefix import default_redirect_fields

    return default_redirect_fields()


@app.get("/api/prerequisites/{panel_id}")
async def api_prerequisites(
    panel_id: str,
    marzban_mode: str | None = None,
    upload_id: str | None = None,
    upload_bundle_id: str | None = None,
):
    if panel_id not in PANELS:
        raise HTTPException(404, "پنل یافت نشد")
    return check_prerequisites(
        panel_id, marzban_mode=marzban_mode, upload_id=upload_id, upload_bundle_id=upload_bundle_id,
    )


@app.get("/api/upload/{upload_id}/analysis")
async def api_upload_analysis(upload_id: str):
    from app.services.upload import get_upload_analysis
    analysis = get_upload_analysis(upload_id)
    if not analysis:
        raise HTTPException(404, "Upload not found")
    return analysis


@app.get("/api/recommendations/{panel_id}/{source_db}")
async def api_recommendations(panel_id: str, source_db: str):
    return get_recommended_target_dbs(panel_id, source_db)


@app.get("/api/upload-requirements")
async def api_upload_requirements(
    panel_id: str,
    source_db: str | None = None,
    marzban_mode: str | None = None,
):
    if panel_id not in PANELS:
        raise HTTPException(404, "پنل یافت نشد")
    return get_upload_requirements(panel_id, source_db, marzban_mode)


@app.get("/api/upload-bundle/{bundle_id}")
async def api_upload_bundle(bundle_id: str):
    status = get_bundle_status(bundle_id)
    if status is None:
        raise HTTPException(404, "Bundle not found")
    return status


@app.post("/api/upload")
async def api_upload(
    file: UploadFile = File(...),
    bundle_id: str | None = Form(None),
    slot: str | None = Form(None),
    panel_id: str | None = Form(None),
    source_db: str | None = Form(None),
    marzban_mode: str | None = Form(None),
    allow_large_upload: str | None = Form(None),
):
    filename = safe_upload_name(file.filename)
    tmp_dir = Path(tempfile.mkdtemp(prefix="pg-upload-", dir=preferred_temp_dir()))
    tmp_path = tmp_dir / filename
    size = 0
    use_large_upload_limit = str(allow_large_upload or "").strip().lower() in ("1", "true", "yes", "on")
    # Zip panel backups may exceed the default HTTP ceiling; stream up to the
    # override cap, then require a recognized panel-backup layout (or explicit tick).
    is_zip = is_archive_filename(filename)
    default_cap = allowed_upload_bytes(False)
    override_cap = allowed_upload_bytes(True)
    stream_cap = override_cap if (use_large_upload_limit or is_zip) else default_cap
    try:
        with open(tmp_path, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > stream_cap:
                    limit_mb = stream_cap // (1024 * 1024)
                    raise HTTPException(400, f"حداکثر حجم فایل {limit_mb} مگابایت است")
                out.write(chunk)

        # tar.gz (marzban.sh) has no cheap namelist check; extraction caps still apply.
        is_tar = is_zip and sniff_archive_kind(tmp_path) in ("gzip", "tar")
        if not use_large_upload_limit and is_zip and size > default_cap and not is_tar:
            if not looks_like_panel_backup_zip(tmp_path):
                limit_mb = default_cap // (1024 * 1024)
                raise HTTPException(
                    400,
                    f"حجم فایل از {limit_mb}MB بیشتر است. تیک «آپلود بزرگ» را بزنید "
                    "یا یک بکاپ استاندارد پنل (db.sqlite3 / db_backup.sql) آپلود کنید.",
                )
            use_large_upload_limit = True

        if is_tar and size > default_cap:
            use_large_upload_limit = True
        if is_zip and not use_large_upload_limit:
            use_large_upload_limit = resolve_allow_large_for_zip(tmp_path, False)

        if slot or bundle_id:
            bid = bundle_id or init_bundle()
            from functools import partial

            result = await run_in_threadpool(
                partial(
                    save_bundle_slot,
                    bid, slot or "bundle_zip", tmp_path, filename,
                    panel_id=panel_id, source_db=source_db, marzban_mode=marzban_mode,
                    allow_large=use_large_upload_limit,
                ),
            )
            if result.get("error"):
                raise HTTPException(400, result["error"])
            return result

        from functools import partial

        result = await run_in_threadpool(
            partial(save_upload, tmp_path, filename, allow_large=use_large_upload_limit),
        )
        if result.get("error"):
            raise HTTPException(400, result["error"])
        return result
    finally:
        await file.close()
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            tmp_dir.rmdir()
        except Exception:
            pass


@app.post("/api/upload/{upload_id}/unlock")
async def api_upload_unlock(upload_id: str, req: UnlockRequest):
    from app.services.backup_crypt import WrongPassword
    from app.services.upload import unlock_upload

    try:
        result = await run_in_threadpool(unlock_upload, upload_id, req.password)
    except WrongPassword:
        raise HTTPException(400, "wrong_password") from None
    except FileNotFoundError:
        raise HTTPException(404, "Upload not found") from None
    if result.get("error"):
        raise HTTPException(400, result["error"])
    return result


@app.get("/api/local-backups")
def api_local_backups():
    """Backups the backup panel made on this server."""
    from app.services.backup_engine import list_backup_files

    return {"items": [
        {"id": b["id"], "filename": b["filename"], "size_bytes": b["size_bytes"], "mtime": b["mtime"],
         "db_type": b["manifest"].get("db_type"), "users": (b["manifest"].get("counts") or {}).get("users"),
         "tested": (b["manifest"].get("restore_test") or {}).get("ok")}
        for b in list_backup_files()[:10]
    ]}


@app.post("/api/local-backups/{backup_id}/use")
def api_use_local_backup(backup_id: str):
    from app.services.backup_engine import resolve_backup_path
    from app.services.upload import use_local_backup

    path = resolve_backup_path(backup_id)
    if not path:
        raise HTTPException(404, "backup_not_found")
    return use_local_backup(path)


@app.post("/api/upload-parts")
async def api_upload_parts(
    files: list[UploadFile] = File(...),
    allow_large_upload: str | None = Form(None),
    bundle_id: str | None = Form(None),
    slot: str | None = Form(None),
    panel_id: str | None = Form(None),
    source_db: str | None = Form(None),
    marzban_mode: str | None = Form(None),
):
    """Assemble split backup parts into one zip, then run the normal upload save.

    Restore: returns an ``upload_id`` (``save_upload``). Migration wizard: when
    ``slot``/``bundle_id`` is sent, the assembled zip goes into the upload bundle
    exactly like a single ``/api/upload`` bundle_zip would.
    """
    from app.services.backup_parts import BackupPartsError, assemble_part_paths

    if not files:
        raise HTTPException(
            400,
            "هیچ فایلی ارسال نشده — No files uploaded.",
        )

    use_large = str(allow_large_upload or "").strip().lower() in ("1", "true", "yes", "on")
    stream_cap = allowed_upload_bytes(True)
    tmp_root = Path(tempfile.mkdtemp(prefix="pg-upload-parts-", dir=preferred_temp_dir()))
    staged: list[tuple[str, Path]] = []
    total = 0
    try:
        for idx, upload in enumerate(files):
            filename = safe_upload_name(upload.filename)
            # Unique path even if two parts share a basename after sanitizing.
            part_dir = tmp_root / f"p{idx:03d}"
            part_dir.mkdir(parents=True, exist_ok=True)
            dest = part_dir / filename
            size = 0
            try:
                with open(dest, "wb") as out:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        total += len(chunk)
                        if total > stream_cap:
                            limit_mb = stream_cap // (1024 * 1024)
                            raise HTTPException(
                                400,
                                f"حداکثر حجم مجموع پارت‌ها {limit_mb} مگابایت است — "
                                f"Combined parts exceed {limit_mb} MB.",
                            )
                        out.write(chunk)
            finally:
                await upload.close()
            staged.append((filename, dest))

        try:
            from functools import partial

            saver = None
            if slot or bundle_id:
                bid = bundle_id or init_bundle()

                def saver(path, filename, *, allow_large=False):
                    return save_bundle_slot(
                        bid, slot or "bundle_zip", path, filename,
                        panel_id=panel_id, source_db=source_db, marzban_mode=marzban_mode,
                        allow_large=allow_large,
                    )

            result = await run_in_threadpool(
                partial(assemble_part_paths, staged, allow_large=use_large, saver=saver),
            )
        except BackupPartsError as e:
            raise HTTPException(400, e.message) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return result
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _resolve_upload_params(params: dict) -> dict:
    if params.get("upload_bundle_id"):
        bid = params["upload_bundle_id"]
        if bundle_has_upload(bid):
            work = prepare_bundle_workspace(bid)
            params["upload_work_dir"] = str(work)
            params["upload_path"] = str(work)
            status = get_bundle_status(bid)
            if status:
                params["upload_analysis"] = status.get("analysis")
    elif params.get("upload_id"):
        path = get_upload_path(params["upload_id"])
        if path:
            params["upload_path"] = path
            analysis = get_upload_analysis(params["upload_id"])
            if analysis:
                params["upload_analysis"] = analysis
    return params


def _migration_params(req: MigrationRequest) -> dict:
    """The request plus everything this server can find out by itself."""
    from app.services.secret_vault import apply_vault_passwords

    params = apply_vault_passwords(_resolve_upload_params(req.model_dump()))
    return fill_known_connections(params)


@app.post("/api/validate-migration")
async def api_validate_migration(req: MigrationRequest):
    return await run_in_threadpool(lambda: validate_migration(_migration_params(req)))


@app.post("/api/migrate")
async def api_migrate(req: MigrationRequest):
    params = await run_in_threadpool(_migration_params, req)
    validation = await run_in_threadpool(validate_migration, params)
    if not validation["ok"]:
        raise HTTPException(400, {"errors": validation["errors"]})

    try:
        job = await start_migration(params)
    except MigrationAlreadyRunning as e:
        raise HTTPException(
            409,
            {
                "en": str(e),
                "fa": (
                    f"یک مهاجرت در حال اجرا است (job={e.job.job_id}، "
                    f"{e.job.progress}٪). تا پایان صبر کنید؛ کلیک دوباره نکنید."
                ),
                "ru": str(e),
                "job_id": e.job.job_id,
                "progress": e.job.progress,
            },
        )
    return {"job_id": job.job_id, "status": job.status}


@app.get("/api/migrate/{job_id}")
async def api_migrate_status(job_id: str, since: int = -1):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "Job یافت نشد")
    return {
        "job_id": job.job_id,
        "status": job.status,
        "progress": job.progress,
        "message": job.message,
        **_log_window(job, since, 2000),
        "result": job.public_result(),
        "pending_choice": _public_choice(job),
    }


def _public_choice(job) -> dict | None:
    pc = getattr(job, "pending_choice", None)
    if not pc:
        return None
    return {k: v for k, v in pc.items() if k != "answer"}


@app.post("/api/migrate/{job_id}/choice")
async def api_migrate_choice(job_id: str, body: dict):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "Job یافت نشد")
    key = str(body.get("key") or "")
    value = str(body.get("value") or "")
    if not job.answer_choice(key, value):
        raise HTTPException(409, "No matching question is pending")
    return {"ok": True}


@app.post("/api/stream/listen")
async def api_stream_listen():
    """Destination: prepare a one-time token so a source can push a backup zip."""
    from app.services.backup_stream import create_listener
    info = create_listener(label="wizard")
    suggested_base_url = f"http://{_server_ip()}:{WEB_PORT}"
    token = info["token"]
    return {
        "token": token,
        "expires_in_sec": int(info["expires_at"] - info["created_at"]),
        "receive_path": f"/api/stream/receive/{token}",
        "suggested_base_url": suggested_base_url,
        "copy_pair": f"{suggested_base_url}\n{token}",
        "hint": {
            "en": "On the source backup panel: Stream → paste this server URL and token (or copy both).",
            "fa": "روی پنل بکاپ مبدأ: استریم → آدرس این سرور و توکن را وارد کنید (یا هر دو را یکجا کپی کنید).",
            "ru": "На панели бэкапа источника: Stream → URL этого сервера и токен.",
        },
    }


@app.get("/api/stream/status/{token}")
async def api_stream_status(token: str):
    from app.services.backup_stream import get_listener
    info = get_listener(token)
    if not info:
        raise HTTPException(404, "listener_not_found")
    return {
        "status": info.get("status"),
        "bytes_received": info.get("bytes_received") or 0,
        "expected_size": info.get("expected_size"),
        "upload_id": info.get("upload_id"),
        "filename": info.get("filename"),
        "error": info.get("error"),
        "sha256": info.get("sha256"),
    }


@app.get("/api/stream/receive/{token}")
async def api_stream_resume_point(token: str):
    """After a cut connection the source asks here where to go on."""
    from app.services.backup_stream import resume_offset

    try:
        return resume_offset(token)
    except FileNotFoundError:
        raise HTTPException(404, "listener_not_found")


@app.put("/api/stream/receive/{token}")
@app.post("/api/stream/receive/{token}")
async def api_stream_receive(token: str, request: Request):
    """Source pushes the zip body here. Auth = one-time listener token only."""
    from app.services.backup_stream import receive_stream

    filename = request.headers.get("X-Backup-Filename")
    sha = request.headers.get("X-Backup-Sha256")
    size_raw = request.headers.get("X-Backup-Size")
    offset = request.headers.get("X-Backup-Offset") or ""
    expected_size = int(size_raw) if size_raw and size_raw.isdigit() else None
    try:
        result = await receive_stream(
            token,
            request.stream(),
            filename=filename,
            expected_sha256=sha,
            expected_size=expected_size,
            offset=int(offset) if offset.isdigit() else 0,
        )
        return result
    except FileNotFoundError:
        raise HTTPException(404, "listener_not_found")
    except TimeoutError:
        raise HTTPException(410, "listener_expired")
    except Exception as e:
        from app.services.backup_stream import ListenerBusyError

        if isinstance(e, ListenerBusyError):
            raise HTTPException(409, str(e)) from e
        raise HTTPException(400, str(e))


@app.get("/api/self-uninstall")
async def api_self_uninstall_preview():
    return uninstall_preview()


@app.post("/api/self-uninstall")
async def api_self_uninstall():
    """Remove PGClockMG service and /opt/pg-migrator after a short delay."""
    return await schedule_self_uninstall(delay_sec=2.0)
