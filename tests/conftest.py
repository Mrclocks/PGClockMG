"""Keep the unit tests away from a real PasarGuard on the same machine.

Several code paths call ``docker compose`` or read /opt/pasarguard. Without this, running
the suite on a server with a live panel would stop its containers.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_sandbox = Path(tempfile.mkdtemp(prefix="pgclock-tests-"))
os.environ["PASARGUARD_DIR"] = str(_sandbox / "opt-pasarguard")
# Locks and job markers live here; parallel test workers must not share them.
os.environ["PG_BACKUP_HOME"] = str(_sandbox / "backup-home")
os.environ["PG_MIGRATOR_INSTALL_DIR"] = str(_sandbox / "opt-migrator")
os.environ["PG_BACKUP_INSTALL_DIR"] = str(_sandbox / "opt-backup")
_bin = _sandbox / "bin"
_bin.mkdir()
for _name in ("docker", "systemctl"):
    _stub = _bin / _name
    _stub.write_text("#!/bin/sh\necho 'not available in unit tests' >&2\nexit 1\n")
    _stub.chmod(0o755)
os.environ["PATH"] = f"{_bin}{os.pathsep}{os.environ['PATH']}"


import pytest  # noqa: E402

from app.services import public_ip  # noqa: E402

public_ip._ask_outside = lambda: ""  # no test asks the internet for our address


@pytest.fixture
def unguarded_jobs(monkeypatch):
    """Run migrators without the safety backup and rollback point (no panel in tests)."""
    from app.services import orchestrator

    async def direct(job, *, kind, attempt, **_kw):
        return dict(await attempt(False) or {})

    monkeypatch.setattr(orchestrator, "run_with_rollback", direct)


@pytest.fixture(autouse=True)
def _restore_faked_drivers():
    """Some tests put a fake psycopg2 in sys.modules; the next test needs the real one."""
    names = ("psycopg2", "psycopg2.sql", "app.services.native_migration.adapters")
    saved = {n: sys.modules.get(n) for n in names}
    yield
    if sys.modules.get("psycopg2") is saved["psycopg2"]:
        return
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
            parent, _, child = name.rpartition(".")
            if child and hasattr(sys.modules.get(parent), child):
                delattr(sys.modules[parent], child)
        else:
            sys.modules[name] = module
            parent, _, child = name.rpartition(".")
            if parent in sys.modules:
                setattr(sys.modules[parent], child, module)
