"""A backup of a newer PasarGuard is refused before anything is touched, and the panel's
user search index survives the replacement of its users."""

import asyncio
import gzip
import sqlite3

import pytest

from app.services import newer_backup
from app.services import pasarguard_ops as ops
from app.services.migrators import panel_import
from app.services.migrators.base import MigrationJob
from app.services.pg_restore import _RestoreMini, explain_restore_error

PG = """CREATE TABLE public.alembic_version (
    version_num character varying(32) NOT NULL
);
{groups}COPY public.admins (id, note) FROM stdin;
1\t('1a2b3c4d5e6f')
\\.
COPY public.alembic_version (version_num) FROM stdin;
e4b8a1c6d2f7
\\.
"""
MYSQL = """INSERT INTO `alembic_version` VALUES ('e4b8a1c6d2f7');
CREATE TABLE `groups` (
  `id` int NOT NULL
);
"""
MARIADB = MYSQL.replace("VALUES (", "VALUES\n(")


@pytest.mark.parametrize("text, revision", [
    (PG.format(groups="CREATE TABLE public.groups (\n"), "e4b8a1c6d2f7"),
    (PG.format(groups=""), None),  # Marzban: its unknown revisions are bridged, not refused
    (PG.format(groups="CREATE TABLE public.groups (\n").replace("e4b8a1c6d2f7\n", ""), None),
    ("INSERT INTO public.alembic_version (version_num) VALUES ('ab12');\nCREATE TABLE public.groups (\n", "ab12"),
    (MYSQL, "e4b8a1c6d2f7"), (MARIADB, "e4b8a1c6d2f7"),
])
def test_revision_in_a_dump(tmp_path, text, revision):
    plain, packed = tmp_path / "db.sql", tmp_path / "db.sql.gz"
    plain.write_text(text)
    packed.write_bytes(gzip.compress(text.encode()))
    assert newer_backup.pasarguard_revision(plain) == revision
    assert newer_backup.pasarguard_revision(packed) == revision


def _panel(path, revision="e4b8a1c6d2f7"):
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE groups (id INTEGER PRIMARY KEY); CREATE TABLE alembic_version (version_num);"
            f"INSERT INTO alembic_version VALUES ('{revision}');"
        )
    return path


def _known(monkeypatch, *revisions):
    async def alembic(_m, _cmd, revision, **_k):
        return (True, "Rev:") if revision in revisions else (False, "Can't locate revision identified by 'x'")

    monkeypatch.setattr(ops, "_run_pasarguard_alembic", alembic)


def test_newer_sqlite_backup_is_refused_and_a_known_one_is_not(tmp_path, monkeypatch):
    path, mini = _panel(tmp_path / "db.sqlite3"), _RestoreMini(MigrationJob(), {})
    _known(monkeypatch, "e4b8a1c6d2f7")
    asyncio.run(newer_backup.refuse_newer_backup(mini, path))
    _known(monkeypatch)
    with pytest.raises(newer_backup.NewerBackup) as refused:
        asyncio.run(newer_backup.refuse_newer_backup(mini, path))
    told = explain_restore_error(refused.value)
    assert "newer PasarGuard" in told["en"] and "جدیدتری" in told["fa"]


def test_unreadable_backup_is_left_to_the_restore_itself(tmp_path, monkeypatch):
    path = tmp_path / "db.sqlite3"
    path.write_bytes(b"SQLite format 3\0broken")
    asyncio.run(newer_backup.refuse_newer_backup(_RestoreMini(MigrationJob(), {}), path))


def test_a_newer_schema_is_never_stamped_as_the_current_one(tmp_path, monkeypatch):
    _known(monkeypatch)
    path = _panel(tmp_path / "db.sqlite3")
    conn = {"sqlite_path": str(path), "_allow_live_alembic_heal": True}
    with pytest.raises(newer_backup.NewerBackup):
        asyncio.run(ops.heal_unknown_alembic_revision(
            _RestoreMini(MigrationJob(), {}), "sqlite", conn, missing_revision="e4b8a1c6d2f7"))
    assert ops.read_sqlite_alembic_version(path) == "e4b8a1c6d2f7"


SEARCH = """
CREATE TABLE users (id INTEGER PRIMARY KEY, username, note);
CREATE TABLE hosts (id INTEGER PRIMARY KEY);
CREATE TABLE admins (id INTEGER PRIMARY KEY);
CREATE VIRTUAL TABLE users_search_fts USING fts5(username, note, content='users', content_rowid='id');
CREATE TRIGGER users_search_ai AFTER INSERT ON users BEGIN
  INSERT INTO users_search_fts(rowid, username, note) VALUES (new.id, new.username, new.note); END;
CREATE TRIGGER users_search_ad AFTER DELETE ON users BEGIN
  INSERT INTO users_search_fts(users_search_fts, rowid, username, note)
  VALUES ('delete', old.id, old.username, old.note); END;
INSERT INTO users (username) VALUES ('old1'), ('old2');
INSERT INTO hosts VALUES (1);
INSERT INTO admins VALUES (1);
"""


def test_replacing_the_users_keeps_the_search_index_working(tmp_path, monkeypatch):
    land = tmp_path / "new.sqlite3"

    async def upgrade(*_a, **_k):
        with sqlite3.connect(land) as db:
            db.executescript(SEARCH)

    async def nothing(*_a, **_k):
        pass

    monkeypatch.setattr("app.services.db_switch.upgrade_to_head", upgrade)
    monkeypatch.setattr("app.services.native_migration.model_copy.exact_copy", nothing)
    monkeypatch.setattr("app.services.native_migration.cross_db._ensure_db_running", nothing)
    mig = panel_import.PanelImportMigrator(MigrationJob(), {"target_db": "sqlite"})
    assert asyncio.run(mig._base_database("", land)) == 2
    db = sqlite3.connect(land)
    assert [db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("users", "hosts", "admins")] == [0, 0, 1]
    db.execute("INSERT INTO users (username) VALUES ('fresh')")
    db.execute("INSERT INTO users_search_fts(users_search_fts) VALUES ('integrity-check')")
    hits = "SELECT count(*) FROM users_search_fts WHERE users_search_fts MATCH ?"
    assert [db.execute(hits, (w,)).fetchone()[0] for w in ("fresh", "old1")] == [1, 0]
