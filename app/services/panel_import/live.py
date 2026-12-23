"""Another panel installed on this very server: read its data and switch it off."""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from app.config import XUI_DB_PATHS
from app.services.panel_import.source_db import is_sqlite


@dataclass(frozen=True)
class Install:
    """Where a panel's official installer puts things."""

    compose_dirs: tuple[str, ...] = ()
    data_dir: str = ""
    sqlite: tuple[str, ...] = ()
    units: tuple[str, ...] = ()
    services: tuple[str, ...] = field(default=("mysql", "mariadb", "db", "postgres", "postgresql"))


INSTALLS: dict[str, Install] = {
    "3x-ui": Install(
        compose_dirs=("/opt/3x-ui", "/root/3x-ui"),
        sqlite=(*map(str, XUI_DB_PATHS), "/opt/3x-ui/db/x-ui.db", "/root/3x-ui/db/x-ui.db"),
        units=("x-ui",),
    ),
    "s-ui": Install(sqlite=("/usr/local/s-ui/db/s-ui.db",), units=("s-ui", "sing-box")),
    "marzneshin": Install(
        compose_dirs=("/etc/opt/marzneshin", "/opt/marzneshin"), data_dir="/var/lib/marzneshin",
        sqlite=("/var/lib/marzneshin/db.sqlite3",),
    ),
    "rebecca": Install(
        compose_dirs=("/opt/rebecca",), data_dir="/var/lib/rebecca",
        sqlite=("/var/lib/rebecca/db.sqlite3",), units=("rebecca",),
    ),
    "remnawave": Install(compose_dirs=("/opt/remnawave",), services=("remnawave-db",)),
}
_COMPOSE_NAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml")

# The dump tools read the password from the container's own environment.
_DUMP = (
    'if command -v pg_dump >/dev/null; then '
    'exec pg_dump -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-postgres}" --no-owner --no-privileges; fi; '
    'export MYSQL_PWD="${MYSQL_ROOT_PASSWORD:-$MARIADB_ROOT_PASSWORD}"; '
    'exec "$(command -v mariadb-dump || command -v mysqldump)" -uroot --single-transaction '
    '--no-tablespaces "${MYSQL_DATABASE:-$MARIADB_DATABASE}"'
)


def compose_dir(panel: str) -> Path | None:
    for folder in INSTALLS[panel].compose_dirs:
        if any((Path(folder) / name).is_file() for name in _COMPOSE_NAMES):
            return Path(folder)
    return None


def live_sqlite(panel: str) -> Path | None:
    """The live SQLite file, if this panel is installed here and uses one."""
    for name in INSTALLS[panel].sqlite:
        path = Path(name)
        if path.is_file() and path.stat().st_size > 0 and is_sqlite(path):
            return path
    return None


def is_installed(panel: str) -> bool:
    return panel in INSTALLS and bool(compose_dir(panel) or live_sqlite(panel))


def config_roots(panel: str) -> list[Path]:
    """Folders of a live install that may hold .env, xray_config.json and certificates."""
    install = INSTALLS[panel]
    roots = [compose_dir(panel), Path(install.data_dir) if install.data_dir else None]
    return [r for r in roots if r and r.is_dir()]


def _sh(args: list[str], cwd: Path | None = None, timeout: int = 60) -> tuple[bool, str]:
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout or r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def _database_container(panel: str) -> str:
    folder = compose_dir(panel)
    if not folder:
        return ""
    for service in INSTALLS[panel].services:
        ok, out = _sh(["docker", "compose", "ps", "-q", service], cwd=folder)
        if ok and out:
            return out.splitlines()[0]
    return ""


def _dump_to(container: str, target: Path) -> None:
    with open(target, "wb") as out:
        r = subprocess.run(
            ["docker", "exec", container, "sh", "-c", _DUMP], stdout=out, stderr=subprocess.PIPE, timeout=3600,
        )
    if r.returncode != 0 or target.stat().st_size < 500:
        target.unlink(missing_ok=True)
        raise RuntimeError(f"The live database could not be read: {r.stderr.decode(errors='replace')[-300:]}")


async def fetch(panel: str, work: Path) -> Path | None:
    """Database file or fresh dump of the panel installed on this server."""
    if panel not in INSTALLS:
        return None
    container = await asyncio.to_thread(_database_container, panel)
    if container:
        target = work / f"{panel}-live.sql"
        await asyncio.to_thread(_dump_to, container, target)
        return target
    return live_sqlite(panel)


def switch_off(panel: str) -> list[list[str]]:
    """Stop the old panel (its ports are needed here). Returns the commands that undo it."""
    undo: list[list[str]] = []
    if panel not in INSTALLS:
        return undo
    folder = compose_dir(panel)
    if folder:
        ok, running = _sh(["docker", "compose", "ps", "-q"], cwd=folder)
        if ok and running and _sh(["docker", "compose", "stop", "-t", "20"], cwd=folder, timeout=180)[0]:
            undo.append(["docker", "compose", "--project-directory", str(folder), "start"])
    for unit in INSTALLS[panel].units:
        if _sh(["systemctl", "is-active", "--quiet", unit])[0]:
            _sh(["systemctl", "disable", "--now", unit], timeout=90)
            undo.append(["systemctl", "enable", "--now", unit])
    return undo


def switch_on(undo: list[list[str]]) -> None:
    for command in undo:
        _sh(command, timeout=180)
