"""Backups: never half-written, provably restorable, protected outside the server."""
import io
import json
import sqlite3
import zipfile

import pytest

from app.services import backup_check, backup_crypt, backup_engine


def make_backup(path, users=3, claimed=None):
    db = path.with_suffix(".db")
    with sqlite3.connect(db) as c:
        for table in ("users", "nodes", "admins", "inbounds", "hosts", "groups"):
            c.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY)')
        c.executemany("INSERT INTO users VALUES (?)", [(i,) for i in range(users)])
    c.close()
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(".env", "SQLALCHEMY_DATABASE_URL=sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3\n")
        zf.write(db, "db.sqlite3")
        zf.writestr("pgclockmg-manifest.json", json.dumps(
            {"db_type": "sqlite", "counts": {"users": users if claimed is None else claimed, "nodes": 0}}))
    db.unlink()
    return path


def test_restore_test_accepts_a_good_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_check, "WORK_DIR", tmp_path)
    result = backup_check.restore_test(make_backup(tmp_path / "a.zip"))
    assert result["ok"] is True and result["counts"]["users"] == 3
    assert not list(tmp_path.glob("pg-backup-test-*"))


def test_restore_test_finds_missing_users(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_check, "WORK_DIR", tmp_path)
    result = backup_check.restore_test(make_backup(tmp_path / "a.zip", users=3, claimed=300))
    assert result["ok"] is False and "users" in result["error"]


def test_a_test_that_cannot_run_does_not_blame_the_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_check, "WORK_DIR", tmp_path)
    monkeypatch.setattr(backup_check, "_live_image", lambda _e: (_ for _ in ()).throw(OSError("no docker")))
    path = tmp_path / "p.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("db_backup.sql", "-- x")
        zf.writestr("pgclockmg-manifest.json", '{"db_type": "postgresql"}')
    assert backup_check.restore_test(path)["ok"] is None


def test_uploaded_backup_joins_the_list_only_when_valid(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_engine, "BACKUP_DIR", tmp_path / "b")
    good = make_backup(tmp_path / "a.zip")
    added = backup_engine.add_backup_file(io.BytesIO(good.read_bytes()))
    assert [b["id"] for b in backup_engine.list_backup_files()] == [added["id"]]
    assert backup_engine.list_backup_files()[0]["manifest"]["counts"]["users"] == 3
    with pytest.raises(ValueError):
        backup_engine.add_backup_file(io.BytesIO(good.read_bytes()[:-300]))
    assert len(list((tmp_path / "b").iterdir())) == 2  # the good one and its sidecar


def test_protected_copy_opens_only_with_its_password(tmp_path):
    source = make_backup(tmp_path / "pgclockmg-1.zip")
    locked = backup_crypt.encrypt_copy(source, "پسورد 1", tmp_path / "locked.zip")
    assert backup_crypt.is_encrypted(locked) and not backup_crypt.is_encrypted(source)
    assert b"SQLALCHEMY" not in locked.read_bytes()
    with pytest.raises(backup_crypt.WrongPassword):
        backup_crypt.decrypt(locked, "wrong", tmp_path / "out.zip")
    assert backup_crypt.decrypt(locked, "پسورد 1", tmp_path / "out.zip").read_bytes() == source.read_bytes()


def test_locked_upload_opens_without_a_second_upload(tmp_path, monkeypatch):
    from app.services import upload

    monkeypatch.setattr(upload, "UPLOAD_DIR", tmp_path / "up")
    locked = backup_crypt.encrypt_copy(make_backup(tmp_path / "pgclockmg-1.zip"), "pw", tmp_path / "locked.zip")
    first = upload.save_upload(locked, "locked.zip")
    assert first["needs_password"] and "analysis" not in first
    with pytest.raises(backup_crypt.WrongPassword):
        upload.unlock_upload(first["upload_id"], "no")
    opened = upload.unlock_upload(first["upload_id"], "pw")
    assert opened["analysis"] and not (tmp_path / "up" / first["upload_id"]).exists()


def test_telegram_gets_the_protected_copy(tmp_path):
    from app.services import backup_telegram as tg

    source = make_backup(tmp_path / "pgclockmg-1.zip")
    with tg._outgoing_file(source, {}) as plain:
        assert plain == source
    with tg._outgoing_file(source, {"encrypt_password": "pw"}) as out:
        assert out.name == source.name and backup_crypt.is_encrypted(out)
    assert not out.exists()


def test_password_is_never_sent_to_the_browser():
    from app.services.backup_settings import public_settings

    shown = public_settings({"telegram": {"encrypt_password": "secret-pw"}})
    assert shown["telegram"]["encrypt_password_set"] is True
    assert "secret-pw" not in json.dumps(shown)
