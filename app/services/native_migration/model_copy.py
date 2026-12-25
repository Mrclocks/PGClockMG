"""Host side of the exact copy: start ``panel_copy.py`` in the panel image, read its report."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from app.config import PASARGUARD_DATA

SCRIPT = Path(__file__).with_name("panel_copy.py")
COPY_TIMEOUT_SEC = 4 * 3600


class ExactCopyFailed(RuntimeError):
    """The exact copy did not finish; the target holds nothing usable."""


def _sqlite_mount(url: str) -> list[str]:
    """Bind-mount the folder of a SQLite URL that is outside the panel data folder."""
    if not url.startswith("sqlite"):
        return []
    folder = Path("/" + url.split("///", 1)[1].split("?", 1)[0].lstrip("/")).parent
    if folder == PASARGUARD_DATA or PASARGUARD_DATA in folder.parents:
        return []
    return ["-v", f"{folder}:{folder}"]


async def exact_copy(
    migrator, source_url: str, target_url: str, *, drop_bad_rows: bool = False,
    network: str = "host",
) -> dict:
    """Copy every table and compare content hashes. Raises ExactCopyFailed."""
    from app.services.pasarguard_ops import resolve_pasarguard_image

    job = migrator.job
    image = resolve_pasarguard_image()
    mounts = [*_sqlite_mount(source_url)]
    for part in _sqlite_mount(target_url):
        if part == "-v" or part not in mounts:
            mounts.append(part)
    if mounts[-1:] == ["-v"]:
        mounts.pop()
    # URLs hold passwords: pass them through the environment, never in argv.
    env = {
        **os.environ, "COPY_SRC": source_url, "COPY_DST": target_url,
        "SQLALCHEMY_DATABASE_URL": target_url, "COPY_DROP_BAD": "1" if drop_bad_rows else "0",
    }
    cmd = [
        "docker", "run", "--rm", "--network", network,
        "-e", "COPY_SRC", "-e", "COPY_DST", "-e", "COPY_DROP_BAD", "-e", "SQLALCHEMY_DATABASE_URL",
        "-v", f"{PASARGUARD_DATA}:/var/lib/pasarguard", *mounts,
        "-v", f"{SCRIPT}:/pgclock/panel_copy.py:ro",
        "-w", "/code", "--entrypoint", "python", image, "/pgclock/panel_copy.py",
    ]
    job.log("Exact copy: reading every table with the panel's own models…")
    proc = await asyncio.create_subprocess_exec(
        *cmd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        limit=16 * 1024 * 1024,
    )
    report: dict = {}
    error, tail = "", []

    async def _read() -> None:
        nonlocal error
        async for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                msg = None
            if not isinstance(msg, dict):
                tail.append(line)
                del tail[:-20]
                continue
            if msg.get("done"):
                report.update(msg)
            elif msg.get("error"):
                error = str(msg["error"])
            elif msg.get("table"):
                job.log(f"  {msg['table']}: {msg['rows']}/{msg['source']}")
                job.message = f"Copying {msg['table']} ({msg['step']}/{msg['steps']})"
            elif msg.get("note"):
                job.log(f"  {msg['note']}: {', '.join(msg.get('tables') or []) or '-'} {msg.get('columns') or ''}")

    try:
        await asyncio.wait_for(_read(), timeout=COPY_TIMEOUT_SEC)
        code = await proc.wait()
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        raise
    if code != 0 or not report:
        detail = error or (
            f"content differs after copy: {report.get('mismatch')}" if report else "\n".join(tail)[-800:]
        )
        raise ExactCopyFailed(detail or f"copy container exited with {code}")
    for item in report.get("repairs") or []:
        job.log(f"  repaired {item['table']}: {item['fix']} × {item['rows']}")
    total = sum(report["stats"].values())
    job.log(
        f"Exact copy done: {total} rows in {len(report['stats'])} tables, content hashes match "
        f"(copy {report['copy_seconds']}s, check {report['verify_seconds']}s)"
    )
    return report


def report_for_ui(report: dict) -> dict:
    """Same shape the older copier produced, so the result page needs one code path."""
    stats, source = report["stats"], report["source_counts"]
    short = [
        {"table": t, "copied": stats[t], "source": n, "missing": n - stats[t]}
        for t, n in source.items() if stats.get(t, 0) < n
    ]
    refused: dict[str, dict] = {}
    for item in report.get("repairs") or []:
        if item["fix"].startswith("row "):  # left out: rejected by the target, or its owner is gone
            seen = refused.setdefault(item["table"], {"skipped": 0, "samples": []})
            seen["skipped"] += item["rows"]
            seen["samples"] += [{"id": s, "error": item["fix"]} for s in item.get("samples") or []][:3]
    return {
        "row_skips": refused,
        "engine": "exact", "verified": True, "source_counts": source,
        "incomplete": short, "soft_incomplete": short, "critical_incomplete": [],
        "has_gaps": False, "repairs": report.get("repairs") or [],
    }
