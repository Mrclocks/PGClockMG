"""PasarGuard's compose has no role `postgres`; that is no reason for password recovery."""
import asyncio

from app.services import db_auth, pg_restore
from app.services.migrators.base import MigrationJob


def test_missing_postgres_role_starts_no_recovery(monkeypatch):
    async def psql(_job, _svc, *, sql, **_kw):
        if 'ROLE "postgres"' in sql:
            return False, 'ERROR:  role "postgres" does not exist'
        return True, "ALTER ROLE"

    async def env(*_a):
        return {}

    async def recovery(*_a, **_kw):
        raise AssertionError("recovery started")

    monkeypatch.setattr(pg_restore, "_psql_in_db_container", psql)
    monkeypatch.setattr(pg_restore, "_read_pg_container_init_env", env)
    monkeypatch.setattr(pg_restore, "_read_current_env", lambda: 'DB_USER="pasarguard"\n')
    monkeypatch.setattr(db_auth, "force_align_postgres_password", recovery)
    job = MigrationJob()
    asyncio.run(pg_restore._sync_pg_role_passwords(job, "postgresql", "pw", "pasarguard", "pasarguard"))
    assert any("Synced password for role pasarguard" in line for line in job.logs)
