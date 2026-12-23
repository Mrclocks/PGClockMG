"""Read another panel's database, whatever engine it came from.

SQLite files are opened directly. SQL dumps are loaded into a throwaway container of the
matching engine and read from there, so the importers only ever see rows as dicts.
"""

from __future__ import annotations

import gzip
import json
import re
import shutil
import sqlite3
import zlib
from pathlib import Path
from typing import Any, Iterator

from app.services.sqlite_files import copy_sqlite

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_]+$")


class SourceDb:
    """Read-only access to one source database."""

    def __init__(self, conn: Any, tables: dict[str, set[str]], quote: str = '"', container: str = ""):
        self._conn, self.tables, self._quote, self.container = conn, tables, quote, container
        self.staging: tuple[str, dict] | None = None
        self.engine, self.dsn = "sqlite", {}

    def has(self, *names: str) -> bool:
        return all(n in self.tables for n in names)

    def rows(self, table: str, order: str = "") -> Iterator[dict]:
        """All rows of a table; an absent table is simply empty."""
        if table not in self.tables or not _SAFE_NAME.match(table):
            return iter(())
        q = self._quote
        sql = f"SELECT * FROM {q}{table}{q}"
        if order and order in self.tables[table]:
            sql += f" ORDER BY {q}{order}{q}"
        cur = self._conn.cursor()
        cur.execute(sql)
        names = [d[0] for d in cur.description]
        return (dict(zip(names, row)) for row in _batches(cur))

    def count(self, table: str) -> int:
        cur = self._conn.cursor()
        cur.execute(f"SELECT count(*) FROM {self._quote}{table}{self._quote}")
        return int(cur.fetchone()[0])

    def one(self, table: str) -> dict:
        return next(self.rows(table), {})

    def close(self) -> None:
        self._conn.close()


def _batches(cur: Any) -> Iterator[tuple]:
    while batch := cur.fetchmany(2000):
        yield from batch


def open_sqlite(path: Path) -> SourceDb:
    conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, check_same_thread=False)
    conn.text_factory = lambda raw: raw.decode("utf-8", errors="replace")
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    tables = {
        n: {r[1] for r in conn.execute(f'PRAGMA table_info("{n}")')}
        for n in names if _SAFE_NAME.match(n)
    }
    return SourceDb(conn, tables)


def open_mysql(dsn: dict) -> SourceDb:
    import pymysql

    conn = pymysql.connect(
        host=dsn["host"], port=int(dsn["port"]), user=dsn["user"],
        password=dsn.get("password") or "", database=dsn["database"], charset="utf8mb4",
    )
    return SourceDb(conn, _information_schema(conn, "DATABASE()"), quote="`")


def open_postgres(dsn: dict) -> SourceDb:
    import psycopg2

    conn = psycopg2.connect(
        host=dsn["host"], port=int(dsn["port"]), user=dsn["user"],
        password=dsn.get("password") or "", dbname=dsn["database"],
    )
    conn.set_session(readonly=True, autocommit=True)
    return SourceDb(conn, _information_schema(conn, "'public'"))


class _JsonSource(SourceDb):
    """An export made of named lists of rows."""

    def __init__(self, data: dict):
        lists = {k: [r for r in v if isinstance(r, dict)] for k, v in data.items() if isinstance(v, list)}
        super().__init__(None, {k: set().union(*(r.keys() for r in v)) for k, v in lists.items()})
        self._lists = lists
        self.engine = "json"

    def rows(self, table: str, order: str = "") -> Iterator[dict]:
        return iter(self._lists.get(table) or [])

    def count(self, table: str) -> int:
        return len(self._lists.get(table) or [])

    def close(self) -> None:
        pass


def open_json(path: Path) -> SourceDb | None:
    """A Hiddify export, or None for any other JSON file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return _JsonSource(data) if isinstance(data, dict) and "hconfigs" in data and "users" in data else None


def _information_schema(conn: Any, schema: str) -> dict[str, set[str]]:
    tables: dict[str, set[str]] = {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            f"WHERE table_schema = {schema}"
        )
        for table, column in cur.fetchall():
            tables.setdefault(str(table), set()).add(str(column))
    return tables


# ── finding and opening ──────────────────────────────────────────────


def dump_engine(path: Path) -> str | None:
    """Engine of an SQL dump, from its first lines."""
    head = _head(path)
    if head.startswith("PGDMP") or "PostgreSQL database dump" in head or "SET statement_timeout" in head:
        return "postgresql"
    if "MariaDB dump" in head:
        return "mariadb"
    if "MySQL dump" in head or "ENGINE=InnoDB" in head or re.search(r"/\*!\d{5} SET", head):
        return "mysql"
    return None


def _head(path: Path, size: int = 200_000) -> str:
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    data = b""
    try:
        with opener(path, "rb") as fh:
            while len(data) < size and (chunk := fh.read(min(8192, size - len(data)))):
                data += chunk
    except (OSError, EOFError, zlib.error):
        pass  # a file that breaks off still shows what it is
    return data.decode("utf-8", errors="ignore")


def is_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def candidates(root: Path) -> list[Path]:
    """Database files in an upload, most likely first (largest, live copies before backups)."""
    if root.is_file():
        return [root]
    found = []
    for p in root.rglob("*"):
        if p.is_symlink() or not p.is_file() or p.stat().st_size < 100:
            continue
        if is_sqlite(p) or (p.name.lower().endswith((".sql", ".sql.gz", ".dump", ".gz")) and dump_engine(p)):
            found.append(p)
        elif p.suffix.lower() == ".json" and b'"hconfigs"' in p.read_bytes() and open_json(p):
            found.append(p)
    return sorted(found, key=lambda p: ("bak" in p.name.lower(), -p.stat().st_size))


async def open_source(migrator: Any, path: Path, work: Path) -> SourceDb:
    """Open a database file or dump. Close it with ``close_source``."""
    path = Path(path)
    if is_sqlite(path):
        local = work / "source.sqlite3"
        copy_sqlite(path, local)
        return open_sqlite(local)
    if path.suffix.lower() == ".json" and (export := open_json(path)):
        return export
    engine = dump_engine(path)
    if not engine:
        raise RuntimeError(f"{path.name} is not a SQLite database or an SQL dump")
    if path.suffix.lower() == ".gz":
        plain = work / path.stem
        try:
            with gzip.open(path, "rb") as src, open(plain, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
        except (EOFError, zlib.error) as exc:
            raise RuntimeError(f"{path.name} is damaged or incomplete: {exc}") from exc
        path = plain
    if engine == "postgresql":
        return await _stage_postgres(migrator, path)
    from app.services.native_migration.sql_staging import import_sql_dump_to_live_db

    dsn = await import_sql_dump_to_live_db(migrator, str(path), engine, _live_admin(migrator, engine))
    source = open_mysql(dsn)
    source.engine, source.dsn = engine, dsn
    source.container = dsn.get("_ephemeral_container") or ""
    source.staging = None if source.container else (engine, dsn)
    return source


def _live_admin(migrator: Any, engine: str) -> dict:
    """Login for the installed database server, used when it is the dump's own engine."""
    from app.services.db_credentials import get_target_connection

    conn = get_target_connection({**(migrator.params or {}), "target_db": engine}) or {}
    return {**conn, "db_type": engine}


async def _stage_postgres(migrator: Any, path: Path) -> SourceDb:
    import asyncio
    import uuid

    from app.services.native_migration.sql_staging import _pick_free_host_port, _wait_ephemeral_pg_ready

    name = f"pgmig-src-{uuid.uuid4().hex[:6]}"
    port = _pick_free_host_port(54330)
    major = re.search(r"Dumped from database version (\d+)", _head(path))
    image = f"postgres:{max(17, min(18, int(major.group(1))))}" if major else "postgres:17"
    run = migrator._run_cmd
    ok, out = await run([
        "docker", "run", "-d", "--name", name, "-e", "POSTGRES_PASSWORD=pgmigrator",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-p", f"127.0.0.1:{port}:5432",
        "-v", f"{path.parent}:/dump:ro", image,
    ], timeout=600)
    if not ok:
        raise RuntimeError(f"Could not start a temporary PostgreSQL: {out[-300:]}")
    try:
        await _wait_ephemeral_pg_ready(name, "pgmigrator")
        await run(["docker", "exec", name, "createdb", "-U", "postgres", "src"], timeout=60)
        if _head(path, 5) == "PGDMP":
            load = ["pg_restore", "-U", "postgres", "--no-owner", "--no-privileges", "-d", "src"]
        else:
            # Roles and extensions of the old server do not exist here; data still loads.
            load = ["psql", "-U", "postgres", "-q", "-d", "src", "-f"]
        ok, out = await run(["docker", "exec", name, *load, f"/dump/{path.name}"], timeout=3600)
        dsn = {"host": "127.0.0.1", "port": port, "user": "postgres", "password": "pgmigrator", "database": "src"}
        source = await asyncio.to_thread(open_postgres, dsn)
        if not source.tables and not ok:
            source.close()
            raise RuntimeError(f"The dump could not be loaded: {out[-400:]}")
        if not source.tables:  # pg_dumpall / dump with \connect: data went to its own database
            source.close()
            source = await asyncio.to_thread(open_postgres, {**dsn, "database": "postgres"})
        source.container = name
        source.engine, source.dsn = "postgresql", dsn
        return source
    except BaseException:
        await run(["docker", "rm", "-f", name], timeout=60)
        raise


async def close_source(migrator: Any, source: SourceDb | None) -> None:
    """Close and remove whatever ``open_source`` created."""
    if source is None:
        return
    source.close()
    if source.container:
        await migrator._run_cmd(["docker", "rm", "-f", "-v", source.container], timeout=60)
    if source.staging:
        import pymysql

        _engine, dsn = source.staging
        conn = pymysql.connect(
            host=dsn["host"], port=int(dsn["port"]), user=dsn["user"], password=dsn.get("password") or "",
        )
        try:
            with conn.cursor() as cur:
                if _SAFE_NAME.match(dsn["database"]) and dsn["database"].startswith("pgmig_"):
                    cur.execute(f"DROP DATABASE IF EXISTS `{dsn['database']}`")
        finally:
            conn.close()
