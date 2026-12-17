"""Regression tests for v5.1.1 verified audit bug fixes."""

from __future__ import annotations

import pytest


# ---------------------------------------------------------------------------
# CRIT-02: PostgresWriter.reset_sequence must flush _batch_buf before MAX(id)
# ---------------------------------------------------------------------------

def test_crit02_postgres_reset_sequence_flushes_batch_before_max_id():
    from app.services.native_migration.adapters import PostgresWriter

    class FakeCursor:
        def __init__(self, state):
            self.state = state
            self._last_row = None

        def execute(self, sql, params=None):
            s = str(sql)
            if "SELECT MAX(id)" in s:
                max_id = max(self.state["rows"]) if self.state["rows"] else None
                self._last_row = (max_id,)
            elif "setval(" in s:
                if "1, false" in s:
                    self.state["seq"] = 0
                else:
                    self.state["seq"] = int(params[1])
                self._last_row = (self.state["seq"],)

        def copy_expert(self, sql, stream):
            for line in stream.getvalue().splitlines():
                if not line:
                    continue
                row_id = int(line.split("\t")[0])
                self.state["rows"].append(row_id)

        def fetchone(self):
            return self._last_row

    class FakeConn:
        def __init__(self):
            self.state = {"rows": [], "seq": 0}

        def cursor(self):
            return FakeCursor(self.state)

        def commit(self):
            pass

    w = object.__new__(PostgresWriter)
    w._conn = FakeConn()
    w._bulk_load_active = True
    w._batch_buf = []
    w._batch_table = None
    w._batch_columns = None
    w._col_types = {"groups": {"id": "integer", "name": "text"}}
    w._enum_labels = {}
    w._not_null = {"groups": set()}
    w._max_len = {"groups": {}}
    w._value_clears = {}
    w._notes = []
    w._psql = None
    w._Json = None

    # Insert 730 rows in bulk mode: 500 flush on threshold, 230 remain buffered.
    for i in range(1, 731):
        w.insert("groups", ["id", "name"], (i, f"g{i}"))

    w.reset_sequence("groups")
    w.commit()

    max_id = max(w._conn.state["rows"])
    nextval = w._conn.state["seq"] + 1
    assert max_id == 730
    assert nextval > max_id, f"expected nextval ({nextval}) > max_id ({max_id})"
