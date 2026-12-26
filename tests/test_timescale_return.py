"""A restore that needed an older TimescaleDB ends at the version the server had."""
import asyncio

import pytest

from app.services import pg_restore
from app.services.migrators.base import MigrationJob

OWN, OLD = "image: timescale/timescaledb:latest-pg17", "image: timescale/timescaledb:2.17.2-pg17"


@pytest.mark.parametrize("script, alter_ok, image", [(True, True, OWN), (True, False, OLD), (False, True, OLD)])
def test_return(tmp_path, monkeypatch, script, alter_ok, image):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(f"services:\n  timescaledb:\n    {OLD}\n")
    monkeypatch.setattr(pg_restore, "PASARGUARD_DIR", tmp_path)
    version = ["2.17.2"]

    async def run(_job, cmd, **_kw):
        text = " ".join(cmd)
        if "docker run" in text:
            return script, "update:2.32.3" if script else ""
        if "ALTER EXTENSION" in text:
            if alter_ok:
                version[0] = "2.32.3"
            return alter_ok, ""
        return True, version[0] if "extversion" in text else "1"

    async def up(_job, *_services, **_kw):
        return True, ""

    monkeypatch.setattr(pg_restore, "_run", run)
    monkeypatch.setattr(pg_restore, "_compose_up_services", up)
    job = MigrationJob()
    job.timescale_own_tag = "latest-pg17"
    asyncio.run(pg_restore._return_to_own_timescale(job, "u", "p", "d"))
    assert image in compose.read_text()
