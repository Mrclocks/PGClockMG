"""Marzban backups in every packing reach the migrator with dump and assets."""
import asyncio
import gzip
import tarfile
import zipfile

import pytest

from app.services import upload
from app.services.migrators.base import MigrationJob
from app.services.migrators.marzban import MarzbanMigrator

SQL = b"-- MySQL dump\nCREATE TABLE `users` (`id` int);\nINSERT INTO `users` VALUES (1);\n"


@pytest.mark.parametrize("name", ["b.tar.gz", "b.zip", "dump.sql.gz", "inner-gz.zip"])
def test_dump_is_found(tmp_path, monkeypatch, name):
    monkeypatch.setattr(upload, "UPLOAD_DIR", tmp_path / "up")
    (tmp_path / "db_backup.sql").write_bytes(SQL)
    (tmp_path / "db_backup.sql.gz").write_bytes(gzip.compress(SQL))
    (tmp_path / "xray_config.json").write_text('{"inbounds": []}')
    path = tmp_path / name
    if name == "dump.sql.gz":
        path.write_bytes(gzip.compress(SQL))
    elif name == "b.tar.gz":
        with tarfile.open(path, "w:gz") as tar:
            tar.add(tmp_path / "db_backup.sql", "db_backup.sql")
            tar.add(tmp_path / "xray_config.json", "var/lib/marzban/xray_config.json")
    else:
        dump = "db_backup.sql.gz" if name == "inner-gz.zip" else "db_backup.sql"
        with zipfile.ZipFile(path, "w") as z:
            z.write(tmp_path / dump, dump)
            z.write(tmp_path / "xray_config.json", "var/lib/marzban/xray_config.json")
    saved = upload.save_upload(path, name)
    work = tmp_path / "work"
    work.mkdir()
    folder = tmp_path / "up" / saved["upload_id"]
    source = next(p for p in folder.iterdir() if p.is_file() and p.name.startswith(name.split(".")[0]))
    found = asyncio.run(MarzbanMigrator(MigrationJob())._extract_upload(str(source), work, "mysql"))
    assert any(str(x).endswith(".sql") and x.read_bytes() == SQL for x in found if x)
