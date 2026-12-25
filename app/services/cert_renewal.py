"""Install the daily job that takes renewed certificates over (tools/pg_redirect/renew.py)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable

from app.config import PASARGUARD_DATA, PASARGUARD_DIR

UNIT = "pgclock-certs"
SCRIPT = Path("/opt/pgclock-certs/renew.py")
UNITS = Path("/etc/systemd/system")


def _command() -> str:
    from app.services.pasarguard_ops import compose_file_prefix, panel_compose_service
    from app.services.redirect_ops import CONFIG_DIR, SERVICE_NAME

    files = compose_file_prefix() or ["-f", str(PASARGUARD_DIR / "docker-compose.yml")]
    panel = " ".join(["docker", "compose", *files, "restart", panel_compose_service()])
    return (
        f"/usr/bin/python3 {SCRIPT} --config {CONFIG_DIR}/config.json --certs {PASARGUARD_DATA}/certs "
        f'--restart-redirect "systemctl try-restart {SERVICE_NAME}" --restart-panel "{panel}"'
    )


def units(command: str) -> dict[str, str]:
    return {
        f"{UNIT}.service": (
            "[Unit]\nDescription=PGClockMG: use renewed certificates for the panel and old links\n"
            f"After=network.target docker.service\n\n[Service]\nType=oneshot\nExecStart={command}\n"
        ),
        f"{UNIT}.timer": (
            f"[Unit]\nDescription=Daily run of {UNIT}\n\n[Timer]\nOnCalendar=daily\nRandomizedDelaySec=1h\n"
            "Persistent=true\n\n[Install]\nWantedBy=timers.target\n"
        ),
    }


def ensure(log: Callable[[str], None]) -> bool:
    """Set up the timer and run the job once. Never raises: nothing else depends on it."""
    from app.services.redirect_ops import CONFIG_DIR, bundled_pg_redirect_src

    source = bundled_pg_redirect_src()
    wanted = (PASARGUARD_DATA / "certs").is_dir() or Path(CONFIG_DIR, "config.json").is_file()
    if not source or not wanted or not shutil.which("systemctl") or not Path("/run/systemd/system").is_dir():
        return False
    try:
        SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / "renew.py", SCRIPT)
        for name, text in units(_command()).items():
            (UNITS / name).write_text(text, encoding="utf-8")
        for args in (["daemon-reload"], ["enable", "--now", f"{UNIT}.timer"], ["start", f"{UNIT}.service"]):
            run = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=120)
            if run.returncode:
                log(f"Certificate renewal job: {(run.stderr or run.stdout).strip()[-200:]}")
                return False
    except Exception as exc:  # noqa: BLE001 - a finished job must not fail over this
        log(f"Certificate renewal job was not set up: {exc}")
        return False
    log("Renewed certificates are taken over once a day (pgclock-certs.timer)")
    return True
