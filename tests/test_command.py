"""The shared program runner."""

import asyncio
import sys
import time

from app.services.command import run_command


def run(cmd, **kw):
    log = []
    ok, out = asyncio.run(run_command(cmd, log=log.append, **kw))
    return ok, out, log


def test_a_line_over_64_kb_does_not_break_the_reader():
    ok, out, log = run([sys.executable, "-c", "print('x' * 300_000); print('end')"])
    assert ok and len(out.split("\n")[0]) == 300_000 and out.endswith("end")
    assert max(map(len, log)) < 5000


def test_timeout_kills_children_and_keeps_output():
    start = time.monotonic()
    ok, out, _ = run("echo first; sleep 30 & wait", timeout=1)
    assert not ok and "first" in out and "timed out" in out
    assert time.monotonic() - start < 8


def test_failure_quiet_and_missing_program():
    assert run("echo hi; exit 3", quiet=True) == (False, "hi", [])
    assert run(["/no/such/program"])[:2] == (False, "command not found")
