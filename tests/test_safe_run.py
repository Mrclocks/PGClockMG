"""A failed job must leave the previous panel running; a second try is automatic."""

import asyncio
import threading

import pytest

from app.services import rollback_point, safe_run
from app.services.migrators.base import MigrationJob


@pytest.fixture
def world(monkeypatch):
    log = []
    main_thread = threading.get_ident()

    def safety(_log):
        assert threading.get_ident() != main_thread, "backup must not block the event loop"
        log.append("safety")
        return {"backup_id": "b1", "path": "/x/b1.zip"}

    monkeypatch.setattr(safe_run, "try_pre_restore_backup", safety)
    monkeypatch.setattr(safe_run, "write_incomplete_job_marker", lambda **k: log.append(("mark", k.get("rollback", False))))
    monkeypatch.setattr(safe_run, "clear_incomplete_job_marker", lambda **k: log.append("unmark"))
    monkeypatch.setattr(safe_run, "read_incomplete_job_marker", lambda: None)
    monkeypatch.setattr(safe_run, "put_marker_back", lambda _m, **k: log.append("unmark"))
    monkeypatch.setattr(rollback_point, "create", lambda job_id, _log: log.append("point") or {"job_id": job_id})
    monkeypatch.setattr(rollback_point, "prune", lambda everything=False: log.append("discard"))
    monkeypatch.setattr(
        rollback_point, "rollback",
        lambda job_id, _log, keep=False, **k: log.append(("rollback", keep)) or {"ok": True},
    )
    return log


def run(attempt, **kw):
    job = MigrationJob()
    return job, asyncio.run(safe_run.run_with_rollback(job, kind="restore", attempt=attempt, **kw))


def test_success_orders_backup_then_point_then_work(world):
    async def attempt(stronger):
        world.append(("work", stronger))
        return {"users": 3}

    _job, result = run(attempt)
    assert world == ["safety", ("mark", False), "point", ("mark", True), ("work", False), "discard", "unmark"]
    assert result == {"users": 3, "pre_restore_backup": {"backup_id": "b1", "path": "/x/b1.zip"}, "attempts": 1}


def test_first_failure_rolls_back_and_retries_stronger(world):
    async def attempt(stronger):
        if not stronger:
            raise RuntimeError("panel did not start")
        return {}

    job, result = run(attempt)
    assert result["attempts"] == 2
    assert ("rollback", True) in world and world[-2:] == ["discard", "unmark"]


def test_second_failure_leaves_old_panel_and_raises(world):
    async def attempt(_stronger):
        raise RuntimeError("panel did not start")

    with pytest.raises(RuntimeError):
        run(attempt)
    assert [x for x in world if x[0] == "rollback"] == [("rollback", True), ("rollback", False)]


def test_bad_input_is_not_retried(world):
    async def attempt(_stronger):
        raise RuntimeError("No space left on device")

    with pytest.raises(RuntimeError):
        run(attempt)
    assert [x for x in world if x[0] == "rollback"] == [("rollback", False)]


def test_nothing_runs_without_a_rollback_point(world, monkeypatch):
    def no_disk(*_a):
        raise rollback_point.RollbackUnavailable("free 1 MB")

    monkeypatch.setattr(rollback_point, "create", no_disk)
    calls = []

    async def attempt(_stronger):
        calls.append(1)
        return {}

    with pytest.raises(safe_run.SafetyBackupMissing, match="Nothing was changed"):
        run(attempt)
    assert not calls
    _job, result = run(attempt, allow_without_rollback=True)
    assert calls == [1] and result["attempts"] == 1


def test_failed_rollback_keeps_the_marker_for_the_next_start(world, monkeypatch):
    monkeypatch.setattr(rollback_point, "rollback", lambda *a, **k: {"ok": False, "reason": "disk"})

    async def attempt(_stronger):
        raise RuntimeError("panel did not start")

    with pytest.raises(RuntimeError):
        run(attempt)
    assert "unmark" not in world


def _fake_install(tmp_path, monkeypatch, running="pasarguard\nmysql\n"):
    opt, data, db = tmp_path / "opt", tmp_path / "data", tmp_path / "mysql"
    for p in (opt, data / "certs", db):
        p.mkdir(parents=True)
    (opt / ".env").write_text("A=1")
    (opt / "docker-compose.yml").write_text("services: {}")
    (data / "db.sqlite3").write_text("old")
    (data / "certs" / "a.pem").write_text("cert")
    (db / "ibdata1").write_text("rows")
    calls = []

    def compose(*args, timeout=0):
        calls.append(args[0])
        return True, running if args[0] == "ps" else ""

    monkeypatch.setattr(rollback_point, "PASARGUARD_DIR", opt)
    monkeypatch.setattr(rollback_point, "PASARGUARD_DATA", data)
    monkeypatch.setattr(rollback_point, "ROLLBACK_DIR", tmp_path / "rollback")
    monkeypatch.setattr(rollback_point, "_compose", compose)
    monkeypatch.setattr(rollback_point, "database_dirs", lambda: [db])
    monkeypatch.setattr(rollback_point, "panel_http_healthy", lambda: True)
    monkeypatch.setattr(rollback_point, "_DISK_RESERVE", 0)
    return opt, data, db, calls


def test_rollback_point_brings_every_file_back(tmp_path, monkeypatch):
    opt, data, db, calls = _fake_install(tmp_path, monkeypatch)
    rollback_point.create("job1", print)
    assert calls.index("stop") < calls.index("start")
    (opt / ".env").write_text("A=2")
    (opt / "docker-compose.multi.yml").write_text("new")
    (data / "db.sqlite3").write_text("new")
    (data / "db.sqlite3-wal").write_text("new pages")
    (data / "certs" / "a.pem").unlink()
    (db / "ibdata1").write_text("half imported")
    assert rollback_point.rollback("job1", print) == {"ok": True}
    assert (opt / ".env").read_text() == "A=1"
    assert not (opt / "docker-compose.multi.yml").exists()
    assert (data / "db.sqlite3").read_text() == "old"
    assert not (data / "db.sqlite3-wal").exists()
    assert (data / "certs" / "a.pem").read_text() == "cert"
    assert (db / "ibdata1").read_text() == "rows"
    assert rollback_point.load("job1") is None


def test_rollback_can_be_repeated_when_kept(tmp_path, monkeypatch):
    opt, _data, db, _calls = _fake_install(tmp_path, monkeypatch)
    rollback_point.create("job1", print)
    for _ in range(2):
        (db / "ibdata1").write_text("broken")
        assert rollback_point.rollback("job1", print, keep=True)["ok"]
        assert (db / "ibdata1").read_text() == "rows"


def test_no_space_changes_nothing(tmp_path, monkeypatch):
    _opt, _data, _db, calls = _fake_install(tmp_path, monkeypatch)
    monkeypatch.setattr(rollback_point, "_DISK_RESERVE", 1 << 60)
    with pytest.raises(rollback_point.RollbackUnavailable):
        rollback_point.create("job1", print)
    assert "stop" not in calls


def test_a_slow_panel_does_not_bring_the_old_copy_back_later(world, monkeypatch):
    monkeypatch.setattr(rollback_point, "rollback", lambda *_a, **_k: {
        "ok": False, "reason": "panel_not_healthy", "files_restored": True})

    async def attempt(_stronger):
        raise RuntimeError("panel did not start")

    with pytest.raises(RuntimeError):
        run(attempt)
    assert world[-1] == "unmark"


def test_copy_of_an_unfinished_rollback_outlives_the_next_job(tmp_path, monkeypatch):
    _opt, _data, db, _calls = _fake_install(tmp_path, monkeypatch)
    rollback_point.create("job1", print)
    copy_tree = rollback_point._copy_tree

    def disk_error(*_a):
        raise OSError("I/O error")

    monkeypatch.setattr(rollback_point, "_copy_tree", disk_error)
    assert not rollback_point.rollback("job1", print)["ok"]
    monkeypatch.setattr(rollback_point, "_copy_tree", copy_tree)
    db.mkdir(exist_ok=True)
    rollback_point.create("job2", print)
    assert rollback_point.load("job1") and rollback_point.load("job2")
    assert rollback_point.rollback("job1", print)["ok"]
    assert (db / "ibdata1").read_text() == "rows"
    rollback_point.prune(everything=True)
    assert not list((tmp_path / "rollback").iterdir())


def test_unhealthy_panel_leaves_a_copy_the_next_job_may_drop(tmp_path, monkeypatch):
    _fake_install(tmp_path, monkeypatch)
    rollback_point.create("job1", print)
    monkeypatch.setattr(rollback_point, "panel_http_healthy", lambda: False)
    outcome = rollback_point.rollback("job1", print, health_timeout=0)
    assert outcome["files_restored"] and rollback_point.load("job1")
    assert rollback_point.still_needed() == []


@pytest.mark.parametrize("url, refused", [("postgresql+asyncpg://u:p@127.0.0.1/db", True), ("sqlite:///x", False)])
def test_no_rollback_point_without_the_database_folder(tmp_path, monkeypatch, url, refused):
    (tmp_path / ".env").write_text(f'SQLALCHEMY_DATABASE_URL="{url}"\n')
    calls = []
    monkeypatch.setattr(rollback_point, "PASARGUARD_DIR", tmp_path)
    monkeypatch.setattr(rollback_point, "_compose", lambda *a, **_k: calls.append(a) or (True, ""))
    if refused:
        with pytest.raises(rollback_point.RollbackUnavailable):
            rollback_point.database_dirs()
        assert ("up", "--no-start", "--no-recreate") in calls
    else:
        assert rollback_point.database_dirs() == []


def test_lock_of_a_reused_process_number_is_dead(tmp_path, monkeypatch):
    from app.services import panel_job_lock as lock

    path = tmp_path / ".panel_busy"
    monkeypatch.setattr(lock, "PANEL_BUSY_FILE", path)
    monkeypatch.setattr(lock, "_candidate_lock_paths", lambda *_a: [path])
    lock.acquire_panel_busy(kind="restore", job_id="j")
    assert lock.is_panel_busy_locked()
    path.write_text(path.read_text().replace('"process": "', '"process": "other-boot'))
    assert not lock.is_panel_busy_locked()


def test_lock_of_a_killed_process_is_dead_at_once():
    import os
    import signal
    import subprocess

    from app.services import panel_job_lock as lock

    child = subprocess.Popen(["sleep", "60"])
    info = {"process": lock._process_identity(child.pid)}
    assert lock._owner_alive(info, child.pid)
    child.send_signal(signal.SIGKILL)
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # dead, not yet collected
    assert not lock._owner_alive(info, child.pid)
    child.wait()


def test_rollback_covers_the_service_for_old_links(tmp_path, monkeypatch):
    from app.services import redirect_ops

    _fake_install(tmp_path, monkeypatch)
    etc, code, unit = tmp_path / "etc-redirect", tmp_path / "opt-redirect", tmp_path / "pg-redirect.service"
    for name, path in (("CONFIG_DIR", etc), ("INSTALL_ROOT", code), ("SERVICE_FILE", unit)):
        monkeypatch.setattr(redirect_ops, name, str(path))
    calls = []
    monkeypatch.setattr(rollback_point, "_sh", lambda cmd, **_k: calls.append(cmd[1:]) or (etc.exists(), ""))

    etc.mkdir()
    (etc / "mapping.json").write_text("old")
    unit.write_text("old")
    rollback_point.create("job1", print)
    (etc / "mapping.json").write_text("new")
    code.mkdir()
    assert rollback_point.rollback("job1", print)["ok"]
    assert (etc / "mapping.json").read_text() == unit.read_text() == "old" and not code.exists()
    assert ["restart", "pg-redirect"] in calls

    import shutil
    shutil.rmtree(etc)
    unit.unlink()
    calls.clear()
    rollback_point.create("job2", print)
    etc.mkdir()
    unit.write_text("new")
    assert rollback_point.rollback("job2", print)["ok"]
    assert not etc.exists() and not unit.exists()
    assert ["disable", "--now", "pg-redirect"] in calls and ["restart", "pg-redirect"] not in calls
