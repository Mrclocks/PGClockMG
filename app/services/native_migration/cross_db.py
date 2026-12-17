"""Two-phase cross-DB migration — intermediate@head → target@head.

Never bootstraps alembic to a source revision (that path was the main failure mode).
"""

from __future__ import annotations

import shutil
from pathlib import Path

from app.config import PASARGUARD_DIR, PASARGUARD_DATA, PASARGUARD_ENV, BACKUP_DIR
from app.services.db_credentials import get_source_connection, get_target_connection
from app.services.pasarguard_ops import (
    docker_compose_up,
    resolve_db_service,
    normalize_target_db,
    _wait_db_service,
    build_sqlite_alembic_url,
    build_alembic_url_from_conn,
    build_local_alembic_url,
    run_alembic_upgrade_head,
    heal_unknown_alembic_revision,
    read_sqlite_alembic_version,
)
from app.services.native_migration.sql_staging import import_sql_dump_to_live_db
from app.services.native_migration.universal_copy import copy_database_universal
from app.services.native_migration.source_version import (
    normalize_alembic_revision,
    _read_live_alembic_version,
)

SUPPORTED_ENGINES = frozenset({
    "sqlite", "mysql", "mariadb", "postgresql", "timescaledb",
})


def migration_strategy(source_db: str, target_db: str) -> str:
    source_db = normalize_target_db(source_db)
    target_db = normalize_target_db(target_db)
    if source_db == target_db:
        return "same_db"
    if source_db not in SUPPORTED_ENGINES or target_db not in SUPPORTED_ENGINES:
        return "unsupported"
    # Never convert non-SQLite → SQLite (destination must already be a server DB)
    if target_db == "sqlite" and source_db != "sqlite":
        return "unsupported"
    return "two_phase"


async def _ensure_db_running(migrator, db_type: str) -> None:
    if db_type == "sqlite":
        PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
        return
    service = resolve_db_service(db_type)
    if service:
        migrator.job.log(f"Starting database service {service}...")
        await docker_compose_up(migrator, [service])
        await _wait_db_service(migrator, db_type, service)


async def _stop_panel(migrator) -> None:
    await migrator._run_cmd(
        ["docker", "compose", "stop", "pasarguard"],
        cwd=str(PASARGUARD_DIR),
        timeout=120,
    )


async def _flush_pg_type_caches(migrator, target_db: str) -> None:
    """After DROP SCHEMA CASCADE, PgBouncer keeps stale enum OIDs.

    Only restart pgbouncer — restarting TimescaleDB/PostgreSQL is unnecessary
    and produces scary benign FATAL lines in logs.
    """
    import asyncio
    import re

    if target_db not in ("postgresql", "timescaledb"):
        return
    cwd = str(PASARGUARD_DIR)
    from app.services.pasarguard_ops import _compose_text

    text = _compose_text()
    if re.search(r"^\s*pgbouncer\s*:", text, re.M):
        migrator.job.log("Restarting pgbouncer to clear PG type/OID cache...")
        await migrator._run_cmd(
            ["docker", "compose", "restart", "pgbouncer"],
            cwd=cwd,
            timeout=120,
        )
        await asyncio.sleep(5)
    service = resolve_db_service(target_db)
    if service:
        await _wait_db_service(migrator, target_db, service)


async def _snapshot_target_before_wipe(migrator, target_db: str) -> Path | None:
    """Logical dump of live target before Phase2 DROP — enables rollback on failure."""
    import asyncio
    from datetime import datetime, timezone

    if target_db == "sqlite":
        return None
    conn = get_target_connection(migrator.params)
    service = resolve_db_service(target_db)
    if not service:
        return None
    user = conn.get("user") or (
        "postgres" if target_db in ("postgresql", "timescaledb") else "root"
    )
    pwd = conn.get("password") or ""
    db = conn.get("database") or "pasarguard"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    job_id = getattr(getattr(migrator, "job", None), "job_id", "job") or "job"
    out_path = BACKUP_DIR / f"phase2-prewipe-{job_id}-{stamp}.sql"
    cwd = str(PASARGUARD_DIR)
    try:
        if target_db in ("postgresql", "timescaledb"):
            safe_db = "".join(c for c in db if c.isalnum() or c in "_-")
            if safe_db != db or safe_db.startswith("-"):
                return None
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={pwd}",
                service, "pg_dump", "-U", user, "-d", safe_db,
                "--no-owner", "--no-acl",
            ]
        else:
            from app.services.pasarguard_ops import mysql_client_bins

            safe_db = "".join(c for c in db if c.isalnum() or c in "_-")
            if safe_db != db or safe_db.startswith("-"):
                return None
            bins = mysql_client_bins(target_db, service)
            dump_bin = "mysqldump"
            for b in bins:
                if "dump" in b:
                    dump_bin = b
                    break
            else:
                dump_bin = "mysqldump" if target_db == "mysql" else "mariadb-dump"
            cmd = [
                "docker", "compose", "exec", "-T",
                "-e", f"MYSQL_PWD={pwd}",
                service, dump_bin, "-u", user, "--single-transaction",
                "--routines", "--triggers", safe_db,
            ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        if proc.returncode != 0 or not out_b or len(out_b) < 64:
            migrator.job.log(
                "Phase2 pre-wipe snapshot skipped/failed: "
                + ((err_b or out_b or b"")[-300:]).decode("utf-8", errors="ignore")
            )
            return None
        out_path.write_bytes(out_b)
        migrator.job.log(
            f"Phase2 pre-wipe snapshot saved ({len(out_b)} bytes) → {out_path}"
        )
        migrator._phase2_prewipe_snapshot = str(out_path)
        return out_path
    except Exception as exc:
        migrator.job.log(f"Phase2 pre-wipe snapshot note: {exc}")
        return None


async def _reset_target_schema(migrator, target_db: str) -> None:
    """Wipe target so alembic upgrade head creates a clean head schema.

    Fail hard on wipe failure — continuing into alembic/copy on a dirty target
    is the main cause of partial merges and unique/FK collisions.
    """
    import asyncio

    if target_db == "sqlite":
        path = PASARGUARD_DATA / "db.sqlite3"
        # Keep intermediate data on a side copy if it is the current file
        if path.exists():
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            side = BACKUP_DIR / "phase2-intermediate.sqlite3"
            shutil.copy2(path, side)
            path.unlink()
            migrator.job.log(f"Moved intermediate SQLite aside → {side}")
            migrator._phase2_sqlite_intermediate = str(side)
        return

    conn = get_target_connection(migrator.params)
    service = resolve_db_service(target_db)
    if not service:
        raise RuntimeError(
            f"Cannot reset target schema for {target_db}: no compose DB service found"
        )

    user = conn.get("user") or (
        "postgres" if target_db in ("postgresql", "timescaledb") else "root"
    )
    pwd = conn.get("password") or ""
    db = conn.get("database") or "pasarguard"
    cwd = str(PASARGUARD_DIR)
    # Snapshot live target BEFORE irreversible DROP — rollback path on Phase2 fail.
    await _snapshot_target_before_wipe(migrator, target_db)
    migrator.job.log(f"Resetting target schema on {service}/{db}...")

    last_out = ""
    ok = False

    if target_db in ("postgresql", "timescaledb"):
        # Keep user identifier conservative for GRANT; passwords go via env, not shell.
        safe_user = "".join(c for c in user if c.isalnum() or c in ("_", "-"))
        if safe_user != user or not safe_user:
            raise RuntimeError(f"Unsafe PostgreSQL user for schema reset: {user!r}")
        sql = (
            "DROP SCHEMA IF EXISTS public CASCADE; "
            "CREATE SCHEMA public; "
            f'GRANT ALL ON SCHEMA public TO "{safe_user}"; '
            "GRANT ALL ON SCHEMA public TO public;"
        )
        proc = await asyncio.create_subprocess_exec(
            "docker", "compose", "exec", "-T",
            "-e", f"PGPASSWORD={pwd}",
            service, "psql", "-U", user, "-d", db, "-v", "ON_ERROR_STOP=1", "-c", sql,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_b, _ = await proc.communicate()
        last_out = (out_b or b"").decode("utf-8", errors="ignore")
        ok = proc.returncode == 0
        if ok and target_db == "timescaledb":
            # Best-effort: recreate extension after CASCADE wipe (needs superuser).
            ext_proc = await asyncio.create_subprocess_exec(
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={pwd}",
                service, "psql", "-U", user, "-d", db, "-c",
                "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;",
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            ext_b, _ = await ext_proc.communicate()
            ext_out = (ext_b or b"").decode("utf-8", errors="ignore")
            if ext_proc.returncode == 0:
                migrator.job.log("Recreated timescaledb extension after schema wipe")
            else:
                migrator.job.log(
                    "timescaledb extension recreate note (continuing): "
                    + ext_out[-300:]
                )
    else:
        from app.services.pasarguard_ops import mysql_client_bins
        from app.services.native_migration.sql_staging import mysql_create_db_sql

        sql = mysql_create_db_sql(db, drop_first=True)
        for bin_name in mysql_client_bins(target_db, service):
            proc = await asyncio.create_subprocess_exec(
                "docker", "compose", "exec", "-T",
                "-e", f"MYSQL_PWD={pwd}",
                service, bin_name, "-u", user, "-e", sql,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out_b, _ = await proc.communicate()
            last_out = (out_b or b"").decode("utf-8", errors="ignore")
            if proc.returncode == 0:
                ok = True
                break

    if not ok:
        raise RuntimeError(
            f"Target schema reset failed on {service}/{db} — aborting before "
            f"alembic/copy to avoid merging into leftover schema.\n{last_out[-800:]}"
        )


async def _heal_staging_alembic_if_unknown(
    migrator, db_type: str, conn: dict,
) -> None:
    """If staging alembic_version is missing from PasarGuard scripts, re-stamp it."""
    from app.services.pasarguard_ops import _revision_known_to_pasarguard

    if db_type == "sqlite":
        path = conn.get("sqlite_path") or ""
        current = read_sqlite_alembic_version(path) if path else None
    else:
        current = _read_live_alembic_version(conn, db_type)
    current = normalize_alembic_revision(current) if current else None
    if not current:
        return
    if await _revision_known_to_pasarguard(migrator, current):
        return
    migrator.job.log(
        f"Staging alembic_version {current} not in PasarGuard image — healing..."
    )
    await heal_unknown_alembic_revision(
        migrator, db_type, conn, missing_revision=current,
    )


async def _phase1_land_intermediate(
    migrator,
    source_path: str,
    source_db: str,
    *,
    skip_alembic: bool = False,
) -> tuple[str, str, dict | None]:
    """Land source data on an intermediate DB and upgrade it to alembic head.

    Returns (intermediate_path, intermediate_db, staging_conn).

    When skip_alembic=True (Marzban panel-boot path), only land + heal unknown
    revision stamps — host-network upgrade is deferred so proxies→inbounds
    transforms are not skipped.
    """
    path = Path(source_path)
    staging_conn: dict | None = None

    if source_db == "sqlite":
        if not path.exists():
            raise RuntimeError(f"SQLite source not found: {source_path}")
        dest = PASARGUARD_DATA / "db.sqlite3"
        PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.resolve() != path.resolve():
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, BACKUP_DIR / "pre-phase1-db.sqlite3")
        if dest.resolve() != path.resolve():
            shutil.copy2(path, dest)
        migrator.job.log(f"Phase1: intermediate SQLite at {dest}")
        sqlite_conn = {"sqlite_path": str(dest), "_allow_live_alembic_heal": True}
        if skip_alembic:
            await _heal_staging_alembic_if_unknown(migrator, "sqlite", sqlite_conn)
            return str(dest), "sqlite", None
        url = build_sqlite_alembic_url(dest)
        await run_alembic_upgrade_head(
            migrator, url_override=url, heal_db="sqlite", heal_conn=sqlite_conn,
        )
        return str(dest), "sqlite", None

    # MySQL/MariaDB/PG source: .sql dump → staging, or live connection
    if path.suffix.lower() == ".sql":
        conn = get_source_connection(migrator.params)
        staging_conn = await import_sql_dump_to_live_db(
            migrator, source_path, source_db, conn,
        )
        # Dump lands in pgmig_* / ephemeral — never the live Marzban database.
        await _heal_staging_alembic_if_unknown(migrator, source_db, staging_conn)
        if skip_alembic:
            migrator.job.log(
                "Phase1: skip host alembic (panel-boot will upgrade Marzban schema)"
            )
            return source_path, source_db, staging_conn
        url = build_alembic_url_from_conn(source_db, staging_conn)
        await run_alembic_upgrade_head(
            migrator,
            url_override=url,
            heal_db=source_db,
            heal_conn=staging_conn,
        )
        return source_path, source_db, staging_conn

    # Live non-sqlite source (credentials from wizard) — never run alembic on
    # the live customer DB (stamps/heals must stay on staging / sqlite only).
    conn = get_source_connection(migrator.params)
    migrator.job.log(
        "Phase1: live source — host alembic skipped "
        "(will not mutate live alembic_version; use staging dump or panel-boot)"
    )
    if not skip_alembic:
        migrator.job.log(
            "Phase1 note: skip_alembic=False ignored for live non-sqlite source "
            "(alembic on live source is banned)"
        )
    return source_path, source_db, None

async def _prepare_target_for_migration(migrator, target_db: str) -> None:
    """Ensure target DB is up, credentials verified, and role passwords aligned."""
    from app.services.db_auth import (
        ensure_target_auth_ready,
        migration_params_from_connection,
        sync_mysql_roles_to_password,
        sync_postgres_roles_to_app_password,
        refresh_pgbouncer_if_stale,
    )

    await _ensure_db_running(migrator, target_db)
    # Restore convert already probed with install-snapshot credentials — reuse them.
    # Re-reading the merged backup .env often loses MYSQL_ROOT / confuses POSTGRES_*.
    existing = migrator.params.get("_resolved_target_conn")
    preferred_pwd = None
    reused = None
    if (
        isinstance(existing, dict)
        and existing.get("password")
        and (existing.get("db_type") in (None, target_db) or not existing.get("db_type"))
    ):
        reused = dict(existing)
        reused["db_type"] = target_db
        preferred_pwd = reused.get("password")
        migrator.job.log(
            f"Reusing verified target admin ({reused.get('user')}) for {target_db}"
        )

    try:
        admin = await ensure_target_auth_ready(
            migrator,
            target_db,
            password=preferred_pwd,
            sync_roles=True,
            refresh_pgbouncer=True,
        )
    except Exception as heal_err:
        if not reused:
            raise
        migrator.job.log(
            f"Target auth re-probe note ({heal_err}) — "
            "continuing with previously verified admin + role sync"
        )
        admin = reused
        if target_db in ("postgresql", "timescaledb"):
            await sync_postgres_roles_to_app_password(
                migrator, target_db, admin, password=preferred_pwd,
            )
            await refresh_pgbouncer_if_stale(
                migrator, target_db, password=preferred_pwd, force=True,
            )
        elif target_db in ("mysql", "mariadb"):
            await sync_mysql_roles_to_password(
                migrator, target_db, admin, password=preferred_pwd,
            )

    prev_params = dict(migrator.params or {})
    migrator.params = migration_params_from_connection(
        prev_params.get("source_db") or prev_params.get("source_db_type") or "sqlite",
        target_db,
        admin,
    )
    for opt_key in (
        "skip_bad_user_rows",
        "stronger_heal",
        "disable_nodes_after_migrate",
        "disable_nodes",
        "relocate_inbound_certs",
        "install_redirect",
        "accept_experimental",
        "source_panel",
        "marzban_mode",
        "upload_id",
        "upload_bundle_id",
        "force",
    ):
        if opt_key in prev_params:
            migrator.params[opt_key] = prev_params[opt_key]
    migrator.params["_auto_db_credentials"] = True


async def _panel_boot_upgrade_intermediate(
    migrator,
    inter_db: str,
    inter_path: str,
    staging_conn: dict | None,
) -> None:
    """Boot real PasarGuard against intermediate so Marzban→PG alembic runs fully.

    Host-network `alembic upgrade head` can heal/stamp too early on Marzban schemas
    and skip proxies→inbounds transforms. Panel boot matches the proven sqlite→sqlite path.
    """
    from app.services.env_migration import (
        _set_sqlalchemy_url,
        _set_env_var_simple,
        build_sqlalchemy_url_for_target,
    )
    from app.services.pasarguard_ops import safe_start_pasarguard

    if not PASARGUARD_ENV.exists():
        migrator.job.log("No .env — skipping panel-boot upgrade")
        return

    backup_env = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
    try:
        if inter_db == "sqlite":
            url = build_sqlalchemy_url_for_target("sqlite", None, backup_env)
        else:
            conn = staging_conn or get_source_connection(migrator.params)
            pwd = conn.get("password") or ""
            user = conn.get("user") or (
                "postgres" if inter_db in ("postgresql", "timescaledb") else "root"
            )
            db = conn.get("database") or "pasarguard"
            host = conn.get("host") or "127.0.0.1"
            port = str(conn.get("port") or (
                "5432" if inter_db in ("postgresql", "timescaledb") else "3306"
            ))
            if inter_db in ("mysql", "mariadb"):
                url = f"mysql+asyncmy://{user}:{pwd}@{host}:{port}/{db}"
            else:
                url = f"postgresql+asyncpg://{user}:{pwd}@{host}:{port}/{db}"

        text = _set_sqlalchemy_url(backup_env, url)
        text = _set_env_var_simple(text, "PASARGUARD_DB_ENGINE", inter_db)
        PASARGUARD_ENV.write_text(text, encoding="utf-8")
        migrator.job.log(f"Panel-boot upgrade on intermediate {inter_db}...")
        orig = migrator.params.get("target_db")
        migrator.params["target_db"] = inter_db
        # Safe pre-boot hygiene (no-op when clean): unique names + orphan FKs.
        try:
            from app.services.marzban_preboot_heal import (
                cleanup_orphans_on_conn,
                heal_marzban_preboot,
            )
            from app.services.unique_name_heal import dedupe_unique_names_on_conn

            if staging_conn:
                # Same hygiene as heal_marzban_preboot, but on pgmig_* / ephemeral.
                # Shrink heavy usage FIRST — large Marzban dumps often have millions of
                # node_user_usages rows (scales with user count); orphan DELETE on those
                # before truncate can hang for hours, and bigint alembic rebuilds them.
                from app.services.marzban_preboot_heal import (
                    HEAVY_USAGE_ROW_THRESHOLD,
                    shrink_heavy_usage_tables_on_conn,
                )

                row_threshold = HEAVY_USAGE_ROW_THRESHOLD
                if (migrator.params or {}).get("stronger_heal"):
                    row_threshold = max(1_000, int(HEAVY_USAGE_ROW_THRESHOLD) // 10)
                shrink_failed: list = []
                truncated = shrink_heavy_usage_tables_on_conn(
                    inter_db, staging_conn, row_threshold=row_threshold, failed=shrink_failed,
                )
                for table in shrink_failed:
                    migrator.job.log(
                        f"Intermediate: `{table}` could not be set aside — left untouched "
                        "(schema upgrade may take longer)"
                    )
                for table, rows in truncated:
                    migrator.job.log(
                        f"Intermediate: truncated large `{table}` (~{rows} rows) "
                        "before panel alembic (avoids multi-hour bigint rebuild)"
                    )
                renamed = dedupe_unique_names_on_conn(inter_db, staging_conn)
                deleted, nulled = cleanup_orphans_on_conn(inter_db, staging_conn)
                if renamed or deleted or nulled or truncated:
                    migrator.job.log(
                        f"Intermediate pre-boot heal: renamed={renamed} "
                        f"orphans_deleted={deleted} orphans_nulled={nulled} "
                        f"usage_tables_truncated={len(truncated)}"
                    )
            else:
                await heal_marzban_preboot(migrator)
        except Exception as e:
            migrator.job.log(f"Pre-boot heal note (intermediate): {e}")
        # Custom/large Marzban schemas (bigint id alters) can take a long time.
        await safe_start_pasarguard(migrator, health_max_wait=1800)
        migrator.params["target_db"] = orig
        await _stop_panel(migrator)
        if inter_db in ("mysql", "mariadb", "sqlite"):
            try:
                from app.services.marzban_preboot_heal import restore_heavy_usage_tables

                # panel is stopped here: restore into the intermediate before the copy reads it
                saved_target = migrator.params.get("target_db")
                migrator.params["target_db"] = inter_db  # connection must point at the intermediate
                try:
                    await restore_heavy_usage_tables(
                        migrator, conn=dict(staging_conn) if staging_conn else None, db_type=inter_db,
                    )
                finally:
                    migrator.params["target_db"] = saved_target
            except Exception as exc:
                migrator.job.log(f"Usage history restore note: {exc}")
        migrator.job.log("Panel-boot schema upgrade complete")
    finally:
        # Restore pre-boot .env; caller finalizes for target later
        PASARGUARD_ENV.write_text(backup_env, encoding="utf-8")


async def run_two_phase_migration(
    migrator,
    source_path: str,
    source_db: str,
    target_db: str,
    *,
    upgrade_via_panel: bool = False,
    allow_same_engine: bool = False,
) -> dict[str, int]:
    """Migrate any supported source → any supported target via head→head copy."""
    source_db = normalize_target_db(source_db)
    target_db = normalize_target_db(target_db)
    strategy = migration_strategy(source_db, target_db)
    if strategy == "unsupported":
        raise RuntimeError(f"Unsupported cross-DB migration: {source_db} → {target_db}")
    if strategy == "same_db":
        if not allow_same_engine:
            raise RuntimeError("same_db should not use two-phase migrator")
        migrator.job.log(
            f"Same-engine native refresh {source_db}: stage dump → wipe → copy "
            "(no external db-migrations)"
        )

    migrator.job.log(f"Two-phase migration: {source_db} → {target_db}")
    await _stop_panel(migrator)

    # Stay monotonic with caller progress (restore convert starts ~85)
    base = max(int(getattr(migrator.job, "progress", 0) or 0), 80)

    staging_conn: dict | None = None
    try:
        # Phase 1 — land + upgrade intermediate to head
        # Marzban panel-boot path skips host alembic (avoids early stamp / missing-rev crash).
        migrator.job.set_progress(min(92, base + 3), "Phase 1: intermediate DB → alembic head...")
        inter_path, inter_db, staging_conn = await _phase1_land_intermediate(
            migrator, source_path, source_db, skip_alembic=upgrade_via_panel,
        )

        if upgrade_via_panel:
            if staging_conn:
                await _heal_staging_alembic_if_unknown(
                    migrator, inter_db, staging_conn,
                )
            migrator.job.set_progress(
                min(93, base + 5),
                "Phase 1b: panel-boot Marzban→PasarGuard schema upgrade...",
            )
            await _panel_boot_upgrade_intermediate(
                migrator, inter_db, inter_path, staging_conn,
            )

        if inter_db == target_db and target_db == "sqlite":
            migrator.job.log("Phase1 complete — target is SQLite intermediate; skip Phase2")
            return {"users": -1, "admins": -1}  # counts unknown; same-file path

        # Sanity: refuse to wipe target if intermediate source looks empty for key tables.
        # This prevents the classic "DROP SCHEMA then copy nothing" empty-panel outcome.
        try:
            from app.services.native_migration.adapters import (
                create_reader,
                _count_source_rows,
            )

            pre_reader = create_reader(
                inter_db,
                inter_path if inter_db == "sqlite" else None,
                staging_conn or get_source_connection(migrator.params),
            )
            try:
                critical = ("users", "admins", "hosts", "inbounds", "nodes", "groups")
                pre_counts = {}
                for t in critical:
                    n = _count_source_rows(pre_reader, t)
                    if n > 0:
                        pre_counts[t] = n
                if pre_counts:
                    migrator.job.log(
                        "Phase1 source ready: "
                        + ", ".join(f"{k}={v}" for k, v in pre_counts.items())
                    )
                else:
                    raise RuntimeError(
                        "Phase1 intermediate has 0 rows in users/admins/hosts/"
                        "inbounds/nodes/groups — refusing to wipe target and copy nothing"
                    )
            finally:
                pre_reader.close()
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(
                f"Phase1 pre-count failed — refusing to wipe target schema: {e}"
            ) from e

        # Phase 2 — empty target at head, then copy head→head
        migrator.job.set_progress(min(94, base + 8), f"Phase 2: create {target_db} schema at head...")
        await _prepare_target_for_migration(migrator, target_db)
        try:
            await _reset_target_schema(migrator, target_db)
            if target_db in ("postgresql", "timescaledb"):
                from app.services.db_auth import sync_postgres_roles_to_app_password

                await sync_postgres_roles_to_app_password(
                    migrator, target_db, get_target_connection(migrator.params),
                )
            elif target_db in ("mysql", "mariadb"):
                from app.services.db_auth import sync_mysql_roles_to_password

                await sync_mysql_roles_to_password(
                    migrator,
                    target_db,
                    get_target_connection(migrator.params),
                )
            await run_alembic_upgrade_head(
                migrator,
                url_override=build_local_alembic_url(migrator.params),
                heal_db=target_db,
            )

            migrator.job.set_progress(min(97, base + 12), f"Phase 2: copy {inter_db} → {target_db}...")
            stats = await copy_database_universal(
                migrator,
                inter_path,
                inter_db,
                target_db,
                "head",
                staging_conn=staging_conn,
                fail_hard=True,
                stamp_alembic=False,
            )
            # Pin alembic_version to head so panel does not re-run old migrations over data
            try:
                from app.services.pasarguard_ops import get_alembic_head_revision, set_target_alembic_version

                head = await get_alembic_head_revision(migrator)
                if not head:
                    raise RuntimeError("Could not resolve alembic head revision after data copy")
                if not await set_target_alembic_version(migrator, target_db, head):
                    raise RuntimeError(
                        f"Failed to pin alembic_version to head ({head}) after data copy"
                    )
                migrator.job.log(f"Pinned alembic_version to head ({head}) after data copy")
            except Exception as e:
                raise RuntimeError(
                    f"Alembic pin after convert failed — aborting to avoid panel re-migrating "
                    f"over copied data: {e}"
                ) from e
        except Exception as e:
            snap = getattr(migrator, "_phase2_prewipe_snapshot", None)
            if snap:
                raise RuntimeError(
                    f"{e}\n\nPre-wipe snapshot available for manual recovery: {snap}"
                ) from e
            raise
        migrator.job.log(
            f"Two-phase done: users={stats.get('users', 0)} admins={stats.get('admins', 0)} "
            f"hosts={stats.get('hosts', 0)} groups={stats.get('groups', 0)} nodes={stats.get('nodes', 0)}"
        )
        await _flush_pg_type_caches(migrator, target_db)
        migrator.copy_stats = stats
        migrator.copy_report = getattr(migrator, "copy_report", None) or {}
        return stats
    finally:
        container = (staging_conn or {}).get("_ephemeral_container")
        if container:
            migrator.job.log(f"Removing staging container {container}...")
            await migrator._run_cmd(["docker", "rm", "-f", container], timeout=30)


async def run_cross_db_migration(
    migrator,
    source_path: str,
    source_db: str,
    target_db: str,
    *,
    upgrade_via_panel: bool = False,
    allow_same_engine: bool = False,
) -> None:
    """Public entry — always uses two-phase engine."""
    await run_two_phase_migration(
        migrator, source_path, source_db, target_db,
        upgrade_via_panel=upgrade_via_panel,
        allow_same_engine=allow_same_engine,
    )


run_native_cross_db_migration = run_cross_db_migration
