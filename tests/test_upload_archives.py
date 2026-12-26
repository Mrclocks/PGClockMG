"""The start page takes whatever people have: zip, tar.gz under any name, or one gzipped dump."""
import gzip
import io
import tarfile

import pytest

from app.services import upload
from app.services.archive_guard import is_tar_or_zip


@pytest.mark.parametrize("name", ["backup.tar.gz", "backup_part_aa.zip", "marzban.tgz"])
def test_marzban_script_backup(tmp_path, monkeypatch, name):
    monkeypatch.setattr(upload, "UPLOAD_DIR", tmp_path / "up")
    path = tmp_path / name
    with tarfile.open(path, "w:gz") as tar:
        for member, text in ((".env", b"SQLALCHEMY_DATABASE_URL=sqlite:////var/lib/marzban/db.sqlite3\n"), ("note", b"x")):
            info = tarfile.TarInfo(f"opt/marzban/{member}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    result = upload.save_upload(path, name)
    assert not result.get("error")
    assert list((tmp_path / "up" / result["upload_id"] / "extracted").rglob(".env"))


def test_one_gzipped_dump_is_not_an_archive(tmp_path):
    path = tmp_path / "dump.sql.gz"
    path.write_bytes(gzip.compress(b"-- MySQL dump\n" * 100))
    assert not is_tar_or_zip(path)
