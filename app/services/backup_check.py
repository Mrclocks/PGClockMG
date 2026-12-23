"""Prove that a backup can be restored: load it into a throwaway database and count.

The panel and its database are not touched. The test container has no network and
its volume disappears with it.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Callable

from app.config import WORK_DIR

_TEST_LOCK = threading.Lock()
_DB = "restoretest"
_PASSWORD = "restore-test"
# psql reports these while --clean runs on an empty database
_HARMLESS = re.compile(r"does not exist|already exists|must be owner of extension|there is no unique or exclusion", re.I)


class RestoreTestFailed(RuntimeError):
    """The backup did not come back as a complete database."""


def _docker(*args: str, timeout: int = 60, stdin=None) -> tuple[int, str]:
    done = subprocess.run(["docker", *args], stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout)
    return done.returncode, done.stdout.decode("utf-8", errors="replace")


def _live_image(engine: str) -> str:
    """The image the panel's own database runs on, so versions match."""
    from app.config import PASARGUARD_DIR
    from app.services.pasarguard_ops import compose_file_prefix, resolve_db_service

    service = resolve_db_service(engine)
    if service:
        found = subprocess.run(["docker", "compose", *compose_file_prefix(), "ps", "-q", service],
                               cwd=str(PASARGUARD_DIR), capture_output=True, text=True, timeout=30)
        container = (found.stdout or "").strip().splitlines()
        if container:
            code, image = _docker("inspect", "--format", "{{.Config.Image}}", container[0])
            if code == 0 and image.strip():
                return image.strip()
    return {"mysql": "mysql:lts", "mariadb": "mariadb:lts", "postgresql": "postgres:latest",
            "timescaledb": "timescale/timescaledb:latest-pg17"}[engine]


def _engine_of(database: Path) -> str:
    """Engine of a backup without a manifest (PasarGuard's own backups have none)."""
    from app.services.panel_import.source_db import _head, dump_engine, is_sqlite

    if is_sqlite(database):
        return "sqlite"
    engine = dump_engine(database)
    if not engine:
        raise RuntimeError("the kind of database could not be recognised")
    return "timescaledb" if engine == "postgresql" and "timescaledb" in _head(database, 400_000).lower() else engine


def _expected(manifest: dict) -> dict[str, int]:
    return {t: n for t, n in (manifest.get("counts") or {}).items() if isinstance(n, int)}


def _compare(found: dict[str, int | None], expected: dict[str, int]) -> dict[str, int]:
    """A user made while the dump ran may differ by a row or two; a missing table may not."""
    for table, want in expected.items():
        got = found.get(table)
        if got is None:
            raise RestoreTestFailed(f"table {table} is missing")
        if abs(got - want) > max(2, want // 100):
            raise RestoreTestFailed(f"table {table} has {got} rows, expected {want}")
    if not found.get("users") and expected.get("users"):
        raise RestoreTestFailed("no users came back")
    return {t: n for t, n in found.items() if n is not None}


def _test_sqlite(path: Path, expected: dict[str, int]) -> dict[str, int]:
    from app.services.backup_engine import _sqlite_counts

    with sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True) as db:
        state = db.execute("PRAGMA integrity_check").fetchone()[0]
    if state != "ok":
        raise RestoreTestFailed(f"SQLite integrity: {state}")
    return _compare(_sqlite_counts(path), expected)


class _Server:
    def __init__(self, engine: str, image: str):
        self.engine, self.name = engine, f"pgclockmg-restore-test-{uuid.uuid4().hex[:6]}"
        self.mysql = engine in ("mysql", "mariadb")
        env = ([f"MYSQL_ROOT_PASSWORD={_PASSWORD}", f"MARIADB_ROOT_PASSWORD={_PASSWORD}", f"MYSQL_DATABASE={_DB}",
                f"MARIADB_DATABASE={_DB}"] if self.mysql
               else [f"POSTGRES_PASSWORD={_PASSWORD}", f"POSTGRES_DB={_DB}", "TIMESCALEDB_TELEMETRY=off"])
        code, out = _docker("run", "-d", "--rm", "--network", "none", "--name", self.name,
                            *[a for e in env for a in ("-e", e)], image, timeout=600)
        if code:
            raise RuntimeError(f"test database did not start: {out[-300:]}")
        self.client = ""

    def stop(self) -> None:
        _docker("rm", "-f", "-v", self.name)

    def _args(self, *extra: str) -> list[str]:
        if self.mysql:
            return ["exec", "-i", "-e", f"MYSQL_PWD={_PASSWORD}", self.name, self.client, "-h", "127.0.0.1",
                    "-u", "root", "-N", "--default-character-set=utf8mb4", *extra, _DB]
        return ["exec", "-i", "-e", f"PGPASSWORD={_PASSWORD}", self.name, "psql", "-h", "127.0.0.1", "-U", "postgres",
                "-d", _DB, "-qtA", *extra]

    def query(self, sql: str) -> tuple[int, str]:
        return _docker(*self._args("-e" if self.mysql else "-c", sql), timeout=300)

    def wait(self, seconds: int = 120) -> None:
        # TCP answers only after the image's own first-start phase is over
        end = time.time() + seconds
        out = ""
        while time.time() < end:
            for client in ("mariadb", "mysql") if self.mysql else ("psql",):
                self.client = client
                code, out = self.query("SELECT 1")
                if code == 0:
                    return
            time.sleep(1)
        raise RuntimeError(f"test database is not ready: {out[-300:]}")

    def load(self, dump: Path) -> None:
        timescale = self.engine == "timescaledb"
        if timescale:
            self.query("CREATE EXTENSION IF NOT EXISTS timescaledb")
            self.query("SELECT timescaledb_pre_restore()")
        from app.services.pg_restore import iter_filtered_timescaledb_sql_lines

        proc = subprocess.Popen(["docker", *self._args()], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        errors: list[str] = []
        reader = threading.Thread(
            target=lambda: errors.extend(line.decode("utf-8", "replace") for line in proc.stderr), daemon=True)
        reader.start()
        try:
            if timescale:
                for chunk in iter_filtered_timescaledb_sql_lines(dump, strip_all=False):
                    proc.stdin.write(chunk.encode("utf-8", errors="ignore"))
            else:
                with dump.open("rb") as fh:
                    shutil.copyfileobj(fh, proc.stdin, 1024 * 1024)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        code = proc.wait(timeout=3600)
        reader.join(10)
        bad = [e.strip() for e in errors if "ERROR" in e and not _HARMLESS.search(e)]
        if code or bad:
            raise RestoreTestFailed((bad or errors or [f"exit code {code}"])[0][:300])
        if timescale:
            self.query("SELECT timescaledb_post_restore()")

    def counts(self, tables) -> dict[str, int | None]:
        found: dict[str, int | None] = {}
        for table in tables:
            code, out = self.query(f"SELECT COUNT(*) FROM {table if self.mysql is False else f'`{table}`'}")
            numbers = [line for line in out.split() if line.isdigit()]
            found[table] = int(numbers[-1]) if code == 0 and numbers else None
        return found


def restore_test(zip_path: Path, *, log: Callable[[str], None] = lambda _m: None) -> dict:
    """Load the backup's database into an empty server of the same version."""
    from app.services.sql_dump_counts import STAT_TABLES

    started = time.time()
    with _TEST_LOCK:
        work = Path(tempfile.mkdtemp(prefix="pg-backup-test-", dir=str(WORK_DIR)))
        server = None
        try:
            with zipfile.ZipFile(zip_path) as zf:
                names = zf.namelist()
                manifest = json.loads(zf.read("pgclockmg-manifest.json")) if "pgclockmg-manifest.json" in names else {}
                member = "db.sqlite3" if "db.sqlite3" in names else "db_backup.sql"
                if shutil.disk_usage(work).free < zf.getinfo(member).file_size * 3:
                    raise RuntimeError("not enough free disk for the test")
                zf.extract(member, work)
            engine = manifest.get("db_type") or _engine_of(work / member)
            expected = _expected(manifest)
            if engine == "sqlite":
                counts = _test_sqlite(work / member, expected)
            else:
                image = _live_image(engine)
                log(f"Restore test: starting an empty {image}…")
                server = _Server(engine, image)
                server.wait()
                log("Restore test: loading the backup…")
                server.load(work / member)
                counts = _compare(server.counts(expected or STAT_TABLES), expected)
            result = {"ok": True, "counts": counts, "engine": engine}
        except RestoreTestFailed as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception as exc:  # the test itself could not run; says nothing about the backup
            result = {"ok": None, "error": str(exc)[:300]}
        finally:
            if server:
                server.stop()
            shutil.rmtree(work, ignore_errors=True)
    from app.services.backup_settings import utc_now_iso

    result |= {"at": utc_now_iso(), "seconds": round(time.time() - started, 1)}
    log(f"Restore test: {'passed' if result['ok'] else 'failed' if result['ok'] is False else 'could not run'} "
        f"in {result['seconds']}s" + (f" — {result['error']}" if result.get("error") else ""))
    return result
