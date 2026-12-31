"""A backup of an older panel, or of one with other names, restored over a fresh install."""

import asyncio
from pathlib import Path

import pytest

from app.services import pasarguard_ops, pg_restore, rollback_point
from app.services.migrators.base import MigrationJob

LIVE = (
    "DB_NAME=pasarguard\nDB_USER=pasarguard\nDB_PASSWORD=new\nMYSQL_ROOT_PASSWORD=new\n"
    'SQLALCHEMY_DATABASE_URL="mysql+asyncmy://pasarguard:new@127.0.0.1:3306/pasarguard"\n'
)
OLD = LIVE.replace("pasarguard", "mypanel").replace("new", "old")


class _Proc:
    def __init__(self, out=b"", code=0):
        self.out, self.returncode = out, code

    async def communicate(self, input=None):
        return self.out, b""


def _restore_mysql(tmp_path, monkeypatch, *, service="mysql", refuse=()):
    """Run the restore against a fake server; what it was told, in order."""
    dump = tmp_path / "db_backup.sql"
    dump.write_text(
        "-- MySQL dump\nCREATE DATABASE `mypanel`;\nUSE `mypanel`;\n"
        "CREATE TABLE `users` (`id` int, CONSTRAINT `1` FOREIGN KEY (`id`) REFERENCES `a` (`id`));\n"
        "CREATE TABLE `admins` (`id` int, CONSTRAINT `1` FOREIGN KEY (`id`) REFERENCES `a` (`id`));\n",
        encoding="utf-8",
    )
    calls = []

    async def run(_job, cmd, **_kw):
        calls.append(("sql", cmd[cmd.index("-u") + 1], cmd[-1]))
        return (False, "ERROR 1045 (28000): Access denied") if cmd[cmd.index("-u") + 1] in refuse else (True, "")

    async def spawn(*cmd, stdin=None, **_kw):
        if stdin is not None and hasattr(stdin, "read"):
            calls.append(("import", cmd[-1], stdin.read().decode()))
        return _Proc()

    async def value(result):
        return result

    monkeypatch.setattr(pg_restore, "_run", run)
    monkeypatch.setattr(pg_restore.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(pg_restore.asyncio, "sleep", lambda *_a: value(None))
    monkeypatch.setattr(pg_restore, "_communicate_with_timeout", lambda *_a, **_k: value((0, "")))
    monkeypatch.setattr(pg_restore, "_detect_db_container", lambda *_a: value(service))
    monkeypatch.setattr(pg_restore, "_compose", lambda *_a, **_k: value((True, "")))
    monkeypatch.setattr(pg_restore, "_read_mysql_container_init_env", lambda *_a: value({}))
    monkeypatch.setattr(pg_restore, "_resolve_mysql_client_bins", lambda *_a: value([service]))
    monkeypatch.setattr(pg_restore, "_sync_mysql_passwords", lambda *_a, **_k: value(True))
    asyncio.run(pg_restore._restore_mysql(MigrationJob("t"), tmp_path, service, LIVE, OLD, dump=dump))
    assert [p.name for p in tmp_path.iterdir()] == ["db_backup.sql"]
    return calls


def test_mysql_restore_starts_from_an_empty_database_of_this_server(tmp_path, monkeypatch):
    empty, load = _restore_mysql(tmp_path, monkeypatch)
    assert empty == ("sql", "root", "DROP DATABASE IF EXISTS `pasarguard`; CREATE DATABASE `pasarguard`;")
    assert load[:2] == ("import", "pasarguard")
    assert "mypanel" not in load[2]


def test_nothing_is_imported_by_a_user_that_could_not_empty_the_database(tmp_path, monkeypatch):
    calls = _restore_mysql(tmp_path, monkeypatch, refuse=("root",))
    assert [c[0] for c in calls][-2:] == ["sql", "import"]
    assert calls[-2][1] == "pasarguard"
    assert sum(c[0] == "import" for c in calls) == 1


@pytest.mark.parametrize("service, renamed", [("mysql", True), ("mariadb", False)])
def test_foreign_key_names_change_only_where_they_must_be_unique(tmp_path, monkeypatch, service, renamed):
    text = _restore_mysql(tmp_path, monkeypatch, service=service)[-1][2]
    assert ("`1_2`" in text) is renamed


@pytest.mark.parametrize("env, expected", [
    (LIVE, ("pasarguard", "pasarguard")),
    (LIVE.replace("DB_NAME=pasarguard", "DB_NAME=other"), ("pasarguard", "pasarguard")),
    ('SQLALCHEMY_DATABASE_URL="postgresql+asyncpg://me:x@127.0.0.1:6432/panel"\n', ("me", "panel")),
    ('DB_USER=app\nSQLALCHEMY_DATABASE_URL="mysql+asyncmy://root:x@127.0.0.1/panel"\n', ("app", "panel")),
    ("DB_NAME=a\nDB_USER=b\n", ("b", "a")),
    ('SQLALCHEMY_DATABASE_URL="sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3"\n', (None, None)),
])
def test_names_the_installed_panel_uses(env, expected):
    assert pg_restore.live_database_identity(env) == expected


def test_heal_marks_the_step_that_failed_not_the_first_one():
    log = (
        "INFO  [alembic.runtime.migration] Running upgrade a1 -> aaaaaaaaaaa1, one\n"
        "INFO  [alembic.runtime.migration] Running upgrade c1, c2 -> aaaaaaaaaaa2, merge\n"
        "INFO  [alembic.runtime.migration] Running upgrade aaaaaaaaaaa2 -> aaaaaaaaaaa3, two\n"
        "(1050, \"Table 'x' already exists\")\n"
    )
    assert pasarguard_ops._parse_upgrade_target_revision(log) == "aaaaaaaaaaa3"


def test_mysql_schema_revision_is_really_read(monkeypatch):
    seen = []

    async def spawn(*cmd, **_kw):
        seen.append(cmd)
        return _Proc(b"1a2b3c4d5e6f\n")

    monkeypatch.setattr(pasarguard_ops.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(pasarguard_ops, "resolve_db_service", lambda _db: "mysql")
    monkeypatch.setattr(pasarguard_ops, "_target_conn", lambda _m: {"user": "root", "password": "x", "database": "panel"})
    assert asyncio.run(pasarguard_ops.read_target_alembic_version(None, "mysql")) == "1a2b3c4d5e6f"
    assert seen[0][-1] == "SELECT version_num FROM `panel`.alembic_version LIMIT 1"


def test_a_row_that_exists_twice_is_not_a_schema_that_exists():
    text = (
        "sqlalchemy.exc.IntegrityError: UniqueViolationError: duplicate key value violates "
        'unique constraint "users_pkey"\nDETAIL:  Key (id)=(1) already exists.'
    )
    assert not pasarguard_ops._is_duplicate_schema_error(text)
    assert pasarguard_ops._is_duplicate_schema_error('relation "api_keys" already exists')


@pytest.mark.parametrize("error, tip", [
    ("(1061, \"Duplicate key name 'ix_users'\")", True),
    ("(1050, \"Table 'api_keys' already exists\")", True),
    ("(1062, \"Duplicate entry 'a' for key 'b'\")", False),
])
def test_error_page_says_what_to_do_about_different_versions(error, tip):
    explain = pg_restore.explain_restore_error(
        RuntimeError(f"Failed to sync Alembic before PasarGuard startup.\n{error}"), "mysql", "mysql",
    )
    assert ("same version" in str(explain)) is tip


def test_rollback_does_not_wait_for_a_panel_that_was_down_before(tmp_path, monkeypatch):
    opt, data, db = tmp_path / "opt", tmp_path / "data", tmp_path / "db"
    for folder in (opt, data, db):
        folder.mkdir()
    (opt / ".env").write_text("A=1")
    monkeypatch.setattr(rollback_point, "PASARGUARD_DIR", opt)
    monkeypatch.setattr(rollback_point, "PASARGUARD_DATA", data)
    monkeypatch.setattr(rollback_point, "ROLLBACK_DIR", tmp_path / "rollback")
    monkeypatch.setattr(rollback_point, "_compose", lambda *a, **_k: (True, "mysql\n" if a[0] == "ps" else ""))
    monkeypatch.setattr(rollback_point, "_redirect_files", lambda: [])
    monkeypatch.setattr(rollback_point, "_redirect_active", lambda: False)
    monkeypatch.setattr(rollback_point, "_redirect_back", lambda _a: None)
    monkeypatch.setattr(rollback_point, "_sh", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(rollback_point, "database_dirs", lambda: [db])
    monkeypatch.setattr(rollback_point, "panel_http_healthy", lambda: False)
    monkeypatch.setattr(rollback_point, "_DISK_RESERVE", 0)
    log = []
    rollback_point.create("j", log.append)
    (opt / ".env").write_text("A=2")
    assert rollback_point.rollback("j", log.append, health_timeout=0) == {"ok": True}
    assert Path(opt / ".env").read_text() == "A=1"
    assert "not answering before" in log[-1]
