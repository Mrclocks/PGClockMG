"""Change the database engine of the PasarGuard on this server, keeping all its data.

The new engine is built and brought to the panel's schema beside the live one. Only the
copy itself and the swap need the panel to be down. ``run_with_rollback`` puts the old
engine back if anything fails.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
import traceback
from pathlib import Path
from urllib.parse import quote_plus

import yaml

from app.config import PASARGUARD_DATA, PASARGUARD_DIR, PASARGUARD_ENV
from app.services import compose_stack, rollback_point
from app.services.env_migration import (
    _set_env_var_simple,
    _set_sqlalchemy_url,
    mysql_app_user,
    parse_sqlalchemy_url,
    read_env_var,
)
from app.services.migrators.base import BaseMigrator, MigrationJob
from app.services.native_migration.model_copy import exact_copy, report_for_ui
from app.services.safe_run import run_with_rollback
from app.services.rollback_point import _swap_in, clear_folder
from app.services.sqlite_files import SIDE_SUFFIXES, copy_sqlite, remove_sqlite

SWAP_ROOT = PASARGUARD_DIR / ".db-switch"
SQLITE_FILE = PASARGUARD_DATA / "db.sqlite3"
_PORT = {"mysql": 3306, "mariadb": 3306, "postgresql": 5432, "timescaledb": 5432}
_jobs: dict[str, MigrationJob] = {}
_tasks: set[asyncio.Task] = set()


class SwitchRefused(ValueError):
    """The live install cannot be switched; nothing was changed."""


def get_switch_job(job_id: str) -> MigrationJob | None:
    return _jobs.get(job_id)


def get_running_switch_job() -> MigrationJob | None:
    return next((j for j in _jobs.values() if j.status in ("pending", "running")), None)


def _compose_doc() -> dict:
    path = PASARGUARD_DIR / "docker-compose.yml"
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SwitchRefused(f"{path} could not be read: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        raise SwitchRefused(f"{path} has no services")
    return doc


def current_engine(doc: dict, env: str) -> str:
    url = (read_env_var(env, "SQLALCHEMY_DATABASE_URL") or "").lower()
    if not url or url.startswith("sqlite"):
        return "sqlite"
    services = doc["services"]
    if url.startswith("mysql") or url.startswith("mariadb"):
        return "mariadb" if "mariadb" in services else "mysql" if "mysql" in services else "external"
    if url.startswith("postgres"):
        if "timescaledb" in services:
            return "timescaledb"
        return "postgresql" if {"postgresql", "postgres"} & set(services) else "external"
    return "external"


def direct_database_url(env: str) -> str:
    """The live database, bypassing pgbouncer (it cannot hold a long stream)."""
    url = read_env_var(env, "SQLALCHEMY_DATABASE_URL") or ""
    if not url or url.startswith("sqlite"):
        return "sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3"
    if url.startswith(("mysql", "mariadb")):
        return url
    c = parse_sqlalchemy_url(url, env)
    host, port = str(c.get("host") or "127.0.0.1"), str(c.get("port") or "5432")
    return (
        f"postgresql+asyncpg://{quote_plus(c.get('user') or '')}:{quote_plus(c.get('password') or '')}"
        f"@{host}:{'5432' if port == '6432' else port}/{c.get('database') or 'pasarguard'}"
    )


async def upgrade_to_head(migrator: BaseMigrator, url: str, folder: Path, *, tries: int = 1) -> None:
    """Bring a database to the installed panel's schema, with the settings the panel has."""
    from app.services.native_migration import schema_upgrade
    from app.services.pasarguard_ops import resolve_pasarguard_image

    out = ""
    image = resolve_pasarguard_image()
    env = {**os.environ, "SQLALCHEMY_DATABASE_URL": url}
    for n in range(tries):
        if n:
            await asyncio.sleep(2)  # the first boot of an engine restarts once
        proc = await asyncio.create_subprocess_exec(
            "docker", "run", "--rm", "--network", "host", "-e", "SQLALCHEMY_DATABASE_URL",
            "-v", f"{PASARGUARD_DATA}:/var/lib/pasarguard", "-v", f"{folder}:{folder}",
            # Old settings move from here to the database, and hosts whose inbound is not in
            # the xray file named here are deleted.
            *(["-v", f"{PASARGUARD_ENV}:/code/.env:ro"] if PASARGUARD_ENV.is_file() else []),
            *schema_upgrade.MOUNTS, "-w", "/code", "--entrypoint", "python", image, schema_upgrade.SCRIPT, "head",
            env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        raw, _ = await proc.communicate()
        out = raw.decode("utf-8", errors="replace")
        if proc.returncode == 0:
            schema_upgrade.keep_report(migrator.job, out)
            return
    raise RuntimeError(f"The new database did not reach the panel's schema: {out[-600:]}")


def _data_dir(service: dict | None) -> Path | None:
    """Host folder mounted as the engine's data directory."""
    for vol in (service or {}).get("volumes") or []:
        src, dest = (
            (vol.split(":") + [""])[:2] if isinstance(vol, str)
            else (str(vol.get("source") or ""), str(vol.get("target") or ""))
        )
        if dest.startswith(("/var/lib/postgresql", "/var/lib/mysql")):
            return Path(src) if src.startswith("/") else None
    return None


def _has_data(path: Path) -> bool:
    if path.is_dir():
        return any(p.name != "lost+found" for p in path.iterdir())
    return path.is_file() and path.stat().st_size > 0


def switch_status() -> dict:
    """What the button shows: current engine, possible targets, and why not if blocked."""
    if not PASARGUARD_ENV.is_file():
        return {"available": False, "reason": "not_installed", "targets": []}
    env = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
    try:
        engine = current_engine(_compose_doc(), env)
    except SwitchRefused as exc:
        return {"available": False, "reason": "compose", "detail": str(exc), "targets": []}
    reason = None
    if engine == "external":
        reason = "external_database"
    elif (PASARGUARD_DIR / "docker-compose.multi.yml").exists():
        reason = "multi_worker"
    return {
        "available": reason is None, "reason": reason, "current": engine,
        "targets": [e for e in compose_stack.ENGINES if e != engine] if not reason else [],
    }


async def start_switch(target: str, *, admin_gui: bool = True) -> MigrationJob:
    from app.services.panel_job_lock import acquire_panel_busy, ensure_panel_idle, release_panel_busy
    from app.services.pg_restore import explain_restore_error

    status = await asyncio.to_thread(switch_status)
    if not status["available"]:
        raise SwitchRefused(f"This install cannot be switched ({status['reason']})")
    if target not in status["targets"]:
        raise SwitchRefused(f"Target must be one of: {', '.join(status['targets'])}")
    ensure_panel_idle()
    job = MigrationJob()
    for old in [j for j in _jobs.values() if j.status in ("success", "error")][:-10]:
        _jobs.pop(old.job_id, None)
    _jobs[job.job_id] = job
    acquire_panel_busy(kind="change_db", job_id=job.job_id)

    async def _run() -> None:
        source = status["current"]
        switcher = None
        try:
            job.status = "running"
            switcher = DatabaseSwitch(job, {"target_db": target, "source_db": source})
            await switcher.precheck()
            job.result = await run_with_rollback(
                job, kind="change_db",
                attempt=lambda stronger: switcher.run({"admin_gui": admin_gui, "stronger": stronger}),
            )
            job.status = "success"
            job.set_progress(100, "Database changed")
        except Exception as exc:
            if switcher and (job.rollback or {}).get("ok"):
                try:
                    await asyncio.to_thread(switcher.clean_target)
                except OSError as err:
                    job.log(f"The unused {target} folder could not be tidied up: {err}")
            explain = explain_restore_error(exc, source, target)
            job.status = "error"
            job.message = explain.get("fa") or str(exc)
            job.log(f"ERROR: {exc}")
            job.log(traceback.format_exc())
            job.result = {"error": str(exc), "error_explain": explain, "rollback": job.rollback}
        finally:
            release_panel_busy(job_id=job.job_id)

    task = asyncio.create_task(_run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return job


class DatabaseSwitch(BaseMigrator):
    def __init__(self, job: MigrationJob, params: dict):
        super().__init__(job, params)
        self.source, self.target = params["source_db"], params["target_db"]
        self.staging = f"pgclock-switch-{job.job_id}"
        self.placed: Path | None = None  # target folder that was not part of the live panel
        self.in_point: list[Path] = []  # live folders and files the rollback point brings back
        self.set_aside: Path | None = None  # data found in it, kept under another name

    async def _sh(self, *args: str, timeout: int = 300, quiet: bool = True) -> tuple[bool, str]:
        return await self._run_cmd(list(args), cwd=str(PASARGUARD_DIR), timeout=timeout, quiet=quiet)

    async def _compose(self, *args: str, timeout: int = 300) -> tuple[bool, str]:
        return await self._sh("docker", "compose", *args, timeout=timeout)

    async def precheck(self) -> None:
        """Everything that can be known before the panel is touched."""
        job = self.job
        job.set_progress(1, "Checking this server...")
        self.env = PASARGUARD_ENV.read_text(encoding="utf-8")
        self.doc = _compose_doc()
        needs = compose_stack.missing_env(self.target, lambda k: read_env_var(self.env, k))
        self.new_env = self.env
        for key, value in needs.items():
            self.new_env = _set_env_var_simple(self.new_env, key, value)
        if self.target in ("mysql", "mariadb"):  # an earlier version could leave root here
            user = mysql_app_user(read_env_var(self.new_env, "DB_USER"), "")
            self.new_env = _set_env_var_simple(self.new_env, "DB_USER", user)
        self.user = read_env_var(self.new_env, "DB_USER")
        self.password = read_env_var(self.new_env, "DB_PASSWORD")
        self.name = read_env_var(self.new_env, "DB_NAME")
        self.root_password = read_env_var(self.new_env, "MYSQL_ROOT_PASSWORD") or ""
        job.add_secret(self.password, self.root_password)
        self.new_doc = compose_stack.rewrite(self.doc, self.target)
        folder = _data_dir(self.new_doc["services"].get(self.target))
        if folder and not self._is_source(folder) and _has_data(folder) and rollback_point._mounts_in(folder.resolve()):
            raise SwitchRefused(
                f"{folder} is a disk of its own and still holds data of an older database. "
                "Move that data elsewhere first; it would be lost."
            )
        rendered = PASARGUARD_DIR / f".compose-check-{job.job_id}.yml"
        env_file = PASARGUARD_DIR / f".env-check-{job.job_id}"
        try:
            rendered.write_text(compose_stack.dump(self.new_doc), encoding="utf-8")
            env_file.write_text(self.new_env, encoding="utf-8")
            os.chmod(env_file, 0o600)
            ok, out = await self._sh(
                "docker", "compose", "--env-file", str(env_file), "-f", str(rendered), "config", "-q",
            )
        finally:
            rendered.unlink(missing_ok=True)
            env_file.unlink(missing_ok=True)
        if not ok:
            raise SwitchRefused(f"Docker does not accept the new compose file: {out[-400:]}")
        if self.target != "sqlite":
            image = self.new_doc["services"][self.target]["image"]
            job.set_progress(3, f"Downloading {image}...")
            ok, _ = await self._sh("docker", "image", "inspect", image)
            if not ok:
                ok, out = await self._sh("docker", "pull", image, timeout=1800)
                if not ok:
                    raise SwitchRefused(f"Could not download {image}: {out[-400:]}")
            ok, out = await self._compose("ps", "-q", timeout=60)
            if not ok:
                raise SwitchRefused(f"docker compose is not usable: {out[-300:]}")

    def _app_url(self) -> str:
        auth = f"{quote_plus(self.user)}:{quote_plus(self.password)}"
        if self.target == "sqlite":
            return "sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3"
        if self.target in ("mysql", "mariadb"):
            return f"mysql+asyncmy://{auth}@127.0.0.1:3306/{self.name}"
        return f"postgresql+asyncpg://{auth}@127.0.0.1:6432/{self.name}"

    async def _start_staging(self, folder: Path) -> str:
        """Empty new engine beside the live one, already at the panel's schema."""
        data = folder / "data"
        data.mkdir(parents=True)
        if self.target == "sqlite":
            return f"sqlite+aiosqlite:///{data / 'db.sqlite3'}"
        from app.services.native_migration.sql_staging import _pick_free_host_port

        port = _PORT[self.target]
        host_port = _pick_free_host_port(40000 + port)
        svc = self.new_doc["services"][self.target]
        mount = next(v for v in svc["volumes"] if "/var/lib/" in v.split(":")[1]).split(":")[1]
        env = {
            "MYSQL_ROOT_PASSWORD": self.root_password, "MYSQL_ROOT_HOST": "%", "MYSQL_DATABASE": self.name,
            "MYSQL_USER": self.user, "MYSQL_PASSWORD": self.password,
        } if port == 3306 else {
            "POSTGRES_DB": self.name, "POSTGRES_USER": self.user, "POSTGRES_PASSWORD": self.password,
        }
        extra = ["--character_set_server=utf8mb4", "--collation_server=utf8mb4_unicode_ci"] if port == 3306 else []
        env_file = folder / "staging.env"
        env_file.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
        os.chmod(env_file, 0o600)
        ok, out = await self._sh(
            "docker", "run", "-d", "--name", self.staging, "-p", f"127.0.0.1:{host_port}:{port}",
            "-v", f"{data}:{mount}", "--env-file", str(env_file), svc["image"], *extra, timeout=600,
        )
        if not ok:
            raise RuntimeError(f"The new {self.target} could not start: {out[-400:]}")
        auth = f"{quote_plus(self.user)}:{quote_plus(self.password)}"
        driver = "mysql+asyncmy" if port == 3306 else "postgresql+asyncpg"
        return f"{driver}://{auth}@127.0.0.1:{host_port}/{self.name}"

    async def run(self, params: dict) -> dict:
        job = self.job
        folder = SWAP_ROOT / job.job_id
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        os.chmod(SWAP_ROOT, 0o700)
        try:
            job.set_progress(15, f"Preparing an empty {self.target}...")
            new_url = await self._start_staging(folder)
            await upgrade_to_head(self, new_url, folder, tries=45)

            job.set_progress(40, "Stopping the panel...")
            down = time.monotonic()
            ok, out = await self._compose("stop", "-t", "30", "pasarguard", timeout=120)
            if not ok:  # it would go on writing into the old database during the copy
                raise RuntimeError(f"The panel could not be stopped: {out[-300:]}")
            job.set_progress(45, "Copying all data...")
            report = await exact_copy(self, direct_database_url(self.env), new_url, drop_bad_rows=bool(params.get("stronger")))

            job.set_progress(80, "Switching to the new database...")
            ok, out = await self._compose("down", "-t", "60", timeout=240)
            if not ok:
                raise RuntimeError(f"The old database could not be stopped: {out[-300:]}")
            if self.target != "sqlite":
                ok, out = await self._sh("docker", "stop", "-t", "120", self.staging, timeout=180)
                if not ok:
                    raise RuntimeError(f"The new {self.target} did not stop cleanly: {out[-300:]}")
                await self._sh("docker", "rm", self.staging)
            await asyncio.to_thread(self._swap_files, folder, params.get("admin_gui", True))

            job.set_progress(88, "Starting the panel...")
            ok, out = await self._compose("up", "-d", timeout=600)
            if not ok:
                raise RuntimeError(f"The panel did not start on {self.target}: {out[-600:]}")
            await self._wait_healthy()
            seconds = round(time.monotonic() - down)
            job.log(f"Panel is healthy on {self.target}; it was down for {seconds}s")
        finally:
            await self._sh("docker", "rm", "-f", self.staging)
            shutil.rmtree(folder, ignore_errors=True)
        from app.services.pg_access import get_panel_access_info
        from app.services.pg_restore import build_transfer_summary

        return {
            **get_panel_access_info(), "method": f"{self.source} → {self.target}",
            "backup_db": self.source, "final_db": self.target, "copy_stats": report["stats"],
            "copy_report": report_for_ui(report), "transfer_summary": build_transfer_summary(report["stats"]),
            "downtime_seconds": seconds, "panel_healthy": True,
            "set_aside": str(self.set_aside) if self.set_aside else None,
        }

    def _swap_files(self, folder: Path, admin_gui: bool) -> None:
        """Old data is still in the rollback point, so the live folders can be replaced."""
        point = rollback_point.load(self.job.job_id) or {}
        self.in_point = [Path(item["path"]) for item in point.get("files") or []]
        old_dir = self._source_dir()
        if self.source == "sqlite":
            remove_sqlite(SQLITE_FILE)
        elif old_dir and old_dir.exists():
            clear_folder(old_dir)
        if self.target == "sqlite":
            self._keep_foreign_data(SQLITE_FILE)
            copy_sqlite(folder / "data" / "db.sqlite3", SQLITE_FILE)
        else:
            new_dir = _data_dir(self.new_doc["services"][self.target])
            if new_dir is None:
                raise RuntimeError("The new compose file has no data folder")
            if not self._is_source(new_dir):
                self._keep_foreign_data(new_dir)
            _swap_in(folder / "data", new_dir.resolve(), keep_copy=False)
        doc = compose_stack.rewrite(self.doc, self.target, keep_admin_gui=admin_gui)
        env = _set_sqlalchemy_url(self.new_env, self._app_url())
        if read_env_var(env, "PASARGUARD_DB_ENGINE"):
            env = _set_env_var_simple(env, "PASARGUARD_DB_ENGINE", self.target)
        for path, text in ((PASARGUARD_DIR / "docker-compose.yml", compose_stack.dump(doc)), (PASARGUARD_ENV, env)):
            tmp = path.with_name(path.name + ".new")
            tmp.write_text(text, encoding="utf-8")
            shutil.copystat(path, tmp)
            os.replace(tmp, path)

    def _source_dir(self) -> Path | None:
        services = self.doc["services"]
        names = ("postgresql", "postgres") if self.source == "postgresql" else (self.source,)
        return next((d for n in names if (d := _data_dir(services.get(n)))), None)

    def _is_source(self, folder: Path) -> bool:
        """Data of the live panel, however its compose file names or mounts it."""
        real, old = folder.resolve(), self._source_dir()
        return bool(old and old.resolve() == real) or self._is_restored(real)

    def _is_restored(self, real: Path) -> bool:
        return any(p == real or p in real.parents or real in p.parents for p in self.in_point)

    def _keep_foreign_data(self, path: Path) -> None:
        """Data left by an earlier install is in no rollback point: rename it, never delete it."""
        real = path.resolve()
        if self.placed == real:
            return  # second attempt: what is there now came from the first
        self.placed = real
        if not _has_data(real):
            return
        self.set_aside = real.with_name(f"{real.name}.bak-{self.job.job_id}")
        for side in ("", *SIDE_SUFFIXES) if real.is_file() else ("",):
            if real.with_name(real.name + side).exists():
                os.rename(real.with_name(real.name + side), self.set_aside.with_name(self.set_aside.name + side))
        self.job.log(f"{path} held data of an older database; it was kept as {self.set_aside}")

    def clean_target(self) -> None:
        """After a failed switch: the target folder as it was found."""
        if not self.placed or self.target == "sqlite":  # the rollback point covers db.sqlite3
            if self.set_aside:
                remove_sqlite(self.set_aside)
            return
        if self._is_restored(self.placed):
            return  # the live database is running on it again
        if self.placed.is_dir():
            clear_folder(self.placed)
        if self.set_aside:
            self.placed.rmdir()
            os.rename(self.set_aside, self.placed)

    async def _wait_healthy(self, timeout: int = 180) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await asyncio.to_thread(rollback_point.panel_http_healthy):
                return
            await asyncio.sleep(1)
        _ok, out = await self._compose("logs", "--no-color", "--tail", "60", "pasarguard", timeout=60)
        raise RuntimeError(f"The panel is not healthy on {self.target}:\n{out[-1500:]}")
