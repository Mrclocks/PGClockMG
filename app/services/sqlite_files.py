"""Safe handling of SQLite files that may have WAL side files.

Copying only ``db.sqlite3`` loses pages that still live in ``-wal``; dropping a new main
file next to an old ``-wal`` makes SQLite replay foreign pages ("disk image is malformed").
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

SIDE_SUFFIXES = ("-wal", "-shm", "-journal")


def side_files(path: Path) -> list[Path]:
    return [path.with_name(path.name + s) for s in SIDE_SUFFIXES]


def remove_sqlite(path: Path) -> None:
    for p in (path, *side_files(path)):
        p.unlink(missing_ok=True)


def copy_sqlite(src: Path, dest: Path) -> None:
    """Replace ``dest`` with a complete, consistent copy of ``src``."""
    src, dest = Path(src), Path(dest).resolve()  # a link to another disk stays a link
    if src.resolve() == dest:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".incoming")
    remove_sqlite(tmp)
    if any(p.exists() and p.stat().st_size for p in side_files(src)):
        # Let SQLite merge the side files; the backup API reads a stable snapshot.
        a = sqlite3.connect(str(src))
        b = sqlite3.connect(str(tmp))
        try:
            a.backup(b)
        finally:
            a.close()
            b.close()
        shutil.copystat(src, tmp)
    else:
        shutil.copy2(src, tmp)
    for p in side_files(dest):
        p.unlink(missing_ok=True)
    os.replace(tmp, dest)
