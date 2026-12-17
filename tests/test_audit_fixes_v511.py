"""Regression tests for v5.1.1 verified audit bug fixes."""

from __future__ import annotations

import pytest


# ---------------------------------------------------------------------------
# CRIT-02: PostgresWriter.reset_sequence must flush _batch_buf before MAX(id)
# ---------------------------------------------------------------------------

def test_crit02_postgres_reset_sequence_flushes_batch_before_max_id():
    from app.services.native_migration.adapters import PostgresWriter

    class FakeCursor:
        def __init__(self, state):
            self.state = state
            self._last_row = None

        def execute(self, sql, params=None):
            s = str(sql)
            if "SELECT MAX(id)" in s:
                max_id = max(self.state["rows"]) if self.state["rows"] else None
                self._last_row = (max_id,)
            elif "setval(" in s:
                if "1, false" in s:
                    self.state["seq"] = 0
                else:
                    self.state["seq"] = int(params[1])
                self._last_row = (self.state["seq"],)

        def copy_expert(self, sql, stream):
            for line in stream.getvalue().splitlines():
                if not line:
                    continue
                row_id = int(line.split("\t")[0])
                self.state["rows"].append(row_id)

        def fetchone(self):
            return self._last_row

    class FakeConn:
        def __init__(self):
            self.state = {"rows": [], "seq": 0}

        def cursor(self):
            return FakeCursor(self.state)

        def commit(self):
            pass

    w = object.__new__(PostgresWriter)
    w._conn = FakeConn()
    w._bulk_load_active = True
    w._batch_buf = []
    w._batch_table = None
    w._batch_columns = None
    w._col_types = {"groups": {"id": "integer", "name": "text"}}
    w._enum_labels = {}
    w._not_null = {"groups": set()}
    w._max_len = {"groups": {}}
    w._value_clears = {}
    w._notes = []
    w._psql = None
    w._Json = None

    # Insert 730 rows in bulk mode: 500 flush on threshold, 230 remain buffered.
    for i in range(1, 731):
        w.insert("groups", ["id", "name"], (i, f"g{i}"))

    w.reset_sequence("groups")
    w.commit()

    max_id = max(w._conn.state["rows"])
    nextval = w._conn.state["seq"] + 1
    assert max_id == 730
    assert nextval > max_id, f"expected nextval ({nextval}) > max_id ({max_id})"


# ---------------------------------------------------------------------------
# CRIT-01: PostgresWriter._flush_batch_insert savepoint + row-by-row fallback
# ---------------------------------------------------------------------------

def test_crit01_postgres_flush_batch_recovers_single_bad_row():
    from psycopg2 import sql as psql
    from app.services.native_migration.adapters import PostgresWriter

    class FakeCursor:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, query, params=None):
            s = str(query)
            if s.startswith("SAVEPOINT "):
                sp = s.split(" ", 1)[1].strip()
                self.conn.savepoints[sp] = list(self.conn.uncommitted)
                return
            if s.startswith("ROLLBACK TO SAVEPOINT "):
                sp = s.split(" ", 3)[3].strip()
                self.conn.uncommitted = list(self.conn.savepoints[sp])
                self.conn.in_error = False
                return
            if s.startswith("RELEASE SAVEPOINT "):
                sp = s.split(" ", 2)[2].strip()
                self.conn.savepoints.pop(sp, None)
                return
            if self.conn.in_error:
                raise RuntimeError("current transaction is aborted")
            if params is not None:
                # Simulate execute_batch sending single-row params or list
                row_id, name = params
                if name == "BAD_ROW":
                    self.conn.in_error = True
                    raise ValueError("invalid input syntax for row")
                self.conn.uncommitted.append((row_id, name))

        def copy_expert(self, sql, stream):
            if self.conn.in_error:
                raise RuntimeError("current transaction is aborted")
            buf_rows = []
            for line in stream.getvalue().splitlines():
                if not line:
                    continue
                rid, name = line.split("\t", 1)
                if name == "BAD_ROW":
                    self.conn.in_error = True
                    raise ValueError("COPY bad row")
                buf_rows.append((int(rid), name))
            self.conn.uncommitted.extend(buf_rows)

        def mogrify(self, query, params):
            return b"INSERT"

    class FakeConn:
        def __init__(self):
            self.committed = []
            self.uncommitted = []
            self.savepoints = {}
            self.in_error = False

        def cursor(self):
            return FakeCursor(self)

        def commit(self):
            if self.in_error:
                raise RuntimeError("cannot commit aborted txn")
            self.committed.extend(self.uncommitted)
            self.uncommitted.clear()

        def rollback(self):
            self.uncommitted.clear()
            self.in_error = False

    # Monkeypatch execute_batch to iterate cur.execute(q, row) just like psycopg2
    import psycopg2.extras as _extras
    orig_exec_batch = _extras.execute_batch

    def fake_execute_batch(cur, q, argslist, page_size=100):
        for row in argslist:
            cur.execute(q, row)

    _extras.execute_batch = fake_execute_batch
    try:
        conn = FakeConn()
        w = object.__new__(PostgresWriter)
        w._conn = conn
        w._bulk_load_active = True
        w._batch_buf = []
        w._batch_table = None
        w._batch_columns = None
        w._col_types = {"groups": {"id": "integer", "name": "text"}}
        w._enum_labels = {}
        w._not_null = {"groups": set()}
        w._max_len = {"groups": {}}
        w._value_clears = {}
        notes = []
        w._log = notes.append
        w._psql = psql
        w._Json = None

        for i in range(1, 601):
            name = "BAD_ROW" if i == 300 else f"g{i}"
            w.insert("groups", ["id", "name"], (i, name))
        w.commit()

        assert len(conn.committed) == 599
        assert any("skipped 1/500" in n.lower() for n in notes)
    finally:
        _extras.execute_batch = orig_exec_batch


# ---------------------------------------------------------------------------
# CRIT-06: Cross-process .panel_busy lock seen across migrator / backup homes
# ---------------------------------------------------------------------------

def test_crit06_panel_busy_visible_across_different_backup_homes(tmp_path, monkeypatch):
    import app.services.panel_job_lock as lock

    dir_x = tmp_path / "pg-migrator"
    dir_y = tmp_path / "pg-backup"
    dir_x.mkdir()
    dir_y.mkdir()

    # Process 1 (wizard) has BACKUP_HOME=dir_x, writes .panel_busy in dir_x
    monkeypatch.setattr(lock, "BACKUP_HOME", dir_x)
    monkeypatch.setattr(lock, "BASE_DIR", dir_x)
    monkeypatch.setattr(lock, "PANEL_BUSY_FILE", dir_x / ".panel_busy")
    monkeypatch.setattr(lock, "INCOMPLETE_JOB_FILE", dir_x / ".panel_job_incomplete")
    lock.acquire_panel_busy(kind="migrate", job_id="job-cross-1")
    assert (dir_x / ".panel_busy").is_file()

    # Process 2 (backup panel) has BACKUP_HOME=dir_y, BASE_DIR=dir_y,
    # and default migrator install dir pointed at dir_x
    monkeypatch.setattr(lock, "BACKUP_HOME", dir_y)
    monkeypatch.setattr(lock, "BASE_DIR", dir_y)
    monkeypatch.setattr(lock, "PANEL_BUSY_FILE", dir_y / ".panel_busy")
    monkeypatch.setattr(lock, "INCOMPLETE_JOB_FILE", dir_y / ".panel_job_incomplete")
    monkeypatch.setattr(lock, "PG_MIGRATOR_INSTALL_DIR", dir_x)
    monkeypatch.setattr(lock, "PG_BACKUP_INSTALL_DIR", dir_y)

    busy = lock.read_panel_busy()
    assert busy is not None, "backup process should see lock written in migrator dir"
    assert busy["job_id"] == "job-cross-1"
    assert lock.is_panel_busy_locked() is True


# ---------------------------------------------------------------------------
# CRIT-07: self_uninstall uses systemd-run to escape pg-migrator cgroup
# ---------------------------------------------------------------------------

def test_crit07_self_uninstall_uses_systemd_run_and_falls_back(monkeypatch):
    import asyncio
    import shutil
    from app.services import self_uninstall as su

    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    # Case 1: systemd-run available
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else None)
    asyncio.run(su._do_uninstall(0))
    assert len(calls) == 1
    argv, _kw = calls[0]
    assert argv[0] == "/usr/bin/systemd-run" or argv[0] == "systemd-run"
    assert any(a.startswith("--unit=pg-migrator-uninstall-") for a in argv)
    assert "--collect" in argv
    assert "--no-block" in argv
    assert "bash" in argv

    # Case 2: systemd-run unavailable -> fallback to start_new_session bash
    calls.clear()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    asyncio.run(su._do_uninstall(0))
    assert len(calls) == 1
    argv2, kw2 = calls[0]
    assert argv2[0] == "bash"
    assert kw2.get("start_new_session") is True


# ---------------------------------------------------------------------------
# CRIT-08: updateStepButtons re-enables #btnStep4 when not submitting
# ---------------------------------------------------------------------------

def test_crit08_update_step_buttons_reenables_btn_step4():
    import subprocess
    from pathlib import Path

    js = (Path(__file__).resolve().parent.parent / "app/static/js/app.js").read_text(encoding="utf-8")
    # Extract updateStepButtons function and verify behavior via Node
    start = js.index("function updateStepButtons()")
    end = js.index("async function goStep(", start)
    fn_src = js[start:end]

    script = f"""
    const b4 = {{ disabled: true }};
    const state = {{ _migrateStarting: false, phase: 'migrate', currentStep: 4 }};
    const document = {{ getElementById: (id) => (id === 'btnStep4' ? b4 : null) }};
    const canProceedStep1 = () => null;
    const canProceedStep2 = () => null;
    const canProceedStep3 = () => null;
    const showStepBlock = () => {{}};
    {fn_src}
    updateStepButtons();
    if (b4.disabled !== false) {{ console.error('expected b4.disabled=false'); process.exit(1); }}
    state._migrateStarting = true;
    updateStepButtons();
    if (b4.disabled !== true) {{ console.error('expected b4.disabled=true while starting'); process.exit(2); }}
    """
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


# ---------------------------------------------------------------------------
# HIGH-03: _restore_data_files must not overwrite rewritten xray_config.json
# ---------------------------------------------------------------------------

def test_high03_restore_data_files_preserves_rewritten_xray_config(tmp_path, monkeypatch):
    from app.services import pg_restore as pr
    from app.services.migrators.base import MigrationJob

    backup_root = tmp_path / "backup"
    marz_dir = backup_root / "var" / "lib" / "marzban"
    marz_dir.mkdir(parents=True)
    (marz_dir / "xray_config.json").write_text(
        '{"log": {"access": "/var/lib/marzban/access.log"}}',
        encoding="utf-8",
    )

    pg_data = tmp_path / "pg_data"
    pg_dir = tmp_path / "pg_dir"
    pg_data.mkdir()
    pg_dir.mkdir()
    monkeypatch.setattr(pr, "PASARGUARD_DATA", pg_data)
    monkeypatch.setattr(pr, "PASARGUARD_DIR", pg_dir)

    import asyncio
    job = MigrationJob()
    asyncio.run(pr._restore_data_files(job, backup_root))

    out = (pg_data / "xray_config.json").read_text(encoding="utf-8")
    assert "/var/lib/pasarguard/access.log" in out
    assert "/var/lib/marzban/" not in out


# ---------------------------------------------------------------------------
# HIGH-11: find_user_by_uuid O(1) lookup when uuid_index is a dict + no dupes
# ---------------------------------------------------------------------------

def test_high11_hiddify_find_user_by_uuid_no_full_scan_and_no_duplicates():
    import asyncio
    from uuid import UUID
    from app.services.migrators.hiddify_pg_import import IMPORT_SCRIPT

    # Extract find_user_by_uuid from IMPORT_SCRIPT
    start = IMPORT_SCRIPT.index("async def find_user_by_uuid(")
    end = IMPORT_SCRIPT.index("async def build_uuid_index(", start)
    fn_src = IMPORT_SCRIPT[start:end]
    ns = {"UUID": UUID}
    exec(fn_src, ns)
    find_user_by_uuid = ns["find_user_by_uuid"]

    class CountingDB:
        def __init__(self):
            self.exec_calls = 0

        async def execute(self, *args, **kwargs):
            self.exec_calls += 1
            raise AssertionError("DB full-table scan should not run when uuid_index dict is provided")

    db = CountingDB()
    uid1 = UUID("11111111-1111-1111-1111-111111111111")
    uid2 = UUID("22222222-2222-2222-2222-222222222222")
    idx = {}

    # Missing user: must return None without querying DB
    assert asyncio.run(find_user_by_uuid(db, uid1, idx)) is None
    assert db.exec_calls == 0

    # After creating user, script inserts into uuid_index; second lookup finds it (no duplicate)
    fake_user = {"id": 42, "username": "alice"}
    idx[str(uid1).lower()] = fake_user
    assert asyncio.run(find_user_by_uuid(db, uid1, idx)) is fake_user
    assert asyncio.run(find_user_by_uuid(db, uid2, idx)) is None
    assert db.exec_calls == 0
    assert "uuid_index[str(uid).lower()] = user" in IMPORT_SCRIPT


# ---------------------------------------------------------------------------
# HIGH-26 (+ HIGH-08): start_migration returns immediately; safety backup runs
# inside background task before any migration step, with busy lock held.
# ---------------------------------------------------------------------------

def test_high26_start_migration_nonblocking_and_ordered(monkeypatch):
    import asyncio
    import time
    from unittest.mock import patch
    from app.services import orchestrator as orch

    events = []
    backup_release = None

    async def _run():
        nonlocal backup_release
        orch._active_jobs.clear()
        backup_started = asyncio.Event()
        backup_release = asyncio.Event()

        class FakeMigrator:
            def __init__(self, job, params):
                self.job = job
                self.params = params

            async def run(self, params):
                events.append("migrator_run")
                return {"ok": True}

        async def fake_to_thread(fn, *a, **k):
            if fn is orch.try_pre_restore_backup:
                events.append("safety_start")
                backup_started.set()
                await backup_release.wait()
                events.append("safety_end")
                return {"backup_id": "pre1", "path": "/tmp/pre1.zip"}
            return None

        with patch.dict(orch.MIGRATORS, {"marzban": FakeMigrator}, clear=False), \
             patch.object(orch.asyncio, "to_thread", side_effect=fake_to_thread), \
             patch.object(orch, "acquire_panel_busy", side_effect=lambda **k: events.append("acquire_busy")), \
             patch.object(orch, "release_panel_busy", side_effect=lambda **k: events.append("release_busy")), \
             patch.object(orch, "write_incomplete_job_marker", side_effect=lambda **k: events.append("write_marker")), \
             patch.object(orch, "clear_incomplete_job_marker", side_effect=lambda **k: events.append("clear_marker")):
            # start_migration must return immediately without blocking on backup_release!
            job = await asyncio.wait_for(
                orch.start_migration({"source_panel": "marzban"}),
                timeout=0.5,
            )
            assert job.job_id in orch._active_jobs
            assert "acquire_busy" in events
            await asyncio.wait_for(backup_started.wait(), timeout=1.0)
            assert "migrator_run" not in events
            backup_release.set()
            for _ in range(50):
                if job.status in ("success", "error"):
                    break
                await asyncio.sleep(0.02)
            assert job.status == "success"
            assert events.index("acquire_busy") < events.index("safety_start")
            assert events.index("safety_end") < events.index("migrator_run")
            assert events.index("migrator_run") < events.index("release_busy")
            orch._active_jobs.clear()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# HIGH-27: get_marzban_db_type ignores commented sample MySQL/MariaDB lines
# ---------------------------------------------------------------------------

def test_high27_get_marzban_db_type_ignores_comments(tmp_path, monkeypatch):
    from app.services import prerequisites as pre

    marz_dir = tmp_path / "marzban"
    marz_data = tmp_path / "marzban_data"
    marz_dir.mkdir()
    marz_data.mkdir()
    (marz_dir / ".env").write_text(
        "# SQLALCHEMY_DATABASE_URL = 'mysql+pymysql://marzban:pass@127.0.0.1/marzban'\n"
        "# MYSQL_ROOT_PASSWORD = secret\n"
        "# mariadb sample\n"
        "SQLALCHEMY_DATABASE_URL = 'sqlite:////var/lib/marzban/db.sqlite3'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pre, "MARZBAN_DIR", marz_dir)
    monkeypatch.setattr(pre, "MARZBAN_DATA", marz_data)

    assert pre.get_marzban_db_type() == "sqlite"


# ---------------------------------------------------------------------------
# HIGH-34: #chkAutoRestoreOnStream uses visible ios-toggle-track markup
# ---------------------------------------------------------------------------

def test_high34_auto_restore_toggle_uses_visible_ios_markup():
    from pathlib import Path

    html_src = (Path(__file__).resolve().parent.parent / "app/static/index.html").read_text(encoding="utf-8")
    idx = html_src.index("chkAutoRestoreOnStream")
    snippet = html_src[max(0, idx - 150) : idx + 500]
    assert "ios-toggle-track" in snippet
    assert "ios-toggle-thumb" in snippet
    assert "chkAutoRestoreOnStreamLabel" in snippet
    assert "chkAutoRestoreOnStreamHint" in snippet
    assert "toggle-ui" not in snippet
    assert "checked" in snippet


# ---------------------------------------------------------------------------
# HIGH-36 (cache): index.html and backup.html stamp APP_VERSION on /static/?v=
# ---------------------------------------------------------------------------

def test_high36_static_asset_version_stamped_at_serve_time():
    import app.main as wizard_main
    import app.backup_main as backup_main

    wiz_resp = wizard_main._render_html_with_version(wizard_main.STATIC_DIR / "index.html")
    wiz_html = wiz_resp.body.decode("utf-8")
    assert f"/static/css/style.css?v={wizard_main.APP_VERSION}" in wiz_html
    assert f"/static/js/app.js?v={wizard_main.APP_VERSION}" in wiz_html
    assert "?v=4.5.8" not in wiz_html

    bk_resp = backup_main._render_backup_html()
    bk_html = bk_resp.body.decode("utf-8")
    assert f"/static/js/backup.js?v={backup_main.APP_VERSION}" in bk_html
    assert "?v=4.6.0" not in bk_html
    assert "?v=4.5.8" not in bk_html


# ---------------------------------------------------------------------------
# CRIT-05: Marzban _finalize_env_after_convert preserves pristine target DB
# credentials captured before Marzban .env merge, while keeping merged keys.
# ---------------------------------------------------------------------------

def test_crit05_marzban_finalize_keeps_pristine_target_password(tmp_path, monkeypatch):
    import asyncio
    from app.services.migrators import marzban as mz
    from app.services.migrators.base import MigrationJob

    pg_dir = tmp_path / "pasarguard"
    marz_dir = tmp_path / "marzban"
    backup_dir = tmp_path / "backups"
    pg_dir.mkdir()
    marz_dir.mkdir()
    backup_dir.mkdir()

    pg_env_path = pg_dir / ".env"
    pg_env_path.write_text(
        "SQLALCHEMY_DATABASE_URL = 'postgresql+asyncpg://pasarguard:TARGET_SECRET@127.0.0.1:5432/pasarguard'\n"
        "POSTGRES_USER = 'pasarguard'\n"
        "POSTGRES_PASSWORD = 'TARGET_SECRET'\n"
        "POSTGRES_DB = 'pasarguard'\n"
        "PASARGUARD_DB_ENGINE = 'postgresql'\n",
        encoding="utf-8",
    )
    (marz_dir / ".env").write_text(
        "SQLALCHEMY_DATABASE_URL = 'mysql+pymysql://marzban:MARZBAN_OLD_PASS@127.0.0.1:3306/marzban'\n"
        "MYSQL_ROOT_PASSWORD = 'MARZBAN_OLD_PASS'\n"
        "UVICORN_PORT = 8443\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(mz, "PASARGUARD_ENV", pg_env_path)
    monkeypatch.setattr(mz, "MARZBAN_DIR", marz_dir)
    monkeypatch.setattr(mz, "BACKUP_DIR", backup_dir)
    monkeypatch.setattr(mz, "pin_xray_json_env", lambda **k: None)

    job = MigrationJob()
    migrator = mz.MarzbanMigrator(
        job,
        {"source_panel": "marzban", "source_db": "mysql", "target_db": "postgresql"},
    )
    # Simulate _migrate capturing pristine env BEFORE _apply_live_marzban_env
    migrator._capture_pristine_target_env()
    asyncio.run(migrator._apply_live_marzban_env("postgresql"))
    # Snapshot taken after merge (existing behavior for _force_env_sqlite)
    post_merge_snapshot = pg_env_path.read_text(encoding="utf-8")
    # Finalize with no explicit target password in params
    asyncio.run(migrator._finalize_env_after_convert("postgresql", post_merge_snapshot))

    final_env = pg_env_path.read_text(encoding="utf-8")
    assert "TARGET_SECRET" in final_env
    assert "MARZBAN_OLD_PASS" not in final_env
    assert "8443" in final_env


# ---------------------------------------------------------------------------
# HIGH-01: sync_alembic_for_startup passes _allow_live_alembic_heal=True for
# the PasarGuard target DB, while source guard remains intact.
# ---------------------------------------------------------------------------

def test_high01_sync_alembic_for_startup_passes_allow_live_flag(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.services import pasarguard_ops as ops
    from app.services.migrators.base import MigrationJob

    captured = {}

    async def fake_read_ver(migrator, target_db):
        return "old_unknown_rev"

    async def fake_heads(migrator):
        return ["new_head_rev"]

    async def fake_known(migrator, rev):
        return False

    async def fake_heal(migrator, target_db, conn, missing_revision=None):
        captured["conn"] = dict(conn)
        return True

    async def fake_upgrade(*args, **kwargs):
        return None

    monkeypatch.setattr(ops, "read_target_alembic_version", fake_read_ver)
    monkeypatch.setattr(ops, "get_alembic_head_revisions", fake_heads)
    monkeypatch.setattr(ops, "_revision_known_to_pasarguard", fake_known)
    monkeypatch.setattr(ops, "heal_unknown_alembic_revision", fake_heal)
    monkeypatch.setattr(ops, "_run_alembic_upgrade_head_with_heal", fake_upgrade)

    migrator = SimpleNamespace(
        job=MigrationJob(),
        params={"target_db": "postgresql", "target_db_name": "pasarguard"},
    )
    asyncio.run(ops.sync_alembic_for_startup(migrator, "postgresql", data_filled=True))
    assert captured.get("conn", {}).get("_allow_live_alembic_heal") is True


# ---------------------------------------------------------------------------
# HIGH-19: _prepare_target_for_migration preserves user/job option flags
# (e.g. skip_bad_user_rows=False) without retaining stale connection keys.
# ---------------------------------------------------------------------------

def test_high19_prepare_target_preserves_user_option_flags(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.services.native_migration import cross_db as cdb
    from app.services.migrators.base import MigrationJob
    import app.services.db_auth as db_auth

    async def fake_ensure_admin(migrator, target_db, **kwargs):
        return {
            "host": "127.0.0.1",
            "port": 5432,
            "user": "pasarguard",
            "password": "new_target_pwd",
            "database": "pasarguard",
        }

    async def fake_ensure_db(migrator, target_db):
        return None

    monkeypatch.setattr(cdb, "_ensure_db_running", fake_ensure_db)
    monkeypatch.setattr(db_auth, "ensure_target_auth_ready", fake_ensure_admin)

    migrator = SimpleNamespace(
        job=MigrationJob(),
        params={
            "source_db": "sqlite",
            "target_db": "postgresql",
            "target_db_password": "stale_password",
            "skip_bad_user_rows": False,
            "stronger_heal": True,
            "source_panel": "marzban",
        },
    )
    asyncio.run(cdb._prepare_target_for_migration(migrator, "postgresql"))
    assert migrator.params["target_db_password"] == "new_target_pwd"
    assert migrator.params.get("skip_bad_user_rows") is False
    assert migrator.params.get("stronger_heal") is True
    assert migrator.params.get("source_panel") == "marzban"


# ---------------------------------------------------------------------------
# HIGH-29: pg-redirect mapping skips empty and "/" old paths
# ---------------------------------------------------------------------------

def test_high29_pg_redirect_mapping_skips_empty_and_root_old_path(tmp_path):
    import json
    from tools.pg_redirect.mapping import load_path_index, normalize_mapping_file

    mp = tmp_path / "mapping.json"
    mp.write_text(
        json.dumps({
            "version": 1,
            "mappings": {
                "u1": {
                    "old_subscription_url": "",
                    "old_paths": ["/old/u1", "/"],
                    "new_subscription_url": "/sub/secret_u1",
                },
                "u2": {
                    "old_subscription_url": "/",
                    "new_subscription_url": "/sub/secret_u2",
                },
            },
        }),
        encoding="utf-8",
    )

    norm = normalize_mapping_file(mp)
    assert norm["mappings"]["u1"]["old_subscription_url"] == ""
    idx = load_path_index(mp)
    assert "/" not in idx
    assert idx.get("/old/u1") == "/sub/secret_u1"


# ---------------------------------------------------------------------------
# CRIT-04: pg-redirect _read_request drains HTTP headers before responding
# ---------------------------------------------------------------------------

def test_crit04_pg_redirect_drains_request_headers():
    import asyncio
    from tools.pg_redirect.server import _read_request

    async def _run():
        reader = asyncio.StreamReader()
        reader.feed_data(
            b"GET /sub/old123 HTTP/1.1\r\n"
            b"Host: example.com\r\n"
            b"User-Agent: v2rayNG/1.8\r\n"
            b"Accept: */*\r\n"
            b"\r\n"
        )
        reader.feed_eof()
        method, path = await _read_request(reader)
        assert (method, path) == ("GET", "/sub/old123")
        # All header bytes must be drained so closing the socket won't send TCP RST
        remaining = await reader.read()
        assert remaining == b"", f"unread header bytes remained: {remaining!r}"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# HIGH-33 (part 3): backup panel security headers + auth throttle + pruning
# ---------------------------------------------------------------------------

def test_high33_backup_security_headers_and_setup_throttle(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.backup_main as bm
    from app.services import backup_auth as ba

    monkeypatch.setattr(ba, "BACKUP_PASSWORD_FILE", tmp_path / ".password")
    monkeypatch.setattr(ba, "BACKUP_SECRET_FILE", tmp_path / ".session_secret")
    monkeypatch.setattr(ba, "BACKUP_SETUP_TOKEN_FILE", tmp_path / ".setup_token")
    ba._LOGIN_HITS.clear()
    ba._LOGIN_LOCK_UNTIL.clear()
    ba.issue_setup_token()

    client = TestClient(bm.app)
    r = client.get("/api/setup/status")
    assert r.status_code == 200
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    assert r.headers.get("referrer-policy") == "same-origin"
    assert "content-security-policy" not in {k.lower() for k in r.headers.keys()}

    # Repeated bad setup_token attempts trigger 429
    statuses = []
    for _ in range(9):
        resp = client.post(
            "/api/setup/password",
            json={
                "password": "StrongPassword!123",
                "password_confirm": "StrongPassword!123",
                "setup_token": "wrong-token",
            },
        )
        statuses.append(resp.status_code)
    assert 429 in statuses

    # Verify stale entries are pruned when exceeding _LOGIN_MAX_KEYS
    monkeypatch.setattr(ba, "_LOGIN_MAX_KEYS", 2)
    ba._LOGIN_HITS.clear()
    ba._LOGIN_LOCK_UNTIL.clear()
    for i in range(5):
        ba._LOGIN_HITS[f"old-{i}"] = [1.0]
    ba.login_is_throttled("fresh-ip")
    assert len(ba._LOGIN_HITS) == 0
    ba._LOGIN_HITS.clear()
    ba._LOGIN_LOCK_UNTIL.clear()


# ---------------------------------------------------------------------------
# MED-09: non-ASCII session cookie returns False (401, not 500) and concurrent
# exclusive set_password returns "password_already_set" (not "weak_password:...").
# ---------------------------------------------------------------------------

def test_med09_non_ascii_cookie_and_concurrent_password_set(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.backup_main as bm
    from app.services import backup_auth as ba

    monkeypatch.setattr(ba, "BACKUP_PASSWORD_FILE", tmp_path / ".password")
    monkeypatch.setattr(ba, "BACKUP_SECRET_FILE", tmp_path / ".session_secret")
    monkeypatch.setattr(ba, "BACKUP_SETUP_TOKEN_FILE", tmp_path / ".setup_token")
    ba._LOGIN_HITS.clear()
    ba._LOGIN_LOCK_UNTIL.clear()

    # Non-ASCII cookie must return False, never raise UnicodeEncodeError
    assert ba.session_cookie_valid("سلام.امضا") is False

    # Concurrent setup race: password_is_set() False initially, but exclusive open hits FileExistsError
    tok = ba.issue_setup_token()
    monkeypatch.setattr(ba, "password_is_set", lambda: False)
    (tmp_path / ".password").write_text("already-there\n", encoding="utf-8")
    monkeypatch.setattr(ba, "clear_empty_password_file", lambda: None)
    client = TestClient(bm.app)
    resp = client.post(
        "/api/setup/password",
        json={
            "password": "StrongPassword!123",
            "password_confirm": "StrongPassword!123",
            "setup_token": tok,
        },
    )
    assert resp.status_code == 400
    assert resp.json().get("detail") == "password_already_set"

















