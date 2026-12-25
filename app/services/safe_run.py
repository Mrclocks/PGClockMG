"""Run a panel-changing job so that a failure always leaves the old panel running.

Order: logical safety backup → physical rollback point → attempt → (on error) put the
old panel back → one automatic retry with stronger repair → on a second error put the
old panel back for good.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from app.services import cert_renewal, rollback_point
from app.services.panel_job_lock import (
    clear_incomplete_job_marker,
    put_marker_back,
    read_incomplete_job_marker,
    remember_undo,
    try_pre_restore_backup,
    write_incomplete_job_marker,
)

Attempt = Callable[[bool], Awaitable[dict]]


class SafetyBackupMissing(RuntimeError):
    """Refused: the job would delete live data with nothing to go back to."""


# Repeating these cannot help: the input itself is unusable.
_NO_RETRY = (
    "unsupported cross-db", "unsupported backup database", "password required",
    "not a valid", "badzipfile", "no owner", "owner found", "no space left",
    "not enough disk", "invalid input syntax", "error in your sql syntax",
    "backup file is damaged",
    # The file holds nothing to import.
    "database has no users", "holds no database file", "no database was uploaded",
    "no supported panel database", "has no inbound that xray", "dump missing",
    "database not found in backup", "no sqlite database found", "no .sql dump found",
    "missing dump file", "database file missing", "unsafe ",
    # Not about the file, but the same on every try.
    "is not installed on this server", "must be installed manually", "nothing was replaced",
)


def worth_retry(exc: BaseException) -> bool:
    text = str(exc).lower()
    return not any(marker in text for marker in _NO_RETRY)


async def run_with_rollback(
    job,
    *,
    kind: str,
    attempt: Attempt,
    allow_retry: bool = True,
    allow_without_rollback: bool = False,
    needs_live_panel: bool = True,
) -> dict[str, Any]:
    """Run ``attempt(stronger)`` guarded. Re-raises the last error after rolling back.

    The outcome of the rollback is stored on ``job.rollback`` for the API.
    """
    job.rollback = None
    job.core_certs = None
    job.set_progress(0, "Creating safety backup...")
    job.log("Creating safety backup...")
    safety = await asyncio.to_thread(try_pre_restore_backup, job.log)
    point = None
    reason = ""
    unfinished = read_incomplete_job_marker()
    write_incomplete_job_marker(kind=kind, job_id=job.job_id, snapshot=True)  # the panel stops for the copy
    try:
        point = await asyncio.to_thread(rollback_point.create, job.job_id, job.log)
    except Exception as exc:
        put_marker_back(unfinished, job_id=job.job_id)
        if not isinstance(exc, rollback_point.RollbackUnavailable):
            raise
        reason = str(exc)
        job.log(f"Rollback point not available: {reason}")
    if not point and needs_live_panel and not allow_without_rollback:
        raise SafetyBackupMissing(
            "Nothing was changed: a rollback point could not be created, so a failure "
            f"could not be undone. {reason}"
        )
    write_incomplete_job_marker(
        kind=kind,
        job_id=job.job_id,
        pre_restore_backup_id=(safety or {}).get("backup_id"),
        pre_restore_path=(safety or {}).get("path"),
        rollback=bool(point),
    )
    tries = 2 if (allow_retry and point) else 1
    try:
        for n in range(1, tries + 1):
            try:
                result = dict(await attempt(n > 1) or {})
                if safety:
                    result["pre_restore_backup"] = safety
                result["attempts"] = n
                if job.core_certs:
                    result["core_certs"] = job.core_certs
                if point:
                    await asyncio.to_thread(rollback_point.prune, everything=True)
                await asyncio.to_thread(cert_renewal.ensure, job.log)
                return result
            except (Exception, asyncio.CancelledError) as exc:
                if not point:
                    job.rollback = {"ok": False, "reason": reason or "no_rollback_point"}
                    raise
                again = n < tries and isinstance(exc, Exception) and worth_retry(exc)
                job.log(f"Attempt {n} failed: {exc}")
                outcome = await asyncio.shield(asyncio.to_thread(
                    rollback_point.rollback, job.job_id, job.log, keep=again,
                ))
                job.rollback = outcome
                if not again or not outcome.get("ok"):
                    raise
                job.log("Retrying automatically with stronger repair…")
                job.progress = 0
                job.set_progress(1, "Retrying with stronger repair...")
        raise RuntimeError("unreachable")
    finally:
        # Old files not back yet: the marker stays so the next start tries again. Once they
        # are back it must go, or a later start would undo everything done since.
        if not (point and job.rollback and not _files_are_back(job.rollback)):
            clear_incomplete_job_marker(job_id=job.job_id)


def _files_are_back(outcome: dict[str, Any]) -> bool:
    return bool(outcome.get("ok") or outcome.get("files_restored"))


_recovery_job = None


def get_running_recovery_job():
    job = _recovery_job
    return job if job is not None and job.status == "running" else None


async def recover_on_start() -> None:
    """Wizard start after a crash or reboot mid-job. Other jobs wait until this ends."""
    global _recovery_job
    from app.services.migrators.base import MigrationJob

    job = MigrationJob()
    job.status = "running"
    _recovery_job = job
    try:
        outcome = await asyncio.to_thread(recover_interrupted_job, job.log)
        try:
            await asyncio.to_thread(remove_leftovers)
        except Exception as exc:  # noqa: BLE001 - only tidying up
            job.log(f"Leftovers of an earlier job could not be removed: {exc}")
        job.result = {"rollback": outcome} if outcome else None
        job.status = "success" if not outcome or outcome.get("ok") else "error"
    except Exception as exc:
        job.log(f"Recovery failed: {exc}")
        job.status = "error"


def remove_leftovers() -> None:
    """Temporary databases of a job that was killed; no job runs while the wizard starts."""
    import shutil
    import subprocess

    from app.services.db_switch import SWAP_ROOT
    from app.services.panel_job_lock import is_panel_busy_locked

    if is_panel_busy_locked():
        return
    names = subprocess.run(
        ["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=60,
    ).stdout.split()
    ours = [n for n in names if n.startswith(("pgclock-switch-", "pgmig-src-", "pgmig-pg-", "pgmig-mysql-"))]
    if ours:
        subprocess.run(["docker", "rm", "-f", "-v", *ours], capture_output=True, timeout=120)
    shutil.rmtree(SWAP_ROOT, ignore_errors=True)


def recover_interrupted_job(log: Callable[[str], None] = print) -> dict[str, Any] | None:
    """Put the previous panel back if a job died half-way. Blocking."""
    from app.services.panel_import.live import switch_on
    from app.services.panel_job_lock import is_panel_busy_locked

    marker = read_incomplete_job_marker()
    if not marker or is_panel_busy_locked():
        return None
    job_id = str(marker.get("job_id") or "")
    outcome = None
    if marker.get("snapshot"):
        outcome = rollback_point.finish_snapshot(job_id, log)
    elif marker.get("rollback") and rollback_point.load(job_id):
        log(f"Job {job_id} was interrupted — restoring the previous panel")
        outcome = rollback_point.rollback(job_id, log)
    if marker.get("undo"):
        log("Starting the old panel again, which the interrupted job had switched off")
        switch_on(marker["undo"])
        remember_undo([])
    if outcome and _files_are_back(outcome):
        clear_incomplete_job_marker(job_id=job_id)
    return outcome
