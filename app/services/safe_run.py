"""Run a panel-changing job so that a failure always leaves the old panel running.

Order: logical safety backup → physical rollback point → attempt → (on error) put the
old panel back → one automatic retry with stronger repair → on a second error put the
old panel back for good.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from app.services import rollback_point
from app.services.panel_job_lock import (
    clear_incomplete_job_marker,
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
    try:
        point = await asyncio.to_thread(rollback_point.create, job.job_id, job.log)
    except rollback_point.RollbackUnavailable as exc:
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
                    await asyncio.to_thread(rollback_point.discard, job.job_id)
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
        # A failed rollback keeps the marker so the next start tries again.
        if not (job.rollback and not job.rollback.get("ok") and point):
            clear_incomplete_job_marker(job_id=job.job_id)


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
        job.result = {"rollback": outcome} if outcome else None
        job.status = "success" if not outcome or outcome.get("ok") else "error"
    except Exception as exc:
        job.log(f"Recovery failed: {exc}")
        job.status = "error"


def recover_interrupted_job(log: Callable[[str], None] = print) -> dict[str, Any] | None:
    """Put the previous panel back if a job died half-way. Blocking."""
    from app.services.panel_job_lock import is_panel_busy_locked, read_incomplete_job_marker

    marker = read_incomplete_job_marker()
    if not marker or is_panel_busy_locked():
        return None
    job_id = str(marker.get("job_id") or "")
    if not marker.get("rollback") or not rollback_point.load(job_id):
        return None
    log(f"Job {job_id} was interrupted — restoring the previous panel")
    outcome = rollback_point.rollback(job_id, log)
    if outcome.get("ok"):
        clear_incomplete_job_marker(job_id=job_id)
    return outcome
