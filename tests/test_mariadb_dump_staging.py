"""A MariaDB dump is read by MariaDB, whatever the installed panel runs on."""
import asyncio

import pytest

from app.services.migrators.base import MigrationJob
from app.services.native_migration import sql_staging as st


class Mini:
    job = MigrationJob()


@pytest.mark.parametrize("service, live_ok, where", [
    ("mysql", True, "container"), ("mariadb", True, "live"), ("mariadb", False, "container"),
])
def test_where_a_mariadb_dump_is_opened(tmp_path, monkeypatch, service, live_ok, where):
    dump = tmp_path / "d.sql"
    dump.write_text("-- MariaDB dump 10.20-12.3.4-MariaDB\n")
    dropped = []

    async def nothing(*_a, **_kw):
        return None

    async def live(*_a, **_kw):
        if not live_ok:
            raise RuntimeError("Unknown collation")

    async def container(_m, _p, _c, _db, _name, engine):
        assert engine == "mariadb"
        return {"_ephemeral_container": "x"}

    monkeypatch.setattr(st, "resolve_db_service", lambda _e: service)
    monkeypatch.setattr(st, "_compose_has_service", lambda s: s == service)
    monkeypatch.setattr(st, "docker_compose_up", nothing)
    monkeypatch.setattr(st.asyncio, "sleep", nothing)
    monkeypatch.setattr(st, "_import_via_compose_service", live)
    monkeypatch.setattr(st, "_import_via_ephemeral_mysql", container)
    monkeypatch.setattr(st, "_drop_live_staging", lambda dsn, _log: dropped.append(dsn["database"]))
    out = asyncio.run(st.import_sql_dump_to_live_db(Mini(), str(dump), "mysql", {"password": "p"}))
    assert ("_ephemeral_container" in out) == (where == "container")
    assert bool(dropped) == (not live_ok)
