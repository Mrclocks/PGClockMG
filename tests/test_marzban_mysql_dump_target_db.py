"""Marzban MySQL dump must land in the client-selected PasarGuard DB.

User report: Marzban(MySQL) → PasarGuard(MySQL) finished without error, but
only core config arrived — no users/hosts. The dump's ``CREATE DATABASE``/
``USE`` lines diverted rows away from the database the panel boots on.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.env_migration import (  # noqa: E402
    pick_marzban_db_from_mysql_dump,
)
from app.services.migrators.base import MigrationJob  # noqa: E402
from app.services.migrators.marzban import MarzbanMigrator  # noqa: E402

MARZBAN_DUMP = """-- MySQL dump 10.13
/*!40101 SET NAMES utf8mb4 */;
SET @@GLOBAL.GTID_PURGED=/*!80000 '+'*/ '';
--
-- Current Database: `marzban`
--
/*!40000 DROP DATABASE IF EXISTS `marzban`*/;
CREATE DATABASE /*!32312 IF NOT EXISTS*/ `marzban` /*!40100 DEFAULT CHARACTER SET utf8mb4 */ /*!80016 DEFAULT ENCRYPTION='N' */;
USE `marzban`;
CREATE TABLE `admins` (`id` int NOT NULL);
CREATE TABLE `users` (`id` int NOT NULL, `username` varchar(34));
INSERT INTO `users` VALUES (1,'a'),(2,'b'),(3,'c');
INSERT INTO `admins` VALUES (1);
"""

ALL_DBS_DUMP = """-- dump --all-databases
CREATE DATABASE /*!32312 IF NOT EXISTS*/ `mysql`;
USE `mysql`;
CREATE TABLE `user` (`Host` char(255));
INSERT INTO `user` VALUES ('localhost');
CREATE DATABASE /*!32312 IF NOT EXISTS*/ `marzban_db`;
USE `marzban_db`;
CREATE TABLE `users` (`id` int);
CREATE TABLE `admins` (`id` int);
INSERT INTO `users` VALUES (1),(2);
CREATE DATABASE /*!32312 IF NOT EXISTS*/ `sys`;
USE `sys`;
CREATE TABLE `sys_config` (`variable` varchar(128));
"""


def test_pick_marzban_sql_prefers_file_with_users(tmp_path):
    (tmp_path / "a_mysql.sql").write_text(
        "CREATE TABLE `user` (`Host` char(255));\nINSERT INTO `user` VALUES ('x');\n"
    )
    sub = tmp_path / "db-backup"
    sub.mkdir()
    (sub / "marzban.sql").write_text(MARZBAN_DUMP)
    m = MarzbanMigrator(MigrationJob(job_id="pick"), {"target_db": "mysql"})
    assert m._pick_marzban_sql(tmp_path) == sub / "marzban.sql"


def test_post_boot_refuses_core_only_result():
    m = MarzbanMigrator(MigrationJob(job_id="shape"), {"target_db": "mysql"})
    m._expected_dump_counts = {"users": 3}
    with pytest.raises(RuntimeError, match="3 users"):
        m._assert_pasarguard_shape_ready(
            {"inbounds": 4, "core_configs": 1},
            tables_present={"users", "inbounds", "core_configs"},
            engine="mysql",
        )


def _mk_sqlite(path, users):
    import sqlite3

    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
    c.executemany("INSERT INTO users (username) VALUES (?)", [(f"u{i}",) for i in range(users)])
    c.commit()
    c.close()


def test_other_databases_in_the_dump_stay_out_of_staging(tmp_path):
    from app.services.native_migration.sql_staging import write_mysql_dump_for_staging

    dump = tmp_path / "all.sql"
    dump.write_text(
        "CREATE DATABASE `shop`;\nUSE `shop`;\nCREATE TABLE `orders` (`id` int);\nINSERT INTO `orders` VALUES (1);\n"
        "CREATE DATABASE `marzban`;\nUSE `marzban`;\nCREATE TABLE `users` (`id` int);\n"
        "INSERT INTO `users` VALUES (1,'marzban_ali');\nCREATE TABLE `admins` (`id` int);\n"
    )
    text = write_mysql_dump_for_staging(dump, "pgmig_x")[0].read_text()
    assert "marzban_ali" in text and "orders" not in text and "USE" not in text


def test_auto_pick_prefers_sql_over_stale_sqlite(tmp_path):
    """User report: success card showed admins=1, inbounds=13, core=1, no users —
    a stale db.sqlite3 next to marzban.sql was migrated instead of the dump."""
    sq = tmp_path / "db.sqlite3"
    _mk_sqlite(sq, 0)
    sql = tmp_path / "marzban.sql"
    sql.write_text(MARZBAN_DUMP)
    m = MarzbanMigrator(MigrationJob(job_id="pick-src"), {"target_db": "mysql", "source_db": "sqlite"})
    assert m._auto_pick_source("sqlite", "mysql", sq, sql) == "mysql"
    assert m.params["source_db"] == "mysql"
    assert m._expected_dump_counts == {"users": 3}


def test_auto_pick_keeps_sqlite_when_it_has_the_users(tmp_path):
    sq = tmp_path / "db.sqlite3"
    _mk_sqlite(sq, 5)
    sql = tmp_path / "other.sql"
    sql.write_text("CREATE TABLE `x` (`id` int);\n")
    m = MarzbanMigrator(MigrationJob(job_id="pick-src2"), {"target_db": "mysql"})
    assert m._auto_pick_source("mysql", "mysql", sq, sql) == "sqlite"
    assert m._expected_dump_counts == {"users": 5}
    assert m._auto_pick_source("sqlite", "mysql", sq, None) == "sqlite"


def test_sqlite_path_refuses_core_only_when_source_had_users():
    m = MarzbanMigrator(MigrationJob(job_id="sq-shape"), {"target_db": "mysql"})
    m._expected_dump_counts = {"users": 40}
    with pytest.raises(RuntimeError, match="40 users"):
        m._assert_pasarguard_shape_ready(
            {"admins": 1, "inbounds": 13, "core_configs": 1},
            tables_present={"users", "admins", "inbounds", "core_configs"},
            engine="sqlite",
        )


def _ready_db(path, flows, hosts=1):
    import json

    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE users (id INTEGER, proxy_settings TEXT); CREATE TABLE inbounds (id INTEGER, tag TEXT);"
            "CREATE TABLE hosts (inbound_tag TEXT); CREATE TABLE users_groups_association (user_id INT, groups_id INT);"
            "CREATE TABLE inbounds_groups_association (inbound_id INT, group_id INT);"
            "INSERT INTO inbounds VALUES (1,'R'); INSERT INTO inbounds_groups_association VALUES (1,1);")
        for n, flow in enumerate(flows):
            db.execute("INSERT INTO users VALUES (?,?)", (n, json.dumps({"vless": {"flow": flow}})))
            db.execute("INSERT INTO users_groups_association VALUES (?,1)", (n,))
        db.executemany("INSERT INTO hosts VALUES (?)", [("R",)] * hosts)


@pytest.mark.parametrize("flows, expected, changed", [
    (["", "", "xtls-rprx-vision"], None, 1), (["xtls-rprx-vision"] * 2 + [""], "xtls-rprx-vision", 1), (["", ""], None, 0),
])
def test_flow_most_users_have_wins(tmp_path, flows, expected, changed):
    path = tmp_path / "r.sqlite3"
    _ready_db(path, flows)
    m = MarzbanMigrator(MigrationJob())
    config = {"inbounds": [{"tag": "R", "protocol": "vless", "settings": {},
                            "streamSettings": {"network": "tcp", "security": "reality"}}]}
    with sqlite3.connect(path) as db:
        m._choose_vision(db, config)
    assert config["inbounds"][0]["settings"].get("flow") == expected and m._flow_changed == changed


def test_lost_hosts_stop_the_migration(tmp_path):
    from app.services.migrators.marzban import MarzbanDataLandingError

    path = tmp_path / "r.sqlite3"
    _ready_db(path, [""], hosts=0)
    m = MarzbanMigrator(MigrationJob())
    m._source_hosts = 5
    with pytest.raises(MarzbanDataLandingError):
        m._assert_hosts_survived(path)
