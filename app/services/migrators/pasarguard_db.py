"""PasarGuard database migration between DB engines (two-phase head→head copy)."""

from pathlib import Path
import shutil

from app.config import PASARGUARD_DIR, PASARGUARD_DATA, PASARGUARD_ENV, BACKUP_DIR
from app.services.migrators.base import BaseMigrator
from app.services.env_migration import (
    finalize_pasarguard_env_after_restore,
    env_points_to_db,
    transform_pasarguard_env_for_target,
)
from app.services.sqlite_files import copy_sqlite
from app.services.native_migration import run_cross_db_migration
from app.services.pasarguard_ops import safe_start_pasarguard, docker_compose_up, resolve_db_service


class PasarguardDbMigrator(BaseMigrator):
    async def run(self, params: dict) -> dict:
        source_db = params["source_db"]
        target_db = params["target_db"]
        upload_path = params.get("upload_path")
        if "skip_bad_user_rows" not in params:
            params["skip_bad_user_rows"] = False
            self.params["skip_bad_user_rows"] = False

        self.job.set_progress(5, "Checking PasarGuard installation...")

        if not PASARGUARD_DIR.exists():
            raise RuntimeError("PasarGuard is not installed on this server")

        install_env_snapshot = (
            PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            if PASARGUARD_ENV.exists()
            else ""
        )

        self.job.set_progress(15, "Locating source database...")
        source_path = upload_path or self._detect_source_path(source_db)
        if not source_path or not Path(source_path).exists():
            raise RuntimeError(f"Source database ({source_db}) not found — upload a backup")

        self.job.set_progress(25, "Backing up current database...")
        self._backup_current_db(source_db)

        if source_db != target_db:
            self.job.set_progress(30, f"Two-phase cross-DB: {source_db} → {target_db}...")
            await self._ensure_target_database_stack(target_db)
            await run_cross_db_migration(self, str(source_path), source_db, target_db)
            self._assert_convert_counts(source_db, target_db)
        elif source_db == target_db and source_db == "sqlite":
            self.job.set_progress(40, "Replacing SQLite database...")
            dest = PASARGUARD_DATA / "db.sqlite3"
            PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
            copy_sqlite(Path(source_path), dest)
        elif source_db == target_db:
            # Native same-engine refresh (stage → wipe → copy). Avoids external
            # TOOLS_DIR/db-migrations which drifted from wizard heals.
            self.job.set_progress(40, f"Refreshing {source_db} database (native)...")
            await self._ensure_target_database_stack(target_db)
            await run_cross_db_migration(
                self, str(source_path), source_db, target_db,
                allow_same_engine=True,
            )
            self._assert_convert_counts(source_db, target_db)

        self.job.set_progress(75, "Updating PasarGuard .env...")
        await self._update_pasarguard_env(target_db, install_env_snapshot)

        if target_db != "sqlite" and (source_db == "sqlite" or source_db != target_db):
            self._relocate_sqlite()

        self.job.set_progress(90, "Starting PasarGuard...")
        await safe_start_pasarguard(self)

        stats = getattr(self, "copy_stats", None) or {}
        self.job.set_progress(100, "Database migration completed")
        from app.services.pg_restore import build_transfer_summary
        out = {
            "panel_url": self._get_panel_url(),
            "subscription_mode": "native",
            "method": f"{source_db} → {target_db}",
            "copy_stats": stats,
            "verified_counts": stats,
            "transfer_summary": build_transfer_summary(stats),
        }
        if self.copy_report:
            out["copy_report"] = self.copy_report
        return out

    def _detect_source_path(self, db_type: str) -> str | None:
        if db_type == "sqlite":
            p = PASARGUARD_DATA / "db.sqlite3"
            return str(p) if p.exists() else None
        return None

    def _backup_current_db(self, db_type: str):
        if db_type == "sqlite":
            p = PASARGUARD_DATA / "db.sqlite3"
            if p.exists():
                self._backup_file(p, BACKUP_DIR)

    async def _ensure_target_database_stack(self, target_db: str):
        if target_db == "sqlite":
            return
        svc = resolve_db_service(target_db)
        if svc:
            services = [svc]
            if target_db in ("postgresql", "timescaledb"):
                from app.services.multiworker_stack import compose_has_service

                if compose_has_service("pgbouncer"):
                    services.append("pgbouncer")
            self.job.log(f"Starting {' + '.join(services)}...")
            await docker_compose_up(self, services)
            import asyncio
            await asyncio.sleep(8)

    def _assert_convert_counts(self, source_db: str, target_db: str) -> None:
        """Hard-fail Change-DB when critical tables copied as empty/partial."""
        stats = getattr(self, "copy_stats", None) or {}
        report = getattr(self, "copy_report", None) or {}
        critical = ("users", "admins", "hosts", "inbounds", "nodes", "groups")
        # Gap report from copy (partial critical tables).
        if report.get("has_gaps"):
            crit = report.get("critical_incomplete") or report.get("incomplete") or []
            raise RuntimeError(
                f"Change-DB {source_db}→{target_db} incomplete — critical tables:\n"
                + ", ".join(
                    f"{i.get('table')} {i.get('copied')}/{i.get('source')}" for i in crit
                )
            )
        src = report.get("source_counts") or {}
        # Source had rows but dest landed empty for a critical table.
        emptied = [
            t for t in critical
            if int(src.get(t, 0) or 0) > 0 and int(stats.get(t, 0) or 0) <= 0
        ]
        if emptied:
            raise RuntimeError(
                f"Change-DB {source_db}→{target_db} left critical tables empty "
                f"while source had data: {', '.join(emptied)} — refusing SUCCESS"
            )
        if stats and all(
            (not isinstance(stats.get(t), int)) or stats.get(t, 0) <= 0 for t in critical
        ):
            raise RuntimeError(
                f"Change-DB {source_db}→{target_db} produced 0 rows in "
                f"users/admins/hosts/inbounds/nodes/groups — refusing SUCCESS"
            )

    def _relocate_sqlite(self) -> None:
        sqlite_path = PASARGUARD_DATA / "db.sqlite3"
        if not sqlite_path.exists():
            return
        bak = PASARGUARD_DATA / f"db.sqlite3.pre-migrate-{self.job.job_id}.bak"
        if bak.exists():
            bak.unlink()
        shutil.move(str(sqlite_path), str(bak))
        self.job.log(f"Moved SQLite aside → {bak.name} (panel uses server DB)")

    async def _update_pasarguard_env(self, target_db: str, install_env_snapshot: str):
        if not PASARGUARD_ENV.exists() and not install_env_snapshot:
            return
        from app.services.db_credentials import get_target_connection

        self._backup_file(PASARGUARD_ENV, BACKUP_DIR) if PASARGUARD_ENV.exists() else None
        text = (
            PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            if PASARGUARD_ENV.exists()
            else install_env_snapshot
        )
        conn = get_target_connection(self.params)
        pwd = conn.get("password")
        user = conn.get("user")
        db_name = conn.get("database")

        # Prefer the same finalize path as restore so URL/engine stamp stay consistent.
        if install_env_snapshot:
            finalized = finalize_pasarguard_env_after_restore(
                text,
                target_db,
                pwd,
                install_env_snapshot,
                db_user=user,
                db_name=db_name,
            )
        else:
            finalized = transform_pasarguard_env_for_target(text, target_db, pwd)

        if not env_points_to_db(finalized, target_db):
            raise RuntimeError(
                f".env SQLALCHEMY_DATABASE_URL does not match target engine {target_db}"
            )
        PASARGUARD_ENV.write_text(finalized, encoding="utf-8")
        self.job.log(f".env finalized for {target_db}")

    def _get_panel_url(self) -> str:
        from app.services.pg_access import get_panel_access_info, build_dashboard_url, resolve_dashboard_path
        from app.config import PASARGUARD_ENV

        access = get_panel_access_info()
        if access.get("login_url"):
            return access["login_url"]
        env_text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore") if PASARGUARD_ENV.exists() else ""
        dash = resolve_dashboard_path(env_text) if env_text else "/dashboard/"
        return build_dashboard_url("127.0.0.1", access.get("port") or "8000", https=True, dashboard_path=dash)
