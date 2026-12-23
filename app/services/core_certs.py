"""Certificates that cores point to: keep them in the backup, make them usable after a restore."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from pathlib import Path

from app.config import PASARGUARD_DATA, PASARGUARD_DIR

SCRIPT = Path(__file__).with_name("core_certs_panel.py")
_PATH = re.compile(rb'(?:certificateFile|keyFile)[\\"]*\s*:\s*[\\"]*(/[^"\\]+)')


def referenced_paths(dump: Path) -> set[str]:
    """Certificate and key paths inside the cores of a database file or SQL dump."""
    if dump.suffix == ".sqlite3":
        try:
            with sqlite3.connect(f"file:{dump}?mode=ro", uri=True) as db:
                blobs = [str(r[0]).encode() for r in db.execute("SELECT config FROM core_configs")]
        except sqlite3.Error:
            return set()
    else:
        with dump.open("rb") as fh:
            blobs = [line for line in fh if b"certificateFile" in line or b"keyFile" in line]
    return {m.decode("utf-8", "replace").strip() for blob in blobs for m in _PATH.findall(blob)}


def collect_outside(dump: Path, staging: Path) -> list[str]:
    """Copy certificates outside the panel's data folder to ``certs/outside/<full path>``."""
    copied = []
    for name in sorted(referenced_paths(dump)):
        source = Path(name)
        if ".." in source.parts or PASARGUARD_DATA in source.parents or not source.is_file():
            continue
        for root in (staging / "certs", staging / "var/lib/pasarguard/certs"):
            target = root / "outside" / name.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        copied.append(name)
    return copied


async def repair_core_certs(migrator) -> dict:
    """Once per job, before the panel starts. Never stops the job."""
    if getattr(migrator, "_core_certs_done", False):
        return {}
    migrator._core_certs_done = True
    from app.services.pasarguard_ops import compose_file_prefix

    job = migrator.job
    try:
        ok, out = await migrator._run_cmd(
            ["docker", "compose", *compose_file_prefix(), "run", "--rm", "--no-deps", "-T",
             "-v", f"{SCRIPT}:/pgclock/core_certs.py:ro", "-w", "/code", "-e", "PYTHONPATH=/code",
             "--entrypoint", "python", "pasarguard", "/pgclock/core_certs.py"],
            cwd=str(PASARGUARD_DIR), timeout=180, quiet=True,
        )
        line = next((x for x in (out or "").splitlines() if "CORE_CERTS " in x), "")
        if not line:
            job.log(f"Certificate check of the cores did not run: {(out or '')[-300:]}")
            return {}
        report = json.loads(line.split("CORE_CERTS ", 1)[1])
    except Exception as exc:
        job.log(f"Certificate check of the cores did not run: {exc}")
        return {}
    for item in report["moved"]:
        job.log(f"Certificate of inbound {item['inbound']} (core {item['core']}): {item['from']} → {item['to']}")
    for item in report["placeholder"]:
        job.log(f"WARNING: certificate {item['path']} of inbound {item['inbound']} is not on this server; "
                "a temporary self-signed one keeps the core running")
    if not report["moved"] and not report["placeholder"]:
        job.log("Certificates of all cores are in place")
    job.core_certs = report
    return report
