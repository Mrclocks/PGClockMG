"""Database readers/writers for universal cross-DB copy."""

from __future__ import annotations

import json
import sqlite3
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, Iterable

from app.services.native_migration.copy_core import (
    TABLE_ORDER,
    SKIP_TABLES,
    SUBSCRIPTION_TABLES,
    MIGRATION_ABORT_IF_ZERO,
    STRICT_COMPLETE_TABLES,
    OPTIONAL_FK_COLUMNS,
    TARGET_INSERT_DEFAULTS,
    JSON_COLUMNS,
    BOOL_COLUMNS,
    convert_value,
    register_binary_columns,
    build_table_column_plan,
    build_inbound_tag_lookup,
    apply_host_defaults,
    parse_not_null_column,
    to_bool,
    sqlite_columns,
    sqlite_table_names,
)


def _dsn_from_conn(conn: dict, db_type: str) -> dict:
    from app.services.db_credentials import migration_port

    default_user = "postgres" if db_type in ("postgresql", "timescaledb") else "root"
    return {
        "host": conn.get("host") or "127.0.0.1",
        "port": migration_port(conn, db_type),
        "database": conn.get("database") or "pasarguard",
        "user": conn.get("user") or default_user,
        "password": conn.get("password") or "",
    }


class TableReader(ABC):
    @abstractmethod
    def source_tables(self) -> set[str]:
        pass

    @abstractmethod
    def source_columns(self, table: str) -> list[str]:
        pass

    @abstractmethod
    def fetch_rows(self, table: str, columns: list[str]) -> Iterable[tuple]:
        pass

    def count_rows(self, table: str) -> int:
        """Row count without loading the table into memory. -1 on failure."""
        try:
            cols = self.source_columns(table)
            if not cols:
                return 0
            key_col = "id" if "id" in cols else cols[0]
            return sum(1 for _ in self.fetch_rows(table, [key_col]))
        except Exception:
            return -1

    @abstractmethod
    def close(self) -> None:
        pass


class TableWriter(ABC):
    @abstractmethod
    def target_columns(self, table: str) -> list[str]:
        pass

    def binary_columns(self, table: str) -> list[str]:
        """Columns of ``table`` that hold raw bytes in the TARGET schema (bytea / BLOB / VARBINARY)."""
        return []

    @abstractmethod
    def truncate(self, table: str) -> None:
        pass

    def prepare_replace(self, tables: list[str]) -> None:
        """Optional: wipe all listed tables once before inserts (avoids mid-copy CASCADE)."""
        return None

    def begin_bulk_load(self) -> None:
        """Optional: disable FK checks for the duration of inserts."""
        return None

    def end_bulk_load(self) -> None:
        """Optional: restore FK checks after inserts."""
        return None

    @abstractmethod
    def insert(self, table: str, columns: list[str], values: tuple) -> None:
        pass

    @abstractmethod
    def reset_sequence(self, table: str) -> None:
        pass

    @abstractmethod
    def set_alembic_version(self, version: str) -> None:
        pass

    @abstractmethod
    def commit(self) -> None:
        pass

    @abstractmethod
    def close(self) -> None:
        pass

    def row_count(self, table: str) -> int:
        """Rows in table after last commit (best effort)."""
        return -1

    def recover(self) -> None:
        """Recover writer after a failed statement (no-op by default)."""
        pass


class SqliteReader(TableReader):
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row

    def source_tables(self) -> set[str]:
        return sqlite_table_names(self._conn)

    def source_columns(self, table: str) -> list[str]:
        return sqlite_columns(self._conn, table)

    def count_rows(self, table: str) -> int:
        safe = "".join(c for c in table if c.isalnum() or c == "_")
        if safe != table:
            return -1
        try:
            cur = self._conn.execute(f'SELECT COUNT(*) FROM "{safe}"')
            return int(cur.fetchone()[0])
        except Exception:
            return -1

    def fetch_rows(self, table: str, columns: list[str]) -> Iterable[tuple]:
        # Quote identifiers like MysqlReader/PostgresReader — reserved names break otherwise.
        safe = "".join(c for c in table if c.isalnum() or c == "_")
        if safe != table or not safe:
            raise RuntimeError(f"Unsafe SQLite table name: {table!r}")
        cols = ", ".join(f'"{c}"' for c in columns)
        for row in self._conn.execute(f'SELECT {cols} FROM "{safe}"'):
            yield tuple(row[c] for c in columns)

    def close(self) -> None:
        self._conn.close()


def _pg_session_utc(conn) -> None:
    """Best-effort ``SET TIME ZONE 'UTC'`` (PgBouncer may not keep it — the writer also
    sends explicit ``+00:00`` offsets for timestamptz columns, so correctness never
    depends on the session zone)."""
    try:
        cur = conn.cursor()
        cur.execute("SET TIME ZONE 'UTC'")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


class MysqlReader(TableReader):
    def __init__(self, dsn: dict):
        import pymysql

        self._conn = pymysql.connect(
            host=dsn["host"],
            port=int(dsn["port"]),
            user=dsn["user"],
            password=dsn["password"],
            database=dsn["database"],
            charset="utf8mb4",
            # TIMESTAMP columns are read/written in the session zone — pin it to UTC.
            init_command="SET time_zone = '+00:00'",
        )
        self._db = dsn["database"]

    def source_tables(self) -> set[str]:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s",
            (self._db,),
        )
        return {r[0] for r in cur.fetchall()}

    def source_columns(self, table: str) -> list[str]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT COLUMN_NAME FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            ORDER BY ORDINAL_POSITION
            """,
            (self._db, table),
        )
        return [r[0] for r in cur.fetchall()]

    def count_rows(self, table: str) -> int:
        safe = "".join(c for c in table if c.isalnum() or c == "_")
        if safe != table:
            return -1
        try:
            cur = self._conn.cursor()
            cur.execute(f"SELECT COUNT(*) FROM `{safe}`")
            row = cur.fetchone()
            return int(row[0]) if row else -1
        except Exception:
            return -1

    def fetch_rows(self, table: str, columns: list[str]) -> Iterable[tuple]:
        # SSCursor streams rows — fetchall() OOM'd large Marzban `users` tables.
        import pymysql.cursors

        cur = self._conn.cursor(pymysql.cursors.SSCursor)
        cols = ", ".join(f"`{c}`" for c in columns)
        cur.execute(f"SELECT {cols} FROM `{table}`")
        try:
            while True:
                row = cur.fetchone()
                if row is None:
                    break
                yield row
        finally:
            cur.close()

    def close(self) -> None:
        self._conn.close()


class PostgresReader(TableReader):
    def __init__(self, dsn: dict):
        import psycopg2

        self._conn = psycopg2.connect(
            host=dsn["host"],
            port=int(dsn["port"]),
            dbname=dsn["database"],
            user=dsn["user"],
            password=dsn["password"],
        )
        _pg_session_utc(self._conn)

    def source_tables(self) -> set[str]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
            """
        )
        return {r[0] for r in cur.fetchall()}

    def source_columns(self, table: str) -> list[str]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            ORDER BY ordinal_position
            """,
            (table,),
        )
        return [r[0] for r in cur.fetchall()]

    def count_rows(self, table: str) -> int:
        safe = "".join(c for c in table if c.isalnum() or c == "_")
        if safe != table:
            return -1
        try:
            cur = self._conn.cursor()
            cur.execute(f'SELECT COUNT(*) FROM "{safe}"')
            row = cur.fetchone()
            return int(row[0]) if row else -1
        except Exception:
            return -1

    def fetch_rows(self, table: str, columns: list[str]) -> Iterable[tuple]:
        # Named server-side cursor — fetchall() OOM'd large tables on convert.
        cols = ", ".join(f'"{c}"' for c in columns)
        # Named cursors require an open transaction; commit any idle work first.
        self._conn.commit()
        cur = self._conn.cursor(name=f"pgmig_{table}")
        cur.itersize = 2_000
        try:
            cur.execute(f'SELECT {cols} FROM "{table}"')
            while True:
                rows = cur.fetchmany(2_000)
                if not rows:
                    break
                for row in rows:
                    yield row
        finally:
            cur.close()
            try:
                self._conn.commit()
            except Exception:
                pass

    def close(self) -> None:
        self._conn.close()


class SqliteWriter(TableWriter):
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._bulk_prepared = False
        self._bulk_load_active = False
        # Keep FK off for the lifetime of bulk replace — SQLite "foreign key mismatch"
        # also fires when unique indexes are missing/rebuilt mid-copy.
        self._conn.execute("PRAGMA foreign_keys = OFF")

    def _coerce_row(self, table: str, columns: list[str], values: tuple) -> tuple:
        out = []
        for col, val in zip(columns, values):
            val = convert_value(table, col, val)
            if col in BOOL_COLUMNS and val is not None:
                val = 1 if to_bool(val) else 0
            out.append(val)
        return tuple(out)

    def target_columns(self, table: str) -> list[str]:
        return sqlite_columns(self._conn, table)

    def binary_columns(self, table: str) -> list[str]:
        try:
            return [
                r[1] for r in self._conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                if "BLOB" in str(r[2] or "").upper()
            ]
        except Exception:
            return []

    def prepare_replace(self, tables: list[str]) -> None:
        self._conn.execute("PRAGMA foreign_keys = OFF")
        for t in tables:
            safe = "".join(c for c in t if c.isalnum() or c == "_")
            if safe != t:
                continue
            try:
                self._conn.execute(f'DELETE FROM "{safe}"')
            except Exception:
                pass
        self._conn.commit()
        self._bulk_prepared = True
        self._bulk_load_active = True

    def begin_bulk_load(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = OFF")
        self._bulk_load_active = True

    def end_bulk_load(self) -> None:
        if not getattr(self, "_bulk_load_active", False):
            return
        self._conn.commit()
        # Re-enable for any post-copy verification the caller may do on this connection.
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._bulk_load_active = False

    def truncate(self, table: str) -> None:
        if self._bulk_prepared:
            return
        self._conn.execute(f'DELETE FROM "{table}"')

    def insert(self, table: str, columns: list[str], values: tuple) -> None:
        values = self._coerce_row(table, columns, values)
        cols = ", ".join(f'"{c}"' for c in columns)
        ph = ", ".join(["?"] * len(columns))
        # Per-row savepoint so a bad row does not wipe earlier successful inserts.
        self._conn.execute("SAVEPOINT pgmig_row")
        try:
            self._conn.execute(f'INSERT INTO "{table}" ({cols}) VALUES ({ph})', values)
            self._conn.execute("RELEASE SAVEPOINT pgmig_row")
        except Exception:
            try:
                self._conn.execute("ROLLBACK TO SAVEPOINT pgmig_row")
            except Exception:
                pass
            raise

    def reset_sequence(self, table: str) -> None:
        pass

    def set_alembic_version(self, version: str) -> None:
        from app.services.native_migration.source_version import alembic_revisions_for_stamp

        revisions = alembic_revisions_for_stamp(version)
        if not revisions:
            return
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32))"
        )
        self._conn.execute("DELETE FROM alembic_version")
        for rev in revisions:
            self._conn.execute(
                "INSERT INTO alembic_version (version_num) VALUES (?)", (rev,)
            )

    def commit(self) -> None:
        self._conn.commit()

    def row_count(self, table: str) -> int:
        cur = self._conn.execute(f'SELECT COUNT(*) FROM "{table}"')
        return int(cur.fetchone()[0])

    def recover(self) -> None:
        """Rollback failed row only — never wipe successful inserts in this table."""
        try:
            self._conn.execute("ROLLBACK TO SAVEPOINT pgmig_row")
        except Exception:
            pass

    def close(self) -> None:
        self._conn.close()


class MysqlWriter(TableWriter):
    def __init__(self, dsn: dict):
        import pymysql

        self._db = dsn["database"]
        self._conn = pymysql.connect(
            host=dsn["host"],
            port=int(dsn["port"]),
            user=dsn["user"],
            password=dsn["password"],
            database=self._db,
            charset="utf8mb4",
            autocommit=False,
            init_command="SET time_zone = '+00:00'",
        )
        self._col_meta: dict[str, dict[str, dict]] = {}
        self._enum_labels: dict[str, frozenset[str]] = {}
        self._bulk_prepared = False
        self._bulk_load_active = False
        self._value_clears: list[dict] = []
        self._batch_buf: list[tuple] = []
        self._batch_table: str | None = None
        self._batch_columns: list[str] | None = None
        self._batch_skips: dict[str, int] = {}
        self._batch_first_err: dict[str, str] = {}

    # Volume-only history tables: bad rows are rare, so multi-row INSERT is safe.
    # The row-by-row path below is the fallback if a batch fails.
    _BATCH_TABLES = frozenset({
        "node_user_usages", "node_usages", "node_usage_reset_logs", "node_outbound_usages",
        "user_subscription_updates", "notification_reminders",
    })
    _BATCH_FLUSH = 1000

    def _flush_batch(self) -> None:
        buf = self._batch_buf
        table, columns = self._batch_table, self._batch_columns
        self._batch_buf = []
        self._batch_table = None
        self._batch_columns = None
        if not buf or not table or not columns:
            return
        cols = ", ".join(f"`{c}`" for c in columns)
        ph = ", ".join(["%s"] * len(columns))
        sql = f"INSERT INTO `{table}` ({cols}) VALUES ({ph})"
        cur = self._conn.cursor()
        try:
            cur.executemany(sql, buf)
            return
        except Exception as exc:  # noqa: BLE001 — fall back to row-by-row
            note = getattr(self, "_log", None)
            if callable(note):
                try:
                    note(f"batch insert into {table} failed ({str(exc)[:120]}); retrying row by row")
                except Exception:
                    pass
        skipped = 0
        first_err = ""
        for row in buf:
            try:
                cur.execute(sql, row)
            except Exception as exc:  # noqa: BLE001
                skipped += 1
                if not first_err:
                    first_err = str(exc)[:160]
        if skipped:
            self._batch_skips[table] = self._batch_skips.get(table, 0) + skipped
            self._batch_first_err.setdefault(table, first_err)
            note = getattr(self, "_log", None)
            if callable(note):
                try:
                    note(f"batch insert {table}: {skipped} row(s) skipped (first error: {first_err})")
                except Exception:
                    pass

    def _load_meta(self, table: str) -> dict[str, dict]:
        if table in self._col_meta:
            return self._col_meta[table]
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            ORDER BY ORDINAL_POSITION
            """,
            (self._db, table),
        )
        meta: dict[str, dict] = {}
        for name, data_type, column_type, is_nullable in cur.fetchall():
            entry = {
                "data_type": data_type,
                "column_type": column_type or "",
                "nullable": is_nullable == "YES",
            }
            if data_type == "enum" and column_type:
                labels: list[str] = []
                inner = column_type[column_type.find("(") + 1 : column_type.rfind(")")]
                for part in inner.split(","):
                    part = part.strip().strip("'\"")
                    if part:
                        labels.append(part)
                entry["enum_labels"] = frozenset(labels)
            meta[name] = entry
        self._col_meta[table] = meta
        return meta

    def _fit_mysql_enum(self, labels: frozenset[str], val, nullable: bool):
        if val is None:
            return None
        if not isinstance(val, str):
            val = str(val)
        s = val.strip()
        if not s:
            return None if nullable else (sorted(labels)[0] if labels else None)
        if s in labels:
            return s
        low = s.lower()
        if low in labels:
            return low
        for lbl in labels:
            if lbl.lower() == low:
                return lbl
        # PasarGuard fingerprint.none may store as empty string in PG enum
        if low == "none" and "" in labels:
            return ""
        if nullable:
            return None
        if "none" in labels:
            return "none"
        return sorted(labels)[0] if labels else s

    def _coerce_row(self, table: str, columns: list[str], values: tuple) -> tuple:
        from app.services.native_migration.copy_core import (
            coerce_json_value,
            convert_value,
            normalize_datetime_for_sql,
            to_bool,
        )

        meta = self._load_meta(table)
        out = []
        for col, val in zip(columns, values):
            val = convert_value(table, col, val)
            col_meta = meta.get(col, {})
            data_type = col_meta.get("data_type", "")
            column_type = (col_meta.get("column_type") or "").lower()
            if data_type == "enum":
                labels = col_meta.get("enum_labels") or frozenset()
                val = self._fit_mysql_enum(
                    labels, val, col_meta.get("nullable", True),
                )
            elif data_type == "json" or "json" in column_type:
                # MariaDB often reports JSON columns as longtext + check constraint
                val = coerce_json_value(val)
            elif data_type in ("datetime", "timestamp", "date", "time"):
                if val is not None:
                    val = normalize_datetime_for_sql(val)
            elif (
                col in BOOL_COLUMNS
                or data_type == "bit"
                or (data_type == "tinyint" and "tinyint(1)" in column_type)
            ):
                if val is not None:
                    val = 1 if to_bool(val) else 0
            # Hard guarantee: PyMySQL rejects dict/list bind params
            if isinstance(val, (dict, list, tuple)):
                val = coerce_json_value(val if not isinstance(val, tuple) else list(val))
            out.append(val)
        return tuple(out)

    def enum_columns(self, table: str) -> list[str]:
        meta = self._load_meta(table)
        return [c for c, m in meta.items() if m.get("data_type") == "enum"]

    def json_columns(self, table: str, columns: list[str]) -> list[str]:
        meta = self._load_meta(table)
        return [
            c for c in columns
            if meta.get(c, {}).get("data_type") == "json" or c in JSON_COLUMNS
        ]

    def target_columns(self, table: str) -> list[str]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT COLUMN_NAME FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            ORDER BY ORDINAL_POSITION
            """,
            (self._db, table),
        )
        return [r[0] for r in cur.fetchall()]

    def binary_columns(self, table: str) -> list[str]:
        try:
            meta = self._load_meta(table)
        except Exception:
            return []
        binary = {"binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"}
        return [c for c, m in meta.items() if str(m.get("data_type") or "").lower() in binary]

    def truncate(self, table: str) -> None:
        self._flush_batch()
        if getattr(self, "_bulk_prepared", False):
            return
        cur = self._conn.cursor()
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        cur.execute(f"TRUNCATE TABLE `{table}`")
        cur.execute("SET FOREIGN_KEY_CHECKS = 1")

    def prepare_replace(self, tables: list[str]) -> None:
        cur = self._conn.cursor()
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        for t in tables:
            safe = "".join(c for c in t if c.isalnum() or c == "_")
            if safe != t:
                continue
            try:
                cur.execute(f"TRUNCATE TABLE `{safe}`")
            except Exception:
                pass
        # Keep FK checks off until end_bulk_load
        self._conn.commit()
        self._bulk_prepared = True
        self._bulk_load_active = True

    def begin_bulk_load(self) -> None:
        cur = self._conn.cursor()
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        self._conn.commit()
        self._bulk_load_active = True

    def end_bulk_load(self) -> None:
        if not getattr(self, "_bulk_load_active", False):
            return
        self._flush_batch()
        cur = self._conn.cursor()
        cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        self._conn.commit()
        self._bulk_load_active = False

    def commit(self) -> None:
        self._flush_batch()
        self._conn.commit()

    def row_count(self, table: str) -> int:
        self._flush_batch()
        cur = self._conn.cursor()
        cur.execute(f"SELECT COUNT(*) FROM `{table}`")
        row = cur.fetchone()
        return int(row[0]) if row else -1

    def recover(self) -> None:
        """Rollback failed row only — never wipe successful inserts in this table."""
        try:
            cur = self._conn.cursor()
            cur.execute("ROLLBACK TO SAVEPOINT pgmig_row")
        except Exception:
            pass

    def insert(self, table: str, columns: list[str], values: tuple) -> None:
        values = self._coerce_row(table, columns, values)
        # InnoDB keeps the txn usable after a failed INSERT — SAVEPOINT per row
        # is pure overhead and dominates wall time on large Marzban `users` tables.
        if getattr(self, "_bulk_load_active", False):
            if table in self._BATCH_TABLES:
                if self._batch_table not in (None, table) or self._batch_columns not in (None, columns):
                    self._flush_batch()
                self._batch_table = table
                self._batch_columns = list(columns)
                self._batch_buf.append(values)
                if len(self._batch_buf) >= self._BATCH_FLUSH:
                    self._flush_batch()
                return
            self._flush_batch()
            self._insert_plain(table, columns, values)
            return
        cur = self._conn.cursor()
        try:
            cur.execute("SAVEPOINT pgmig_row")
            cols = ", ".join(f"`{c}`" for c in columns)
            ph = ", ".join(["%s"] * len(columns))
            cur.execute(f"INSERT INTO `{table}` ({cols}) VALUES ({ph})", values)
            cur.execute("RELEASE SAVEPOINT pgmig_row")
        except Exception:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT pgmig_row")
            except Exception:
                pass
            raise

    def _insert_plain(self, table: str, columns: list[str], values: tuple) -> None:
        cur = self._conn.cursor()
        cols = ", ".join(f"`{c}`" for c in columns)
        ph = ", ".join(["%s"] * len(columns))
        cur.execute(f"INSERT INTO `{table}` ({cols}) VALUES ({ph})", values)

    def reset_sequence(self, table: str) -> None:
        self._flush_batch()
        cur = self._conn.cursor()
        cur.execute(f"SELECT COALESCE(MAX(id), 0) + 1 FROM `{table}`")
        row = cur.fetchone()
        nxt = row[0] if row else 1
        cur.execute(f"ALTER TABLE `{table}` AUTO_INCREMENT = {int(nxt)}")

    def set_alembic_version(self, version: str) -> None:
        from app.services.native_migration.source_version import alembic_revisions_for_stamp

        revisions = alembic_revisions_for_stamp(version)
        if not revisions:
            return
        cur = self._conn.cursor()
        cur.execute("DELETE FROM alembic_version")
        for rev in revisions:
            cur.execute(
                "INSERT INTO alembic_version (version_num) VALUES (%s)", (rev,)
            )

    def close(self) -> None:
        self._conn.close()


class PostgresWriter(TableWriter):
    def __init__(self, dsn: dict):
        import psycopg2
        from psycopg2 import sql as psql

        self._psql = psql
        self._conn = psycopg2.connect(
            host=dsn["host"],
            port=int(dsn["port"]),
            dbname=dsn["database"],
            user=dsn["user"],
            password=dsn["password"],
        )
        _pg_session_utc(self._conn)
        self._col_types: dict[str, dict[str, str]] = {}
        self._col_nullable: dict[str, dict[str, bool]] = {}
        self._enum_labels: dict[str, frozenset[str]] = {}
        self._bulk_prepared = False
        self._bulk_load_active = False
        self._fk_disabled = False
        self._fk_mode: str | None = None  # "replica" | "triggers" | None
        self._trigger_tables: list[str] = []
        self._batch_buf: list[tuple] = []
        self._batch_table: str | None = None
        self._batch_columns: list[str] | None = None
        self._value_clears: list[dict] = []
        self._BATCH_FLUSH = 500

    def _note(self, msg: str) -> None:
        fn = getattr(self, "_log", None)
        if callable(fn):
            try:
                fn(msg)
            except Exception:
                pass

    def _set_replication_role(self, role: str) -> bool:
        """Best-effort SET session_replication_role (needs superuser)."""
        try:
            cur = self._conn.cursor()
            cur.execute(
                self._psql.SQL("SET session_replication_role = {}").format(
                    self._psql.Literal(role)
                )
            )
            return True
        except Exception as exc:  # noqa: BLE001
            try:
                self._conn.rollback()
            except Exception:
                pass
            self._note(f"session_replication_role={role} not applied ({exc})")
            return False

    def _disable_table_triggers(self, tables: list[str]) -> bool:
        """Fallback for non-superuser: table owner can DISABLE TRIGGER ALL.

        This is what actually makes admins/users copy succeed when the DB role is
        `pasarguard` (not superuser) — session_replication_role is denied there.
        """
        cur = self._conn.cursor()
        disabled: list[str] = []
        for t in tables:
            try:
                cur.execute(
                    self._psql.SQL("ALTER TABLE {} DISABLE TRIGGER ALL").format(
                        self._psql.Identifier(t)
                    )
                )
                disabled.append(t)
            except Exception as exc:  # noqa: BLE001
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                # Re-open a clean txn and continue — partial disable still helps.
                cur = self._conn.cursor()
                self._note(f"DISABLE TRIGGER ALL failed on {t}: {exc}")
        if not disabled:
            return False
        self._conn.commit()
        self._trigger_tables = disabled
        return True

    def _enable_table_triggers(self) -> None:
        tables = list(getattr(self, "_trigger_tables", []) or [])
        if not tables:
            return
        cur = self._conn.cursor()
        for t in tables:
            try:
                cur.execute(
                    self._psql.SQL("ALTER TABLE {} ENABLE TRIGGER ALL").format(
                        self._psql.Identifier(t)
                    )
                )
            except Exception as exc:  # noqa: BLE001
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                cur = self._conn.cursor()
                self._note(f"ENABLE TRIGGER ALL failed on {t}: {exc}")
        try:
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
        self._trigger_tables = []

    def _disable_fk(self, tables: list[str]) -> bool:
        if self._set_replication_role("replica"):
            self._fk_mode = "replica"
            self._fk_disabled = True
            self._note("FK enforcement during copy: disabled (session_replication_role=replica)")
            return True
        if self._disable_table_triggers(tables):
            self._fk_mode = "triggers"
            self._fk_disabled = True
            self._note(
                f"FK enforcement during copy: disabled via ALTER TABLE DISABLE TRIGGER ALL "
                f"({len(self._trigger_tables)} tables)"
            )
            return True
        self._fk_mode = None
        self._fk_disabled = False
        self._note(
            "FK enforcement during copy: ENABLED — relying on parent-first table order "
            "(admin_roles→admins→users). Non-superuser + no trigger rights."
        )
        return False

    def prepare_replace(self, tables: list[str]) -> None:
        """Wipe all copy targets once, up front. Per-table TRUNCATE CASCADE was wiping
        users/admins when a later parent table (e.g. admin_roles) was truncated."""
        existing = []
        for t in tables:
            safe = "".join(c for c in t if c.isalnum() or c == "_")
            if safe != t:
                continue
            if self.target_columns(t):
                existing.append(t)
        if not existing:
            return
        # Disable FK before TRUNCATE+insert. Prefer replica role; fall back to
        # DISABLE TRIGGER ALL (works as table owner without superuser).
        self._disable_fk(existing)
        cur = self._conn.cursor()
        idents = self._psql.SQL(", ").join(self._psql.Identifier(t) for t in existing)
        cur.execute(
            self._psql.SQL("TRUNCATE TABLE {} RESTART IDENTITY CASCADE").format(idents)
        )
        self._conn.commit()
        self._bulk_prepared = True
        self._bulk_load_active = True

    def begin_bulk_load(self) -> None:
        # prepare_replace already disabled FK; only retry if that never ran.
        if not getattr(self, "_fk_disabled", False):
            # Without a table list we can still try replica mode.
            if self._set_replication_role("replica"):
                self._fk_mode = "replica"
                self._fk_disabled = True
        self._bulk_load_active = True

    def end_bulk_load(self) -> None:
        if not getattr(self, "_bulk_load_active", False):
            return
        try:
            self._flush_batch()
        except Exception as exc:
            self._note(f"batch flush at end_bulk_load: {exc}")
            try:
                self._conn.rollback()
            except Exception:
                pass
        mode = getattr(self, "_fk_mode", None)
        if mode == "replica":
            self._set_replication_role("origin")
        elif mode == "triggers":
            self._enable_table_triggers()
        try:
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
        self._bulk_load_active = False
        self._fk_disabled = False
        self._fk_mode = None

    def truncate(self, table: str) -> None:
        if self._bulk_prepared:
            return
        # Never CASCADE here — that deletes already-copied child tables (users via admins).
        cur = self._conn.cursor()
        cur.execute(
            self._psql.SQL("TRUNCATE TABLE {} RESTART IDENTITY").format(
                self._psql.Identifier(table)
            )
        )

    def _enum_labels_for(self, udt_name: str) -> frozenset[str]:
        if udt_name not in self._enum_labels:
            cur = self._conn.cursor()
            cur.execute(
                """
                SELECT e.enumlabel
                FROM pg_enum e
                JOIN pg_type t ON e.enumtypid = t.oid
                WHERE t.typname = %s
                """,
                (udt_name,),
            )
            self._enum_labels[udt_name] = frozenset(r[0] for r in cur.fetchall())
        return self._enum_labels[udt_name]

    def _types_for(self, table: str) -> dict[str, str]:
        if table in self._col_types:
            return self._col_types[table]
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT column_name, data_type, udt_name, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            """,
            (table,),
        )
        types: dict[str, str] = {}
        nullable: dict[str, bool] = {}
        for name, data_type, udt_name, is_nullable in cur.fetchall():
            nullable[name] = is_nullable == "YES"
            if data_type == "boolean" or udt_name == "bool":
                types[name] = "boolean"
            elif data_type == "USER-DEFINED":
                types[name] = f"enum:{udt_name}"
            else:
                types[name] = data_type or udt_name or ""
        self._col_types[table] = types
        self._col_nullable[table] = nullable
        return types

    def _nullable_for(self, table: str, column: str) -> bool:
        if table not in self._col_nullable:
            self._types_for(table)
        return self._col_nullable.get(table, {}).get(column, True)

    def binary_columns(self, table: str) -> list[str]:
        try:
            return [c for c, kind in self._types_for(table).items() if kind == "bytea"]
        except Exception:
            return []

    def _note_value_clear(
        self, table: str, col: str, raw, action: str, *, reason: str,
    ) -> None:
        samples = getattr(self, "_value_clears", None)
        if samples is None:
            self._value_clears = []
            samples = self._value_clears
        if len(samples) >= 40:
            return
        samples.append({
            "table": table,
            "column": col,
            "raw": (str(raw)[:80] if raw is not None else None),
            "action": action,
            "reason": reason,
        })

    def _fit_enum(self, udt_name: str, val, nullable: bool, *, table: str = "", col: str = ""):
        labels = self._enum_labels_for(udt_name)
        if val is None:
            return None
        if not isinstance(val, str):
            return val
        s = val.strip()
        if not s:
            if nullable:
                return None
            if "none" in labels:
                return "none"
            return sorted(labels)[0] if labels else None
        # Match real enum labels FIRST — ProxyHostSecurity/Fingerprint use
        # literal ``none``; collapsing it to NULL before the label check
        # corrupted hosts after sqlite→postgresql/timescaledb.
        if s in labels:
            return s
        low = s.lower()
        if low in labels:
            return low
        for lbl in labels:
            if lbl.lower() == low:
                return lbl
        if low in ("none", "null", "default"):
            if nullable:
                if table and col and s:
                    self._note_value_clear(table, col, s, "null", reason="enum_none_alias")
                return None
            if "none" in labels:
                return "none"
            return sorted(labels)[0] if labels else None
        if nullable:
            if table and col:
                self._note_value_clear(table, col, s, "null", reason="unknown_enum")
            return None
        fallback = sorted(labels)[0] if labels else None
        if table and col and fallback is not None and fallback != s:
            self._note_value_clear(
                table, col, s, str(fallback), reason="unknown_enum_default",
            )
        return fallback

    def _coerce_row(self, table: str, columns: list[str], values: tuple) -> tuple:
        from psycopg2.extras import Json

        from app.services.native_migration.copy_core import (
            coerce_json_value, convert_value, to_bool,
        )

        types = self._types_for(table)
        out = []
        for col, val in zip(columns, values):
            kind = types.get(col, "")
            raw_in = val
            val = convert_value(table, col, val)
            if kind == "boolean":
                out.append(to_bool(val) if val is not None else None)
            elif kind.startswith("enum:"):
                udt = kind.split(":", 1)[1]
                out.append(
                    self._fit_enum(
                        udt, val, self._nullable_for(table, col),
                        table=table, col=col,
                    )
                )
            elif kind in ("json", "jsonb"):
                parsed = coerce_json_value(val)
                if parsed:
                    out.append(Json(json.loads(parsed)))
                else:
                    if raw_in not in (None, "", b"", [], {}):
                        self._note_value_clear(
                            table, col, raw_in, "null", reason="invalid_json",
                        )
                    out.append(None)
            elif kind in (
                "integer", "bigint", "smallint", "numeric", "double precision", "real",
            ) and val is not None and isinstance(val, str) and val.strip().isdigit():
                out.append(int(val.strip()))
            elif kind == "timestamp with time zone" and isinstance(val, str) and ":" in val:
                # Values are naive UTC strings; without an offset PostgreSQL would read
                # them in the server/session zone and shift every date.
                from app.services.native_migration.copy_core import _TZ_TAIL_RE

                out.append(val if _TZ_TAIL_RE.search(val.strip()) else f"{val.strip()}+00:00")
            else:
                out.append(val)
        return tuple(out)

    def json_columns(self, table: str, columns: list[str]) -> list[str]:
        types = self._types_for(table)
        return [
            c for c in columns
            if types.get(c, "") in ("json", "jsonb") or c in JSON_COLUMNS
        ]

    def recover(self) -> None:
        """Rollback failed row only — never wipe successful inserts in this table."""
        from psycopg2 import extensions

        if self._conn.get_transaction_status() != extensions.TRANSACTION_STATUS_INERROR:
            return
        try:
            cur = self._conn.cursor()
            cur.execute("ROLLBACK TO SAVEPOINT pgmig_row")
        except Exception:
            pass

    def target_columns(self, table: str) -> list[str]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            ORDER BY ordinal_position
            """,
            (table,),
        )
        return [r[0] for r in cur.fetchall()]

    # Prefer COPY FROM STDIN once a bulk buffer is large enough.
    _COPY_MIN = 64

    @staticmethod
    def _copy_cell(val) -> str:
        """Serialize one already-coerced value for PostgreSQL text COPY."""
        import json as _json

        if val is None:
            return "\\N"
        if isinstance(val, bool):
            return "t" if val else "f"
        if isinstance(val, (bytes, bytearray, memoryview)):
            val = bytes(val).decode("utf-8", errors="replace")
        # psycopg2.extras.Json — dump adapted payload
        adapted = getattr(val, "adapted", None)
        if adapted is not None and type(val).__name__ == "Json":
            dumps = getattr(val, "dumps", None)
            try:
                s = dumps(adapted) if callable(dumps) else _json.dumps(adapted, ensure_ascii=False)
            except Exception:
                s = _json.dumps(adapted, ensure_ascii=False, default=str)
        elif isinstance(val, (dict, list, tuple)):
            s = _json.dumps(val if not isinstance(val, tuple) else list(val), ensure_ascii=False, default=str)
        else:
            s = str(val)
        return (
            s.replace("\\", "\\\\")
            .replace("\t", "\\t")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )

    def _flush_batch_copy(self, table: str, columns: list[str], buf: list[tuple]) -> None:
        import io

        col_list = ", ".join(f'"{c}"' for c in columns)
        sql = f'COPY "{table}" ({col_list}) FROM STDIN'
        stream = io.StringIO()
        for row in buf:
            stream.write("\t".join(self._copy_cell(v) for v in row))
            stream.write("\n")
        stream.seek(0)
        cur = self._conn.cursor()
        cur.copy_expert(sql, stream)

    def _flush_batch_insert(self, table: str, columns: list[str], buf: list[tuple]) -> None:
        from psycopg2.extras import execute_batch

        cur = self._conn.cursor()
        col_list = self._psql.SQL(", ").join(self._psql.Identifier(c) for c in columns)
        placeholders = self._psql.SQL(", ").join(self._psql.Placeholder() for _ in columns)
        q = self._psql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            self._psql.Identifier(table), col_list, placeholders
        )
        try:
            cur.execute("SAVEPOINT pgmig_batch")
            execute_batch(cur, q, buf, page_size=min(len(buf), 200))
            cur.execute("RELEASE SAVEPOINT pgmig_batch")
            return
        except Exception as batch_exc:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT pgmig_batch")
            except Exception:
                pass
            try:
                cur.execute("RELEASE SAVEPOINT pgmig_batch")
            except Exception:
                pass
            skipped = 0
            for row in buf:
                cur.execute("SAVEPOINT pgmig_row")
                try:
                    cur.execute(q, row)
                    cur.execute("RELEASE SAVEPOINT pgmig_row")
                except Exception as row_exc:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT pgmig_row")
                    except Exception:
                        pass
                    try:
                        cur.execute("RELEASE SAVEPOINT pgmig_row")
                    except Exception:
                        pass
                    skipped += 1
                    if skipped <= 5:
                        self._note(f"batch insert skipped bad row in {table}: {row_exc}")
            if skipped:
                self._note(
                    f"batch insert {table}: skipped {skipped}/{len(buf)} bad row(s) "
                    f"after execute_batch error ({batch_exc})"
                )

    def _flush_batch(self) -> None:
        buf = getattr(self, "_batch_buf", None) or []
        if not buf:
            return
        table = self._batch_table
        columns = self._batch_columns
        self._batch_buf = []
        self._batch_table = None
        self._batch_columns = None
        if not table or not columns:
            return
        use_copy = len(buf) >= int(getattr(self, "_COPY_MIN", 64) or 64)
        if use_copy:
            cur = self._conn.cursor()
            # SAVEPOINT — never rollback the whole txn (that would drop earlier
            # successful flushes still uncommitted in this bulk load).
            try:
                cur.execute("SAVEPOINT pgmig_copy")
                self._flush_batch_copy(table, columns, buf)
                cur.execute("RELEASE SAVEPOINT pgmig_copy")
                return
            except Exception as exc:
                self._note(f"COPY FROM {table} failed ({exc}); falling back to execute_batch")
                try:
                    cur.execute("ROLLBACK TO SAVEPOINT pgmig_copy")
                except Exception:
                    pass
                try:
                    cur.execute("RELEASE SAVEPOINT pgmig_copy")
                except Exception:
                    pass
        self._flush_batch_insert(table, columns, buf)

    # Soft-skip / retry tables need per-row savepoints — batch would hide bad rows.
    _NO_BATCH_TABLES = frozenset({
        "users", "user_templates", "hosts", "admins", "inbounds",
    })

    def insert(self, table: str, columns: list[str], values: tuple) -> None:
        values = self._coerce_row(table, columns, values)
        # Bulk path: buffer multi-row inserts (savepoint-per-row kills large copies).
        use_batch = (
            getattr(self, "_bulk_load_active", False)
            and table not in self._NO_BATCH_TABLES
            and not self.binary_columns(table)  # bytea must not go through text COPY
        )
        if use_batch:
            if (
                self._batch_table not in (None, table)
                or self._batch_columns not in (None, columns)
            ):
                self._flush_batch()
            self._batch_table = table
            self._batch_columns = list(columns)
            self._batch_buf.append(values)
            if len(self._batch_buf) >= getattr(self, "_BATCH_FLUSH", 500):
                self._flush_batch()
            return
        if getattr(self, "_batch_buf", None):
            self._flush_batch()
        # Per-row savepoint so soft-skip / enum-retry can continue after a bad row.
        cur = self._conn.cursor()
        cur.execute("SAVEPOINT pgmig_row")
        try:
            col_list = self._psql.SQL(", ").join(self._psql.Identifier(c) for c in columns)
            placeholders = self._psql.SQL(", ").join(self._psql.Placeholder() for _ in columns)
            q = self._psql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                self._psql.Identifier(table), col_list, placeholders
            )
            cur.execute(q, values)
            cur.execute("RELEASE SAVEPOINT pgmig_row")
        except Exception:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT pgmig_row")
            except Exception:
                pass
            raise

    def commit(self) -> None:
        try:
            self._flush_batch()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise
        self._conn.commit()

    def reset_sequence(self, table: str) -> None:
        self._flush_batch()
        cur = self._conn.cursor()
        safe = "".join(c for c in table if c.isalnum() or c == "_")
        if safe != table:
            return
        cur.execute(f'SELECT MAX(id) FROM "{safe}"')
        row = cur.fetchone()
        max_id = row[0] if row else None
        if max_id is None:
            # Empty table: next nextval must be 1 (is_called=false).
            cur.execute(
                "SELECT setval(pg_get_serial_sequence(%s, 'id'), 1, false)",
                (table,),
            )
        else:
            cur.execute(
                "SELECT setval(pg_get_serial_sequence(%s, 'id'), %s, true)",
                (table, int(max_id)),
            )

    def set_alembic_version(self, version: str) -> None:
        from app.services.native_migration.source_version import alembic_revisions_for_stamp

        revisions = alembic_revisions_for_stamp(version)
        if not revisions:
            return
        self._flush_batch()
        cur = self._conn.cursor()
        cur.execute("DELETE FROM alembic_version")
        for rev in revisions:
            cur.execute(
                "INSERT INTO alembic_version (version_num) VALUES (%s)", (rev,)
            )

    def row_count(self, table: str) -> int:
        cur = self._conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "{table}"')
        row = cur.fetchone()
        return int(row[0]) if row else -1

    def enum_columns(self, table: str) -> list[str]:
        types = self._types_for(table)
        return [c for c, k in types.items() if k.startswith("enum:")]

    def boolean_columns(self, table: str, columns: list[str]) -> list[str]:
        types = self._types_for(table)
        return [c for c in columns if types.get(c) == "boolean"]

    def close(self) -> None:
        self._conn.close()


def create_reader(db_type: str, source_path: str | None, conn: dict) -> TableReader:
    if db_type == "sqlite":
        if not source_path:
            raise ValueError("SQLite source path required")
        return SqliteReader(source_path)
    dsn = _dsn_from_conn(conn, db_type)
    if db_type in ("mysql", "mariadb"):
        return MysqlReader(dsn)
    if db_type in ("postgresql", "timescaledb"):
        return PostgresReader(dsn)
    raise ValueError(f"Unsupported source database: {db_type}")


def create_writer(db_type: str, conn: dict, target_path: str | None = None) -> TableWriter:
    if db_type == "sqlite":
        path = target_path or conn.get("sqlite_path")
        if not path:
            raise ValueError("SQLite target path required")
        return SqliteWriter(path)
    dsn = _dsn_from_conn(conn, db_type)
    if db_type in ("mysql", "mariadb"):
        return MysqlWriter(dsn)
    if db_type in ("postgresql", "timescaledb"):
        return PostgresWriter(dsn)
    raise ValueError(f"Unsupported target database: {db_type}")


def _attempt_insert(
    writer: TableWriter,
    table: str,
    columns: list[str],
    values: tuple,
) -> tuple[bool, str | None]:
    try:
        writer.insert(table, columns, values)
        return True, None
    except Exception as exc:
        writer.recover()
        return False, str(exc)


def _retry_null_columns(
    writer: TableWriter,
    table: str,
    columns: list[str],
    values: tuple,
    cols_to_null: list[str],
) -> tuple[bool, str | None]:
    if not cols_to_null:
        return False, "no columns to null"
    cols = list(columns)
    vals = list(values)
    for col in cols_to_null:
        if col in cols:
            vals[cols.index(col)] = None
    return _attempt_insert(writer, table, cols, tuple(vals))


def _retry_null_columns_minimal(
    writer: TableWriter,
    table: str,
    columns: list[str],
    values: tuple,
    cols_to_null: list[str],
) -> tuple[bool, str | None, list[str]]:
    """Null the fewest columns possible: try each offending column alone first.

    Falls back to nulling all candidates (previous behaviour) so no row that
    used to copy is lost. Returns (ok, err, cleared_columns).
    """
    cols = list(columns)
    candidates = [
        c for c in cols_to_null
        if c in cols and values[cols.index(c)] is not None
    ]
    if len(candidates) > 1:
        for col in candidates:
            ok, _err = _retry_null_columns(writer, table, columns, values, [col])
            if ok:
                return True, None, [col]
    ok, err = _retry_null_columns(writer, table, columns, values, cols_to_null)
    return ok, err, list(cols_to_null) if ok else []


def _retry_with_defaults(
    writer: TableWriter,
    table: str,
    columns: list[str],
    values: tuple,
    overrides: dict[str, object],
) -> tuple[bool, str | None]:
    if not overrides:
        return False, "no defaults"
    cols = list(columns)
    vals = list(values)
    for col, default in overrides.items():
        if col in cols:
            vals[cols.index(col)] = default
    return _attempt_insert(writer, table, cols, tuple(vals))


def _try_insert_host_row(
    writer: TableWriter,
    columns: list[str],
    values: tuple,
    log: Callable[[str], None],
) -> tuple[bool, str | None]:
    """Hosts: multi-tier fallback so subscription hosts always copy."""
    table = "hosts"
    values = apply_host_defaults(columns, values)

    ok, err = _try_insert_row(writer, table, columns, values, log)
    if ok:
        return True, None

    host_defaults = {
        k: v for k, v in TARGET_INSERT_DEFAULTS.get("hosts", {}).items() if k in columns
    }
    ok2, err2 = _retry_with_defaults(writer, table, columns, values, host_defaults)
    if ok2:
        log("hosts: copied with PasarGuard defaults fallback")
        return True, None

    relax = [c for c in columns if c in JSON_COLUMNS or c in ("alpn", "inbound_tag")]
    if relax:
        ok3, err3 = _retry_null_columns(writer, table, columns, values, relax)
        if ok3:
            log("hosts: copied with relaxed JSON/ALPN/inbound_tag")
            return True, None
        err = err3 or err

    minimal_order = (
        "id", "remark", "address", "priority", "security", "fingerprint",
        "random_user_agent", "use_sni_as_host", "inbound_tag",
    )
    minimal = [c for c in minimal_order if c in columns]
    if minimal and len(minimal) < len(columns):
        min_vals = []
        for col in minimal:
            idx = columns.index(col)
            v = values[idx]
            if v is None and col in host_defaults:
                v = host_defaults[col]
            min_vals.append(v)
        min_vals = apply_host_defaults(minimal, tuple(min_vals))
        ok4, err4 = _attempt_insert(writer, table, minimal, min_vals)
        if ok4:
            log(f"hosts: copied minimal row ({len(minimal)} columns)")
            return True, None
        err = err4 or err

    return False, err


def _try_insert_row(
    writer: TableWriter,
    table: str,
    columns: list[str],
    values: tuple,
    log: Callable[[str], None],
) -> tuple[bool, str | None]:
    """Insert one row with FK / enum retries for maximum copy fidelity."""
    ok, err = _attempt_insert(writer, table, columns, values)
    if ok:
        return True, None

    err_low = (err or "").lower()

    # Optional FK columns (nodes, hosts)
    for fk_col in OPTIONAL_FK_COLUMNS.get(table, ()):
        if fk_col in columns and (
            "foreign key" in err_low
            or "violates foreign key" in err_low
            or fk_col.replace("_", "") in err_low.replace("_", "")
        ):
            ok2, err2 = _retry_null_columns(writer, table, columns, values, [fk_col])
            if ok2:
                log(f"{table}: copied with {fk_col}=NULL (FK retry)")
                return True, None
            err = err2 or err

    # PostgreSQL enum: null enum fields and retry
    if isinstance(writer, PostgresWriter) and (
        "invalid input value for enum" in err_low or "enum" in err_low
    ):
        enum_cols = [c for c in writer.enum_columns(table) if c in columns]
        ok3, err3, cleared3 = _retry_null_columns_minimal(writer, table, columns, values, enum_cols)
        if ok3:
            log(f"{table}: copied after clearing invalid enum values")
            clears = getattr(writer, "_value_clears", None)
            if clears is not None and len(clears) < 40:
                clears.append({
                    "table": table,
                    "column": ",".join(cleared3[:6]),
                    "raw": None,
                    "action": "null",
                    "reason": "enum_retry",
                })
            return True, None
        err = err3 or err

    # JSON syntax errors — null JSON columns and retry
    if (
        "invalid input syntax for type json" in err_low
        or "json" in err_low and ("syntax" in err_low or "truncated" in err_low)
    ):
        json_cols = []
        if isinstance(writer, PostgresWriter):
            json_cols = writer.json_columns(table, columns)
        elif isinstance(writer, MysqlWriter):
            json_cols = writer.json_columns(table, columns)
        else:
            json_cols = [c for c in columns if c in JSON_COLUMNS]
        if json_cols:
            ok4, err4, cleared4 = _retry_null_columns_minimal(writer, table, columns, values, json_cols)
            if ok4:
                log(f"{table}: copied after clearing invalid JSON values")
                clears = getattr(writer, "_value_clears", None)
                if clears is not None and len(clears) < 40:
                    clears.append({
                        "table": table,
                        "column": ",".join(cleared4[:6]),
                        "raw": None,
                        "action": "null",
                        "reason": "json_retry",
                    })
                return True, None
            err = err4 or err

    # MySQL enum truncation
    if isinstance(writer, MysqlWriter) and (
        "data truncated" in err_low or "enum" in err_low
    ):
        enum_cols = [c for c in writer.enum_columns(table) if c in columns]
        ok5, err5, cleared5 = _retry_null_columns_minimal(writer, table, columns, values, enum_cols)
        if ok5:
            log(f"{table}: copied after clearing invalid MySQL enum values")
            clears = getattr(writer, "_value_clears", None)
            if clears is not None and len(clears) < 40:
                clears.append({
                    "table": table,
                    "column": ",".join(cleared5[:6]),
                    "raw": None,
                    "action": "null",
                    "reason": "enum_retry",
                })
            return True, None
        err = err5 or err

    # NOT NULL violations — apply known target defaults
    if "not null" in err_low or "cannot be null" in err_low:
        col = parse_not_null_column(err or "")
        defaults = TARGET_INSERT_DEFAULTS.get(table, {})
        if col and col in defaults and col in columns:
            ok6, err6 = _retry_with_defaults(
                writer, table, columns, values, {col: defaults[col]},
            )
            if ok6:
                log(f"{table}: copied with default {col}={defaults[col]!r}")
                return True, None
            err = err6 or err

    # PostgreSQL boolean coercion retry
    if isinstance(writer, PostgresWriter) and (
        "invalid input syntax for type boolean" in err_low
        or "type boolean" in err_low
    ):
        bool_cols = writer.boolean_columns(table, columns)
        if bool_cols:
            cols = list(columns)
            vals = list(values)
            for col in bool_cols:
                if col in cols:
                    idx = cols.index(col)
                    vals[idx] = to_bool(vals[idx]) if vals[idx] is not None else None
            ok7, err7 = _attempt_insert(writer, table, cols, tuple(vals))
            if ok7:
                log(f"{table}: copied after boolean coercion")
                return True, None
            err = err7 or err

    return False, err


def _count_source_rows(reader: TableReader, table: str) -> int:
    if table not in reader.source_tables():
        return 0
    try:
        return int(reader.count_rows(table))
    except Exception:
        return -1


# Mid-table commits keep undo logs bounded on large Marzban user tables.
_COPY_COMMIT_EVERY = 2_500


def build_copy_report(
    source_counts: dict[str, int],
    stats: dict[str, int],
    soft_incomplete_tables: frozenset[str] | set[str] | None = None,
) -> dict:
    """Summarize tables that were not fully copied (for post-migration UI).

    ``has_gaps`` is True only when a *critical* table is incomplete.
    Best-effort history tables (usages, subscription updates, hwids, …) may
    appear in ``incomplete`` / ``soft_incomplete`` without failing the job —
    SQLite often keeps orphan FK rows that PostgreSQL correctly rejects.

    ``soft_incomplete_tables`` (e.g. users when skip_bad_user_rows) are treated
    like soft history: listed in the report but do not set ``has_gaps``.
    """
    incomplete: list[dict] = []
    seen: set[str] = set()
    soft_extra = frozenset(soft_incomplete_tables or ())
    critical = (STRICT_COMPLETE_TABLES | SUBSCRIPTION_TABLES | MIGRATION_ABORT_IF_ZERO) - soft_extra
    for table in list(TABLE_ORDER) + sorted(source_counts.keys()):
        if table in seen:
            continue
        seen.add(table)
        src = source_counts.get(table, 0)
        if src <= 0:
            continue
        copied = stats.get(table, 0)
        if copied < src:
            incomplete.append({
                "table": table,
                "source": src,
                "copied": copied,
                "missing": src - copied,
            })
    critical_incomplete = [i for i in incomplete if i["table"] in critical]
    soft_only = [i for i in incomplete if i["table"] not in critical]
    return {
        "incomplete": incomplete,
        "critical_incomplete": critical_incomplete,
        "soft_incomplete": soft_only,
        "has_gaps": bool(critical_incomplete),
    }


def copy_tables_universal(
    reader: TableReader,
    writer: TableWriter,
    log: Callable[[str], None],
    source_version: str | None = None,
    fail_hard: bool = True,
    stamp_alembic: bool = True,
    soft_incomplete_tables: frozenset[str] | set[str] | None = None,
) -> tuple[dict[str, int], dict]:
    """Copy shared PasarGuard/Marzban tables from any reader to any writer."""
    stats: dict[str, int] = {}
    soft_tables = frozenset(soft_incomplete_tables or ())
    # Let writers emit diagnostics (e.g. whether FK enforcement was disabled).
    try:
        setattr(writer, "_log", log)
    except Exception:
        pass
    source_tables = reader.source_tables()
    source_counts: dict[str, int] = {}
    attempted_tables: set[str] = set()
    table_first_errors: dict[str, str] = {}
    for t in TABLE_ORDER:
        n = _count_source_rows(reader, t)
        if n > 0:
            source_counts[t] = n
        elif n < 0:
            log(f"Warning: could not count source rows for {t}")

    # Copy whitelist first, then any extra tables present in both schemas
    ordered = list(TABLE_ORDER)
    for t in sorted(source_tables):
        if (
            t in SKIP_TABLES
            or t in ordered
            or t.startswith("sqlite_")
            or t.startswith("pg_")
        ):
            continue
        if writer.target_columns(t):
            ordered.append(t)
            n = _count_source_rows(reader, t)
            if n > 0:
                source_counts[t] = n
            log(f"Extra table queued for copy: {t}" + (f" ({n} rows)" if n > 0 else ""))

    # Build wipe list first — one bulk TRUNCATE avoids CASCADE wiping earlier tables
    wipe_tables: list[str] = []
    for table in ordered:
        if table in SKIP_TABLES or table not in source_tables:
            continue
        if not reader.source_columns(table):
            continue
        if not writer.target_columns(table):
            continue
        wipe_tables.append(table)
    if wipe_tables:
        try:
            writer.prepare_replace(wipe_tables)
            log(f"Pre-wiped {len(wipe_tables)} target tables before copy (safe bulk replace)")
        except Exception as exc:
            log(f"Bulk prepare_replace note: {str(exc)[:200]} — falling back to per-table truncate")
            # Never leave the connection in an aborted-transaction state.
            for meth in ("rollback",):
                fn = getattr(getattr(writer, "_conn", None), meth, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass

    try:
        writer.begin_bulk_load()
        return _copy_tables_universal_body(
            reader,
            writer,
            log,
            source_version=source_version,
            fail_hard=fail_hard,
            stamp_alembic=stamp_alembic,
            soft_incomplete_tables=soft_tables,
            ordered=ordered,
            source_tables=source_tables,
            source_counts=source_counts,
            attempted_tables=attempted_tables,
            table_first_errors=table_first_errors,
            stats=stats,
        )
    finally:
        try:
            writer.end_bulk_load()
        except Exception as exc:
            log(f"end_bulk_load note: {str(exc)[:160]}")


def _copy_tables_universal_body(
    reader: TableReader,
    writer: TableWriter,
    log: Callable[[str], None],
    *,
    source_version: str | None,
    fail_hard: bool,
    stamp_alembic: bool,
    soft_incomplete_tables: frozenset[str],
    ordered: list[str],
    source_tables: set[str],
    source_counts: dict[str, int],
    attempted_tables: set[str],
    table_first_errors: dict[str, str],
    stats: dict[str, int],
) -> tuple[dict[str, int], dict]:
    row_skips: dict[str, dict] = {}
    for table in ordered:
        if table in SKIP_TABLES or table not in source_tables:
            continue

        src_cols = reader.source_columns(table)
        if not src_cols:
            continue
        tgt_cols = writer.target_columns(table)
        if not tgt_cols:
            log(f"Skip {table}: not in target schema")
            continue

        try:
            register_binary_columns(table, writer.binary_columns(table))
        except Exception:
            pass
        insert_cols, select_cols = build_table_column_plan(table, src_cols, tgt_cols)
        if not insert_cols:
            log(f"Skip {table}: no matching columns")
            continue

        attempted_tables.add(table)

        fetch_src = list(dict.fromkeys(c for c in select_cols if c is not None))
        defaults = TARGET_INSERT_DEFAULTS.get(table, {})
        src_index = {col: i for i, col in enumerate(fetch_src)}

        inbound_lookup: dict[int, str] = {}
        if table == "hosts" and "inbounds" in source_tables:
            ic = reader.source_columns("inbounds")
            if "id" in ic and "tag" in ic:
                inbound_lookup = build_inbound_tag_lookup(
                    reader.fetch_rows("inbounds", ["id", "tag"])
                )
            if (
                "inbound_tag" in tgt_cols
                and "inbound_tag" not in insert_cols
                and "inbound_id" in src_cols
            ):
                insert_cols.append("inbound_tag")
                select_cols.append("__inbound_id__")
                if "inbound_id" not in fetch_src:
                    fetch_src.append("inbound_id")
                    src_index["inbound_id"] = len(fetch_src) - 1

        writer.truncate(table)
        count = 0
        errors = 0
        first_error = None
        src_total = source_counts.get(table, 0)
        for row in reader.fetch_rows(table, fetch_src):
            values = []
            for ins_col, sel_col in zip(insert_cols, select_cols):
                if sel_col == "__inbound_id__":
                    iid = row[src_index["inbound_id"]]
                    raw = None
                    if iid is not None:
                        try:
                            raw = inbound_lookup.get(int(iid))
                        except (TypeError, ValueError):
                            raw = None
                elif sel_col is None:
                    raw = defaults.get(ins_col)
                else:
                    raw = row[src_index[sel_col]]
                values.append(convert_value(table, ins_col, raw))
            if table == "hosts":
                ok, row_err = _try_insert_host_row(
                    writer, insert_cols, tuple(values), log,
                )
            else:
                ok, row_err = _try_insert_row(
                    writer, table, insert_cols, tuple(values), log,
                )
            if ok:
                count += 1
                if count % _COPY_COMMIT_EVERY == 0:
                    try:
                        writer.commit()
                        if src_total > _COPY_COMMIT_EVERY:
                            log(f"… {table}: {count}/{src_total} rows committed")
                    except Exception as exc:
                        writer.recover()
                        log(f"Mid-copy commit note {table}@{count}: {str(exc)[:120]}")
            else:
                errors += 1
                if first_error is None:
                    first_error = row_err
                skip_bucket = row_skips.setdefault(
                    table,
                    {"skipped": 0, "copied": 0, "source": src_total, "samples": []},
                )
                skip_bucket["skipped"] += 1
                if len(skip_bucket["samples"]) < 20:
                    sample: dict = {"error": (row_err or "")[:240]}
                    if table == "users":
                        for label, col in (("id", "id"), ("username", "username")):
                            if col in src_index:
                                try:
                                    sample[label] = row[src_index[col]]
                                except Exception:
                                    pass
                    skip_bucket["samples"].append(sample)
                log_limit = errors <= 3 or table in SUBSCRIPTION_TABLES or table in STRICT_COMPLETE_TABLES
                if log_limit:
                    log(f"Row skip {table}: {(row_err or '')[:200]}")
                elif errors == 4:
                    log(f"Row skip {table}: … further skips suppressed (non-critical orphans)")
        stats[table] = count
        if table in row_skips:
            row_skips[table]["copied"] = count
            row_skips[table]["source"] = src_total
        if first_error:
            table_first_errors[table] = first_error
        if errors:
            log(
                f"Imported {table}: {count} rows, {errors} skipped — "
                f"first error: {(first_error or '')[:200]}"
            )
        else:
            log(f"Imported {table}: {count} rows ({len(insert_cols)} columns)")

        if "id" in tgt_cols:
            try:
                writer.reset_sequence(table)
            except Exception as exc:
                writer.recover()
                log(f"Sequence reset skip {table}: {str(exc)[:120]}")

        try:
            writer.commit()
            verified = writer.row_count(table)
            if verified >= 0 and verified != count:
                log(f"Count verify {table}: inserted {count}, committed {verified}")
                count = verified
                stats[table] = count
                if table in row_skips:
                    row_skips[table]["copied"] = count
        except Exception as exc:
            writer.recover()
            log(f"Commit warning {table}: {str(exc)[:120]}")
            verified = writer.row_count(table)
            if verified >= 0:
                stats[table] = verified
                if table in row_skips:
                    row_skips[table]["copied"] = verified

    if stamp_alembic and source_version and source_version != "head":
        from app.services.native_migration.source_version import alembic_revisions_for_stamp

        revisions = alembic_revisions_for_stamp(source_version)
        if revisions:
            writer.set_alembic_version(source_version)
            writer.commit()
            log(f"alembic_version stamped: {', '.join(revisions)}")
        else:
            log(
                "Skipping alembic_version stamp — target schema already at head "
                f"(unparsed stamp {source_version[:64]!r})"
            )
    else:
        writer.commit()

    # Final truth check — catch mid-copy CASCADE wipes that inflated earlier stats
    for table in MIGRATION_ABORT_IF_ZERO:
        src_n = source_counts.get(table, 0)
        if src_n <= 0 or table not in attempted_tables:
            continue
        try:
            live = writer.row_count(table)
        except Exception:
            live = -1
        if live >= 0:
            stats[table] = live
            if live == 0 and src_n > 0:
                hint = (table_first_errors.get(table) or "")[:300]
                raise RuntimeError(
                    f"Migration failed: {table} was {src_n} in source but 0 after full copy"
                    + (f". First error: {hint}" if hint else "")
                    + ". Check FK order / parent tables (e.g. admin_roles before admins)."
                )
            if live < src_n:
                log(f"Post-copy recount {table}: {live}/{src_n}")

    if fail_hard:
        for table in MIGRATION_ABORT_IF_ZERO:
            src_n = source_counts.get(table, 0)
            dst_n = stats.get(table, 0)
            if src_n > 0 and dst_n == 0 and table in attempted_tables:
                hint = (table_first_errors.get(table) or "unknown")[:400]
                raise RuntimeError(
                    f"Migration failed: source has {src_n} {table} but "
                    f"0 were copied to target. First error: {hint}"
                )

        for table in STRICT_COMPLETE_TABLES:
            if table in soft_incomplete_tables:
                continue
            src_n = source_counts.get(table, 0)
            dst_n = stats.get(table, 0)
            if src_n > 0 and dst_n < src_n and table in attempted_tables:
                hint = (table_first_errors.get(table) or "")[:400]
                raise RuntimeError(
                    f"Migration incomplete: {table} copied {dst_n}/{src_n} rows"
                    + (f". First error: {hint}" if hint else "")
                    + ". Nothing should be lost — fix and retry."
                )

    report = build_copy_report(
        source_counts, stats, soft_incomplete_tables=soft_incomplete_tables,
    )
    report["source_counts"] = dict(source_counts)
    report["copied_counts"] = dict(stats)
    report["row_skips"] = row_skips
    report["first_errors"] = dict(table_first_errors)
    value_clears = list(getattr(writer, "_value_clears", None) or [])
    if value_clears:
        report["value_clears"] = value_clears
    batch_skips = dict(getattr(writer, "_batch_skips", None) or {})
    if batch_skips:
        report["batch_skips"] = batch_skips
        for tbl, n in batch_skips.items():
            first = (getattr(writer, "_batch_first_err", None) or {}).get(tbl, "")
            log(f"Batch insert skipped {n} row(s) in {tbl}" + (f" — first error: {first}" if first else ""))
    if soft_incomplete_tables:
        report["soft_policy_tables"] = sorted(soft_incomplete_tables)
    for item in report.get("incomplete", []):
        tbl = item["table"]
        if tbl in soft_incomplete_tables:
            log(
                f"Soft-incomplete {tbl}: {item['copied']}/{item['source']} copied "
                f"({item['missing']} skipped) — continuing"
            )
        elif tbl in SUBSCRIPTION_TABLES or tbl in STRICT_COMPLETE_TABLES:
            log(
                f"INCOMPLETE {tbl}: {item['copied']}/{item['source']} copied "
                f"({item['missing']} missing) — check row-skip errors above"
            )
        else:
            log(
                f"Partial {tbl}: {item['copied']}/{item['source']} copied "
                f"({item['missing']} not transferred)"
            )

    return stats, report
