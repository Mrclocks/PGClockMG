"""Refuse a PasarGuard backup made by a newer panel than the installed one.

Its schema cannot be taken back: the older panel would look for columns that are gone.
PasarGuard never removed a schema revision, so one the installed image does not know
can only come from a newer panel.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from contextlib import closing
from pathlib import Path

_CREATE_GROUPS = re.compile(r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"?\w+"?\.)?["`]?groups["`]?\s*\(', re.I)
_COPY = re.compile(r'^COPY\s+(?:"?\w+"?\.)?"?alembic_version"?\s', re.I)
_INSERT = re.compile(r'^\s*INSERT\s+INTO\s+(?:["`]?\w+["`]?\.)?["`]?alembic_version["`]?[\s(]', re.I)
_VALUE = re.compile(r"\(\s*'([0-9a-zA-Z_]+)'\s*\)")


class NewerBackup(RuntimeError):
    """The database belongs to a newer PasarGuard; nothing was changed in it."""

    def __init__(self, revision: str):
        super().__init__(
            f"The backup is from a newer PasarGuard than the installed one (schema {revision}). "
            "Update the panel first, then start again."
        )


def _sqlite_revision(path: Path) -> str | None:
    with closing(sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"groups", "alembic_version"} <= tables:
            return None
        row = db.execute("SELECT version_num FROM alembic_version").fetchone()
    return str(row[0]) if row and row[0] else None


def _dump_revision(path: Path) -> str | None:
    from app.services.pg_restore import _open_sql_text

    revision, groups, reading = None, False, ""
    with _open_sql_text(path) as lines:
        for line in lines:
            if reading == "copy":
                reading = ""
                if re.fullmatch(r"\w+", line.strip()):
                    revision = line.strip()
            elif reading == "insert" or (not revision and _INSERT.match(line)):
                found = _VALUE.search(line)
                revision = found[1] if found else None
                reading = "" if found or ";" in line else "insert"
            elif not revision and _COPY.match(line):
                reading = "copy"
            elif not groups and _CREATE_GROUPS.match(line):
                groups = True
            if revision and groups:
                return revision
    return None


def pasarguard_revision(path: Path) -> str | None:
    """Schema revision of a PasarGuard backup; None for a Marzban one or when it has none."""
    with open(path, "rb") as fh:
        is_sqlite = fh.read(16).startswith(b"SQLite format 3")
    return _sqlite_revision(path) if is_sqlite else _dump_revision(path)


async def refuse_newer_backup(migrator, path: Path) -> None:
    from app.services.pasarguard_ops import _revision_known_to_pasarguard

    try:
        revision = await asyncio.to_thread(pasarguard_revision, path)
    except (OSError, sqlite3.Error, EOFError) as exc:
        migrator.job.log(f"Schema revision of the backup could not be read: {exc}")
        return
    if revision and not await _revision_known_to_pasarguard(migrator, revision):
        raise NewerBackup(revision)
