"""Defects found by reviewing the 5.3.0 changes."""
import asyncio
import gzip
import json
import sqlite3
import zipfile

import pytest

from app.services import backup_check, backup_engine, backup_settings, core_certs_panel
from app.services.backup_crypt import encrypt_copy
from app.services.backup_parts import assemble_part_paths
from app.services.detect_upload import dump_cut_off, identify_database, identify_folder
from app.services.migrators import panel_import
from app.services.migrators.base import MigrationJob
from app.services.upload_bundle import save_bundle_slot


@pytest.fixture
def backup(tmp_path):
    path = tmp_path / "pgclockmg-1.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("db_backup.sql", "x" * 5000)
        zf.writestr(".env", "A=1")
    return path


@pytest.mark.parametrize("pieces", [1, 2, 3])
def test_backup_with_a_password_asks_for_it_on_the_restore_screen(tmp_path, backup, pieces):
    locked = encrypt_copy(backup, "secret", tmp_path / "locked.zip")
    data = locked.read_bytes()
    size = len(data) // pieces + 1
    items = []
    for i in range(pieces):
        name = f"b-{i + 1}-{pieces}.zip" if pieces > 1 else "b.zip"
        (tmp_path / name).write_bytes(data[i * size:(i + 1) * size])
        items.append((name, tmp_path / name))
    result = assemble_part_paths(items)
    assert result["needs_password"]
    from app.services.upload import unlock_upload

    assert unlock_upload(result["upload_id"], "secret")["analysis"]


def test_numbered_steps_explain_a_password(tmp_path, backup):
    locked = encrypt_copy(backup, "secret", tmp_path / "locked.zip")
    assert "password" in save_bundle_slot("b1", "bundle_zip", locked, "locked.zip", panel_id="marzban")["error"]


def test_plain_split_backup_with_one_file_still_joins(tmp_path):
    whole = tmp_path / "w.zip"
    with zipfile.ZipFile(whole, "w") as zf:
        zf.writestr("db_backup.sql", "-- x\n" * 4000)
    data = whole.read_bytes()
    items = []
    for i in range(2):
        path = tmp_path / f"b-{i + 1}-2.zip"
        path.write_bytes(data[i * 10000:(i + 1) * 10000] if i == 0 else data[10000:])
        items.append((path.name, path))
    assert assemble_part_paths(items)["assembled_from_parts"]


DUMP = "-- MySQL dump 10.13\n" + "".join(
    f"CREATE TABLE `{t}` (\n  `id` int,\n  `status` int\n);\n" for t in ("core_configs", "client_templates", "users")
) + "INSERT INTO `users` VALUES (1,1);\n" * 5000


def test_half_a_gzip_dump_is_recognised_and_refused(tmp_path):
    import random

    noise = "".join(random.Random(1).choices("abcdefghij", k=200_000))
    whole = gzip.compress((DUMP + "-- " + noise + "\n-- Dump completed\n").encode())
    path = tmp_path / "db.sql.gz"
    path.write_bytes(whole)
    assert not dump_cut_off(path)
    path.write_bytes(whole[: len(whole) // 2])
    assert identify_folder(tmp_path)["panel"] == "pasarguard"
    assert dump_cut_off(path)


def certs(entry):
    return {"inbounds": [{"tag": "t", "streamSettings": {"tlsSettings": {"certificates": [entry]}}}]}


def test_client_ca_and_inline_keys_are_not_replaced(tmp_path, monkeypatch):
    monkeypatch.setattr(core_certs_panel, "CERTS", tmp_path / "certs")
    monkeypatch.setattr(core_certs_panel, "OUTSIDE", tmp_path / "certs/outside")
    ca = tmp_path / "ca.pem"
    ca.write_text("ca")
    for entry in ({"usage": "verify", "certificateFile": str(ca)}, {"certificateFile": str(ca), "key": ["k"]}):
        report = {"moved": [], "placeholder": []}
        assert not core_certs_panel.repair(certs(entry), "c", report)
    copy = tmp_path / "certs/outside/root/ca.pem"
    copy.parent.mkdir(parents=True)
    copy.write_text("ca")
    entry = {"usage": "verify", "certificateFile": "/root/ca.pem"}
    assert core_certs_panel.repair(certs(entry), "c", report)
    assert entry == {"usage": "verify", "certificateFile": str(copy)}


def test_telegram_keeps_receiving_scheduled_backups_after_the_update(tmp_path, monkeypatch):
    file = tmp_path / "settings.json"
    monkeypatch.setattr(backup_settings, "BACKUP_SETTINGS_FILE", file)
    old = {"version": 2, "telegram": {"enabled": True}, "schedule": {"send_telegram": False}}
    file.write_text(json.dumps(old))
    assert backup_settings.load_settings()["schedule"]["send_telegram"]
    backup_settings.update_settings({"schedule": {"send_telegram": False}})  # now a real choice
    assert not backup_settings.load_settings()["schedule"]["send_telegram"]
    file.write_text(json.dumps(old | {"telegram": {"enabled": False}}))
    assert not backup_settings.load_settings()["schedule"]["send_telegram"]


def test_wizard_sees_the_backup_panels_files(tmp_path, monkeypatch, backup):
    own, panel = tmp_path / "own", tmp_path / "pg-backup"
    own.mkdir()
    (panel / "backups").mkdir(parents=True)
    backup.rename(panel / "backups" / backup.name)
    monkeypatch.setattr(backup_engine, "BACKUP_DIR", own)
    monkeypatch.setattr(backup_engine, "PG_BACKUP_INSTALL_DIR", panel)
    folders = backup_engine.server_backup_dirs()
    assert [b["id"] for b in backup_engine.list_backup_files(folders)] == ["pgclockmg-1"]
    assert backup_engine.resolve_backup_path("pgclockmg-1", folders)
    assert backup_engine.resolve_backup_path("pgclockmg-1") is None


@pytest.mark.parametrize("text, engine", [
    ("-- MySQL dump 10.13\n", "mysql"), ("-- MariaDB dump 10.19\n", "mariadb"),
    ("-- PostgreSQL database dump\n", "postgresql"),
    ("-- PostgreSQL database dump\nCREATE EXTENSION timescaledb;", "timescaledb"),
])
def test_engine_of_a_backup_without_manifest(tmp_path, text, engine):
    (tmp_path / "db_backup.sql").write_text(text)
    assert backup_check._engine_of(tmp_path / "db_backup.sql") == engine


def _base(tmp_path, monkeypatch, errors):
    calls = []

    async def upgrade(_m, url, _folder, tries=1):
        calls.append(url)
        if url.endswith("new.sqlite3"):
            with sqlite3.connect(tmp_path / "new.sqlite3") as db:
                db.execute("CREATE TABLE users (id)")

    async def copy(*_a, **_k):
        if errors:
            raise RuntimeError(errors.pop(0))

    async def running(*_a):
        pass

    monkeypatch.setattr("app.services.db_switch.upgrade_to_head", upgrade)
    monkeypatch.setattr("app.services.native_migration.model_copy.exact_copy", copy)
    monkeypatch.setattr("app.services.native_migration.cross_db._ensure_db_running", running)
    mig = panel_import.PanelImportMigrator(MigrationJob(), {"target_db": "sqlite"})
    asyncio.run(mig._base_database("", tmp_path / "new.sqlite3"))
    return calls


def test_installed_panels_admins_are_never_dropped_silently(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="nothing was replaced"):
        _base(tmp_path, monkeypatch, ["access denied", "access denied"])


def test_older_schema_is_upgraded_and_read_again(tmp_path, monkeypatch):
    assert len(_base(tmp_path, monkeypatch, ["schema versions differ"])) == 2


def test_a_panel_that_never_started_blocks_nothing(tmp_path, monkeypatch):
    assert len(_base(tmp_path, monkeypatch, ["no such table: alembic_version"])) == 1


def test_wizard_port_comes_from_its_service(tmp_path, monkeypatch):
    from app import config

    unit = tmp_path / "unit"
    unit.write_text("[Service]\nEnvironment=PG_MIGRATOR_PORT=9443\n")
    monkeypatch.setattr(config, "Path", lambda _p: unit)
    assert config.installed_wizard_port() == 9443


def test_dump_file_alone_is_still_identified(tmp_path):
    path = tmp_path / "a.sql"
    path.write_text(DUMP)
    assert identify_database(path)["users"] == 5000
