"""The one place that runs external programs for a job: live log, timeout, no orphans."""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Callable

_CHUNK = 64 * 1024
# A single line longer than this (one INSERT of a dump) is cut in the log only.
_LOG_LINE_MAX = 4000


async def run_command(
    cmd: list[str] | str,
    *,
    log: Callable[[str], None],
    cwd: str | None = None,
    timeout: float = 600,
    quiet: bool = False,
    on_line: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """Return ``(succeeded, output)``. A string runs in a shell, a list does not.

    ``quiet`` keeps the command and its output out of the job log.
    """
    if not quiet:
        log(f"$ {cmd if isinstance(cmd, str) else ' '.join(cmd)}")
    pipe = {
        "cwd": cwd, "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT, "start_new_session": True,
    }
    try:
        if isinstance(cmd, str):
            proc = await asyncio.create_subprocess_shell(cmd, **pipe)
        else:
            proc = await asyncio.create_subprocess_exec(*cmd, **pipe)
    except FileNotFoundError:
        return False, "command not found"

    lines: list[str] = []

    def emit(raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace").rstrip()
        lines.append(text)
        if not quiet and text.strip():
            log(text if len(text) <= _LOG_LINE_MAX else text[:_LOG_LINE_MAX] + "…")
        if on_line:
            on_line(text)

    async def drain() -> None:
        # read(), not readline(): readline raises on lines over 64 KB.
        rest = b""
        while chunk := await proc.stdout.read(_CHUNK):
            *full, rest = (rest + chunk).split(b"\n")
            for raw in full:
                emit(raw)
        if rest:
            emit(rest)

    def kill_tree() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def killed(reason: str) -> tuple[bool, str]:
        kill_tree()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass
        if not quiet:
            log(reason)
        body = "\n".join(lines).rstrip()
        return False, f"{body}\n{reason}" if body else "Timeout"

    try:
        await asyncio.wait_for(drain(), timeout=timeout)
    except asyncio.TimeoutError:
        return await killed(f"command timed out after {timeout}s — killed")
    except asyncio.CancelledError:
        kill_tree()
        raise
    try:
        # EOF on stdout does not always mean the program has exited.
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        return await killed("command hung after stdout closed — killed")
    return proc.returncode == 0, "\n".join(lines)
