"""Rewrite a PasarGuard compose file for another database engine.

The database services come from the official template of that engine (bundled in
``app/assets/compose``); the panel service and anything the operator added are kept.
"""

from __future__ import annotations

import copy
import secrets
from pathlib import Path

import yaml

TEMPLATES = Path(__file__).resolve().parent.parent / "assets" / "compose"
ENGINES = ("sqlite", "mysql", "mariadb", "postgresql", "timescaledb")
DB_SERVICE_NAMES = frozenset({
    "mysql", "mariadb", "postgresql", "postgres", "timescaledb", "pgbouncer",
    "phpmyadmin", "pgadmin",
})


def template(engine: str) -> dict:
    if engine not in ENGINES:
        raise ValueError(f"unknown engine: {engine}")
    return yaml.safe_load((TEMPLATES / f"{engine}.yml").read_text(encoding="utf-8"))


def _names(value) -> list[str]:
    return list(value) if isinstance(value, (list, dict)) else []


def rewrite(current: dict, engine: str, *, keep_admin_gui: bool = True) -> dict:
    """Return the compose document of ``current`` moved to ``engine``."""
    new, old = template(engine), copy.deepcopy(current)
    services = old.get("services") or {}
    if "pasarguard" not in services:
        raise ValueError("docker-compose.yml has no `pasarguard` service")
    out = {k: v for k, v in old.items() if k not in ("services", "volumes", "networks")}
    out["services"] = {}
    wanted = new["services"]
    had_gui = any(n in services for n in ("pgadmin", "phpmyadmin"))
    if not (keep_admin_gui and had_gui):
        for gui in ("pgadmin", "phpmyadmin"):
            wanted.pop(gui, None)

    panel = services.pop("pasarguard")
    waits = panel.pop("depends_on", None)
    keep = {
        n: (waits[n] if isinstance(waits, dict) else {"condition": "service_started"})
        for n in _names(waits) if n not in DB_SERVICE_NAMES
    }
    keep.update(wanted.pop("pasarguard").get("depends_on") or {})
    if keep:
        panel["depends_on"] = keep
    out["services"]["pasarguard"] = panel
    out["services"].update(wanted)
    main_db = next((n for n in ("mysql", "mariadb", "postgresql", "timescaledb") if n in wanted), None)
    for name, svc in services.items():
        if name in DB_SERVICE_NAMES:
            continue
        deps = svc.get("depends_on")
        if deps:
            left = {
                n: (deps[n] if isinstance(deps, dict) else {"condition": "service_started"})
                for n in _names(deps) if n not in DB_SERVICE_NAMES
            }
            if main_db and len(left) < len(_names(deps)):
                left[main_db] = {"condition": "service_healthy"}
            svc["depends_on"] = left
            if not left:
                svc.pop("depends_on")
        out["services"][name] = svc

    used_networks = {n for s in out["services"].values() for n in _names(s.get("networks"))}
    networks = {**(old.get("networks") or {}), **(new.get("networks") or {})}
    networks = {k: v for k, v in networks.items() if k in used_networks or k == "default"}
    if networks:
        out["networks"] = networks
    used_volumes = {
        str(v).split(":", 1)[0] if isinstance(v, str) else str((v or {}).get("source") or "")
        for s in out["services"].values() for v in s.get("volumes") or []
    }
    volumes = {**(old.get("volumes") or {}), **(new.get("volumes") or {})}
    volumes = {k: v for k, v in volumes.items() if k in used_volumes}
    if volumes:
        out["volumes"] = volumes
    return out


def dump(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=4096)


def missing_env(engine: str, env_get) -> dict[str, str]:
    """Settings the engine's compose file needs that the current .env does not have."""
    out: dict[str, str] = {}
    if not env_get("DB_NAME"):
        out["DB_NAME"] = "pasarguard"
    if not env_get("DB_USER"):
        out["DB_USER"] = "pasarguard"
    if not env_get("DB_PASSWORD"):
        out["DB_PASSWORD"] = secrets.token_hex(12)
    if engine in ("mysql", "mariadb") and not env_get("MYSQL_ROOT_PASSWORD"):
        out["MYSQL_ROOT_PASSWORD"] = secrets.token_hex(12)
    if engine in ("postgresql", "timescaledb"):
        if not env_get("PGADMIN_EMAIL"):
            out["PGADMIN_EMAIL"] = "pg@github.io"
        if not env_get("PGADMIN_PASSWORD"):
            out["PGADMIN_PASSWORD"] = secrets.token_hex(12)
    return out
