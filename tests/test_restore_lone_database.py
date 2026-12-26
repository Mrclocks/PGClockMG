"""The database file alone restores like a full backup."""
import gzip
import sqlite3

import pytest

from app.services import pg_restore

DUMP = b"-- MySQL dump 10\nCREATE TABLE `core_configs` (\n  `id` int\n);\nCREATE TABLE `users` (\n  `id` int\n);\n-- Dump completed on 2026-12-22\n"


@pytest.mark.parametrize("name, engine", [("a.sql", "mysql"), ("a.sql.gz", "mysql"), ("a.sqlite3", "sqlite")])
def test_lone_file(tmp_path, monkeypatch, name, engine):
    monkeypatch.setattr(pg_restore, "WORK_DIR", tmp_path)
    monkeypatch.setattr(pg_restore, "is_pasarguard_installed", lambda: True)
    monkeypatch.setattr(pg_restore, "get_pasarguard_db_type", lambda: engine)
    path = tmp_path / name
    if engine == "sqlite":
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE users (id int)")
            db.execute("CREATE TABLE core_configs (id int)")
    else:
        path.write_bytes(gzip.compress(DUMP) if name.endswith(".gz") else DUMP)
    found = pg_restore.analyze_pasarguard_backup(path=path)
    assert found["ok"] and found["backup_db"] == engine, found["warnings"]
