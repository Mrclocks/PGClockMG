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
    import importlib
    import app.config as cfg
    import app.services.panel_job_lock as lock

    dir_x = tmp_path / "pg-migrator"
    dir_y = tmp_path / "pg-backup"
    dir_x.mkdir()
    dir_y.mkdir()

    try:
        # Process 1 (wizard) has BACKUP_HOME=dir_x, writes .panel_busy in dir_x
        monkeypatch.setenv("PG_MIGRATOR_HOME", str(dir_x))
        monkeypatch.setenv("PG_BACKUP_HOME", str(dir_x))
        importlib.reload(cfg)
        importlib.reload(lock)
        lock.acquire_panel_busy(kind="migrate", job_id="job-cross-1")
        assert (dir_x / ".panel_busy").is_file()

        # Process 2 (backup panel) has BACKUP_HOME=dir_y, BASE_DIR=dir_y,
        # and default migrator install dir pointed at dir_x
        monkeypatch.setenv("PG_MIGRATOR_HOME", str(dir_y))
        monkeypatch.setenv("PG_BACKUP_HOME", str(dir_y))
        importlib.reload(cfg)
        monkeypatch.setattr(cfg, "PG_MIGRATOR_INSTALL_DIR", dir_x, raising=False)
        monkeypatch.setattr(cfg, "PG_BACKUP_INSTALL_DIR", dir_y, raising=False)
        importlib.reload(lock)

        busy = lock.read_panel_busy()
        assert busy is not None, "backup process should see lock written in migrator dir"
        assert busy["job_id"] == "job-cross-1"
        assert lock.is_panel_busy_locked() is True
    finally:
        (dir_x / ".panel_busy").unlink(missing_ok=True)
        monkeypatch.delenv("PG_MIGRATOR_HOME", raising=False)
        monkeypatch.delenv("PG_BACKUP_HOME", raising=False)
        importlib.reload(cfg)
        importlib.reload(lock)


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






