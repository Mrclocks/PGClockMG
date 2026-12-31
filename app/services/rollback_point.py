"""Physical rollback point for the live PasarGuard install.

A restore, a migration and an engine change all replace the live database, .env and
compose file. Before any of them starts we stop the stack for a moment and copy those
files as they are; if the job fails (or the wizard dies half-way) the copy is put back
and the previous panel is started again. A file copy of a stopped engine is exact, does
not depend on dump/import working, and needs no credentials.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from app.config import BACKUP_HOME, PASARGUARD_DATA, PASARGUARD_DIR
from app.services.sqlite_files import side_files

ROLLBACK_DIR = BACKUP_HOME / "rollback"
_DB_MOUNTS = ("/var/lib/postgresql", "/var/lib/mysql", "/bitnami", "/home/postgres/pgdata")
_CONFIG_MAX_BYTES = 8 * 1024 * 1024
# Free space that must remain after the copy so the job itself can still work.
_DISK_RESERVE = 512 * 1024 * 1024

LogFn = Callable[[str], None]


class RollbackUnavailable(RuntimeError):
    """A rollback point could not be created (nothing was changed)."""


def _sh(args: list[str], timeout: int = 300) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            args, cwd=str(PASARGUARD_DIR), capture_output=True, text=True,
            errors="replace", timeout=timeout,
        )
    except FileNotFoundError:
        return False, f"{args[0]}: command not found"
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    return proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")


def _compose(*args: str, timeout: int = 300) -> tuple[bool, str]:
    from app.services.pasarguard_ops import compose_file_prefix

    return _sh(["docker", "compose", *compose_file_prefix(), *args], timeout=timeout)


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            # Sparse files: allocated blocks, not apparent size.
            total += min(st.st_size, st.st_blocks * 512) if st.st_blocks else st.st_size
    return total


def _copy_tree(src: Path | str, dst: Path) -> None:
    """cp -a keeps owner/mode/xattrs; reflink makes it instant on btrfs/xfs."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["cp", "-a", "--reflink=auto", "--sparse=always", str(src), str(dst)],
        capture_output=True, text=True, errors="replace",
    )
    if proc.returncode != 0:
        raise OSError(f"copy {src} failed: {(proc.stderr or '').strip()[-300:]}")


def _mounts_in(path: Path) -> list[Path]:
    """``path`` itself and folders below it that are mount points (bind mounts included)."""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [path] if os.path.ismount(path) else []
    points = [Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), ln.split()[4])) for ln in lines]
    return [m for m in points if m == path or path in m.parents]


def clear_folder(folder: Path) -> None:
    """Delete everything in a folder; the folder, a link to it and mounts in it stay."""
    folder = folder.resolve()
    mounts = _mounts_in(folder)
    for child in folder.iterdir():
        if child.is_symlink() or not child.is_dir():
            child.unlink()
        elif any(m == child or child in m.parents for m in mounts):
            clear_folder(child)
        else:
            shutil.rmtree(child)


def database_dirs() -> list[Path]:
    """Host folders holding the live engine's data. Raises when they cannot be found out."""
    mounts = _database_mounts()
    if not mounts and _uses_database_server():
        # Containers removed (``docker compose down``): create them, without starting.
        _compose("up", "--no-start", "--no-recreate", timeout=900)
        mounts = _database_mounts()
        if not mounts:
            raise RollbackUnavailable(
                "The data folder of the live database could not be found on this server "
                "(a database on another server cannot be protected)"
            )
    # The data itself: Docker reports a symbolic link as it is written in the compose file.
    found = list(dict.fromkeys(p.resolve() for p in mounts if p.is_dir()))
    # A parent already covers its children.
    return [p for p in found if not any(q != p and q in p.parents for q in found)]


def _uses_database_server() -> bool:
    from app.services.env_migration import read_env_var

    try:
        env = (PASARGUARD_DIR / ".env").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    url = (read_env_var(env, "SQLALCHEMY_DATABASE_URL") or "").lower()
    return bool(url) and not url.startswith("sqlite")


def _database_mounts() -> list[Path]:
    ok, out = _compose("ps", "-aq", timeout=60)
    ids = [x for x in out.split() if x] if ok else []
    if not ids:
        return []
    ok, out = _sh(["docker", "inspect", *ids], timeout=60)
    if not ok:
        return []
    found: list[Path] = []
    try:
        containers = json.loads(out)
    except json.JSONDecodeError:
        return []
    for info in containers:
        for mount in info.get("Mounts") or []:
            dest = str(mount.get("Destination") or "")
            src = str(mount.get("Source") or "")
            if not src or not dest.startswith(_DB_MOUNTS):
                continue
            p = Path(src)
            if p not in found:
                found.append(p)
    return found


def _config_files() -> list[Path]:
    out: list[Path] = []
    try:
        entries = sorted(PASARGUARD_DIR.iterdir())
    except OSError:
        return out
    for p in entries:
        try:
            if p.is_file() and p.stat().st_size <= _CONFIG_MAX_BYTES:
                out.append(p)
        except OSError:
            continue
    return out


def _panel_entries(db_dirs: list[Path]) -> list[Path]:
    """Top level of the panel data folder, without nested engine data and old backups."""
    out: list[Path] = []
    if not PASARGUARD_DATA.is_dir():
        return out
    for p in sorted(PASARGUARD_DATA.iterdir()):
        real = p.resolve()
        if real in db_dirs or any(real in d.parents for d in db_dirs):
            continue
        if p.name in ("backup", "backups") or ".bak" in p.name:
            continue
        out.append(p)
    return out


def _redirect_files() -> list[Path]:
    """Config, code and unit of the service for old subscription links."""
    from app.services import redirect_ops as ro

    return [Path(ro.CONFIG_DIR), Path(ro.INSTALL_ROOT), Path(ro.SERVICE_FILE)]


def _redirect_active() -> bool:
    return _sh(["systemctl", "is-active", "--quiet", "pg-redirect"], timeout=30)[0]


def _redirect_back(was_active: bool) -> None:
    _sh(["systemctl", "daemon-reload"], timeout=60)
    if was_active:
        _sh(["systemctl", "enable", "pg-redirect"], timeout=60)
        _sh(["systemctl", "restart", "pg-redirect"], timeout=60)


def _point_dir(job_id: str) -> Path:
    if not job_id or "/" in job_id or ".." in job_id:
        raise ValueError("invalid job id")
    return ROLLBACK_DIR / job_id


def discard(job_id: str) -> None:
    shutil.rmtree(_point_dir(job_id), ignore_errors=True)


def load(job_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads((_point_dir(job_id) / "point.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("complete") else None


def still_needed() -> list[Path]:
    """Points whose files never went back completely: the only good copy of that panel."""
    if not ROLLBACK_DIR.is_dir():
        return []
    return [p for p in ROLLBACK_DIR.iterdir() if load(p.name) and not (p / "files_back").exists()]


def prune(*, everything: bool = False) -> None:
    """Drop leftovers of older jobs. ``everything``: a job succeeded, no old copy matters."""
    if not ROLLBACK_DIR.is_dir():
        return
    keep = [] if everything else still_needed()
    for p in ROLLBACK_DIR.iterdir():
        if p not in keep:
            shutil.rmtree(p, ignore_errors=True)


def _write_point(folder: Path, point: dict[str, Any]) -> None:
    tmp = folder / "point.json.tmp"
    tmp.write_text(json.dumps(point, indent=2), encoding="utf-8")
    os.replace(tmp, folder / "point.json")


def finish_snapshot(job_id: str, log: LogFn, health_timeout: int = 120) -> dict[str, Any]:
    """The wizard died while the panel was stopped for the copy: nothing changed, start it."""
    try:
        services = json.loads((_point_dir(job_id) / "point.json").read_text(encoding="utf-8")).get("services") or []
    except (OSError, ValueError, AttributeError):
        services = []  # it had not been stopped yet
    if services:
        log("The panel was stopped for a copy that did not finish — starting it again")
        ok, out = _compose("start", *services, timeout=300)
        if not ok:
            ok, out = _compose("up", "-d", *services, timeout=600)
        if not ok:
            log(f"The panel could not be started: {out[-400:]}")
            return {"ok": False, "reason": out[-300:]}
        deadline = time.monotonic() + health_timeout
        while not panel_http_healthy() and time.monotonic() < deadline:
            time.sleep(1)
    discard(job_id)
    return {"ok": True, "nothing_changed": True}


def create(job_id: str, log: LogFn) -> dict[str, Any]:
    """Stop the stack, copy it, start it again. Raises RollbackUnavailable."""
    prune()
    db_dirs = database_dirs()
    panel = _panel_entries(db_dirs)
    config = _config_files()
    if not config:
        raise RollbackUnavailable(f"No PasarGuard install found in {PASARGUARD_DIR}")
    need = sum(_dir_size(p) for p in db_dirs)
    need += sum(_dir_size(p) if p.is_dir() else p.stat().st_size for p in panel if p.exists())
    ROLLBACK_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(ROLLBACK_DIR, 0o700)
    free = shutil.disk_usage(ROLLBACK_DIR).free
    if free < need + _DISK_RESERVE:
        raise RollbackUnavailable(
            f"Not enough disk for a rollback point: need {(need + _DISK_RESERVE) >> 20} MB, "
            f"free {free >> 20} MB"
            + "".join(f". An earlier rollback did not finish; its copy is in {p}" for p in still_needed())
        )
    dest = _point_dir(job_id)
    dest.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    log(f"Creating rollback point ({max(1, need >> 20)} MB)…")
    ok, running = _compose("ps", "--services", "--status", "running", timeout=60)
    services = [s for s in running.split() if s] if ok else []
    # Known to the next start of the wizard, should this one die while the panel is stopped.
    _write_point(dest, {"job_id": job_id, "services": services, "complete": False})
    answered = panel_http_healthy()
    if services:
        ok, out = _compose("stop", "-t", "60", timeout=240)
        if not ok:
            _compose("start", timeout=240)
            raise RollbackUnavailable(f"Could not stop the panel for a snapshot: {out[-300:]}")
    files: list[dict[str, Any]] = []

    def save(path: Path) -> None:
        """Copy what ``path`` leads to; a link is remembered next to it."""
        real = path.resolve()
        if not real.exists():
            return
        copy = f"files/{len(files)}"
        _copy_tree(real, dest / copy)
        files.append({
            "path": str(real), "copy": copy,
            "link": [str(path), os.readlink(path)] if path.is_symlink() else None,
        })

    try:
        linked = PASARGUARD_DATA / "db.sqlite3"
        for p in [*db_dirs, *panel, *config, *(side_files(linked.resolve()) if linked.is_symlink() else [])]:
            save(p)
        for p in _redirect_files():
            save(p)
        _write_point(dest, {
            "job_id": job_id, "created_at": time.time(), "services": services, "files": files, "complete": True,
            "redirect_active": _redirect_active(), "panel_answered": answered,
        })
    except OSError as exc:
        shutil.rmtree(dest, ignore_errors=True)
        raise RollbackUnavailable(str(exc)) from exc
    finally:
        if services:
            _compose("start", *services, timeout=240)
            wait_databases_ready(log)
    log(f"Rollback point ready in {time.monotonic() - started:.0f}s")
    return {"job_id": job_id, "path": str(dest), "size_bytes": need}


def wait_databases_ready(log: LogFn, timeout: int = 120) -> bool:
    """Wait until every container with a healthcheck reports healthy."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ok, out = _compose("ps", "--format", "{{.Service}} {{.Health}}", timeout=60)
        states = [ln.split() for ln in out.splitlines() if ln.strip()] if ok else []
        if ok and not any(len(s) > 1 and s[1] in ("starting", "unhealthy") for s in states):
            return True
        time.sleep(1)
    log("A database container is still starting — continuing")
    return False


def panel_health_urls() -> list[str]:
    from app.services.env_migration import read_env_var

    try:
        env = (PASARGUARD_DIR / ".env").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        env = ""
    port = (read_env_var(env, "UVICORN_PORT") or "8000").strip()
    if not port.isdigit():
        port = "8000"
    schemes = ("https", "http") if read_env_var(env, "UVICORN_SSL_CERTFILE") else ("http", "https")
    return [f"{s}://127.0.0.1:{port}/health" for s in schemes]


def panel_http_healthy(timeout: float = 3.0) -> bool:
    """True when the panel itself answers /health on loopback."""
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx),
    )
    for url in panel_health_urls():
        try:
            with opener.open(url, timeout=timeout) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return False


def _swap_in(copy: Path, live: Path, *, keep_copy: bool) -> None:
    """Replace ``live`` with ``copy`` so an interrupted rollback can be repeated."""
    failed = live.with_name(f"{live.name}.failed-rollback")
    shutil.rmtree(failed, ignore_errors=True)
    if live.is_dir() and not live.is_symlink() and copy.is_dir():
        # A mount point cannot be renamed or removed, only filled again.
        in_place = bool(_mounts_in(live))
        if not in_place:
            try:
                os.rename(live, failed)
            except OSError as exc:
                if exc.errno != errno.EBUSY:
                    raise
                in_place = True
        if in_place:
            clear_folder(live)
            _copy_tree(f"{copy}/.", live)
            return
    elif live.is_symlink() or live.is_file():
        if live in _mounts_in(live):
            shutil.copyfile(copy, live)
            return
        live.unlink()
    elif live.exists():
        os.rename(live, failed)
    if keep_copy:
        _copy_tree(copy, live)
    else:
        live.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(copy, live)
        except OSError:  # other filesystem
            _copy_tree(copy, live)
    shutil.rmtree(failed, ignore_errors=True)


def _put_link_back(path: Path, target: str) -> None:
    if path.is_symlink() and os.readlink(path) == target:
        return
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, path)


def rollback(job_id: str, log: LogFn, *, keep: bool = False, health_timeout: int = 180) -> dict[str, Any]:
    """Put the previous panel back. ``keep=True`` leaves the point usable for a retry."""
    point = load(job_id)
    if not point:
        return {"ok": False, "reason": "no_rollback_point"}
    src = _point_dir(job_id)
    started = time.monotonic()
    log("Restoring the previous panel from the rollback point…")
    _compose("down", "--remove-orphans", "-t", "30", timeout=240)
    try:
        files = point["files"]
        links = {item["link"][0]: item["link"][1] for item in files if item["link"]}
        saved = {item["path"] for item in files} | set(links)
        for link, target in links.items():
            _put_link_back(Path(link), target)
        # SQLite would replay side files of the failed job into the old database.
        live = PASARGUARD_DATA / "db.sqlite3"
        for stale in {live, *side_files(live), *side_files(live.resolve())}:
            if str(stale) not in saved:
                stale.unlink(missing_ok=True)
        for p in _config_files():
            if str(p) not in saved and p.name.startswith(("docker-compose", "compose")):
                p.unlink(missing_ok=True)
        if "redirect_active" in point:  # not in points of an older version
            if not point["redirect_active"]:
                _sh(["systemctl", "disable", "--now", "pg-redirect"], timeout=60)
            for p in _redirect_files():
                if str(p.resolve()) not in saved and p.exists():
                    shutil.rmtree(p) if p.is_dir() else p.unlink()
        for item in files:
            # The copy is kept until everything is back.
            _swap_in(src / item["copy"], Path(item["path"]), keep_copy=True)
    except OSError as exc:
        log(f"Rollback could not replace files: {exc}. The copy is kept at {src}")
        return {"ok": False, "reason": str(exc), "path": str(src)}
    if not keep:
        (src / "files_back").touch()
    if "redirect_active" in point:
        _redirect_back(point["redirect_active"])
    services = point.get("services") or []
    up_ok, out = _compose("up", "-d", *services, timeout=600)
    if not up_ok:
        log(f"docker compose up failed after rollback: {out[-400:]}")
    # A panel that did not answer before the job cannot be expected to answer now.
    unchecked = not services or point.get("panel_answered") is False
    healthy = unchecked and up_ok
    deadline = time.monotonic() + health_timeout
    while not healthy and time.monotonic() < deadline:
        healthy = panel_http_healthy()
        if not healthy:
            time.sleep(1)
    if healthy:
        state = "back; it was not answering before either" if unchecked else "back and healthy"
        log(f"Previous panel is {state} ({time.monotonic() - started:.0f}s)")
        if not keep:
            discard(job_id)
        return {"ok": True}
    log(f"Files are restored but the panel is not healthy yet. The copy is kept at {src}")
    (src / "files_back").touch()
    return {"ok": False, "reason": "panel_not_healthy", "path": str(src), "files_restored": True}
