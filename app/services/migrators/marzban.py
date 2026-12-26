"""Marzban → PasarGuard migration (fresh install only — PasarGuard must be pre-installed)."""

import asyncio
import copy
import gzip
import json
import shutil
import sqlite3
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

from app.config import (
    MARZBAN_DIR, MARZBAN_DATA, PASARGUARD_DIR, PASARGUARD_DATA,
    PASARGUARD_ENV, BACKUP_DIR,
)
from app.services.migrators.base import BaseMigrator
from app.services.migrators.import_base import detect_public_ip
from app.services.native_migration import schema_upgrade
from app.services.env_migration import (
    transform_compose_marzban_to_pasarguard,
    transform_xray_config,
    rewrite_mysql_dump_file_for_pasarguard,
    read_env_var,
    merge_marzban_env_into_pasarguard,
    get_panel_url_from_env,
    _set_sqlalchemy_url,
    _set_env_var_simple,
    build_sqlalchemy_url_for_target,
    finalize_pasarguard_env_after_restore,
    env_points_to_db,
    sanitize_ssl_env,
)
from app.services.db_credentials import get_source_connection, get_target_connection
from app.services.pasarguard_ops import (
    safe_start_pasarguard,
)
from app.services.backup_analyzer import find_file_in_upload
from app.services.pg_access import get_panel_access_info
from app.services.sqlite_files import copy_sqlite
from app.services import certificates
from app.services.marzban_preboot_heal import (
    cleanup_orphans_on_conn,
    restore_heavy_usage_tables,
    shrink_heavy_usage_tables_on_conn,
)
from app.services.panel_import.landing import VISION, set_vision_flow
from app.services.unique_name_heal import dedupe_unique_names_on_conn
from app.services.marzban_core_sync import (
    assert_server_core_matches_xray,
    assert_sqlite_core_matches_xray,
    pin_xray_json_env,
    require_marzban_xray_on_disk,
    sync_core_from_xray_server_db,
    sync_core_from_xray_sqlite,
    xray_config_path,
)
from app.services.marzban_migrate_heal import (
    is_transient_infra_error,
    normalize_templates_layout,
    safe_replace_tree,
)


# PasarGuard names the formats differently and answers 422 to these; the panel itself serves the port.
LINK_ENDINGS = {
    "en": "Normal subscription links keep working. Only links that someone ended by hand with /sing-box, /clash-meta, "
          "/v2ray or /v2ray-json need the PasarGuard endings /sing_box, /clash_meta, /links_base64 and /xray.",
    "fa": "لینک‌های معمولی اشتراک بدون تغییر کار می‌کنند. فقط لینک‌هایی که دستی به آخرشان ‎/sing-box‎، ‎/clash-meta‎، "
          "‎/v2ray‎ یا ‎/v2ray-json‎ اضافه شده، در پاسارگارد باید ‎/sing_box‎، ‎/clash_meta‎، ‎/links_base64‎ و ‎/xray‎ شوند.",
    "ru": "Обычные ссылки подписки работают без изменений. Только ссылкам, к которым вручную добавлено /sing-box, "
          "/clash-meta, /v2ray или /v2ray-json, нужны окончания PasarGuard: /sing_box, /clash_meta, /links_base64 и /xray.",
}


class MarzbanDataLandingError(RuntimeError):
    """Dump had users but they did not land in the PasarGuard DB (retryable)."""


def _gunzip(packed: Path) -> None:
    """``dump.sql.gz`` → ``dump.sql`` next to it."""
    name = packed.name[:-3]
    with gzip.open(packed, "rb") as src, (packed.parent / (name if "." in name else f"{name}.sql")).open("wb") as out:
        shutil.copyfileobj(src, out, 1 << 20)
    packed.unlink()


class MarzbanMigrator(BaseMigrator):
    """Marzban → PasarGuard (fresh install only — PasarGuard must be pre-installed)."""

    async def run(self, params: dict) -> dict:
        source_db = params["source_db"]
        target_db = params["target_db"]
        upload_path = params.get("upload_path")
        upload_work_dir = params.get("upload_work_dir")
        marzban_exists = MARZBAN_DIR.exists() or MARZBAN_DATA.exists()

        self.job.log("Marzban migration (fresh PasarGuard install)")
        # Default ON: skip broken user rows and continue (still abort if zero users land).
        if "skip_bad_user_rows" not in params:
            params["skip_bad_user_rows"] = True
            self.params["skip_bad_user_rows"] = True
        if params.get("skip_bad_user_rows"):
            self.job.log("Optimization: skip broken user rows and continue with report")
        # Default ON: leave nodes disabled so old Marzban/nodes cannot conflict.
        if "disable_nodes_after_migrate" not in params:
            params["disable_nodes_after_migrate"] = True
            self.params["disable_nodes_after_migrate"] = True
        if params.get("disable_nodes_after_migrate"):
            self.job.log("Optimization: disable nodes after Marzban migration (default on)")
        self.job.set_progress(5, "Starting Marzban → PasarGuard migration...")

        return await self._migrate(
            source_db, target_db, upload_path, marzban_exists, upload_work_dir,
        )

    async def _migrate(
        self, source_db: str, target_db: str,
        upload_path: str | None, marzban_exists: bool, upload_work_dir: str | None = None,
    ) -> dict:
        self.job.set_progress(10, "Preparing fresh PasarGuard installation...")

        work_dir = BACKUP_DIR / f"marzban-{self.job.job_id}"
        work_dir.mkdir(parents=True, exist_ok=True)
        source_sqlite = None
        source_sql = None
        extra_data_dir = None
        self._capture_pristine_target_env()

        if upload_work_dir:
            bundled = Path(upload_work_dir)
            shutil.copytree(bundled, work_dir, dirs_exist_ok=True)
            source_sqlite, source_sql, extra_data_dir = self._parse_work_dir(work_dir, source_db)
            await self._apply_backup_env_and_assets(work_dir, source_db, target_db)
            self.job.log(f"Using upload bundle workspace ({len(list(work_dir.rglob('*')))} items)")
        elif upload_path:
            source_sqlite, source_sql, extra_data_dir = await self._extract_upload(
                upload_path, work_dir, source_db,
            )
            await self._apply_backup_env_and_assets(work_dir, source_db, target_db)
        elif marzban_exists and (source_db := self._resolve_live_source(source_db)) == "sqlite":
            src = MARZBAN_DATA / "db.sqlite3"
            if not src.exists():
                raise RuntimeError("Marzban db.sqlite3 not found at /var/lib/marzban/")
            source_sqlite = work_dir / "db.sqlite3"
            copy_sqlite(Path(src), source_sqlite)
            extra_data_dir = MARZBAN_DATA
            self.job.log(f"Using live Marzban database: {src}")
            await self._apply_live_marzban_env(target_db)
        elif marzban_exists and source_db in ("mysql", "mariadb"):
            try:
                source_sql = await self._dump_marzban_mysql(work_dir)
            except RuntimeError as e:
                fallback = MARZBAN_DATA / "db.sqlite3"
                fb_users = self._sqlite_user_count(fallback)
                if not fb_users:
                    raise
                self.job.log(
                    f"Auto-heal: live MySQL dump failed ({e}) but db.sqlite3 has "
                    f"users={fb_users} — migrating from SQLite"
                )
                source_db = "sqlite"
                self.params["source_db"] = "sqlite"
                source_sqlite = work_dir / "db.sqlite3"
                copy_sqlite(Path(fallback), source_sqlite)
                self._record_sqlite_expected(source_sqlite)
            # Same as live SQLite: copy certs/xray_config and merge .env so panel
            # alembic can seed core_configs/inbounds (previously left extra_data_dir=None).
            if MARZBAN_DATA.exists():
                extra_data_dir = MARZBAN_DATA
                self.job.log(f"Using live Marzban data dir for assets: {MARZBAN_DATA}")
            await self._apply_live_marzban_env(target_db)
        else:
            raise RuntimeError(
                "Marzban backup required — upload ZIP or separate files in the wizard."
            )

        if upload_work_dir or upload_path:
            source_db = await self._ask_source_if_ambiguous(
                source_db, source_sqlite, source_sql,
            )
            source_db = self._auto_pick_source(source_db, target_db, source_sqlite, source_sql)
            if source_db == "sqlite":
                source_sql = None
            else:
                source_sqlite = None
        elif source_db == "sqlite" and source_sqlite:
            self._record_sqlite_expected(source_sqlite)

        if not PASARGUARD_DIR.exists():
            raise RuntimeError(
                "PasarGuard must be installed manually before migration. "
                "Run the PasarGuard installer first."
            )

        install_env_snapshot = (
            PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            if PASARGUARD_ENV.exists() else ""
        )

        if source_db != target_db:
            self.job.log(f"Cross-database migration: Marzban {source_db} → PasarGuard {target_db}")

        source = source_sqlite if source_db == "sqlite" else source_sql
        if not source:
            raise RuntimeError("Source database file missing for Marzban migration")
        await self._transfer(source, source_db, target_db, extra_data_dir, install_env_snapshot, work_dir)

        self.job.set_progress(100, "Marzban migration completed")
        await self._maybe_disable_nodes(target_db)
        return self._result("fresh", target_db)

    async def _transfer(
        self, source: Path, source_db: str, target_db: str,
        extra_data_dir: Path | None, install_env_snapshot: str, work_dir: Path,
    ) -> None:
        """Every engine takes the same road: upgraded SQLite with the real core, then the target.

        The panel must not start before its core is right: on start it deletes inbounds
        that the core does not list, and with them the inbound of every host.
        """
        from app.services.native_migration.cross_db import _stop_panel

        if extra_data_dir:
            await self._copy_marzban_assets(extra_data_dir)
        self._prepare_xray_for_panel_boot()

        self.job.set_progress(35, "Upgrading the Marzban database to PasarGuard's schema...")
        ready = work_dir / "pasarguard-ready.sqlite3"
        await self._upgraded_sqlite(source, source_db, ready)
        self._assert_hosts_survived(ready)
        self._assert_sqlite_pasarguard_ready(ready)
        self._finish_core(ready, extra_data_dir)

        await _stop_panel(self)
        dest = PASARGUARD_DATA / "db.sqlite3"
        PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
        await self._force_env_sqlite(install_env_snapshot)
        await asyncio.to_thread(copy_sqlite, ready, dest)
        if target_db != "sqlite":
            self.job.set_progress(65, f"Converting to {target_db}...")
            await self._convert_pg_sqlite_to_target(dest, target_db, install_env_snapshot)
        self.job.set_progress(90, "Starting PasarGuard...")
        self._settle_panel_certificate([work_dir, extra_data_dir or MARZBAN_DATA])
        await self._safe_start_with_heal()
        await self._assert_target_pasarguard_ready(target_db)

    def _settle_panel_certificate(self, roots: list[Path]) -> None:
        """Marzban's certificate may lie anywhere; PasarGuard sees only its own data folder.

        The panel does not start when a file named in .env is missing.
        """
        if not PASARGUARD_ENV.exists():
            return
        before = text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
        names = ("UVICORN_SSL_CERTFILE", "UVICORN_SSL_KEYFILE")
        cert, key = (read_env_var(text, n) or "" for n in names)
        if not cert or not key:
            return
        inside = [
            PASARGUARD_DATA / p.removeprefix("/var/lib/pasarguard/")
            for p in (cert, key) if p.startswith("/var/lib/pasarguard/")
        ]
        if len(inside) < 2 or not certificates.pair_ok(*inside):
            host = urlparse(read_env_var(text, "XRAY_SUBSCRIPTION_URL_PREFIX") or "").hostname or ""
            pair = next((
                (c, k) for c in certificates.locate(cert, roots) for k in certificates.locate(key, roots)
                if certificates.pair_ok(c, k)
            ), None) or (host and certificates.find_pair(host, [*roots, *certificates.KNOWN_ROOTS]))
            if pair:
                domain = host or next((n for n in sorted(certificates.cert_info(pair[0])["names"]) if "*" not in n), "panel")
                for name, path in zip(names, certificates.install_pair(*pair, domain, PASARGUARD_DATA / "certs")):
                    text = _set_env_var_simple(text, name, path)
                self.job.log(f"Certificate of the panel copied to certs/ ({domain})")
        text = sanitize_ssl_env(text, getattr(self, "_pristine_target_env", "") or None)
        self._panel_certificate_lost = not read_env_var(text, names[0])
        if self._panel_certificate_lost:
            self.job.log("The certificate named in Marzban's .env was not found; PasarGuard starts without one")
        if text != before:
            PASARGUARD_ENV.write_text(text, encoding="utf-8")

    async def _upgraded_sqlite(self, source: Path, source_db: str, ready: Path) -> None:
        """Marzban database of any engine → SQLite at the installed panel's schema."""
        from app.services.db_switch import upgrade_to_head
        from app.services.pasarguard_ops import build_alembic_url_from_conn
        from app.services.native_migration.cross_db import _heal_staging_alembic_if_unknown
        from app.services.native_migration.model_copy import exact_copy
        from app.services.panel_import.source_db import close_source, open_source

        ready.unlink(missing_ok=True)
        ready_url = f"sqlite+aiosqlite:///{ready}"
        if source_db == "sqlite":
            await asyncio.to_thread(copy_sqlite, source, ready)
            conn = {"sqlite_path": str(ready), "_allow_live_alembic_heal": True}
            await _heal_staging_alembic_if_unknown(self, "sqlite", conn)
            await self._heal_source("sqlite", conn)
            await asyncio.to_thread(self._count_source_hosts, "sqlite", conn)
            await upgrade_to_head(self, ready_url, ready.parent)
            await restore_heavy_usage_tables(self, conn=conn, db_type="sqlite")
            return
        staged = await open_source(self, source, ready.parent)
        try:
            engine, conn = staged.engine, {**staged.dsn, "_allow_live_alembic_heal": True}
            await _heal_staging_alembic_if_unknown(self, engine, conn)
            await self._heal_source(engine, conn)
            await asyncio.to_thread(self._count_source_hosts, engine, conn)
            url = build_alembic_url_from_conn(engine, conn)
            await upgrade_to_head(self, url, ready.parent)
            await restore_heavy_usage_tables(self, conn=conn, db_type=engine)
            await upgrade_to_head(self, ready_url, ready.parent)
            await exact_copy(
                self, url, ready_url, drop_bad_rows=bool(self.params.get("skip_bad_user_rows", True)),
            )
        finally:
            await close_source(self, staged)

    def _count_source_hosts(self, engine: str, conn: dict) -> None:
        """Hosts of the old panel whose inbound still exists in its xray file."""
        from app.services.marzban_core_sync import inbound_tags_from_config, load_xray_config, xray_config_path
        from app.services.native_migration.adapters import create_reader

        tags = set(inbound_tags_from_config(load_xray_config(xray_config_path().read_text(encoding="utf-8"))))
        reader = create_reader(engine, conn.get("sqlite_path"), conn)
        try:
            self._source_hosts = sum(tag in tags for (tag,) in reader.fetch_rows("hosts", ["inbound_tag"]))
        finally:
            reader.close()

    def _assert_hosts_survived(self, ready: Path) -> None:
        """The panel's own upgrade deletes hosts whose inbound it does not know."""
        with sqlite3.connect(ready) as db:
            left = db.execute("SELECT count(*) FROM hosts").fetchone()[0]
        if left < getattr(self, "_source_hosts", 0):
            raise MarzbanDataLandingError(f"Only {left} of {self._source_hosts} hosts survived the schema upgrade")

    async def _heal_source(self, engine: str, conn: dict) -> None:
        """Repairs that let the schema upgrade pass. Nothing happens on clean data."""

        def heal() -> dict[str, int]:
            # Huge usage tables first: the other two would scan them row by row.
            aside = shrink_heavy_usage_tables_on_conn(engine, conn)
            renamed = dedupe_unique_names_on_conn(engine, conn)
            deleted, nulled = cleanup_orphans_on_conn(engine, conn)
            return {
                "renamed": renamed, "orphans_deleted": deleted, "orphans_nulled": nulled,
                "usage_tables_truncated": len(aside), "usage_rows_cleared": sum(n for _, n in aside),
            }

        self._preboot_heal = await asyncio.to_thread(heal)
        if any(self._preboot_heal.values()):
            self.job.log(f"Repaired before the upgrade: {self._preboot_heal}")

    def _finish_core(self, ready: Path, assets: Path | None) -> None:
        """VLESS flow and certificates of the core, as PasarGuard needs them."""
        self._certificates: dict[str, list[str]] = {}
        with sqlite3.connect(ready) as db:
            # Marzban put its own address here; PasarGuard would write 127.0.0.1.
            db.execute("UPDATE hosts SET address=replace(address, '{SERVER_IP}', ?)", (detect_public_ip(),))
            # Hosts older than this column have no value in it, and PasarGuard does not start with one.
            db.execute("UPDATE hosts SET is_disabled=0 WHERE is_disabled IS NULL")
            if schema_upgrade.feature(self.job, "ss_method_on_inbound"):
                # The upgrade counted with a sample core; the real one is in place only now.
                others = schema_upgrade.settle_ss_methods(db)
                self.job.schema_report["ss_changed"] = {"count": len(others), "names": others[:5]}
            for core_id, raw in db.execute("SELECT id, config FROM core_configs").fetchall():
                config = json.loads(raw)
                self._choose_vision(db, config)
                report = certificates.transfer(
                    config, upload_roots=[assets] if assets else [], log=self.job.log,
                )
                for kind, domains in report.items():
                    self._certificates[kind] = sorted({*self._certificates.get(kind, []), *domains})
                text = json.dumps(config, ensure_ascii=False)
                db.execute("UPDATE core_configs SET config=? WHERE id=?", (text, core_id))
                # Later checks compare the core with this file.
                (PASARGUARD_DATA / "xray_config.json").write_text(text, encoding="utf-8")

    def _choose_vision(self, db: sqlite3.Connection, config: dict) -> None:
        """Marzban kept the flow on each user, PasarGuard has one for the whole inbound.

        A client whose flow differs cannot connect until it updates its subscription, so
        the flow most users of these inbounds have wins and the others are reported.
        """
        offered = copy.deepcopy(config)
        set_vision_flow(offered)
        tags = [
            new.get("tag") for old, new in zip(config.get("inbounds") or [], offered.get("inbounds") or [])
            if old != new
        ]
        if not tags:
            return
        marks = ",".join("?" * len(tags))
        flows = Counter(
            (json.loads(raw or "{}").get("vless") or {}).get("flow") == VISION
            for (raw,) in db.execute(
                "SELECT proxy_settings FROM users WHERE id IN (SELECT ug.user_id FROM users_groups_association ug "
                "JOIN inbounds_groups_association ig ON ig.group_id = ug.groups_id "
                f"JOIN inbounds i ON i.id = ig.inbound_id WHERE i.tag IN ({marks}))", tags)
        )
        use = flows[True] > flows[False]
        if use:
            set_vision_flow(config)
        self._flow_changed = flows[not use]
        self.job.log(f"VLESS flow: {flows[True]} user(s) with Vision, {flows[False]} without → "
                     f"{'Vision' if use else 'no flow'} on {', '.join(tags)}")

    async def _convert_pg_sqlite_to_target(
        self, sqlite_path: Path, target_db: str, install_env_snapshot: str,
    ) -> None:
        """PasarGuard-shaped SQLite → installed server DB via the proven restore convert path.

        Keep .env on SQLite until convert finishes (same as change-DB / restore→convert),
        then finalize for the target engine.
        """
        from app.services.pg_restore import _maybe_cross_db_after_restore

        dest = PASARGUARD_DATA / "db.sqlite3"
        PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
        if Path(sqlite_path).resolve() != dest.resolve():
            copy_sqlite(Path(sqlite_path), dest)

        # Keep a side copy of the upgraded PasarGuard SQLite before convert.
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        side = BACKUP_DIR / f"marzban-pg-ready-{self.job.job_id}.sqlite3"
        shutil.copy2(dest, side)
        self.job.log(f"Saved PasarGuard SQLite snapshot → {side.name}")

        # Critical: do NOT point .env at target before convert — that was emptying panels.
        await self._force_env_sqlite(install_env_snapshot)
        await self._ensure_target_database_stack(target_db)

        env = install_env_snapshot or ""
        from app.services.db_auth import install_server_password

        user = (
            read_env_var(env, "DB_USER")
            or read_env_var(env, "POSTGRES_USER")
            or read_env_var(env, "MYSQL_USER")
            or "pasarguard"
        )
        # SQLite source has no password — only install Timescale/MySQL secrets.
        password = install_server_password(env, target_db) or (
            read_env_var(env, "DB_PASSWORD")
            or read_env_var(env, "POSTGRES_PASSWORD")
            or read_env_var(env, "MYSQL_ROOT_PASSWORD")
            or read_env_var(env, "MYSQL_PASSWORD")
            or ""
        )
        db_name = (
            read_env_var(env, "DB_NAME")
            or read_env_var(env, "POSTGRES_DB")
            or read_env_var(env, "MYSQL_DATABASE")
            or "pasarguard"
        )

        self.job.log(
            f"Converting PasarGuard SQLite → {target_db} (restore-grade path)..."
        )
        _final_db, stats, report = await _maybe_cross_db_after_restore(
            self.job,
            dict(self.params or {}),
            "sqlite",
            target_db,
            password,
            user,
            db_name,
            source_path=str(dest),
            install_env_snapshot=install_env_snapshot,
        )
        self.copy_stats = stats or {}
        self.copy_report = report or {}

        live_admin = (report or {}).get("live_admin") or {}
        if live_admin:
            self.params = {
                **(self.params or {}),
                "source_db": "sqlite",
                "target_db": target_db,
                "target_db_user": live_admin.get("user") or user,
                "target_db_password": live_admin.get("password") or password,
                "target_db_name": live_admin.get("database") or db_name,
                "_resolved_target_conn": {**live_admin, "db_type": target_db},
                "_auto_db_credentials": True,
            }

        self._abort_if_copy_gaps()
        self._abort_if_empty_convert(side if side.exists() else dest, stats)
        self._abort_if_inbounds_missing_from_stats(stats)
        self._abort_if_core_configs_missing_from_stats(stats)
        await self._finalize_env_after_convert(target_db, install_env_snapshot)
        self._relocate_sqlite_after_convert()

    def _abort_if_empty_convert(self, sqlite_path: Path, stats: dict | None) -> None:
        """Refuse success when source SQLite had rows but convert copied nothing."""
        stats = stats or {}
        copied = sum(int(stats.get(k, 0) or 0) for k in ("users", "admins", "hosts", "inbounds", "nodes", "groups"))
        users_copied = int(stats.get("users", 0) or 0)
        inbounds_copied = int(stats.get("inbounds", 0) or 0)
        if users_copied > 0 and inbounds_copied <= 0:
            raise RuntimeError(
                f"Convert copied users={users_copied} but inbounds=0. "
                "Marzban proxies→inbounds upgrade did not land before convert. Aborting."
            )
        if copied > 0:
            return
        src_users = 0
        try:
            if sqlite_path.exists():
                conn = sqlite3.connect(str(sqlite_path))
                try:
                    tables = {
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    if "users" in tables:
                        src_users = int(conn.execute('SELECT COUNT(*) FROM "users"').fetchone()[0] or 0)
                finally:
                    conn.close()
        except Exception:
            src_users = -1
        if src_users > 0:
            raise RuntimeError(
                f"Convert produced empty target but SQLite source still has users={src_users}. "
                "Aborting so the panel is not left empty."
            )

    def _abort_if_inbounds_missing_from_stats(self, stats: dict | None) -> None:
        """Abort two-phase success when users landed without inbounds."""
        stats = stats or {}
        users = int(stats.get("users", 0) or 0)
        inbounds = int(stats.get("inbounds", 0) or 0)
        if users > 0 and inbounds <= 0:
            raise RuntimeError(
                f"Migration copied users={users} but inbounds=0. "
                "Panel-boot proxies→inbounds transform likely skipped. Aborting."
            )

    def _abort_if_core_configs_missing_from_stats(self, stats: dict | None) -> None:
        """Abort two-phase success when users landed without core_configs."""
        stats = stats or {}
        users = int(stats.get("users", 0) or 0)
        core_configs = int(stats.get("core_configs", 0) or 0)
        if users > 0 and core_configs <= 0:
            raise RuntimeError(
                f"Migration copied users={users} but core_configs=0. "
                "xray_config.json was missing or XRAY_JSON did not resolve. Aborting."
            )

    def _capture_pristine_target_env(self) -> str:
        """Read PasarGuard .env before any Marzban merge so finalize keeps target DB creds."""
        self._pristine_target_env = (
            PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            if PASARGUARD_ENV.exists() else ""
        )
        return self._pristine_target_env

    async def _finalize_env_after_convert(self, target_db: str, install_env_snapshot: str) -> None:
        if not PASARGUARD_ENV.exists():
            return
        text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
        conn = get_target_connection(self.params)
        pristine_snapshot = getattr(self, "_pristine_target_env", "") or install_env_snapshot or text
        finalized = finalize_pasarguard_env_after_restore(
            text,
            target_db,
            conn.get("password"),
            pristine_snapshot,
            db_user=conn.get("user"),
            db_name=conn.get("database"),
        )
        if not env_points_to_db(finalized, target_db):
            raise RuntimeError(
                f".env SQLALCHEMY_DATABASE_URL does not match target engine {target_db}"
            )
        PASARGUARD_ENV.write_text(finalized, encoding="utf-8")
        # finalize rewrites from install snapshot — never lose the absolute XRAY_JSON pin.
        pin_xray_json_env(log=self.job.log)
        self.job.log(f".env finalized for {target_db}")

    def _relocate_sqlite_after_convert(self) -> None:
        sqlite_path = PASARGUARD_DATA / "db.sqlite3"
        if not sqlite_path.exists():
            return
        bak = PASARGUARD_DATA / f"db.sqlite3.pre-convert-{self.job.job_id}.bak"
        if bak.exists():
            bak.unlink()
        shutil.move(str(sqlite_path), str(bak))
        self.job.log(f"Moved SQLite aside → {bak.name} (panel uses server DB)")

    def _abort_if_copy_gaps(self) -> None:
        report = self.copy_report or {}
        if not report.get("has_gaps"):
            return
        crit = report.get("critical_incomplete") or report.get("incomplete") or []
        raise RuntimeError(
            "Migration incomplete — critical tables were not fully copied:\n"
            + ", ".join(
                f"{i.get('table')} {i.get('copied')}/{i.get('source')}" for i in crit
            )
        )

    async def _force_env_sqlite(self, install_env_snapshot: str) -> None:
        """Point live .env at SQLite so panel boot runs Marzban→PasarGuard alembic."""
        if not PASARGUARD_ENV.exists():
            raise RuntimeError(".env not found at /opt/pasarguard — cannot migrate")
        self._backup_file(PASARGUARD_ENV, BACKUP_DIR)
        base = install_env_snapshot or PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
        url = build_sqlalchemy_url_for_target("sqlite", None, base)
        text = _set_sqlalchemy_url(base, url)
        text = _set_env_var_simple(text, "PASARGUARD_DB_ENGINE", "sqlite")
        PASARGUARD_ENV.write_text(text, encoding="utf-8")
        # Snapshot rewrite must not drop a previously pinned absolute XRAY_JSON path.
        # Otherwise panel alembic seeds the install-default core while Marzban's
        # xray_config.json already sits under /var/lib/pasarguard/.
        pin_xray_json_env(log=self.job.log)
        self.job.log(".env temporarily pointed at SQLite for schema upgrade")

    async def _stop_panel(self) -> None:
        from app.services.native_migration.cross_db import _stop_panel

        await _stop_panel(self)

    def _assert_sqlite_pasarguard_ready(self, path: Path) -> None:
        """Ensure panel-boot upgrade produced PasarGuard-shaped data."""
        if not path.exists():
            raise RuntimeError("SQLite intermediate missing after schema upgrade")
        critical = (
            "users", "admins", "hosts", "inbounds", "nodes", "groups", "core_configs",
        )
        found: dict[str, int] = {}
        tables: set[str] = set()
        try:
            conn = sqlite3.connect(str(path))
            try:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for t in critical:
                    if t not in tables:
                        continue
                    n = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] or 0)
                    if n > 0:
                        found[t] = n
            finally:
                conn.close()
        except Exception as e:
            raise RuntimeError(f"Could not verify upgraded SQLite: {e}") from e

        self._assert_pasarguard_shape_ready(found, tables_present=tables, engine="sqlite")
        # File on disk is source of truth — force DB core/inbounds to match even if
        # panel boot seeded the install-default XRAY_JSON.
        self._sync_and_assert_core_from_xray("sqlite", sqlite_path=path)

    async def _assert_target_pasarguard_ready(self, target_db: str) -> None:
        """Post-boot readiness for live target engines (sqlite/mysql/pg/ts)."""
        if target_db == "sqlite":
            self._assert_sqlite_pasarguard_ready(PASARGUARD_DATA / "db.sqlite3")
            return
        if target_db in ("mysql", "mariadb"):
            found, tables = self._count_mysql_pasarguard_tables(target_db)
            self._assert_pasarguard_shape_ready(found, tables_present=tables, engine=target_db)
            self._sync_and_assert_core_from_xray(target_db)
            return
        if target_db in ("postgresql", "timescaledb"):
            found, tables = self._count_postgres_pasarguard_tables(target_db)
            self._assert_pasarguard_shape_ready(found, tables_present=tables, engine=target_db)
            self._sync_and_assert_core_from_xray(target_db)
            return

    def _prepare_xray_for_panel_boot(self) -> None:
        """Pin XRAY_JSON and refuse boot without a real Marzban xray_config.json."""
        pin_xray_json_env(log=self.job.log)
        require_marzban_xray_on_disk(log=self.job.log)

    def _sync_and_assert_core_from_xray(
        self,
        target_db: str,
        *,
        sqlite_path: Path | None = None,
    ) -> None:
        """Replace default core/inbounds with on-disk xray and hard-fail on mismatch."""
        pin_xray_json_env(log=self.job.log)
        require_marzban_xray_on_disk(log=self.job.log)
        if target_db == "sqlite":
            path = sqlite_path or (PASARGUARD_DATA / "db.sqlite3")
            sync_core_from_xray_sqlite(path, log=self.job.log)
            assert_sqlite_core_matches_xray(path)
            return
        from app.services.db_credentials import migration_port

        conn = dict(get_target_connection(self.params) or {})
        conn["host"] = conn.get("host") or "127.0.0.1"
        conn["port"] = migration_port(conn, target_db)
        sync_core_from_xray_server_db(target_db, conn, log=self.job.log)
        assert_server_core_matches_xray(target_db, conn)

    def _count_postgres_pasarguard_tables(
        self, target_db: str,
    ) -> tuple[dict[str, int], set[str]]:
        """Count critical PasarGuard tables on live PostgreSQL/Timescale."""
        import psycopg2

        from app.services.db_credentials import migration_port

        conn = get_target_connection(self.params)
        host = conn.get("host") or "127.0.0.1"
        port = int(migration_port(conn, target_db))
        user = conn.get("user") or "pasarguard"
        password = conn.get("password") or ""
        database = conn.get("database") or "pasarguard"
        critical = (
            "users", "admins", "hosts", "inbounds", "nodes", "groups", "core_configs",
        )
        found: dict[str, int] = {}
        tables: set[str] = set()
        try:
            with psycopg2.connect(
                host=host,
                port=port,
                user=user,
                password=password,
                dbname=database,
                connect_timeout=10,
            ) as db:
                db.autocommit = True
                with db.cursor() as cur:
                    cur.execute(
                        "SELECT tablename FROM pg_catalog.pg_tables "
                        "WHERE schemaname='public'"
                    )
                    tables = {str(r[0]).lower() for r in cur.fetchall() if r and r[0]}
                    for t in critical:
                        if t not in tables:
                            continue
                        cur.execute(f'SELECT COUNT(*) FROM "{t}"')
                        row = cur.fetchone()
                        n = int(row[0] or 0) if row else 0
                        if n > 0:
                            found[t] = n
        except Exception as e:
            raise RuntimeError(
                f"Could not verify upgraded {target_db} PasarGuard tables: {e}"
            ) from e
        return found, tables

    def _count_mysql_pasarguard_tables(
        self, target_db: str,
    ) -> tuple[dict[str, int], set[str]]:
        """Count critical PasarGuard tables on the live MySQL/MariaDB target."""
        import pymysql

        from app.services.db_credentials import migration_port

        conn = get_target_connection(self.params)
        host = conn.get("host") or "127.0.0.1"
        port = int(migration_port(conn, target_db))
        user = conn.get("user") or "root"
        password = conn.get("password") or ""
        database = conn.get("database") or "pasarguard"
        critical = (
            "users", "admins", "hosts", "inbounds", "nodes", "groups", "core_configs",
        )
        found: dict[str, int] = {}
        tables: set[str] = set()
        try:
            with pymysql.connect(
                host=host,
                port=port,
                user=user,
                password=password,
                database=database,
                charset="utf8mb4",
                connect_timeout=10,
                read_timeout=30,
            ) as db:
                with db.cursor() as cur:
                    cur.execute(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema=%s",
                        (database,),
                    )
                    tables = {str(r[0]).lower() for r in cur.fetchall() if r and r[0]}
                    for t in critical:
                        if t not in tables:
                            continue
                        cur.execute(f"SELECT COUNT(*) FROM `{t}`")
                        row = cur.fetchone()
                        n = int(row[0] or 0) if row else 0
                        if n > 0:
                            found[t] = n
        except Exception as e:
            raise RuntimeError(
                f"Could not verify upgraded {target_db} PasarGuard tables: {e}"
            ) from e
        return found, tables

    def _assert_pasarguard_shape_ready(
        self,
        found: dict[str, int],
        *,
        tables_present: set[str],
        engine: str,
    ) -> None:
        """Refuse success when users/hosts landed without inbounds/core_configs."""
        tables_l = {t.lower() for t in tables_present}
        users = int(found.get("users", 0) or 0)
        hosts = int(found.get("hosts", 0) or 0)
        inbounds = int(found.get("inbounds", 0) or 0)
        core_configs = int(found.get("core_configs", 0) or 0)

        expected_users = int((getattr(self, "_expected_dump_counts", None) or {}).get("users") or 0)
        self._landing_counts = {
            "expected": dict(getattr(self, "_expected_dump_counts", None) or {}),
            "landed": {k: int(v) for k, v in found.items()},
        }
        if expected_users > 0 and users <= 0:
            raise MarzbanDataLandingError(
                f"Marzban backup has {expected_users} users but PasarGuard {engine} "
                "has 0 after migration (only core config was seeded). Aborting — "
                "users/hosts did not land in the panel database."
            )
        if users <= 0 and hosts <= 0 and inbounds <= 0:
            raise RuntimeError(
                "Marzban → PasarGuard schema upgrade left critical tables empty "
                f"(users/hosts/inbounds on {engine}). Aborting."
            )
        if (users > 0 or hosts > 0) and inbounds <= 0:
            raise RuntimeError(
                f"Marzban → PasarGuard left inbounds empty while "
                f"users={users} hosts={hosts} ({engine}). "
                "proxies→inbounds / XRAY_JSON seeding likely failed. Aborting."
            )
        if (
            (users > 0 or hosts > 0)
            and "core_configs" in tables_l
            and core_configs <= 0
        ):
            raise RuntimeError(
                f"Marzban → PasarGuard left core_configs empty while "
                f"users={users} hosts={hosts} ({engine}). "
                "xray_config.json was missing or XRAY_JSON did not resolve. Aborting."
            )
        self.job.log(
            f"PasarGuard {engine} ready: "
            + (", ".join(f"{k}={v}" for k, v in found.items()) or "(empty)")
        )
        expected = getattr(self, "_expected_dump_counts", None) or {}
        for table in ("users", "admins", "hosts"):
            want = int(expected.get(table) or 0)
            if want <= 0:
                continue
            got = int(found.get(table, 0) or 0)
            if got == want:
                self.job.log(f"Verified {table}: {got}/{want} from backup")
            else:
                # Orphan/duplicate heal can legitimately drop or merge a few rows.
                self.job.log(
                    f"WARNING: {table} {got}/{want} from backup "
                    f"({want - got:+d} difference after PasarGuard constraint heal)"
                )

    async def _apply_live_marzban_env(self, target_db: str) -> None:
        """Merge live Marzban .env keys (incl. XRAY_JSON) into PasarGuard .env."""
        if not PASARGUARD_ENV.exists():
            return
        env_file = MARZBAN_DIR / ".env"
        if not env_file.exists():
            self.job.log("Live Marzban .env not found — skipping env merge")
            return
        marzban_env = env_file.read_text(encoding="utf-8", errors="ignore")
        pg_env = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
        pwd = (
            get_source_connection(self.params).get("password")
            or read_env_var(marzban_env, "MYSQL_ROOT_PASSWORD")
        )
        merged = merge_marzban_env_into_pasarguard(pg_env, marzban_env, target_db, pwd)
        self._backup_file(PASARGUARD_ENV, BACKUP_DIR)
        PASARGUARD_ENV.write_text(merged, encoding="utf-8")
        self.job.log("Merged live Marzban .env settings into PasarGuard .env")

    def _pin_xray_json_env(self) -> None:
        """Point panel alembic at the copied xray_config (not relative ./xray_config.json)."""
        pin_xray_json_env(log=self.job.log)

    # ─── Helpers ─────────────────────────────────────────────────────

    def _parse_work_dir(self, work_dir: Path, source_db: str):
        source_sqlite = None
        source_sql = None
        extra = None

        source_sqlite = self._pick_marzban_sqlite(work_dir)
        source_sql = self._pick_marzban_sql(work_dir)

        for p in work_dir.rglob("xray_config.json"):
            extra = p.parent
            break
        if not extra:
            for name in ("certs", "templates"):
                for p in work_dir.rglob(name):
                    if p.is_dir():
                        extra = p.parent
                        break
                if extra:
                    break

        # Declared engine is only a hint: _auto_pick_source decides by real data.
        if not source_sqlite and not source_sql:
            if source_db == "sqlite":
                raise RuntimeError("No SQLite database found in backup (db.sqlite3)")
            raise RuntimeError("No .sql dump found in backup")

        return source_sqlite, source_sql, extra

    def _pick_marzban_sqlite(self, work_dir: Path) -> Path | None:
        """Pick the Marzban SQLite with the most users (stale copies/backups lose)."""
        cands = []
        for pattern in ("db.sqlite3", "marzban.db", "*.sqlite3", "*.sqlite"):
            for p in work_dir.rglob(pattern):
                if p.is_file() and p not in cands and "x-ui" not in p.name.lower():
                    cands.append(p)
        if len(cands) <= 1:
            return cands[0] if cands else None

        def _score(p: Path) -> tuple[int, int, int, float]:
            # Has users > is a real Marzban DB > canonical name > newest copy.
            # (Not "most users": an older copy may still hold since-deleted users.)
            n = self._sqlite_user_count(p)
            return (
                int(bool(n)),
                int(n is not None),
                int(p.name.lower() == "db.sqlite3"),
                p.stat().st_mtime,
            )

        best = max(cands, key=_score)
        self.job.log(
            f"Multiple SQLite files in backup ({len(cands)}) — using {best.name} "
            f"(users={self._sqlite_user_count(best)})"
        )
        return best

    @staticmethod
    def _live_marzban_engine() -> str | None:
        """Engine of the live Marzban install from its .env (None if unknown)."""
        env_file = MARZBAN_DIR / ".env"
        if not env_file.exists():
            return None
        url = (read_env_var(env_file.read_text(encoding="utf-8", errors="ignore"),
                            "SQLALCHEMY_DATABASE_URL") or "").lower()
        if url.startswith("mariadb"):
            return "mariadb"
        if url.startswith("mysql"):
            return "mysql"
        if url.startswith("sqlite") or not url:
            return "sqlite"
        return None

    def _resolve_live_source(self, source_db: str) -> str:
        """Live Marzban: migrate from the engine that actually holds the users."""
        live = self._live_marzban_engine()
        sqlite_users = self._sqlite_user_count(MARZBAN_DATA / "db.sqlite3")
        self.job.log(
            f"Live Marzban: .env engine={live or 'unknown'}, "
            f"db.sqlite3 users={'-' if sqlite_users is None else sqlite_users} "
            f"(declared: {source_db})"
        )
        chosen = source_db
        if source_db == "sqlite" and live in ("mysql", "mariadb") and not sqlite_users:
            chosen = live
        elif source_db in ("mysql", "mariadb") and live == "sqlite" and sqlite_users:
            chosen = "sqlite"
        if chosen != source_db:
            self.job.log(
                f"Auto-heal: live Marzban runs on `{chosen}`, not `{source_db}` — "
                f"migrating from `{chosen}`"
            )
            self.params["source_db"] = chosen
        return chosen

    @staticmethod
    def _sqlite_user_count(path: Path | None) -> int | None:
        if not path or not Path(path).exists():
            return None
        try:
            conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)
            try:
                row = conn.execute('SELECT COUNT(*) FROM "users"').fetchone()
                return int(row[0] or 0) if row else 0
            finally:
                conn.close()
        except Exception:
            return None

    def _record_sqlite_expected(self, path: Path) -> None:
        n = self._sqlite_user_count(path)
        if n:
            self._expected_dump_counts = {"users": n}
            self.job.log(f"Source SQLite contains users={n}")

    def _count_source_users(
        self, source_sqlite: Path | None, source_sql: Path | None,
    ) -> tuple[int | None, int | None]:
        sqlite_users = self._sqlite_user_count(source_sqlite)
        sql_users: int | None = None
        if source_sql and Path(source_sql).exists():
            try:
                from app.services.sql_dump_counts import scan_sql_dump_file

                c = (scan_sql_dump_file(Path(source_sql), ("users",)).get("counts") or {})
                sql_users = c.get("users") if isinstance(c.get("users"), int) else None
            except Exception:
                sql_users = None
        return sqlite_users, sql_users

    async def _ask_source_if_ambiguous(
        self,
        source_db: str,
        source_sqlite: Path | None,
        source_sql: Path | None,
    ) -> str:
        """Backup holds a SQLite file AND a SQL dump with different user counts → ask.

        Returns the engine to migrate from (``sqlite`` or the SQL engine).
        """
        sqlite_users, sql_users = self._count_source_users(source_sqlite, source_sql)
        if not ((sqlite_users or 0) > 0 and (sql_users or 0) > 0 and sqlite_users != sql_users):
            return source_db
        sql_engine = source_db if source_db in ("mysql", "mariadb") else "mysql"
        default = "sqlite" if source_db == "sqlite" else sql_engine
        chosen = await self.job.ask_choice(
            "backup_source",
            {
                "fa": "بکاپ شامل دو دیتابیس با تعداد کاربر متفاوت است. کدام بازگردانی شود؟",
                "en": "The backup contains two databases with different user counts. Which one should be restored?",
                "ru": "В бэкапе две базы с разным числом пользователей. Какую восстановить?",
            },
            [
                {
                    "value": "sqlite",
                    "users": sqlite_users,
                    "label": {
                        "fa": f"فایل SQLite — {sqlite_users} کاربر",
                        "en": f"SQLite file — {sqlite_users} users",
                        "ru": f"Файл SQLite — {sqlite_users} польз.",
                    },
                },
                {
                    "value": sql_engine,
                    "users": sql_users,
                    "label": {
                        "fa": f"دامپ SQL ({sql_engine}) — {sql_users} کاربر",
                        "en": f"SQL dump ({sql_engine}) — {sql_users} users",
                        "ru": f"SQL-дамп ({sql_engine}) — {sql_users} польз.",
                    },
                },
            ],
            default,
        )
        return chosen

    def _auto_pick_source(
        self,
        source_db: str,
        target_db: str,
        source_sqlite: Path | None,
        source_sql: Path | None,
    ) -> str:
        """Pick the backup DB that actually holds the Marzban users.

        MySQL Marzban servers often still carry an old, almost empty
        ``db.sqlite3`` from before the switch to MySQL. Migrating that file
        "succeeds" with 1 admin + core config and zero users. Decide by data.
        """
        sqlite_users = self._sqlite_user_count(source_sqlite)
        sql_users: int | None = None
        if source_sql and Path(source_sql).exists():
            try:
                from app.services.sql_dump_counts import scan_sql_dump_file

                c = (scan_sql_dump_file(Path(source_sql), ("users",)).get("counts") or {})
                sql_users = c.get("users") if isinstance(c.get("users"), int) else None
            except Exception as e:
                self.job.log(f"Warning: could not count users in .sql dump — {e}")
        self.job.log(
            f"Backup sources: sqlite={'-' if source_sqlite is None else sqlite_users} users, "
            f"sql={'-' if source_sql is None else sql_users} users (declared: {source_db})"
        )

        if (sqlite_users or 0) > 0 and (sql_users or 0) > 0 and sqlite_users != sql_users:
            self.job.log(
                f"Note: backup holds both a SQLite file ({sqlite_users} users) and a SQL dump "
                f"({sql_users} users) — using the engine from the active .env line "
                f"(`{source_db}`); the other is usually a stale pre-switch copy"
            )

        # Trust the declared engine unless its data has no users while the other has some.
        chosen = source_db
        if source_db == "sqlite":
            if source_sql and (not source_sqlite or (not sqlite_users and (sql_users or 0) > 0)):
                chosen = "mysql"
        elif source_db in ("mysql", "mariadb"):
            if source_sqlite and (not source_sql or (not sql_users and (sqlite_users or 0) > 0)):
                chosen = "sqlite"
        if chosen == "mysql" and source_db not in ("mysql", "mariadb"):
            chosen = "mariadb" if target_db == "mariadb" else "mysql"
        if chosen != source_db:
            self.job.log(
                f"Auto-heal: declared source `{source_db}` but the users are in the "
                f"{'.sql dump' if chosen != 'sqlite' else 'SQLite file'} — migrating from `{chosen}`"
            )
            self.params["source_db"] = chosen
        if chosen == "sqlite" and sqlite_users:
            self._expected_dump_counts = {"users": sqlite_users}
        if chosen != "sqlite" and sql_users:
            self._expected_dump_counts = {"users": sql_users}
        return chosen

    def _pick_marzban_sql(self, work_dir: Path) -> Path | None:
        """Pick the Marzban dump among all ``*.sql`` files in the backup.

        Backups often ship several dumps (per-database files, ``mysql.sql``,
        ``sys.sql``…). Alphabetical-first could import a system/other-app dump
        with no users. Prefer the file whose data actually holds Marzban users.
        """
        cands = [
            p for p in sorted(work_dir.rglob("*.sql"))
            if p.is_file() and not p.name.startswith("fixed_import")
        ]
        if len(cands) <= 1:
            return cands[0] if cands else None
        from app.services.sql_dump_counts import scan_sql_dump_file

        def _score(p: Path) -> tuple[int, int, int, int]:
            try:
                meta = scan_sql_dump_file(p, ("users", "admins"))
                counts = meta.get("counts") or {}
                ddl = meta.get("ddl_seen") or {}
            except Exception:
                counts, ddl = {}, {}
            users = int(counts.get("users") or 0)
            has_schema = int(bool(ddl.get("users")) and bool(ddl.get("admins")))
            name_hit = int("marzban" in p.name.lower())
            return (int(users > 0), has_schema, name_hit, p.stat().st_size)

        best = max(cands, key=_score)
        self.job.log(
            f"Multiple .sql files in backup ({len(cands)}) — using {best.name}"
        )
        return best

    async def _extract_upload(self, upload_path: str, work_dir: Path, source_db: str):
        upload = Path(upload_path)
        upload_dir = upload.parent

        from app.services.archive_guard import is_tar_or_zip, safe_extract_archive

        if is_tar_or_zip(upload):
            if (upload_dir / "extracted").is_dir():
                extract_root = upload_dir / "extracted"  # all of it: dump and assets can be in different folders
                for p in extract_root.rglob("*"):
                    if p.is_file():
                        rel = p.relative_to(extract_root)
                        dest = work_dir / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(p, dest)
                self.job.log(f"Using pre-extracted backup ({len(list(work_dir.rglob('*')))} items)")
            else:
                await asyncio.to_thread(safe_extract_archive, upload, work_dir, allow_large=True)
        else:
            shutil.copy2(upload, work_dir / upload.name)
        for packed in list(work_dir.rglob("*.gz")):
            if not is_tar_or_zip(packed):
                await asyncio.to_thread(_gunzip, packed)

        source_sqlite = find_file_in_upload(upload_dir, ("db.sqlite3", "marzban.db"))
        if source_sqlite and source_sqlite.parent != work_dir:
            dest = work_dir / source_sqlite.name
            if not dest.exists():
                copy_sqlite(source_sqlite, dest)
            source_sqlite = dest
        else:
            source_sqlite = None
            for name in ("db.sqlite3", "marzban.db"):
                for p in work_dir.rglob(name):
                    source_sqlite = p
                    break
                if source_sqlite:
                    break

        source_sql = find_file_in_upload(upload_dir, ("marzban.sql",))
        if not source_sql:
            for p in sorted(work_dir.rglob("*.sql")):
                source_sql = p
                break
        if not source_sql and upload.suffix.lower() == ".sql":
            source_sql = work_dir / upload.name

        extra = None
        for p in work_dir.rglob("xray_config.json"):
            extra = p.parent
            break
        if not extra:
            for name in ("certs", "templates"):
                for p in work_dir.rglob(name):
                    if p.is_dir():
                        extra = p.parent
                        break
                if extra:
                    break

        source_sqlite, source_sql, extra_parsed = self._parse_work_dir(work_dir, source_db)
        extra = extra or extra_parsed
        self.job.log(f"Backup parsed: sqlite={source_sqlite}, sql={source_sql}, assets={extra}")
        return source_sqlite, source_sql, extra

    async def _apply_backup_env_and_assets(self, work_dir: Path, source_db: str, target_db: str):
        """Map Marzban backup settings to PasarGuard per official docs."""
        env_file = work_dir / ".env"
        if not env_file.exists():
            for p in work_dir.rglob(".env"):
                env_file = p
                break
        if env_file and env_file.exists() and PASARGUARD_ENV.exists():
            marzban_env = env_file.read_text(encoding="utf-8", errors="ignore")
            pg_env = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            pwd = get_source_connection(self.params).get("password") or read_env_var(marzban_env, "MYSQL_ROOT_PASSWORD")
            merged = merge_marzban_env_into_pasarguard(pg_env, marzban_env, target_db, pwd)
            self._backup_file(PASARGUARD_ENV, BACKUP_DIR)
            PASARGUARD_ENV.write_text(merged, encoding="utf-8")
            self.job.log("Merged Marzban .env settings into PasarGuard .env")

        compose_file = None
        for name in ("docker-compose.yml", "docker-compose.yaml"):
            for p in work_dir.rglob(name):
                compose_file = p
                break
        pg_compose = PASARGUARD_DIR / "docker-compose.yml"
        if pg_compose.exists():
            text = pg_compose.read_text(encoding="utf-8", errors="ignore")
            if "marzban" in text.lower():
                self._backup_file(pg_compose, BACKUP_DIR)
                pg_compose.write_text(transform_compose_marzban_to_pasarguard(text), encoding="utf-8")
                self.job.log("Fixed marzban paths in PasarGuard docker-compose.yml")
        elif compose_file:
            text = transform_compose_marzban_to_pasarguard(compose_file.read_text(encoding="utf-8", errors="ignore"))
            pg_compose.write_text(text, encoding="utf-8")
            self.job.log("Wrote docker-compose.yml from backup mapping")

        data_src = work_dir
        for candidate in work_dir.rglob("xray_config.json"):
            data_src = candidate.parent
            break
        await self._copy_marzban_assets(data_src)

    async def _ensure_target_database_stack(self, target_db: str):
        """Start target DB services before cross-DB migration."""
        if target_db == "sqlite":
            return

        compose_path = PASARGUARD_DIR / "docker-compose.yml"
        text = compose_path.read_text(encoding="utf-8", errors="ignore") if compose_path.exists() else ""

        svc_map = {
            "timescaledb": "timescaledb",
            "postgresql": "postgresql",
            "mysql": "mysql",
            "mariadb": "mariadb",
        }
        svc = svc_map.get(target_db)
        if not svc:
            return

        if svc not in text:
            raise RuntimeError(
                f"Database service `{svc}` is not in /opt/pasarguard/docker-compose.yml. "
                f"Install PasarGuard yourself with --database {target_db} first "
                "(see the Guide tab), then retry migration."
            )

        self.job.log(f"Starting {svc} container...")
        await self._run_cmd(["docker", "compose", "up", "-d", svc], cwd=str(PASARGUARD_DIR))
        await asyncio.sleep(5)
        # Soft readiness nudge — never skips data; only restarts a stuck DB once.
        try:
            await self._run_cmd(
                ["docker", "compose", "ps", svc],
                cwd=str(PASARGUARD_DIR),
                timeout=30,
            )
        except Exception:
            pass

    async def _copy_marzban_assets(self, source_data: Path):
        """Copy certs, templates, xray_config from Marzban data dir.

        Asset layout glitches auto-heal (merge copy / template rename). Missing
        optional assets warn; xray_config pin still runs so inbounds seeding can
        proceed when the file is present.
        """
        PASARGUARD_DATA.mkdir(parents=True, exist_ok=True)
        for item in ("certs", "templates"):
            src = source_data / item
            if not src.exists():
                for p in source_data.rglob(item):
                    if p.is_dir():
                        src = p
                        break
            dst = PASARGUARD_DATA / item
            if not src.exists():
                continue
            try:
                how = safe_replace_tree(src, dst, log=self.job.log)
                if how in ("replaced", "merged"):
                    self.job.log(f"Copied {item}/ → /var/lib/pasarguard/{item}/ ({how})")
            except Exception as exc:
                self.job.log(
                    f"Warning: could not copy {item}/ ({exc}) — continuing with "
                    "whatever assets are already on disk"
                )
        templates = PASARGUARD_DATA / "templates"
        try:
            normalize_templates_layout(templates, log=self.job.log)
        except Exception as exc:
            self.job.log(f"Warning: templates layout heal skipped — {exc}")
        for p in source_data.rglob("xray_config.json"):
            try:
                text = transform_xray_config(p.read_text(encoding="utf-8", errors="ignore"))
                dst = PASARGUARD_DATA / "xray_config.json"
                dst.write_text(text, encoding="utf-8")
                self.job.log("Copied xray_config.json → /var/lib/pasarguard/")
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to copy Marzban xray_config.json — cannot seed core/inbounds: {exc}"
                ) from exc
            break
        else:
            if not xray_config_path().is_file():
                self.job.log(
                    "Warning: no xray_config.json found in Marzban assets "
                    "(will hard-fail before panel boot if still missing)"
                )
        self._pin_xray_json_env()

    async def _safe_start_with_heal(self, *, health_max_wait: int | None = None) -> None:
        """Start PasarGuard; on transient/auth failure heal once and retry.

        Completeness asserts still run after a successful start. A second
        failure propagates unchanged so operators see the real error.
        """
        try:
            await safe_start_pasarguard(self, health_max_wait=health_max_wait)
            return
        except Exception as first:
            if not is_transient_infra_error(first):
                # Still allow one retry for generic start failures — many are infra.
                self.job.log(
                    f"Panel start failed — attempting one auto-heal retry "
                    f"({type(first).__name__}: {first})"
                )
            else:
                self.job.log(
                    f"Panel start hit transient error — auto-heal retry once: {first}"
                )

        target_db = (self.params or {}).get("target_db") or "sqlite"
        try:
            await self._stop_panel()
        except Exception as stop_exc:
            self.job.log(f"Auto-heal: panel stop note — {stop_exc}")

        if target_db in ("mysql", "mariadb", "postgresql", "timescaledb"):
            try:
                await self._ensure_target_database_stack(target_db)
            except Exception as db_exc:
                self.job.log(f"Auto-heal: DB stack note — {db_exc}")
            await self._try_sync_db_auth(target_db)

        await asyncio.sleep(3)
        await safe_start_pasarguard(self, health_max_wait=health_max_wait)

    async def _try_sync_db_auth(self, target_db: str) -> None:
        """Best-effort role/password sync so a retry can complete the transfer."""
        try:
            from app.services.db_auth import ensure_target_auth_ready
            from app.services.db_credentials import get_target_connection
            from app.services.pasarguard_ops import fetch_pasarguard_logs
            from app.services.pg_restore import is_auth_failure_text

            logs = ""
            try:
                logs = await fetch_pasarguard_logs(self, tail=120)
            except Exception:
                logs = ""
            if logs and not is_auth_failure_text(logs):
                self.job.log("Auto-heal: aligning DB credentials before panel retry")
            else:
                self.job.log("Auto-heal: DB auth failure detected — syncing roles")

            conn = get_target_connection(self.params) or {}
            password = conn.get("password") or ""
            if not password:
                return
            await ensure_target_auth_ready(
                self,
                target_db,
                password=password,
                sync_roles=True,
                refresh_pgbouncer=True,
            )
        except Exception as exc:
            self.job.log(f"Auto-heal: credential sync skipped — {exc}")

    async def _maybe_disable_nodes(self, target_db: str) -> None:
        """Optional: leave all nodes disabled after a successful Marzban migrate."""
        if not self.params.get("disable_nodes_after_migrate"):
            return
        try:
            from app.services.db_credentials import get_target_connection
            from app.services.pg_restore import _disable_nodes_after_restore

            conn = get_target_connection(self.params) or {}
            await _disable_nodes_after_restore(
                self.job,
                target_db,
                conn.get("password") or "",
                conn.get("user") or "pasarguard",
                conn.get("database") or "pasarguard",
            )
            self._nodes_disabled = True
        except Exception as e:
            self.job.log(f"Warning: could not disable nodes after migrate — {e}")
            self._nodes_disabled = False

    def _live_marzban_dump_targets(self) -> tuple[str, list[str], list[str]]:
        """(database, passwords to try, compose services to try) for live Marzban."""
        from app.services.env_migration import parse_sqlalchemy_url

        try:
            conn = get_source_connection(self.params)
        except Exception:
            conn = {}
        env_text = ""
        env_file = MARZBAN_DIR / ".env"
        if env_file.exists():
            env_text = env_file.read_text(encoding="utf-8", errors="ignore")
        parsed = parse_sqlalchemy_url(read_env_var(env_text, "SQLALCHEMY_DATABASE_URL") or "", env_text) if env_text else {}
        db = parsed.get("database") or read_env_var(env_text, "MYSQL_DATABASE") or "marzban"
        pwds: list[str] = []
        for cand in (
            conn.get("password"),
            read_env_var(env_text, "MYSQL_ROOT_PASSWORD"),
            parsed.get("password"),
            read_env_var(env_text, "MYSQL_PASSWORD"),
        ):
            if cand and cand not in pwds:
                pwds.append(cand)
        services = ["mysql", "mariadb", "db"]
        try:
            compose = next(
                (MARZBAN_DIR / n for n in ("docker-compose.yml", "docker-compose.yaml")
                 if (MARZBAN_DIR / n).exists()),
                None,
            )
            if compose:
                import re as _re

                text = compose.read_text(encoding="utf-8", errors="ignore")
                found = _re.findall(r"(?m)^  ([A-Za-z0-9_.-]+):\s*$", text)
                services = [s for s in services if s in found] + [
                    s for s in found if "sql" in s.lower() or "maria" in s.lower()
                    if s not in services
                ] or services
        except Exception:
            pass
        return db, pwds or [""], services

    async def _dump_marzban_mysql(self, work_dir: Path) -> Path:
        db_name, passwords, services = self._live_marzban_dump_targets()
        dump_path = work_dir / "marzban.sql"
        last_err = ""
        combos = [
            (svc, binary, pwd)
            for svc in services
            for binary in ("mysqldump", "mariadb-dump")
            for pwd in passwords
        ]
        for attempt in (1, 2):
            if MARZBAN_DIR.exists():
                for svc, binary, pwd in combos:
                    # Password via MYSQL_PWD env — never argv ``-p…`` (process list leak).
                    with open(dump_path, "wb") as out_fh:
                        proc = await asyncio.create_subprocess_exec(
                            "docker", "compose", "exec", "-T",
                            "-e", f"MYSQL_PWD={pwd}",
                            svc, binary, "-u", "root", "-h", "127.0.0.1",
                            "--single-transaction", "--databases", db_name,
                            cwd=str(MARZBAN_DIR),
                            stdout=out_fh,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        _, err_b = await proc.communicate()
                    if proc.returncode in (0, None) and dump_path.stat().st_size > 0:
                        if (svc, binary) != ("mysql", "mysqldump") or pwd != passwords[0]:
                            self.job.log(f"Live Marzban dump via `{svc}`/{binary} (db `{db_name}`)")
                        break
                    last_err = (
                        f"{svc}/{binary} exit={proc.returncode} "
                        + (err_b or b"").decode("utf-8", errors="ignore")[-200:]
                    )
                    try:
                        dump_path.unlink()
                    except OSError:
                        pass
            if dump_path.exists() and dump_path.stat().st_size > 0:
                break
            if attempt == 1:
                self.job.log(
                    "Auto-heal: Marzban MySQL dump missing/empty — retrying dump once..."
                )
                await asyncio.sleep(2)
                continue
            raise RuntimeError(
                "Failed to dump Marzban MySQL — check password and docker"
                + (f" ({last_err})" if last_err else "")
            )
        changed = rewrite_mysql_dump_file_for_pasarguard(dump_path, dump_path)
        size_mb = dump_path.stat().st_size / (1024 * 1024)
        self.job.log(
            f"Prepared Marzban MySQL dump ({size_mb:.1f} MB, {changed} lines rewritten)"
        )
        return dump_path

    def _result(self, method: str, target_db: str) -> dict:
        access = get_panel_access_info()
        env_text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore") if PASARGUARD_ENV.exists() else None
        port = read_env_var(env_text, "UVICORN_PORT") if env_text else None
        from app.services.pg_access import resolve_dashboard_path

        dash = resolve_dashboard_path(env_text) if env_text else (access.get("dashboard_path") or "/dashboard/")
        root = (read_env_var(env_text, "UVICORN_ROOT_PATH") or "").rstrip("/") if env_text else ""
        from app.services.pg_restore import build_transfer_summary

        landing = getattr(self, "_landing_counts", None) or {}
        stats = getattr(self, "copy_stats", None) or landing.get("landed") or {}
        out = {
            "panel_url": access.get("login_url") or get_panel_url_from_env(env_text),
            "panel_port": port or access.get("port") or "8000",
            "panel_root_path": root or access.get("root_path") or "/",
            "panel_dashboard_path": dash,
            "dashboard_path": dash,
            "login_url": access.get("login_url"),
            "root_path": access.get("root_path"),
            "subscription_mode": "native",
            "method": method,
            "target_db": target_db,
            "nodes_disabled": bool(getattr(self, "_nodes_disabled", False)),
            "copy_stats": stats,
            "verified_counts": stats,
            "transfer_summary": build_transfer_summary(stats),
        }
        if changed := getattr(self, "_flow_changed", 0):
            out["warnings"] = {
                "en": [f"PasarGuard has one VLESS flow for a whole inbound, not one for each user. {changed} user(s) "
                       "had another flow than the rest and must update their subscription once."],
                "fa": [f"در پاسارگارد flow پروتکل VLESS برای کل اینباند یکی است، نه برای هر کاربر. {changed} کاربر flow "
                       "متفاوتی داشتند و باید یک بار اشتراکشان را به‌روز کنند."],
                "ru": ["В PasarGuard flow VLESS один на весь inbound, а не у каждого пользователя. Пользователей с другим "
                       f"flow: {changed}; им нужно один раз обновить подписку."],
            }
        for lang, text in LINK_ENDINGS.items():
            out.setdefault("warnings", {}).setdefault(lang, []).append(text)
        for lang, lines in schema_upgrade.warnings(self.job, env_text or "").items():
            out.setdefault("warnings", {}).setdefault(lang, []).extend(lines)
        from app.services.migrators.panel_import import WARNINGS

        for kind in ("replaced", "self_signed", "expired"):
            if domains := (getattr(self, "_certificates", None) or {}).get(kind):
                for lang, text in WARNINGS[f"certificate_{kind}"].items():
                    out.setdefault("warnings", {}).setdefault(lang, []).append(text.format(items=", ".join(domains)))
        if getattr(self, "_panel_certificate_lost", False):
            for lang, text in WARNINGS["panel_local_only"].items():
                out.setdefault("warnings", {}).setdefault(lang, []).append(text)
        if landing:
            out["marzban_landing"] = landing
        heal = getattr(self, "_preboot_heal", None) or {}
        restored_rows = int(getattr(self, "_usage_rows_restored", 0) or 0)
        if isinstance(heal, dict) and restored_rows > 0:
            heal = dict(heal)
            left = max(0, int(heal.get("usage_rows_cleared") or 0) - restored_rows)
            heal["usage_rows_cleared"] = left
            if left == 0:
                heal["usage_tables_truncated"] = 0
            out["usage_rows_restored"] = restored_rows
        if isinstance(heal, dict) and (
            int(heal.get("usage_tables_truncated") or 0) > 0
            or int(heal.get("usage_rows_cleared") or 0) > 0
        ):
            out["usage_tables_truncated"] = int(heal.get("usage_tables_truncated") or 0)
            out["usage_rows_cleared"] = int(heal.get("usage_rows_cleared") or 0)
            out["preboot_heal"] = {
                k: int(heal.get(k) or 0)
                for k in (
                    "renamed",
                    "orphans_deleted",
                    "orphans_nulled",
                    "usage_tables_truncated",
                    "usage_rows_cleared",
                )
            }
        if self.copy_report:
            out["copy_report"] = self.copy_report
            skips = (self.copy_report or {}).get("row_skips") or {}
            if skips:
                out["skip_report"] = skips
            clears = (self.copy_report or {}).get("value_clears") or []
            if clears:
                out["value_clears"] = clears
        return out

    def _get_panel_url(self) -> str:
        env_text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore") if PASARGUARD_ENV.exists() else None
        return get_panel_url_from_env(env_text)
