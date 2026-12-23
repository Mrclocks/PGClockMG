"""Marzban → PasarGuard MySQL/MariaDB client selection (no hardcoded mysql)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.migrators.base import MigrationJob
from app.services.migrators.marzban import MarzbanMigrator
from app.services.pasarguard_ops import mysql_client_bins


def _migrator(target_db: str = "mariadb") -> MarzbanMigrator:
    job = MigrationJob(job_id="maria-client")
    return MarzbanMigrator(job, {"target_db": target_db})


def test_mysql_client_bins_prefers_mariadb_for_mariadb_target():
    assert mysql_client_bins("mariadb", "mariadb") == ["mariadb", "mysql"]
    assert mysql_client_bins("mysql", "mysql") == ["mysql", "mariadb"]
    print("OK: client bin order")
