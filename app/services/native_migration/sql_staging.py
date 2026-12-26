"""Load .sql dump files into a live database for universal copy."""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path

from app.config import PASARGUARD_DIR
from app.services.pasarguard_ops import resolve_db_service, docker_compose_up, _compose_text

# One of these has rows in every panel's database (Hiddify's is called "user").
PANEL_TABLES = ("users", "admins", "hosts", "inbounds", "nodes", "groups", "user")


def _filter_timescaledb_extension_sql(sql: str) -> str:
    """Strip CREATE/DROP EXTENSION timescaledb and clear extension catalog seeds.

    Staging creates the extension before import; dumps still COPY metadata rows
    like install_timestamp. Reuse the shared Timescale→Timescale filter so
    metadata_pkey collisions cannot abort staging the way panel restore used to.
    """
    from app.services.pg_restore import filter_timescaledb_extension_sql

    return filter_timescaledb_extension_sql(sql, strip_all=False)


def _compose_has_service(name: str) -> bool:
    text = _compose_text()
    return bool(name and re.search(rf"^\s*{re.escape(name)}\s*:", text, re.MULTILINE))


def _safe_mysql_ident(name: str) -> str:
    """Validate a MySQL identifier (alphanumeric + underscore only)."""
    safe = "".join(c for c in (name or "") if c.isalnum() or c == "_")
    if safe != name or not safe:
        raise RuntimeError(f"Invalid MySQL database name: {name}")
    return safe


def mysql_shell_e_arg(sql: str) -> str:
    """Embed SQL in a shell -e argument safely.

    Must use single quotes: double-quoted shell strings expand backticks as
    command substitution, turning ``CREATE DATABASE `pgmig_abc`;`` into
    ``CREATE DATABASE ;`` and breaking ephemeral/compose MySQL staging.
    """
    if "'" in sql:
        raise RuntimeError("MySQL -e SQL must not contain single quotes")
    return f"'{sql}'"


def mysql_create_db_sql(db: str, *, drop_first: bool = False) -> str:
    """Build CREATE DATABASE SQL with backticks (safe when not shell-double-quoted)."""
    safe = _safe_mysql_ident(db)
    if drop_first:
        return f"DROP DATABASE IF EXISTS `{safe}`; CREATE DATABASE `{safe}`;"
    return f"CREATE DATABASE `{safe}`;"


_MYSQL_USE_DB_RE = re.compile(
    r"(?im)^\s*USE\s+[`'\"]?[A-Za-z0-9_]+[`'\"]?\s*;\s*$"
)
_MYSQL_CREATE_DB_RE = re.compile(
    r"(?im)^\s*CREATE\s+DATABASE\b.*?;\s*$"
)
_MYSQL_DROP_DB_RE = re.compile(
    r"(?im)^\s*DROP\s+DATABASE\b.*?;\s*$"
)


_FK_CONSTRAINT_RE = re.compile(
    r"(CONSTRAINT\s+)`([^`]+)`(\s+FOREIGN\s+KEY\b)", re.IGNORECASE,
)


def _make_fk_name_uniquifier():
    """Return ``fn(line) -> (line, n_renamed)`` that de-duplicates FK names.

    MariaDB scopes FK constraint names per table (many tables may each have
    ``CONSTRAINT `1` FOREIGN KEY``), but MySQL 8 requires them to be unique per
    schema and aborts with ERROR 1826. Rename repeats so the dump imports on both.
    """
    seen: set[str] = set()

    def fix(line: str) -> tuple[str, int]:
        if "FOREIGN" not in line.upper() or "CONSTRAINT" not in line.upper():
            return line, 0
        renamed = 0

        def _sub(m: "re.Match[str]") -> str:
            nonlocal renamed
            name = m.group(2)
            key = name.lower()
            if key in seen:
                n = 2
                while f"{name}_{n}".lower() in seen:
                    n += 1
                name = f"{name}_{n}"
                key = name.lower()
                renamed += 1
            seen.add(key)
            return f"{m.group(1)}`{name}`{m.group(3)}"

        return _FK_CONSTRAINT_RE.sub(_sub, line), renamed

    return fix


def prepare_mysql_dump_for_staging(sql_text: str, staging_db: str) -> tuple[str, int]:
    """Keep dump objects inside staging_db.

    PasarGuard / mysqldump / mariadb-dump backups often include::

        CREATE DATABASE … `pasarguard`;
        USE `pasarguard`;

    Importing that into ``pgmig_*`` still switches context, so tables land in
    ``pasarguard`` while Phase1 reads ``pgmig_*`` → 0 rows and aborted convert.
    Strip CREATE/DROP/USE database redirects; the client already selects staging_db.
    Also neutralize mysqldump GTID/SQL_LOG_BIN preamble.

    Returns (rewritten_sql, number_of_stripped_lines).
    """
    from app.services.env_migration import sanitize_mysql_dump_line_for_import

    _safe_mysql_ident(staging_db)  # validate only
    out: list[str] = []
    stripped = 0
    fix_fk = _make_fk_name_uniquifier()
    for line in sql_text.splitlines(keepends=True):
        body = line.strip()
        if not body or body.startswith("--") or body.startswith("#"):
            out.append(line)
            continue
        if (
            _MYSQL_USE_DB_RE.match(body)
            or _MYSQL_CREATE_DB_RE.match(body)
            or _MYSQL_DROP_DB_RE.match(body)
        ):
            stripped += 1
            continue
        new_line, did = sanitize_mysql_dump_line_for_import(line)
        if did:
            stripped += 1
        new_line, n_fk = fix_fk(new_line)
        stripped += n_fk
        out.append(new_line)
    return "".join(out), stripped


def write_mysql_dump_for_staging(dump_path: Path, staging_db: str) -> tuple[Path, int]:
    """Write a staging-safe dump next to the original; return (path, stripped_count).

    Streams line-by-line — large Marzban dumps (hundreds of MB) must not be
    loaded entirely into memory via ``read_text()``.
    Also neutralizes mysqldump GTID/SQL_LOG_BIN preamble for MariaDB imports.
    """
    from app.services.env_migration import (
        _DUMP_CREATE_DB_RE,
        _DUMP_DROP_DB_RE,
        _dump_use_db,
        pick_marzban_db_from_mysql_dump,
        sanitize_mysql_dump_line_for_import,
    )

    dump_path = Path(dump_path)
    _safe_mysql_ident(staging_db)  # validate only
    if not dump_path.exists():
        raise RuntimeError(f"MySQL dump not found: {dump_path}")

    # Multi-database dumps (--all-databases): keep only the panel's section so
    # mysql/sys/other apps do not leak into staging (or win over panel tables).
    keep_db, _all_dbs = pick_marzban_db_from_mysql_dump(dump_path)
    current: str | None = None

    out = dump_path.with_suffix(dump_path.suffix + f".stage-{staging_db}")
    stripped = 0
    fix_fk = _make_fk_name_uniquifier()
    with dump_path.open("r", encoding="utf-8", errors="ignore") as fin, out.open(
        "w", encoding="utf-8", newline=""
    ) as fout:
        for line in fin:
            body = line.strip()
            if not body or body.startswith("--") or body.startswith("#"):
                fout.write(line)
                continue
            head = line[:512]
            use_db = _dump_use_db(head)
            if use_db is not None:
                current = use_db
                stripped += 1
                continue
            if (
                _MYSQL_USE_DB_RE.match(body)
                or _MYSQL_CREATE_DB_RE.match(body)
                or _MYSQL_DROP_DB_RE.match(body)
                or _DUMP_CREATE_DB_RE.match(head)
                or _DUMP_DROP_DB_RE.match(head)
            ):
                stripped += 1
                continue
            if keep_db is not None and current is not None and current != keep_db:
                stripped += 1
                continue
            new_line, did = sanitize_mysql_dump_line_for_import(line)
            if did:
                stripped += 1
            new_line, n_fk = fix_fk(new_line)
            stripped += n_fk
            fout.write(new_line)

    if stripped == 0:
        # No redirects stripped — reuse original and drop the identical copy.
        try:
            out.unlink()
        except OSError:
            pass
        return dump_path, 0
    return out, stripped


async def _await_proc_with_heartbeat(
    migrator,
    proc: asyncio.subprocess.Process,
    *,
    label: str,
    size_mb: float | None = None,
) -> bytes:
    """Wait for a long dump import without going silent on large Marzban dumps."""
    import time

    assert proc.stdout is not None
    chunks: list[bytes] = []

    async def _drain() -> None:
        assert proc.stdout is not None
        while True:
            block = await proc.stdout.read(65_536)
            if not block:
                break
            chunks.append(block)

    drain_task = asyncio.create_task(_drain())
    started = time.monotonic()
    while True:
        try:
            await asyncio.wait_for(asyncio.shield(drain_task), timeout=20)
            break
        except (TimeoutError, asyncio.TimeoutError):
            elapsed = int(time.monotonic() - started)
            size_bit = f", {size_mb:.0f} MB" if size_mb else ""
            migrator.job.log(f"Still {label}{size_bit}... ({elapsed}s elapsed)")
            try:
                migrator.job.set_progress(
                    max(getattr(migrator.job, "progress", 0) or 0, 50),
                    f"{label} ({elapsed}s)...",
                )
            except Exception:
                pass
    await proc.wait()
    if not drain_task.done():
        await drain_task
    return b"".join(chunks)


async def _import_via_compose_service(
    migrator, dump_path: Path, source_db: str, service: str, conn: dict, staging_db: str,
) -> None:
    user = conn.get("user") or (
        "postgres" if source_db in ("postgresql", "timescaledb") else "root"
    )
    pwd = conn.get("password") or ""
    cwd = str(PASARGUARD_DIR)

    if source_db in ("mysql", "mariadb"):
        from app.services.pasarguard_ops import mysql_client_bins

        safe_db = _safe_mysql_ident(staging_db)
        size_mb = dump_path.stat().st_size / (1024 * 1024) if dump_path.exists() else 0.0
        migrator.job.log(
            f"Preparing MySQL dump for staging `{safe_db}` ({size_mb:.1f} MB, streaming)..."
        )
        import_path, stripped = write_mysql_dump_for_staging(dump_path, safe_db)
        if stripped:
            migrator.job.log(
                f"Rewrote MySQL dump for staging DB {safe_db} "
                f"(adjusted {stripped} lines: USE/CREATE/DROP DATABASE redirects, duplicate FK names)"
            )
        create_sql = mysql_create_db_sql(staging_db, drop_first=True)
        created = False
        last_out = ""
        try:
            for bin_name in mysql_client_bins(source_db, service):
                proc = await asyncio.create_subprocess_exec(
                    "docker", "compose", "exec", "-T",
                    "-e", f"MYSQL_PWD={pwd}",
                    service, bin_name, "-u", user, "-e", create_sql,
                    cwd=cwd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                out_b, _ = await proc.communicate()
                last_out = (out_b or b"").decode("utf-8", errors="replace")
                if proc.returncode == 0:
                    created = True
                    break
            if not created:
                raise RuntimeError(
                    f"SQL staging failed (db={staging_db}): {last_out[-400:]}"
                )

            migrator.job.log(
                f"Importing dump into staging `{safe_db}` "
                f"({size_mb:.1f} MB — large dumps can take a long time)..."
            )
            imported = False
            for bin_name in mysql_client_bins(source_db, service):
                with open(import_path, "rb") as fh:
                    proc = await asyncio.create_subprocess_exec(
                        "docker", "compose", "exec", "-T",
                        "-e", f"MYSQL_PWD={pwd}",
                        service, bin_name, "-u", user, safe_db,
                        cwd=cwd,
                        stdin=fh,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    out_b = await _await_proc_with_heartbeat(
                        migrator,
                        proc,
                        label=f"importing Marzban dump into staging `{safe_db}`",
                        size_mb=size_mb,
                    )
                last_out = (out_b or b"").decode("utf-8", errors="replace")
                if proc.returncode == 0:
                    imported = True
                    break
            if not imported:
                raise RuntimeError(
                    f"SQL staging failed (db={staging_db}): {last_out[-400:]}"
                )
            # Refuse hollow compose staging (USE divert / empty dump).
            critical = PANEL_TABLES
            found: dict[str, int] = {}
            for table in critical:
                safe_t = "".join(c for c in table if c.isalnum() or c == "_")
                for bin_name in mysql_client_bins(source_db, service):
                    proc = await asyncio.create_subprocess_exec(
                        "docker", "compose", "exec", "-T",
                        "-e", f"MYSQL_PWD={pwd}",
                        service, bin_name, "-N", "-u", user, safe_db,
                        "-e", f"SELECT COUNT(*) FROM `{safe_t}`;",
                        cwd=cwd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    out_b, _ = await proc.communicate()
                    out = (out_b or b"").decode("utf-8", errors="ignore")
                    if proc.returncode == 0:
                        for line in out.splitlines():
                            if line.strip().isdigit():
                                n = int(line.strip())
                                if n > 0:
                                    found[table] = n
                                break
                        break
            if not found:
                raise RuntimeError(
                    f"Compose staging DB `{safe_db}` has 0 rows in "
                    f"users/admins/hosts/inbounds/nodes/groups after dump import — "
                    f"dump may be empty or USE/CREATE DATABASE redirected data."
                )
            migrator.job.log(
                "Compose staging has data: "
                + ", ".join(f"{k}={v}" for k, v in found.items())
            )
        finally:
            if import_path != dump_path and import_path.exists():
                try:
                    import_path.unlink()
                except OSError:
                    pass
        return

    # PostgreSQL / TimescaleDB via compose
    # CREATE DATABASE cannot share a transaction with DROP — run separately.
    # App role (pasarguard) often lacks CREATEDB — try postgres / superuser too.
    users_to_try = []
    for u in (user, "postgres", "pasarguard"):
        if u and u not in users_to_try:
            users_to_try.append(u)
    created = False
    last_err = ""
    for u in users_to_try:
        for sql in (
            f'DROP DATABASE IF EXISTS "{staging_db}";',
            f'CREATE DATABASE "{staging_db}";',
        ):
            proc = await asyncio.create_subprocess_exec(
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={pwd}",
                service, "psql", "-U", u, "-d", "postgres",
                "-v", "ON_ERROR_STOP=1", "-c", sql,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out_b, _ = await proc.communicate()
            out = (out_b or b"").decode("utf-8", errors="replace")
            if proc.returncode != 0 and "DROP DATABASE" in sql:
                continue
            if proc.returncode != 0 and "CREATE DATABASE" in sql:
                last_err = out
                break
            if "CREATE DATABASE" in sql and proc.returncode == 0:
                created = True
                user = u  # use the user that could create DB for import too
        if created:
            break
    if not created:
        raise RuntimeError(
            f"SQL staging failed creating db={staging_db}: {last_err[-400:]}"
        )

    head = ""
    try:
        with open(dump_path, "r", encoding="utf-8", errors="ignore") as fh:
            head = fh.read(80_000)
    except Exception:
        pass
    use_ts = source_db == "timescaledb" or "timescaledb" in head.lower()
    import_path: Path | None = dump_path
    if use_ts:
        from app.services.pg_restore import (
            TIMESCALEDB_CATALOG_SEED_CLEAR_SQL,
            assert_disk_for_dump_work,
            iter_filtered_timescaledb_sql_lines,
        )

        for sql in (
            "CREATE EXTENSION IF NOT EXISTS timescaledb;",
            "SELECT timescaledb_pre_restore();",
            TIMESCALEDB_CATALOG_SEED_CLEAR_SQL,
        ):
            p = await asyncio.create_subprocess_exec(
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={pwd}",
                service, "psql", "-U", user, "-d", staging_db, "-c", sql,
                cwd=cwd,
            )
            await p.wait()
        # Stream filtered SQL into psql — avoid writing a second multi-GB twin.

        assert_disk_for_dump_work(dump_path, twin=False, label="Timescale staging import")
        proc = await asyncio.create_subprocess_exec(
            "docker", "compose", "exec", "-T",
            "-e", f"PGPASSWORD={pwd}",
            service,
            "psql", "-U", user, "-d", staging_db, "-v", "ON_ERROR_STOP=0",
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None
        try:
            for chunk in iter_filtered_timescaledb_sql_lines(dump_path, strip_all=False):
                proc.stdin.write(chunk.encode("utf-8", errors="ignore"))
                await proc.stdin.drain()
            proc.stdin.close()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            raise
        await proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"SQL staging failed (db={staging_db})")
        import_path = None  # already imported via stream
    else:
        import_path = dump_path

    if import_path is not None:
        from app.services.pg_restore import assert_disk_for_dump_work

        assert_disk_for_dump_work(Path(import_path), twin=False, label="SQL staging import")
        # Prefer stdin so host paths outside compose mounts still work
        with open(import_path, "rb") as fh:
            proc = await asyncio.create_subprocess_exec(
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={pwd}",
                service,
                "psql", "-U", user, "-d", staging_db, "-v", "ON_ERROR_STOP=0",
                cwd=cwd,
                stdin=fh,
            )
            await proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"SQL staging failed (db={staging_db})")

    # ON_ERROR_STOP=0 can exit 0 with an empty/broken import — verify tables landed.
    verify = await asyncio.create_subprocess_exec(
        "docker", "compose", "exec", "-T",
        "-e", f"PGPASSWORD={pwd}",
        service, "psql", "-U", user, "-d", staging_db, "-tAc",
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE';",
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    vout_b, _ = await verify.communicate()
    vout = (vout_b or b"").decode("utf-8", errors="ignore")
    table_count = 0
    for line in vout.splitlines():
        if line.strip().isdigit():
            table_count = int(line.strip())
            break
    if table_count < 1:
        raise RuntimeError(
            f"Compose staging DB {staging_db} has no tables after dump import — "
            "backup dump may be empty or incompatible."
        )

    if use_ts:
        p = await asyncio.create_subprocess_exec(
            "docker", "compose", "exec", "-T",
            "-e", f"PGPASSWORD={pwd}",
            service, "psql", "-U", user, "-d", staging_db, "-c",
            "SELECT timescaledb_post_restore();",
            cwd=cwd,
        )
        await p.wait()


def _ephemeral_mysql_runtime(source_db: str) -> tuple[str, str, str]:
    """Pick image + client binaries that can load the source dump.

    MariaDB 11 dumps use collations (e.g. utf8mb4_uca1400_ai_ci) that MySQL 8
    rejects — staging must use mariadb:11 for mariadb sources.
    """
    if (source_db or "").lower() == "mariadb":
        return "mariadb:11", "mariadb", "mariadb-admin"
    return "mysql:8", "mysql", "mysqladmin"


async def _mysql_ephemeral(
    container: str,
    pwd: str,
    *,
    sql: str | None = None,
    database: str | None = None,
    stdin_path: Path | None = None,
    client: str = "mysql",
) -> tuple[int, str]:
    """Run mysql/mariadb via docker exec argv (never through a shell).

    Shell -e with double-quoted ``CREATE DATABASE `name`;`` expands backticks
    via command substitution and yields ``CREATE DATABASE ;``.
    """
    base = [
        "docker", "exec",
        *(["-i"] if stdin_path is not None else []),
        container,
        client, "-h", "127.0.0.1", "-u", "root", f"-p{pwd}",
    ]
    if database:
        base.append(database)
    if stdin_path is not None:
        with open(stdin_path, "rb") as fh:
            proc = await asyncio.create_subprocess_exec(
                *base,
                stdin=fh,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out_b, _ = await proc.communicate()
            return proc.returncode or 0, (out_b or b"").decode("utf-8", errors="replace")
    proc = await asyncio.create_subprocess_exec(
        *base, "-e", sql or "SELECT 1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out_b, _ = await proc.communicate()
    return proc.returncode or 0, (out_b or b"").decode("utf-8", errors="replace")


async def _wait_ephemeral_mysql_ready(
    container: str,
    pwd: str,
    attempts: int = 90,
    *,
    client: str = "mysql",
    admin_client: str = "mysqladmin",
) -> None:
    """Wait until MySQL/MariaDB accepts queries (not just admin ping during init)."""
    last = ""
    streak = 0
    need_streak = 3  # ~6s of continuous readiness at 2s interval
    for _ in range(attempts):
        if not await _container_running(container):
            logs = await _container_logs_tail(container)
            raise RuntimeError(
                f"Ephemeral MySQL container {container} exited early:\n{logs[-1000:]}"
            )
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", container,
            admin_client, "ping", "-h", "127.0.0.1", "-uroot", f"-p{pwd}", "--silent",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_b, _ = await proc.communicate()
        if proc.returncode == 0:
            rc, out = await _mysql_ephemeral(
                container, pwd, sql="SELECT 1;", client=client,
            )
            if rc == 0:
                streak += 1
                if streak >= need_streak:
                    return
            else:
                streak = 0
                last = out or (out_b or b"").decode("utf-8", errors="replace")
        else:
            streak = 0
            last = (out_b or b"").decode("utf-8", errors="replace")
        await asyncio.sleep(2)
    logs = await _container_logs_tail(container)
    raise RuntimeError(
        f"Ephemeral MySQL container {container} did not become ready: {last[-400:]}\n"
        f"--- docker logs ---\n{logs[-800:]}"
    )


async def _count_mysql_table_rows(
    container: str, pwd: str, database: str, table: str, *, client: str = "mysql",
) -> int:
    """Return COUNT(*) for table, or -1 if missing/error."""
    safe_t = "".join(c for c in table if c.isalnum() or c == "_")
    if safe_t != table or not safe_t:
        return -1
    rc, out = await _mysql_ephemeral(
        container, pwd, database=database,
        sql=f"SELECT COUNT(*) FROM `{safe_t}`;",
        client=client,
    )
    if rc != 0:
        return -1
    for line in (out or "").splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
        # mariadb may print warnings before the number
        parts = line.split()
        if parts and parts[-1].isdigit() and "Warning" not in line:
            return int(parts[-1])
    return -1


async def _verify_mysql_staging_has_data(
    migrator, container: str, pwd: str, database: str, *, client: str = "mysql",
) -> None:
    """Fail early if dump landed outside staging_db (classic USE redirect)."""
    critical = PANEL_TABLES
    found: dict[str, int] = {}
    for t in critical:
        n = await _count_mysql_table_rows(container, pwd, database, t, client=client)
        if n > 0:
            found[t] = n
    if found:
        migrator.job.log(
            "Ephemeral staging has data: "
            + ", ".join(f"{k}={v}" for k, v in found.items())
        )
        return

    # Diagnose: did USE divert into another schema?
    rc, out = await _mysql_ephemeral(
        container, pwd, client=client,
        sql=(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema NOT IN "
            "('information_schema','mysql','performance_schema','sys') "
            "AND table_name IN ('users','admins') "
            "ORDER BY table_schema, table_name;"
        ),
    )
    hint = (out or "").strip()[-400:]
    raise RuntimeError(
        f"Ephemeral staging DB `{database}` has 0 rows in "
        f"users/admins/hosts/inbounds/nodes/groups after dump import. "
        f"The SQL dump likely contains USE/CREATE DATABASE that redirected "
        f"data away from the staging database"
        + (f". Other schemas with panel tables:\n{hint}" if hint else ".")
    )


async def _import_via_ephemeral_mysql(
    migrator,
    dump_path: Path,
    conn: dict,
    staging_db: str,
    container: str,
    source_db: str = "mysql",
) -> dict:
    pwd = "pgmigrator"
    user = "root"
    port = _pick_free_host_port(33060)
    safe_db = _safe_mysql_ident(staging_db)
    image, client, admin_client = _ephemeral_mysql_runtime(source_db)

    await migrator._run_cmd(["docker", "rm", "-f", container], timeout=30)
    migrator.job.log(
        f"Staging {source_db} dump into ephemeral container ({image}, host port {port})..."
    )
    ok, out = await migrator._run_cmd([
        "docker", "run", "-d", "--name", container,
        "-e", f"MYSQL_ROOT_PASSWORD={pwd}",
        "-p", f"127.0.0.1:{port}:3306",
        image,
    ], timeout=180)
    if not ok:
        raise RuntimeError(f"Failed to start ephemeral MySQL/MariaDB ({image}): {out[-500:]}")

    import_path: Path | None = None
    try:
        migrator.job.log(f"Waiting for ephemeral {image} to finish init...")
        await _wait_ephemeral_mysql_ready(
            container, pwd, client=client, admin_client=admin_client,
        )

        create_sql = mysql_create_db_sql(safe_db)
        rc, create_out = await _mysql_ephemeral(
            container, pwd, sql=create_sql, client=client,
        )
        if rc != 0:
            raise RuntimeError(
                f"Failed to create ephemeral MySQL database {safe_db}: {create_out[-500:]}"
            )

        import_path, stripped = write_mysql_dump_for_staging(dump_path, safe_db)
        if stripped:
            migrator.job.log(
                f"Rewrote dump for staging DB {safe_db} "
                f"(adjusted {stripped} lines: USE/CREATE/DROP DATABASE redirects, duplicate FK names)"
            )

        rc, import_out = await _mysql_ephemeral(
            container, pwd, database=safe_db, stdin_path=import_path, client=client,
        )
        if rc != 0:
            raise RuntimeError(
                f"Failed to import {source_db} dump into ephemeral {image}: {import_out[-500:]}"
            )

        await _verify_mysql_staging_has_data(
            migrator, container, pwd, safe_db, client=client,
        )
    except Exception as e:
        migrator.job.log(f"Ephemeral MySQL staging failed — cleaning up ({e})")
        try:
            logs = await _container_logs_tail(container)
            if logs.strip():
                migrator.job.log(f"Ephemeral MySQL logs:\n{logs[-1200:]}")
        except Exception:
            pass
        await migrator._run_cmd(["docker", "rm", "-f", container], timeout=30)
        raise
    finally:
        if import_path is not None and import_path != dump_path and import_path.exists():
            try:
                import_path.unlink()
            except OSError:
                pass

    return {
        "host": "127.0.0.1",
        "port": port,
        "database": safe_db,
        "user": user,
        "password": pwd,
        "_ephemeral_container": container,
        "_ephemeral_image": image,
    }


_PG_TRANSIENT = (
    "shutting down",
    "starting up",
    "connection refused",
    "could not connect",
    "server closed the connection",
    "the database system is",
    "connection reset",
    "too many connections",
)


def _is_transient_pg_error(text: str) -> bool:
    low = (text or "").lower()
    return any(t in low for t in _PG_TRANSIENT)


async def _container_running(name: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "docker", "inspect", "-f", "{{.State.Running}}", name,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out_b, _ = await proc.communicate()
    return (out_b or b"").decode().strip().lower() == "true"


async def _container_logs_tail(name: str, n: int = 60) -> str:
    proc = await asyncio.create_subprocess_exec(
        "docker", "logs", "--tail", str(n), name,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out_b, _ = await proc.communicate()
    return (out_b or b"").decode("utf-8", errors="replace")


def _pick_free_host_port(preferred: int = 54330) -> str:
    """Bind an ephemeral host port so parallel/leftover mappings don't collide."""
    import socket

    for candidate in (preferred, preferred + 1, preferred + 2, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("127.0.0.1", candidate))
                return str(s.getsockname()[1])
        except OSError:
            continue
    return str(preferred)


async def _psql_ephemeral(
    container: str,
    pwd: str,
    db: str,
    sql: str | None = None,
    *,
    stdin_path: Path | None = None,
    on_error_stop: bool = True,
) -> tuple[int, str]:
    stop_flag = "ON_ERROR_STOP=1" if on_error_stop else "ON_ERROR_STOP=0"
    # Force TCP inside the container so we don't race unix-socket reopen during init restart
    base = [
        "docker", "exec",
        "-e", f"PGPASSWORD={pwd}",
        container,
        "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", db, "-v", stop_flag,
    ]
    if stdin_path is not None:
        with open(stdin_path, "rb") as fh:
            proc = await asyncio.create_subprocess_exec(
                "docker", "exec", "-i",
                "-e", f"PGPASSWORD={pwd}",
                container,
                "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", db, "-v", stop_flag,
                stdin=fh,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out_b, _ = await proc.communicate()
            return proc.returncode or 0, (out_b or b"").decode("utf-8", errors="replace")
    # One statement per -c — CREATE/DROP DATABASE cannot share a transaction
    proc = await asyncio.create_subprocess_exec(
        *base, "-c", sql or "SELECT 1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out_b, _ = await proc.communicate()
    return proc.returncode or 0, (out_b or b"").decode("utf-8", errors="replace")


async def _wait_ephemeral_pg_ready(container: str, pwd: str, attempts: int = 90) -> None:
    """
    Wait until Postgres is *stably* ready.

    Official Postgres/Timescale images start a temporary postmaster for initdb,
    shut it down, then start the real server. A single pg_isready/SELECT 1 success
    during that window causes CREATE DATABASE to fail with "shutting down".
    Require several consecutive successes spanning multiple seconds.
    """
    last = ""
    streak = 0
    need_streak = 5  # ~10s of continuous readiness at 2s interval
    for i in range(attempts):
        if not await _container_running(container):
            logs = await _container_logs_tail(container)
            raise RuntimeError(
                f"Ephemeral PostgreSQL container {container} exited early:\n{logs[-1000:]}"
            )
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "-e", f"PGPASSWORD={pwd}", container,
            "pg_isready", "-h", "127.0.0.1", "-U", "postgres",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_b, _ = await proc.communicate()
        if proc.returncode == 0:
            rc, out = await _psql_ephemeral(container, pwd, "postgres", "SELECT 1;")
            if rc == 0 and not _is_transient_pg_error(out):
                streak += 1
                if streak >= need_streak:
                    return
            else:
                streak = 0
                last = out or (out_b or b"").decode("utf-8", errors="replace")
        else:
            streak = 0
            last = (out_b or b"").decode("utf-8", errors="replace")
        await asyncio.sleep(2)
    logs = await _container_logs_tail(container)
    raise RuntimeError(
        f"Ephemeral PostgreSQL container {container} did not become ready: {last[-400:]}\n"
        f"--- docker logs ---\n{logs[-800:]}"
    )


async def _psql_ephemeral_retry(
    container: str,
    pwd: str,
    db: str,
    sql: str,
    *,
    attempts: int = 20,
    on_error_stop: bool = True,
    allow_missing_drop: bool = False,
) -> str:
    """Run one SQL statement with retries across Postgres init restarts."""
    last = ""
    for i in range(attempts):
        if not await _container_running(container):
            raise RuntimeError(
                f"Container {container} stopped during SQL:\n"
                f"{(await _container_logs_tail(container))[-800:]}"
            )
        rc, out = await _psql_ephemeral(
            container, pwd, db, sql, on_error_stop=on_error_stop,
        )
        last = out
        if rc == 0:
            return out
        if allow_missing_drop and "does not exist" in (out or "").lower():
            return out
        if _is_transient_pg_error(out):
            await asyncio.sleep(2 if i < 8 else 3)
            continue
        raise RuntimeError(f"psql failed: {sql[:120]} → {out[-500:]}")
    raise RuntimeError(
        f"psql still failing after retries ({sql[:80]}): {last[-500:]}"
    )


async def _create_pg_staging_db(container: str, pwd: str, staging_db: str) -> None:
    """CREATE DATABASE must be its own psql -c (cannot share a transaction with DROP)."""
    safe = "".join(c for c in staging_db if c.isalnum() or c == "_")
    if safe != staging_db or not safe:
        raise RuntimeError(f"Invalid staging database name: {staging_db}")
    await _psql_ephemeral_retry(
        container, pwd, "postgres",
        f'DROP DATABASE IF EXISTS "{safe}";',
        allow_missing_drop=True,
    )
    await _psql_ephemeral_retry(
        container, pwd, "postgres",
        f'CREATE DATABASE "{safe}";',
    )
    # Prove the new DB accepts connections (catches post-create restart races)
    await _psql_ephemeral_retry(container, pwd, safe, "SELECT 1;")


def _ts_pin_pg_majors(dump_path: Path) -> list[str]:
    """PG majors to try for a pinned Timescale image: the dump's own major first.

    Timescale < 2.17 publishes no ``-pg17`` tag, so pinning only on pg17 always
    fell through to ``latest``.
    """
    majors: list[str] = []
    try:
        with open(dump_path, encoding="utf-8", errors="ignore") as fh:
            head = fh.read(4096)
        m = re.search(r"Dumped from database version (\d+)", head)
        if m and m.group(1) in ("14", "15", "16", "17"):
            majors.append(m.group(1))
    except OSError:
        pass
    for major in ("17", "16"):
        if major not in majors:
            majors.append(major)
    return majors


async def _import_via_ephemeral_postgres(
    migrator,
    dump_path: Path,
    source_db: str,
    conn: dict,
    staging_db: str,
    container: str,
    *,
    ts_pin: str | None = None,
    pg_major: str = "17",
    tolerate_post_restore: bool = False,
) -> dict:
    """Stage PG/Timescale dump when the source engine is not in live compose (e.g. MySQL target).

    ``ts_pin``: pin the throwaway image to the dump's Timescale version. The default
    ``latest`` tag moves on, and ``timescaledb_post_restore()`` refuses a dump whose
    catalog version differs from the image ("catalog version mismatch").
    ``pg_major``: Postgres major of the pinned image (older Timescale has no -pg17 tag).
    ``tolerate_post_restore``: the staging DB is read-only scratch space, so a failed
    post_restore only costs hypertable planner features — row data stays readable.
    """
    # Always use a dedicated password for the throwaway container — never the live MySQL secret.
    pwd = "pgmigrator"
    port = _pick_free_host_port(54330)
    use_ts = source_db == "timescaledb"
    if not use_ts:
        try:
            head = dump_path.read_text(encoding="utf-8", errors="ignore")[:80_000]
            use_ts = "timescaledb" in head.lower()
        except Exception:
            use_ts = False

    if use_ts:
        image = (
            f"timescale/timescaledb:{ts_pin}-pg{pg_major}" if ts_pin
            else "timescale/timescaledb:latest-pg17"
        )
    else:
        image = "postgres:17"
    migrator.job.log(
        f"Staging {source_db} SQL dump into ephemeral container ({image}, host port {port})..."
    )
    # Clean leftover name from a previous crash
    await migrator._run_cmd(["docker", "rm", "-f", container], timeout=30)
    # No --rm until we finish: keeps logs if init crashes; we remove explicitly in finally paths
    ok, out = await migrator._run_cmd([
        "docker", "run", "-d", "--name", container,
        "-e", f"POSTGRES_PASSWORD={pwd}",
        "-e", "POSTGRES_USER=postgres",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
        "-p", f"127.0.0.1:{port}:5432",
        image,
    ], timeout=300)
    if not ok:
        raise RuntimeError(f"Failed to start ephemeral PostgreSQL: {out[-500:]}")

    try:
        migrator.job.log("Waiting for ephemeral Postgres to finish init (stable ready)...")
        await _wait_ephemeral_pg_ready(container, pwd)
        await _create_pg_staging_db(container, pwd, staging_db)
        migrator.job.log(f"Ephemeral staging DB ready: {staging_db}")

        import_path = dump_path
        filtered: Path | None = None
        if use_ts:
            from app.services.pg_restore import TIMESCALEDB_CATALOG_SEED_CLEAR_SQL

            await _psql_ephemeral_retry(
                container, pwd, staging_db,
                "CREATE EXTENSION IF NOT EXISTS timescaledb;",
            )
            await _psql_ephemeral_retry(
                container, pwd, staging_db,
                "SELECT timescaledb_pre_restore();",
                on_error_stop=False,
            )
            await _psql_ephemeral_retry(
                container, pwd, staging_db,
                TIMESCALEDB_CATALOG_SEED_CLEAR_SQL,
                on_error_stop=False,
            )
            filtered = dump_path.with_suffix(dump_path.suffix + ".ephemeral-filtered")
            # Stream filter — never load multi-GB dumps into RAM.
            from app.services.pg_restore import filter_timescaledb_extension_sql_file

            filter_timescaledb_extension_sql_file(dump_path, filtered, strip_all=False)
            import_path = filtered

        # Dump restore: tolerate non-fatal object errors (roles/tablespaces)
        last_import_err = ""
        imported = False
        for attempt in range(5):
            rc, out = await _psql_ephemeral(
                container, pwd, staging_db, stdin_path=import_path, on_error_stop=False,
            )
            last_import_err = out
            if rc == 0 or not _is_transient_pg_error(out):
                # rc!=0 with non-transient may still have loaded most objects — check tables below
                imported = True
                if rc != 0 and not _is_transient_pg_error(out):
                    migrator.job.log(
                        f"Dump import finished with warnings/errors (will verify tables): "
                        f"{out[-300:]}"
                    )
                break
            migrator.job.log(f"Transient import failure — retry {attempt + 1}/5")
            await asyncio.sleep(3)
        if filtered and filtered.exists():
            try:
                filtered.unlink()
            except OSError:
                pass
        if not imported:
            raise RuntimeError(
                "Failed to import PostgreSQL dump into ephemeral container:\n"
                f"{last_import_err[-800:]}"
            )

        # Confirm panel tables landed (detect empty/wrong dump early)
        table_count = 0
        for _ in range(10):
            rc, out = await _psql_ephemeral(
                container, pwd, staging_db,
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_type = 'BASE TABLE';",
            )
            if rc == 0:
                for line in (out or "").splitlines():
                    if line.strip().isdigit():
                        table_count = int(line.strip())
                        break
                if table_count >= 1:
                    break
            if _is_transient_pg_error(out):
                await asyncio.sleep(2)
                continue
            break
        if table_count < 1:
            raise RuntimeError(
                "Ephemeral staging DB has no tables after dump import — "
                f"backup dump may be empty or incompatible.\n{last_import_err[-500:]}"
            )
        migrator.job.log(f"Ephemeral dump import finished ({table_count} tables)")

        if use_ts:
            try:
                await _psql_ephemeral_retry(
                    container, pwd, staging_db,
                    "SELECT timescaledb_post_restore();",
                    on_error_stop=False,
                )
            except RuntimeError as post_exc:
                from app.services.pg_restore import parse_ts_post_restore_catalog_mismatch

                if not (tolerate_post_restore and parse_ts_post_restore_catalog_mismatch(str(post_exc))):
                    raise
                migrator.job.log(
                    "timescaledb_post_restore catalog mismatch in throwaway staging DB — "
                    f"continuing, rows stay readable ({str(post_exc)[-200:]})"
                )
    except Exception as e:
        migrator.job.log(f"Ephemeral staging failed — cleaning up ({e})")
        try:
            logs = await _container_logs_tail(container)
            if logs.strip():
                migrator.job.log(f"Ephemeral container logs:\n{logs[-1200:]}")
        except Exception:
            pass
        await migrator._run_cmd(["docker", "rm", "-f", container], timeout=30)
        if use_ts and not tolerate_post_restore:
            from app.services.pg_restore import (
                parse_timescale_wanted,
                parse_ts_post_restore_catalog_mismatch,
            )

            mismatch = parse_ts_post_restore_catalog_mismatch(str(e))
            if mismatch:
                # "seen" is the catalog version stored in the dump — match the image to it.
                pin = parse_timescale_wanted([mismatch[1]])
                if pin and pin != ts_pin and re.match(r"^\d+\.\d+(\.\d+)?$", pin):
                    for major in _ts_pin_pg_majors(dump_path):
                        migrator.job.log(
                            f"Timescale catalog mismatch (dump {mismatch[1]}, image {mismatch[0]}) — "
                            f"re-staging with timescale/timescaledb:{pin}-pg{major}"
                        )
                        try:
                            return await _import_via_ephemeral_postgres(
                                migrator, dump_path, source_db, conn, staging_db, container,
                                ts_pin=pin, pg_major=major,
                            )
                        except Exception as pin_exc:
                            migrator.job.log(
                                f"Pinned Timescale staging pg{major} failed ({str(pin_exc)[-300:]})"
                            )
                    migrator.job.log(
                        "Pinned Timescale staging failed — retrying on latest and tolerating post_restore"
                    )
                    return await _import_via_ephemeral_postgres(
                        migrator, dump_path, source_db, conn, staging_db, container,
                        tolerate_post_restore=True,
                    )
        raise

    return {
        "host": "127.0.0.1",
        "port": port,
        "database": staging_db,
        "user": "postgres",
        "password": pwd,
        "_ephemeral_container": container,
    }


def sniff_mysql_family_from_dump(path: Path, declared: str) -> str:
    """Return ``mariadb`` when the dump header/body shows it came from MariaDB.

    Marzban stacks usually run MariaDB while ``.env`` says ``mysql``; staging a
    MariaDB dump into ``mysql:8`` breaks on FK names, ``uca1400`` collations,
    ``/*M!...*/`` syntax, etc. ``mysql`` is returned for genuine MySQL dumps.
    """
    if (declared or "").lower() not in ("mysql", "mariadb"):
        return declared
    try:
        with Path(path).open("r", encoding="utf-8", errors="ignore") as fh:
            head = fh.read(200_000)
    except Exception:
        return declared
    low = head.lower()
    if (
        "mariadb dump" in low
        or "-mariadb" in low
        or "/*m!" in low
        or "uca1400" in low
        or "mariadb-dump" in low
    ):
        return "mariadb"
    if "mysql dump" in low and "mariadb" not in low:
        return "mysql"
    return declared


def _drop_live_staging(live: dict, log) -> None:
    """Remove a half-filled staging database from the installed server."""
    import pymysql

    try:
        with pymysql.connect(
            host=live["host"], port=int(live["port"]), user=live["user"], password=live["password"],
        ) as db, db.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{_safe_mysql_ident(live['database'])}`")
    except Exception as exc:
        log(f"Staging database {live['database']} was not removed: {exc}")


async def import_sql_dump_to_live_db(
    migrator,
    dump_path: str,
    source_db: str,
    conn: dict,
) -> dict:
    """Import .sql dump into a staging DB and return DSN for reading.

    Timescale dumps are NEVER staged into plain PostgreSQL (resolve_db_service
    may fall back to the postgresql compose service — that path always breaks).
    """
    path = Path(dump_path)
    if not path.exists():
        raise RuntimeError(f"SQL dump not found: {dump_path}")

    staging_db = f"pgmig_{uuid.uuid4().hex[:8]}"

    dump_is_timescale = source_db == "timescaledb"
    if source_db in ("postgresql", "timescaledb") and not dump_is_timescale:
        try:
            head = path.read_text(encoding="utf-8", errors="ignore")[:80_000]
            dump_is_timescale = "timescaledb" in head.lower()
        except Exception:
            pass

    # ── Timescale source dumps ──────────────────────────────────────────
    if dump_is_timescale or source_db == "timescaledb":
        # Only a real timescaledb compose service can accept this dump.
        if _compose_has_service("timescaledb"):
            migrator.job.log("Staging Timescale dump into compose service timescaledb...")
            await docker_compose_up(migrator, ["timescaledb"])
            await asyncio.sleep(5)
            await _import_via_compose_service(
                migrator, path, "timescaledb", "timescaledb", conn, staging_db,
            )
            from app.services.db_credentials import migration_port
            return {
                "host": conn.get("host") or "127.0.0.1",
                "port": migration_port(conn, "timescaledb"),
                "database": staging_db,
                "user": conn.get("user") or "postgres",
                "password": conn.get("password") or "",
            }
        # No Timescale in compose (e.g. target is mysql/postgresql/mariadb) → ephemeral
        container = f"pgmig-pg-{uuid.uuid4().hex[:6]}"
        return await _import_via_ephemeral_postgres(
            migrator, path, "timescaledb", conn, staging_db, container,
        )

    # ── MySQL / MariaDB source dumps ────────────────────────────────────
    if source_db in ("mysql", "mariadb"):
        sniffed = sniff_mysql_family_from_dump(path, source_db)
        if sniffed != source_db:
            migrator.job.log(
                f"Dump header says {sniffed}, declared {source_db} — staging with {sniffed}"
            )
            source_db = sniffed
        service = resolve_db_service(source_db)
        # Only stage into a matching engine family — never into the wrong service
        if service == source_db and _compose_has_service(service):
            from app.services.db_credentials import migration_port

            live = {
                "host": conn.get("host") or "127.0.0.1",
                "port": migration_port(conn, source_db),
                "database": staging_db,
                "user": conn.get("user") or "root",
                "password": conn.get("password") or "",
            }
            migrator.job.log(f"Staging SQL dump into compose service {service}...")
            try:
                await docker_compose_up(migrator, [service])
                await asyncio.sleep(5)
                await _import_via_compose_service(
                    migrator, path, source_db, service, conn, staging_db,
                )
                return live
            except RuntimeError as exc:
                # Older server than the dump, for example: a container of its own can still read it.
                migrator.job.log(f"The installed {service} did not take the dump: {str(exc)[-300:]}")
                await asyncio.to_thread(_drop_live_staging, live, migrator.job.log)
        container = f"pgmig-mysql-{uuid.uuid4().hex[:6]}"
        migrator.job.log(
            f"Staging {source_db} SQL dump into ephemeral container "
            "beside the installed database..."
        )
        try:
            return await _import_via_ephemeral_mysql(
                migrator, path, conn, staging_db, container, source_db,
            )
        except RuntimeError as first_err:
            # Engine guess wrong (mysql<->mariadb dialect differences): retry once
            # with the other family before giving up.
            other = "mysql" if source_db == "mariadb" else "mariadb"
            migrator.job.log(
                f"Staging as {source_db} failed ({str(first_err)[-160:]!r}) — "
                f"retrying with {other}"
            )
            try:
                return await _import_via_ephemeral_mysql(
                    migrator, path, conn, f"pgmig_{uuid.uuid4().hex[:8]}",
                    f"pgmig-mysql-{uuid.uuid4().hex[:6]}", other,
                )
            except RuntimeError:
                raise first_err

    # ── Plain PostgreSQL source dumps ───────────────────────────────────
    if source_db == "postgresql":
        service = None
        if _compose_has_service("postgresql"):
            service = "postgresql"
        elif _compose_has_service("timescaledb"):
            # Timescale accepts plain PG dumps
            service = "timescaledb"
        if service:
            migrator.job.log(f"Staging PostgreSQL dump into compose service {service}...")
            await docker_compose_up(migrator, [service])
            await asyncio.sleep(5)
            await _import_via_compose_service(
                migrator, path, source_db, service, conn, staging_db,
            )
            from app.services.db_credentials import migration_port
            return {
                "host": conn.get("host") or "127.0.0.1",
                "port": migration_port(conn, source_db),
                "database": staging_db,
                "user": conn.get("user") or "postgres",
                "password": conn.get("password") or "",
            }
        container = f"pgmig-pg-{uuid.uuid4().hex[:6]}"
        return await _import_via_ephemeral_postgres(
            migrator, path, source_db, conn, staging_db, container,
        )

    raise RuntimeError(
        f"Cannot stage {source_db} SQL dump — start the {source_db} service or use SQLite backup"
    )
