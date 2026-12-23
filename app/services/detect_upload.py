"""Say what an uploaded file is: which panel, which engine, how many users.

Only table names and columns are read, so it is quick and nothing is imported.
"""

from __future__ import annotations

import gzip
import re
import zlib
from pathlib import Path

from app.services.panel_import import identify
from app.services.panel_import.source_db import _head, candidates, dump_engine, is_sqlite, open_json, open_sqlite

_CREATE = re.compile(
    r'^\s*CREATE (?:UNLOGGED )?TABLE (?:IF NOT EXISTS )?(?:["`]?\w+["`]?\.)?["`]?(\w+)["`]?\s*\(', re.I,
)
_COLUMN = re.compile(r'^\s*["`]?(\w+)["`]?\s+\w')
_ROWS = re.compile(r'^(?:COPY|INSERT INTO) (?:["`]?\w+["`]?\.)?["`]?(\w+)["`]?', re.I)
_DUMP_HEAD = re.compile(rb"^-- (?:MySQL dump |MariaDB dump |PostgreSQL database (?:cluster )?dump\r?$)", re.M)
_DUMP_END = re.compile(rb"^-- (?:Dump completed|PostgreSQL database (?:cluster )?dump complete)", re.M)
CUT_OFF = {
    "en": "The database file breaks off before its end, so users could be missing. Make the backup again, or send the file again.",
    "fa": "فایل دیتابیس ناقص است و پیش از پایان قطع شده؛ ممکن است بخشی از کاربران در آن نباشد. دوباره بکاپ بگیرید یا فایل را دوباره بفرستید.",
    "ru": "Файл базы обрывается до конца, часть пользователей может отсутствовать. Сделайте копию заново или отправьте файл ещё раз.",
}
_SKIP = {"PRIMARY", "UNIQUE", "KEY", "CONSTRAINT", "INDEX", "FULLTEXT", "FOREIGN", "CHECK"}
_USER_TABLES = {"3x-ui": ("clients", "client_traffics"), "s-ui": ("clients",), "hiddify": ("users", "user")}


def dump_cut_off(path: Path) -> bool:
    """True when an SQL dump ends before the line its own tool closes every dump with.

    Restoring such a file can pass without an error and still miss users.
    """
    opener = gzip.open if Path(path).suffix.lower() == ".gz" else open
    try:
        with opener(path, "rb") as fh:
            if not _DUMP_HEAD.search(fh.read(4096)):
                return False  # another tool, or comments switched off: nothing to go by
            tail = b""
            fh.seek(max(0, Path(path).stat().st_size - 65536) if opener is open else 0)
            while chunk := fh.read(1 << 20):
                tail = (tail + chunk)[-65536:]
    except (EOFError, zlib.error):
        return True
    except OSError:
        return False
    return not _DUMP_END.search(tail)


class DumpSchema:
    """Tables and columns of an SQL dump, with the interface ``matches`` needs."""

    def __init__(self, path: Path):
        self.tables: dict[str, set[str]] = {}
        self.row_counts: dict[str, int] = {}
        try:
            self._read(path)
        except (EOFError, zlib.error):
            pass  # cut off: what was read still names the panel, ``dump_cut_off`` refuses it

    def _read(self, path: Path) -> None:
        current = copying = inserting = None
        opener = gzip.open if path.suffix.lower() == ".gz" else open
        with opener(path, "rb") as fh:
            for raw in fh:
                if copying:
                    if raw.startswith(b"\\."):
                        copying = None
                    else:
                        self.row_counts[copying] += 1
                    continue
                if raw.startswith(b"(") and inserting:  # newer dumps: one row per line
                    self.row_counts[inserting] += 1
                    continue
                inserting = None
                head = raw[:400].decode("utf-8", errors="ignore")
                if current:
                    if head.lstrip().startswith(")"):
                        current = None
                    elif (m := _COLUMN.match(head)) and m.group(1).upper() not in _SKIP:
                        self.tables[current].add(m.group(1))
                    continue
                if m := _CREATE.match(head):
                    current = m.group(1)
                    self.tables.setdefault(current, set())
                elif m := _ROWS.match(head):
                    name = m.group(1)
                    if head[:4].upper() == "COPY":
                        copying = name
                        self.row_counts.setdefault(name, 0)
                    else:
                        same_line = 0 if raw.rstrip().endswith(b"VALUES") else raw.count(b"),(") + 1
                        self.row_counts[name] = self.row_counts.get(name, 0) + same_line
                        inserting = name

    def has(self, *names: str) -> bool:
        return all(n in self.tables for n in names)


def _panel_of(schema) -> str | None:
    # The second pair also names a dump that breaks off before its users.
    if (
        schema.has("core_configs", "users") or schema.has("core_configs", "client_templates")
        or schema.has("users", "users_groups_association")
    ):
        return "pasarguard"
    found = identify(schema)
    if found:
        return found
    if schema.has("users", "proxies", "inbounds") and "status" in schema.tables["users"]:
        return "marzban"
    return None


def identify_database(path: Path) -> dict | None:
    """{"panel", "engine", "users", "file"} for one database file, None when unknown."""
    path = Path(path)
    if is_sqlite(path):
        try:
            source = open_sqlite(path)
        except Exception:  # noqa: BLE001 - a damaged file is simply "unknown" here
            return None
        try:
            panel = _panel_of(source)
            tables = [t for t in _USER_TABLES.get(panel or "", ("users",)) if source.has(t)]
            users = source.count(tables[0]) if tables else None
        except Exception:  # noqa: BLE001
            return None
        finally:
            source.close()
        return {"panel": panel, "engine": "sqlite", "users": users, "file": path.name} if panel else None
    if path.suffix.lower() == ".json":
        export = open_json(path)
        return {"panel": "hiddify", "engine": "json", "users": export.count("users"), "file": path.name} if export else None
    engine = dump_engine(path)
    if not engine:
        return None
    with open(path, "rb") as fh:
        if fh.read(5) == b"PGDMP":  # compressed pg_dump: only pg_restore can read it
            return {"panel": None, "engine": engine, "users": None, "file": path.name}
    schema = DumpSchema(path)
    panel = _panel_of(schema)
    if not panel:
        return None
    if engine == "postgresql" and "timescaledb" in _head(path, 400_000).lower():
        engine = "timescaledb"
    return {"panel": panel, "engine": engine, "users": _dump_users(schema, panel), "file": path.name}


def _dump_users(schema: DumpSchema, panel: str) -> int:
    return max(schema.row_counts.get(t, 0) for t in ("users", *_USER_TABLES.get(panel, ())))


def identify_folder(root: Path) -> dict | None:
    """The best database in an extracted upload: most users, then newest."""
    found = [
        {**hit, "path": str(p)}
        for p in candidates(Path(root))[:12] if (hit := identify_database(p)) and hit["panel"]
    ]
    return max(found, key=lambda h: (h["users"] or 0, Path(h["path"]).stat().st_mtime), default=None)
