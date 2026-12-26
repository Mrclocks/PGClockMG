"""Exact table copy between two databases at the same PasarGuard schema.

Runs INSIDE the panel image, so the panel's own models decide every column type.
Not imported by the wizard: ``model_copy.py`` mounts this file into a container.

Environment: COPY_SRC, COPY_DST (SQLAlchemy async URLs), COPY_BATCH.
Prints one JSON object per line; the last one has ``"done": true``.
Exit codes: 0 exact, 3 verification mismatch, 4 refused (nothing written).
"""

import asyncio
import datetime as dt
import decimal
import enum
import hashlib
import json
import os
import sys
import time

# Login challenges and one-time keys that expire within minutes.
SHORT_LIVED = {"passkey_challenges", "temp_keys"}
_MASK = (1 << 128) - 1


def say(**kw):
    print(json.dumps(kw, ensure_ascii=False, default=str), flush=True)


def normal(value, seconds):
    if isinstance(value, enum.Enum):
        return value.name
    if isinstance(value, dt.datetime):
        value = (
            value.replace(tzinfo=dt.timezone.utc)
            if value.tzinfo is None else value.astimezone(dt.timezone.utc)
        )
        return (value.replace(microsecond=0) if seconds else value).isoformat()
    if isinstance(value, (list, tuple)):
        return [normal(v, seconds) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(str(normal(v, seconds)) for v in value)
    if isinstance(value, dict):
        return {str(k): normal(v, seconds) for k, v in value.items()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value if isinstance(value, (int, float, str, bool, type(None))) else str(value)


def row_hash(row, seconds):
    raw = json.dumps([normal(v, seconds) for v in row], sort_keys=True, ensure_ascii=False)
    return int.from_bytes(hashlib.blake2b(raw.encode("utf-8", "surrogatepass"), digest_size=16).digest(), "big")


class Repair:
    """Fix rows the source engine tolerated but the target rejects, and count each fix."""

    def __init__(self, tables, mysql_target, pg_target):
        self.mysql, self.pg = mysql_target, pg_target
        self.notes = {}
        self.keys = {}
        wanted = set()
        for t in tables:
            for c in t.c:
                for fk in c.foreign_keys:
                    if fk.column.table.name != t.name:
                        wanted.add((fk.column.table.name, fk.column.name))
        self.wanted = wanted
        self.unique = {}

    def note(self, table, what, sample):
        item = self.notes.setdefault((table, what), {"table": table, "fix": what, "rows": 0, "samples": []})
        item["rows"] += 1
        if len(item["samples"]) < 5:
            item["samples"].append(str(sample)[:80])

    def apply(self, table, row, ident):
        for c in table.c:
            v = row[c.name]
            if v is None:
                continue
            for fk in c.foreign_keys:
                parent = fk.column.table.name
                if parent == table.name:
                    continue
                if v not in self.keys.get((parent, fk.column.name), ()):
                    if c.nullable:
                        row[c.name] = None
                        self.note(table.name, f"missing {parent} reference cleared ({c.name})", ident)
                    else:
                        self.note(table.name, f"row of a deleted {parent} dropped", ident)
                        return None
                    break
            v = row[c.name]
            if isinstance(v, str):
                if self.pg and "\x00" in v:
                    v = row[c.name] = v.replace("\x00", "")
                    self.note(table.name, f"NUL character removed ({c.name})", ident)
                limit = getattr(c.type, "length", None)
                if limit and len(v) > limit and not hasattr(c.type, "enums"):
                    row[c.name] = v[:limit]
                    self.note(table.name, f"value shortened to {limit} characters ({c.name})", ident)
            elif self.mysql and isinstance(v, dt.datetime) and v.microsecond:
                # MySQL DATETIME rounds; truncating keeps the original second.
                row[c.name] = v.replace(microsecond=0)
        return row

    def remember(self, table, row):
        for name, col in self.wanted:
            if name == table.name:
                self.keys.setdefault((name, col), set()).add(row[col])


def error_text(exc):
    text = str(getattr(exc, "orig", None) or exc).strip().replace("\n", " ")
    return f"{type(exc).__name__}: {text[:600]}"


async def insert_rows(conn, table, rows, repair, drop_bad):
    """Fast path is one statement; a failing batch is halved down to the bad row."""
    from sqlalchemy import insert
    from sqlalchemy.exc import DBAPIError, StatementError

    if not rows:
        return []
    try:
        async with conn.begin_nested():
            await conn.execute(insert(table), rows)
        return rows
    except (DBAPIError, StatementError) as exc:
        if len(rows) > 1:
            mid = len(rows) // 2
            left = await insert_rows(conn, table, rows[:mid], repair, drop_bad)
            return left + await insert_rows(conn, table, rows[mid:], repair, drop_bad)
        if not drop_bad:
            raise
        ident = rows[0].get("id", rows[0].get("username", "?"))
        # "Ali" and "ali" are two names in PostgreSQL but one in MySQL.
        for col in ("username", "name", "tag"):
            c = table.c.get(col)
            if c is None or not isinstance(rows[0].get(col), str):
                continue
            limit = getattr(c.type, "length", None) or 200
            old = rows[0][col]
            for n in range(2, 6):
                row = {**rows[0], col: f"{old[:limit - 2]}_{n}"}
                try:
                    async with conn.begin_nested():
                        await conn.execute(insert(table), [row])
                except (DBAPIError, StatementError):
                    continue
                repair.note(table.name, f"duplicate {col} renamed", f"{old} → {row[col]}")
                return [row]
        repair.note(table.name, "row rejected by the target database: " + error_text(exc)[:160], ident)
        return []


async def main():
    # The image keeps its code in /code; its models are the single source of truth.
    sys.path.insert(0, "/code")
    import app.db.models  # noqa: F401
    from app.db.base import Base
    from sqlalchemy import String, inspect, select, text
    from sqlalchemy.ext.asyncio import create_async_engine

    src_url, dst_url = os.environ["COPY_SRC"], os.environ["COPY_DST"]
    batch = int(os.environ.get("COPY_BATCH") or 5000)
    drop_bad = os.environ.get("COPY_DROP_BAD") == "1"
    for t in Base.metadata.tables.values():
        for c in t.c:
            # Stored as plain text; the wrapper types would rewrite odd values.
            if type(c.type).__name__ in ("StringArray", "EnumArray"):
                c.type = String()
    source, target = create_async_engine(src_url), create_async_engine(dst_url)
    dialect = target.dialect.name
    seconds = "mysql" in (source.dialect.name, dialect)
    tables = list(Base.metadata.sorted_tables)

    async with source.connect() as a, target.connect() as b:
        version = text("select version_num from alembic_version")
        va = sorted((await a.execute(version)).scalars().all())
        vb = sorted((await b.execute(version)).scalars().all())
        if va != vb:
            say(error=f"schema versions differ: {va} != {vb}")
            return 4
        names = set(await a.run_sync(lambda c: inspect(c).get_table_names()))
        unknown = sorted(names - set(Base.metadata.tables) - {"alembic_version", "sqlite_sequence"})
        extra = {}
        for t in tables:
            if t.name not in names:
                continue
            have = {c["name"] for c in await a.run_sync(lambda c, n=t.name: inspect(c).get_columns(n))}
            more = sorted(have - set(t.c.keys()))
            if more:
                extra[t.name] = more
        if unknown or extra:
            say(note="not part of the PasarGuard schema, left out", tables=unknown, columns=extra)

    repair = Repair(tables, dialect == "mysql", dialect == "postgresql")
    result, started = {}, time.time()
    async with source.connect() as a, target.begin() as b:
        for t in reversed(tables):
            await b.execute(t.delete())
        for i, t in enumerate(tables):
            if t.name in SHORT_LIVED or t.name not in names:
                continue
            digest = read = wrote = 0
            stream = await a.stream(select(t))
            keys = t.c.keys()
            async for part in stream.partitions(batch):
                read += len(part)
                rows = []
                for raw in part:
                    row = dict(zip(keys, raw))
                    row = repair.apply(t, row, row.get("id", row.get("username", "?")))
                    if row is not None:
                        rows.append(row)
                rows = await insert_rows(b, t, rows, repair, drop_bad)
                for row in rows:
                    repair.remember(t, row)
                    digest = (digest + row_hash([row[k] for k in keys], seconds)) & _MASK
                wrote += len(rows)
            result[t.name] = (read, wrote, digest)
            if read:
                say(table=t.name, rows=wrote, source=read, step=i + 1, steps=len(tables))
        if dialect == "postgresql":
            for t in tables:
                if "id" in t.c and t.c.id.primary_key:
                    seq = (await b.execute(
                        text("select pg_get_serial_sequence(:t, 'id')"), {"t": f'"{t.name}"'},
                    )).scalar()
                    if seq:
                        await b.execute(text(
                            f"select setval('{seq}', greatest((select coalesce(max(id),0) from \"{t.name}\"),1), "
                            f"(select count(*)>0 from \"{t.name}\"))"
                        ))
    copied = time.time() - started

    wrong = []
    async with target.connect() as b:
        for t in tables:
            if t.name not in result:
                continue
            digest = count = 0
            stream = await b.stream(select(t))
            async for part in stream.partitions(batch):
                count += len(part)
                digest = (digest + sum(row_hash(r, seconds) for r in part)) & _MASK
            if (count, digest) != result[t.name][1:]:
                wrong.append({"table": t.name, "copied": result[t.name][1], "found": count})
    await source.dispose()
    await target.dispose()
    say(
        done=True,
        stats={k: v[1] for k, v in result.items()},
        source_counts={k: v[0] for k, v in result.items()},
        repairs=list(repair.notes.values()),
        mismatch=wrong,
        copy_seconds=round(copied, 1),
        verify_seconds=round(time.time() - started - copied, 1),
    )
    return 3 if wrong else 0


if __name__ == "__main__":
    try:
        code = asyncio.run(main())
    except Exception as exc:  # reported to the wizard as one line
        say(error=error_text(exc))
        code = 5
    sys.exit(code)
