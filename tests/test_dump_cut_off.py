"""A dump that stops in the middle is refused before anything is touched."""
import gzip

import pytest

from app.services.backup_analyzer import analyze_upload_directory
from app.services.detect_upload import dump_cut_off, identify_database

MYSQL = "-- MySQL dump 10.13  Distrib 8.4\nCREATE TABLE `users` (\n  `id` int,\n  `status` int\n);\nCREATE TABLE `proxies` (\n  `id` int\n);\nCREATE TABLE `inbounds` (\n  `id` int\n);\n"
PG = "--\n-- PostgreSQL database dump\n--\n\nCREATE TABLE public.users (\n    id integer\n);\n"


@pytest.mark.parametrize("text, cut", [
    (MYSQL, True), (MYSQL + "-- Dump completed on 2026-12-22\n", False),
    ("/*M!999999\\- enable the sandbox mode */ \n-- MariaDB dump 10.19\n", True),
    (PG, True), (PG + "--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict abc\n", False),
    ("CREATE TABLE users (id int);\n", False),
])
def test_cut_off(tmp_path, text, cut):
    plain, packed = tmp_path / "a.sql", tmp_path / "a.sql.gz"
    plain.write_text(text)
    packed.write_bytes(gzip.compress(text.encode()))
    assert dump_cut_off(plain) is cut and dump_cut_off(packed) is cut


def test_upload_is_refused_with_a_reason(tmp_path):
    (tmp_path / "extracted").mkdir()
    (tmp_path / "extracted" / "db_backup.sql").write_text(MYSQL)
    found = analyze_upload_directory(tmp_path)
    assert found["panel_hint"] == "marzban" and not found["backup_ok"]
    assert "fa" in found["missing"][0]


def test_cut_off_pasarguard_dump_is_not_called_marzban(tmp_path):
    dump = tmp_path / "db_backup.sql"
    dump.write_text("-- MySQL dump 10\nCREATE TABLE `client_templates` (\n  `id` int\n);\nCREATE TABLE `core_configs` (\n  `id` int\n);\n")
    assert identify_database(dump)["panel"] == "pasarguard"
