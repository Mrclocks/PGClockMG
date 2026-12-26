"""Replacing a SQLite file must not mix it with the previous file's WAL."""

import sqlite3

from app.services.sqlite_files import copy_sqlite, remove_sqlite


def _db(path, value, wal=False):
    c = sqlite3.connect(path)
    if wal:
        c.execute("pragma journal_mode=wal")
        c.execute("pragma wal_autocheckpoint=0")
    c.execute("create table t(v)")
    c.execute("insert into t values(?)", (value,))
    c.commit()
    return c


def _read(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("select v from t").fetchall(), c.execute("pragma integrity_check").fetchone()
    finally:
        c.close()


def test_old_wal_does_not_reach_the_new_file(tmp_path):
    live = _db(tmp_path / "live", "old", wal=True)
    wal = (tmp_path / "live-wal").read_bytes()
    live.close()
    (tmp_path / "live-wal").write_bytes(wal)
    _db(tmp_path / "new", "new").close()
    copy_sqlite(tmp_path / "new", tmp_path / "live")
    assert _read(tmp_path / "live") == ([("new",)], ("ok",))


def test_uncheckpointed_rows_are_copied(tmp_path):
    src = _db(tmp_path / "src", "only in wal", wal=True)
    copy_sqlite(tmp_path / "src", tmp_path / "dst")
    src.close()
    assert _read(tmp_path / "dst")[0] == [("only in wal",)]
    remove_sqlite(tmp_path / "dst")
    assert not list(tmp_path.glob("dst*"))
