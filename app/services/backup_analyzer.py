"""Analyze uploaded backup archives (Marzban, x-ui, etc.)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from app.services.archive_guard import resolve_within
from app.services.detect_upload import CUT_OFF, dump_cut_off, identify_folder
from app.services.env_migration import (
    transform_marzban_env,
    detect_db_type_from_env,
    extract_env_summary,
    extract_env_password_candidates,
    public_env_summary,
    public_password_candidates,
)
from app.services.panel_import import IMPORTERS

CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("database_sqlite", ("db.sqlite3", "marzban.db", "x-ui.db")),
    ("database_sql", (".sql",)),
    ("config_env", (".env",)),
    ("config_compose", ("docker-compose.yml", "docker-compose.yaml")),
    ("config_xray", ("xray_config.json",)),
    ("ssl_certs", ("fullchain.pem", "key.pem", "cert.pem")),
    ("templates", ()),
]

# ``db_backup.sqlite`` is what marzban.sh ``backup`` writes for SQLite installs.
SQLITE_DB_NAMES = ("db.sqlite3", "marzban.db", "x-ui.db", "db_backup.sqlite", "db_backup.sqlite3")

MARZBAN_PATH_MARKERS = (
    "/var/lib/marzban",
    "/opt/marzban",
    "marzban",
    "v2ray/",
    "V2RAY_SUBSCRIPTION",
)


def get_upload_dir(upload_id: str, base: Path) -> Path | None:
    d = resolve_within(base, upload_id)
    return d if d is not None and d.exists() else None


def resolve_extract_root(upload_dir: Path) -> Path:
    """Best directory to search for backup files (handles nested zip layouts)."""
    candidates: list[tuple[int, Path]] = []

    search_roots = []
    extracted = upload_dir / "extracted"
    if extracted.exists():
        search_roots.append(extracted)
    search_roots.append(upload_dir)

    for root in search_roots:
        score = _score_directory(root)
        if score > 0:
            candidates.append((score, root))

        for sub in root.rglob("*"):
            if not sub.is_dir():
                continue
            if sub.name in ("marzban", "pasarguard", "xray", "v2ray", "certs", "templates"):
                s = _score_directory(sub)
                if s > 0:
                    candidates.append((s, sub))
            if sub.parts[-3:] == ("var", "lib", "marzban") or sub.parts[-2:] == ("lib", "marzban"):
                s = _score_directory(sub)
                if s > 0:
                    candidates.append((s + 5, sub))

    if not candidates:
        return extracted if extracted.exists() else upload_dir

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def _score_directory(path: Path) -> int:
    score = 0
    for p in path.rglob("*"):
        if not p.is_file():
            continue
        name = p.name.lower()
        if name in SQLITE_DB_NAMES:
            score += 10
        if name.endswith(".sql"):
            score += 8
        if name.endswith(".json") and name not in ("xray_config.json", "package.json"):
            # Cheap boost; full Hiddify detect happens later
            score += 2
        if name == ".env":
            score += 6
        if name == "xray_config.json":
            score += 4
        if name in ("docker-compose.yml", "docker-compose.yaml"):
            score += 3
    return score


def _categorize_file(path: Path) -> str:
    name = path.name.lower()
    if name in SQLITE_DB_NAMES:
        return "database_sqlite"
    if name.endswith(".sql"):
        return "database_sql"
    if name == ".env":
        return "config_env"
    if name in ("docker-compose.yml", "docker-compose.yaml"):
        return "config_compose"
    if name == "xray_config.json":
        return "config_xray"
    if "certs" in path.parts and name.endswith((".pem", ".crt", ".key")):
        return "ssl_certs"
    if "templates" in path.parts:
        return "templates"
    if "v2ray" in path.parts or "xray" in path.parts:
        return "templates"
    return "other"


def detect_db_from_env(text: str) -> str | None:
    """Detect engine from an *uploaded* backup .env only.

    Must never consult live PasarGuard docker-compose. Otherwise a Timescale
    install makes every Marzban sqlite backup look like ``timescaledb`` and the
    wizard demands Timescale passwords for a passwordless sqlite source.
    """
    return detect_db_type_from_env(text, prefer_compose=False)


def analyze_upload_directory(upload_dir: Path, vault_scope: str | None = None) -> dict:
    root = resolve_extract_root(upload_dir)
    inventory: list[dict] = []
    categories: dict[str, int] = {}
    paths: dict[str, str | None] = {
        "sqlite": None,
        "sql": None,
        "env": None,
        "compose": None,
        "xray_config": None,
        "data_dir": None,
    }

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(upload_dir)).replace("\\", "/")
        cat = _categorize_file(p)
        categories[cat] = categories.get(cat, 0) + 1
        inventory.append({
            "path": rel,
            "name": p.name,
            "category": cat,
            "size": p.stat().st_size,
            "pasarguard_note": _pasarguard_note(p, cat),
        })

        name = p.name.lower()
        if name in SQLITE_DB_NAMES and not paths["sqlite"]:
            paths["sqlite"] = str(p)
            paths["data_dir"] = str(p.parent)
        if name.endswith(".sql") and (
            not paths["sql"]
            # marzban.sh dump name beats any other stray .sql in the archive
            or (name == "db_backup.sql" and Path(paths["sql"]).name.lower() != "db_backup.sql")
        ):
            paths["sql"] = str(p)
        if name == ".env" and not paths["env"]:
            paths["env"] = str(p)
        if name in ("docker-compose.yml", "docker-compose.yaml") and not paths["compose"]:
            paths["compose"] = str(p)
        if name == "xray_config.json" and not paths["xray_config"]:
            paths["xray_config"] = str(p)
            if not paths["data_dir"]:
                paths["data_dir"] = str(p.parent)

    # Also scan upload_dir for single-file uploads (sql/sqlite at top level)
    for p in upload_dir.iterdir():
        if not p.is_file():
            continue
        if p.name.lower().endswith(".sql") and not paths["sql"]:
            paths["sql"] = str(p)
        name_l = p.name.lower()
        if not paths["sqlite"] and (
            name_l in SQLITE_DB_NAMES or name_l.endswith((".db", ".sqlite3"))
        ):
            paths["sqlite"] = str(p)

    panel_hint = _detect_panel(inventory, paths)
    # What the tables say beats what the file is called.
    database = identify_folder(upload_dir)
    imported = bool(database and database["panel"] in IMPORTERS)
    if database:
        panel_hint = database["panel"]
    if imported:
        kind = {"sqlite": "sqlite", "json": "json"}.get(database["engine"], "sql")
        paths[kind] = database["path"]
    elif database and database["engine"] not in ("sqlite", "json") and not paths["sql"]:
        paths["sql"] = database["path"]  # db.sql.gz
    env_text = ""
    if paths["env"]:
        env_text = Path(paths["env"]).read_text(encoding="utf-8", errors="ignore")

    detected_source_db = detect_db_from_env(env_text) if env_text else None

    def _sniff_sql_engine() -> str | None:
        if not paths["sql"]:
            return None
        sql_path = Path(paths["sql"])
        low_name = paths["sql"].lower()
        sniffed = "mariadb" if "mariadb" in low_name else "mysql"
        try:
            from app.services.pg_restore import _sniff_sql_dump

            _score, found = _sniff_sql_dump(sql_path)
            if found in ("mysql", "mariadb"):
                return found
        except Exception:
            pass
        return sniffed

    # Dump artifacts beat .env. A sqlite file without .sql is always sqlite —
    # stale MySQL/PG .env (or live-compose contamination) must not win.
    if paths["sqlite"] and not paths["sql"]:
        detected_source_db = "sqlite"
    elif not detected_source_db:
        if paths["sqlite"]:
            detected_source_db = "sqlite"
        elif paths["sql"]:
            detected_source_db = _sniff_sql_engine() or "mysql"

    # Marzban migrate only supports sqlite/mysql/mariadb. postgresql/timescaledb
    # here means live PasarGuard compose leaked into backup analysis — heal it.
    if panel_hint == "marzban" and detected_source_db not in ("sqlite", "mysql", "mariadb", None):
        if paths["sqlite"] and not paths["sql"]:
            detected_source_db = "sqlite"
        elif paths["sql"]:
            detected_source_db = _sniff_sql_engine() or "mysql"
        elif paths["sqlite"]:
            detected_source_db = "sqlite"
        else:
            detected_source_db = None

    # Both a db.sqlite3 and a .sql dump: MySQL Marzban servers often keep an old,
    # nearly empty db.sqlite3 (marzban.sh copies it into marzban_data/).
    # Pick whichever actually holds the users.
    if panel_hint == "marzban" and paths["sqlite"] and paths["sql"]:
        sq_users = _sqlite_user_count(Path(paths["sqlite"]))
        sql_users = _sql_user_count(Path(paths["sql"]))
        if detected_source_db in ("mysql", "mariadb"):
            if not sql_users and (sq_users or 0) > 0:
                detected_source_db = "sqlite"
        elif (sql_users or 0) > 0 and (not sq_users or detected_source_db is None):
            detected_source_db = _sniff_sql_engine() or "mysql"

    if imported:
        # An export file is not an engine; Hiddify itself runs on MySQL.
        detected_source_db = "mysql" if database["engine"] == "json" else database["engine"]

    env_summary = extract_env_summary(env_text) if env_text else None
    # SQLite never has a DB password — skip candidate extraction entirely.
    password_candidates = (
        []
        if detected_source_db == "sqlite" or not env_text
        else extract_env_password_candidates(env_text, detected_source_db)
    )

    env_mapping: list[dict] = []
    if env_text and panel_hint == "marzban":
        target = detected_source_db or "sqlite"
        transformed = transform_marzban_env(env_text, target, env_summary.get("db_password") if env_summary else None)
        env_mapping = _diff_env_paths(env_text, transformed)

    missing: list[dict] = []
    backup_ok = False
    if panel_hint == "marzban":
        if detected_source_db == "sqlite":
            backup_ok = paths["sqlite"] is not None
            if not backup_ok:
                missing.append(_msg("db.sqlite3 not found in zip", "db.sqlite3 در zip نیست", "db.sqlite3 не найден"))
        elif detected_source_db in ("mysql", "mariadb"):
            backup_ok = paths["sql"] is not None
            if not backup_ok:
                missing.append(_msg(".sql dump not found in zip", "فایل .sql در zip نیست", "Файл .sql не найден"))
        else:
            backup_ok = bool(paths["sqlite"] or paths["sql"])
    elif imported:
        backup_ok = True
    else:
        backup_ok = bool(paths["sqlite"] or paths["sql"] )

    used = Path(database["path"]) if database else Path(paths["sql"]) if paths["sql"] else None
    if used and backup_ok and detected_source_db != "sqlite" and dump_cut_off(used):
        backup_ok = False
        missing.append(CUT_OFF)

    warnings: list[dict] = []
    if panel_hint == "marzban" and backup_ok and not paths["env"]:
        warnings.append(_msg(
            "No .env in backup — subscription/SSL settings may need manual setup",
            "فایل .env در بکاپ نیست — تنظیمات اشتراک/SSL ممکن است دستی لازم باشد",
            "Нет .env в копии — настройки вручную",
        ))

    if vault_scope and password_candidates:
        from app.services import secret_vault
        secret_vault.put_candidates(vault_scope, password_candidates, db_type=detected_source_db)

    return {
        "extract_root": str(root.relative_to(upload_dir)).replace("\\", "/") if root != upload_dir else ".",
        "total_files": len(inventory),
        "categories": categories,
        "inventory": inventory[:200],
        "inventory_truncated": len(inventory) > 200,
        "paths": {k: (str(Path(v).relative_to(upload_dir)).replace("\\", "/") if v else None) for k, v in paths.items()},
        "panel_hint": panel_hint,
        "database": {k: v for k, v in database.items() if k != "path"} if database else None,
        "detected_source_db": detected_source_db,
        "mysql_password_found": bool(password_candidates),
        "env_summary": public_env_summary(env_summary),
        "password_candidates": public_password_candidates(password_candidates),
        "env_mapping": env_mapping[:30],
        "backup_ok": backup_ok,
        "missing": missing,
        "warnings": warnings,
        "has_certs": categories.get("ssl_certs", 0) > 0,
        "has_templates": categories.get("templates", 0) > 0,
        "has_xray_config": paths["xray_config"] is not None,
    }


def _sqlite_user_count(path: Path) -> int | None:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = conn.execute('SELECT COUNT(*) FROM "users"').fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()
    except Exception:
        return None


def _sql_user_count(path: Path) -> int | None:
    try:
        from app.services.sql_dump_counts import scan_sql_dump_file

        n = (scan_sql_dump_file(path, ("users",)).get("counts") or {}).get("users")
        return n if isinstance(n, int) else None
    except Exception:
        return None


def _detect_panel(inventory: list[dict], paths: dict) -> str | None:
    """Best guess from file names, for uploads whose database could not be read."""
    if any(item["name"].lower() == "x-ui.db" for item in inventory):
        return "3x-ui"
    if any("hiddify" in item["path"].lower() for item in inventory):
        return "hiddify"
    if any("lib/pasarguard/" in item["path"].lower() for item in inventory):
        return "pasarguard"
    return "marzban" if paths.get("sqlite") or paths.get("sql") else None


def _pasarguard_note(path: Path, category: str) -> str | None:
    rel = str(path).replace("\\", "/")
    if category == "database_sqlite":
        return "/var/lib/pasarguard/db.sqlite3"
    if category == "config_env":
        return "Marzban .env → PasarGuard .env (paths & drivers)"
    if category == "config_xray":
        return "/var/lib/pasarguard/xray_config.json"
    if category == "config_compose":
        return "/opt/pasarguard/docker-compose.yml"
    if category == "ssl_certs":
        return rel.replace("/var/lib/marzban/", "/var/lib/pasarguard/").replace("marzban", "pasarguard")
    if category == "templates" and "v2ray" in rel:
        return rel.replace("v2ray", "xray").replace("marzban", "pasarguard")
    if "marzban" in rel:
        return rel.replace("/var/lib/marzban", "/var/lib/pasarguard").replace("/opt/marzban", "/opt/pasarguard")
    return None


def _diff_env_paths(old: str, new: str) -> list[dict]:
    mapping = []
    for marker in MARZBAN_PATH_MARKERS:
        if marker.lower() in old.lower():
            mapping.append({
                "from": marker,
                "to": marker.replace("marzban", "pasarguard").replace("v2ray", "xray").replace("V2RAY", "XRAY"),
            })
    if "V2RAY_SUBSCRIPTION_TEMPLATE" in old.upper():
        mapping.append({"from": "V2RAY_SUBSCRIPTION_TEMPLATE", "to": "XRAY_SUBSCRIPTION_TEMPLATE"})
    if "sqlite://" in old and "aiosqlite" in new:
        mapping.append({"from": "sqlite:// (sync)", "to": "sqlite+aiosqlite:// (async)"})
    if "pymysql" in old.lower() and "asyncmy" in new.lower():
        mapping.append({"from": "mysql+pymysql", "to": "mysql+asyncmy"})
    return mapping


def find_file_in_upload(upload_dir: Path, names: tuple[str, ...]) -> Path | None:
    root = resolve_extract_root(upload_dir)
    for name in names:
        for p in root.rglob(name):
            if p.is_file():
                return p
    for p in upload_dir.iterdir():
        if p.is_file() and p.name.lower() in {n.lower() for n in names}:
            return p
    return None


def _msg(en: str, fa: str, ru: str) -> dict:
    return {"en": en, "fa": fa, "ru": ru}
