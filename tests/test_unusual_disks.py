"""Databases on another disk (link or mount), and a wizard that dies at a bad moment."""
import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from app.services import backup_stream as stream
from app.services import db_switch, panel_job_lock, rollback_point, safe_run
from app.services.migrators.base import MigrationJob
from app.services.panel_import import live
from tests.test_safe_run import _fake_install


@pytest.fixture
def linked(tmp_path, monkeypatch):
    """Engine folder, certs and .env are links to another place."""
    opt, data, db, calls = _fake_install(tmp_path, monkeypatch)
    disk = tmp_path / "disk"
    disk.mkdir()
    for path in (db, data / "certs", opt / ".env", data / "db.sqlite3"):
        path.rename(disk / path.name)
        path.symlink_to(disk / path.name)
    monkeypatch.undo()
    _patch(monkeypatch, tmp_path, opt, data, [db.resolve()], calls)
    return opt, data, db, disk


def _patch(monkeypatch, tmp_path, opt, data, dirs, calls):
    def compose(*args, timeout=0):
        calls.append(args)
        return True, "pasarguard\nmysql\n" if args[0] == "ps" else ""

    for name, value in {
        "PASARGUARD_DIR": opt, "PASARGUARD_DATA": data, "ROLLBACK_DIR": tmp_path / "rollback", "_compose": compose,
        "database_dirs": lambda: dirs, "panel_http_healthy": lambda: True, "_DISK_RESERVE": 0,
    }.items():
        monkeypatch.setattr(rollback_point, name, value)


@pytest.mark.parametrize("link_lost", [False, True])
def test_data_behind_links_comes_back(linked, link_lost):
    opt, data, db, disk = linked
    rollback_point.create("j", print)
    (db / "ibdata1").write_text("broken")
    (data / "certs" / "a.pem").unlink()
    (disk / "db.sqlite3-wal").write_text("foreign pages")
    if link_lost:
        for path in (opt / ".env", data / "db.sqlite3"):
            path.unlink()
            path.write_text("new")
    else:
        (opt / ".env").write_text("new")
        (data / "db.sqlite3").write_text("new")
    assert rollback_point.rollback("j", print) == {"ok": True}
    assert all(p.is_symlink() for p in (db, data / "certs", opt / ".env", data / "db.sqlite3"))
    assert (db / "ibdata1").read_text() == "rows"
    assert (data / "certs" / "a.pem").read_text() == "cert"
    assert (opt / ".env").read_text() == "A=1" and (data / "db.sqlite3").read_text() == "old"
    assert not (disk / "db.sqlite3-wal").exists()


@pytest.mark.parametrize("known", [True, False])
def test_a_mounted_folder_is_filled_again_in_place(tmp_path, monkeypatch, known):
    _opt, _data, db, _calls = _fake_install(tmp_path, monkeypatch)
    (db / "sub").mkdir()
    (db / "sub" / "t.ibd").write_text("table")
    rollback_point.create("j", print)
    inode = db.stat().st_ino
    if known:
        monkeypatch.setattr(rollback_point, "_mounts_in", lambda p: [db] if p == db else [])
    rename = os.rename

    def busy(a, b):
        if Path(a) == db:
            raise OSError(16, "Device or resource busy")
        rename(a, b)

    monkeypatch.setattr(rollback_point.os, "rename", busy)
    (db / "sub" / "t.ibd").write_text("broken")
    (db / "extra").write_text("half import")
    assert rollback_point.rollback("j", print)["ok"]
    assert db.stat().st_ino == inode and sorted(p.name for p in db.iterdir()) == ["ibdata1", "sub"]
    assert (db / "sub" / "t.ibd").read_text() == "table"


def test_database_dirs_follow_links(tmp_path, monkeypatch):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.setattr(rollback_point, "_database_mounts", lambda: [tmp_path / "link"])
    assert rollback_point.database_dirs() == [(tmp_path / "real").resolve()]


@pytest.fixture
def marker(tmp_path, monkeypatch):
    path = tmp_path / "marker"
    monkeypatch.setattr(panel_job_lock, "INCOMPLETE_JOB_FILE", path)
    monkeypatch.setattr(panel_job_lock, "PANEL_BUSY_FILE", tmp_path / "busy")
    monkeypatch.setattr(panel_job_lock, "_candidate_lock_paths", lambda _n, primary: [primary])
    monkeypatch.setattr(safe_run, "try_pre_restore_backup", lambda _log: None)
    return path


class Killed(BaseException):
    pass


def test_wizard_killed_while_copying_starts_the_panel_again(tmp_path, monkeypatch, marker):
    _opt, _data, db, calls = _fake_install(tmp_path, monkeypatch)
    calls2 = []
    _patch(monkeypatch, tmp_path, _opt, _data, [db], calls2)

    monkeypatch.setattr(rollback_point, "wait_databases_ready", lambda _log: True)

    def die(*_a):
        monkeypatch.setattr(rollback_point, "_compose", lambda *_a, **_k: (False, ""))  # nothing runs after a kill
        raise Killed

    copy = rollback_point._copy_tree
    monkeypatch.setattr(rollback_point, "_copy_tree", die)
    job = MigrationJob()
    with pytest.raises(Killed):
        asyncio.run(safe_run.run_with_rollback(job, kind="restore", attempt=None))
    assert marker.exists()
    monkeypatch.setattr(rollback_point, "_copy_tree", copy)
    calls2.clear()
    _patch(monkeypatch, tmp_path, _opt, _data, [db], calls2)
    assert safe_run.recover_interrupted_job()["ok"]
    assert ("start", "pasarguard", "mysql") in calls2
    assert not marker.exists() and (db / "ibdata1").read_text() == "rows"
    assert not list((tmp_path / "rollback").iterdir())


def test_a_refused_job_keeps_the_marker_of_an_unfinished_one(marker, monkeypatch):
    panel_job_lock.write_incomplete_job_marker(kind="restore", job_id="old", rollback=True)

    def full(*_a):
        raise rollback_point.RollbackUnavailable("disk")

    monkeypatch.setattr(rollback_point, "create", full)
    with pytest.raises(safe_run.SafetyBackupMissing):
        asyncio.run(safe_run.run_with_rollback(MigrationJob(), kind="restore", attempt=None))
    assert panel_job_lock.read_incomplete_job_marker()["job_id"] == "old"


def test_old_panel_is_started_after_a_crash(marker, monkeypatch):
    ran = []

    def sh(args, **_k):
        # At the moment a unit is stopped, the way back must already be on disk.
        if "disable" in args:
            assert ["systemctl", "enable", "--now", args[-1]] in panel_job_lock.read_incomplete_job_marker()["undo"]
        ran.append(args)
        return True, ""

    monkeypatch.setattr(live, "_sh", sh)
    monkeypatch.setattr(live, "compose_dir", lambda _p: None)
    panel_job_lock.write_incomplete_job_marker(kind="migrate", job_id="j", rollback=True)
    live.switch_off("s-ui", panel_job_lock.remember_undo)
    monkeypatch.setattr(rollback_point, "load", lambda _j: {"complete": True})
    monkeypatch.setattr(rollback_point, "rollback", lambda *_a, **_k: {"ok": True})
    ran.clear()
    assert safe_run.recover_interrupted_job()["ok"]
    assert ran == [["systemctl", "enable", "--now", u] for u in ("s-ui", "sing-box")]
    assert not marker.exists()


@pytest.mark.parametrize("text", [
    "The 3x-ui database has no users — nothing was changed", "SQL dump missing",
    "The upload holds no database file (SQLite or SQL dump)", "SQLite database not found in backup",
])
def test_an_empty_upload_is_not_tried_twice(text):
    assert not safe_run.worth_retry(RuntimeError(text))


# ---- database switch


def _switch(tmp_path, monkeypatch, source="sqlite", target="mysql"):
    opt = tmp_path / "opt"
    opt.mkdir()
    for name, value in {
        "PASARGUARD_DIR": opt, "PASARGUARD_ENV": opt / ".env", "SQLITE_FILE": tmp_path / "db.sqlite3",
        "SWAP_ROOT": opt / ".swap",
    }.items():
        monkeypatch.setattr(db_switch, name, value)
    monkeypatch.setattr(db_switch.compose_stack, "rewrite", lambda *_a, **_k: {"services": {}})
    (opt / ".env").write_text("A=1\n")
    (opt / "docker-compose.yml").write_text("services: {}\n")
    switch = db_switch.DatabaseSwitch(MigrationJob(), {"source_db": source, "target_db": target})
    switch.env = switch.new_env = "A=1\n"
    switch.doc = {"services": {}}
    switch.new_doc = {"services": {"mysql": {"volumes": [f"{tmp_path / 'mysql'}:/var/lib/mysql"]}}}
    switch.user = switch.password = switch.name = "a"
    work = tmp_path / "work"

    def fresh():
        (work / "data").mkdir(parents=True, exist_ok=True)
        (work / "data" / "new").write_text("new")
        return work

    return switch, fresh


@pytest.mark.parametrize("link", [False, True])
def test_older_data_in_the_target_folder_is_kept(tmp_path, monkeypatch, link):
    switch, fresh = _switch(tmp_path, monkeypatch)
    folder = tmp_path / "mysql"
    if link:
        (tmp_path / "disk").mkdir()
        folder.symlink_to(tmp_path / "disk")
    else:
        folder.mkdir()
    (folder / "ibdata1").write_text("older install")
    for _attempt in range(2):
        switch._swap_files(fresh(), True)
        assert [p.name for p in folder.iterdir()] == ["new"] and folder.is_symlink() == link
    assert (switch.set_aside / "ibdata1").read_text() == "older install"
    switch.clean_target()
    assert [p.name for p in folder.iterdir()] == ["ibdata1"] and not switch.set_aside.exists()


def test_nothing_is_copied_while_the_panel_still_runs(tmp_path, monkeypatch):
    switch, _fresh = _switch(tmp_path, monkeypatch)

    async def compose(*args, **_k):
        return args[0] != "stop", "permission denied"

    async def fine(*_a, **_k):
        return True, ""

    async def copy(*_a, **_k):
        raise AssertionError("copied")

    monkeypatch.setattr(switch, "_compose", compose)
    monkeypatch.setattr(switch, "_sh", fine)
    monkeypatch.setattr(switch, "_start_staging", fine)
    monkeypatch.setattr(db_switch, "upgrade_to_head", fine)
    monkeypatch.setattr(db_switch, "exact_copy", copy)
    with pytest.raises(RuntimeError, match="could not be stopped"):
        asyncio.run(switch.run({}))


@pytest.mark.parametrize("by_name", [True, False])
def test_a_failed_switch_never_touches_the_live_folder(tmp_path, monkeypatch, by_name):
    """The service may be called ``postgres``, or its folder be known to the rollback point only."""
    switch, fresh = _switch(tmp_path, monkeypatch, "postgresql", "timescaledb")
    live_dir = tmp_path / "pg"
    live_dir.mkdir()
    (live_dir / "PG_VERSION").write_text("live")
    volume = f"{live_dir}:/var/lib/postgresql/data"
    switch.doc = {"services": {"postgres": {"volumes": [volume if by_name else "${DATA}:/var/lib/postgresql/data"]}}}
    switch.new_doc = {"services": {"timescaledb": {"volumes": [volume]}}}
    monkeypatch.setattr(rollback_point, "load", lambda _j: {"files": [{"path": str(live_dir.resolve())}]})
    switch._swap_files(fresh(), True)
    assert not switch.set_aside and [p.name for p in live_dir.iterdir()] == ["new"]
    (live_dir / "PG_VERSION").write_text("live")  # what the rollback puts back
    switch.placed = live_dir.resolve()
    switch.clean_target()
    assert (live_dir / "PG_VERSION").exists()


def _stop_args(tmp_path, monkeypatch, compose, *, multi="", env="", answer=(True, "")):
    from app.services import multiworker_stack, pasarguard_ops, pg_restore
    from app.services.native_migration.cross_db import _stop_panel

    (tmp_path / "docker-compose.yml").write_text(compose)
    if multi:
        (tmp_path / "docker-compose.multi.yml").write_text(multi)
    (tmp_path / ".env").write_text(env)
    for module in (multiworker_stack, pasarguard_ops):
        monkeypatch.setattr(module, "PASARGUARD_DIR", tmp_path)
        monkeypatch.setattr(module, "PASARGUARD_ENV", tmp_path / ".env")
    calls = []

    async def run(_job, args, **_k):
        calls.append(args)
        return answer

    monkeypatch.setattr(pg_restore, "_run", run)

    class Migrator:
        job = MigrationJob()

    asyncio.run(_stop_panel(Migrator()))
    return calls[0][calls[0].index("stop") + 1:]


@pytest.mark.parametrize("name", ["pasarguard", "panel", "app", "pg"])
def test_the_panel_is_stopped_under_its_own_name(tmp_path, monkeypatch, name):
    # A network or volume called like another candidate is not the panel.
    compose = f"services:\n  {name}:\n    image: x\n    networks:\n      pasarguard: {{}}\nnetworks:\n  pasarguard: {{}}\n"
    assert _stop_args(tmp_path, monkeypatch, compose) == [name]


def test_multi_worker_stops_every_writer(tmp_path, monkeypatch):
    multi = "services:\n  nats:\n    image: n\n  panel:\n    image: x\n  node-worker:\n    image: x\n  scheduler:\n    image: x\n"
    stopped = _stop_args(
        tmp_path, monkeypatch, "services:\n  pasarguard:\n    image: x\n", multi=multi,
        env="UVICORN_WORKERS=4\nNATS_ENABLED=1\n",
    )
    assert stopped == ["node-worker", "scheduler", "panel"]


@pytest.mark.parametrize("compose,answer", [
    ("services:\n  panel:\n    image: x\n", (False, "timed out")),
    ("services:\n  something:\n    image: x\n", (True, "")),
])
def test_import_stops_when_the_panel_does_not(tmp_path, monkeypatch, compose, answer):
    with pytest.raises(RuntimeError, match="could not be stopped"):
        _stop_args(tmp_path, monkeypatch, compose, answer=answer)


# ---- stream


def test_a_hanging_old_connection_cannot_spoil_the_new_one(tmp_path, monkeypatch):
    monkeypatch.setattr(stream, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(stream, "STALE_WRITER_SEC", 0.05)
    monkeypatch.setattr("app.services.backup_engine.verify_backup_archive", lambda *_a, **_k: {"ok": True})
    data = os.urandom(6 << 20)
    import hashlib

    kw = {"expected_sha256": hashlib.sha256(data).hexdigest(), "expected_size": len(data)}

    async def main():
        token = stream.create_listener()["token"]
        cut = asyncio.Event()

        async def old():
            yield data[:1000]
            await cut.wait()
            raise ConnectionError("cut")

        async def new():
            yield data[:5 << 20]
            cut.set()
            await asyncio.sleep(0.1)
            assert stream.get_listener(token)["status"] == "receiving"
            assert stream.resume_offset(token)["received"] == 5 << 20
            yield data[5 << 20:]

        first = asyncio.create_task(stream.receive_stream(token, old(), **kw))
        await asyncio.sleep(0.2)
        assert (await stream.receive_stream(token, new(), **kw))["ok"]
        with pytest.raises(ConnectionError):
            await first
        assert stream.get_listener(token)["status"] == "ready"

    asyncio.run(main())


@pytest.mark.skipif(os.geteuid() != 0, reason="mounting needs root")
def test_real_bind_mount(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    (a / "in").mkdir(parents=True)
    b.mkdir()
    if subprocess.run(["mount", "--bind", str(a), str(b)], capture_output=True).returncode:
        pytest.skip("no permission to mount")
    try:
        copy = tmp_path / "copy"
        copy.mkdir()
        (copy / "f").write_text("x")
        rollback_point._swap_in(copy, b, keep_copy=True)
        assert [p.name for p in a.iterdir()] == ["f"]
    finally:
        subprocess.run(["umount", str(b)], check=True)
