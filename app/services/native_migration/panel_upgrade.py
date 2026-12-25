"""``alembic upgrade`` inside the panel's own container, without losing settings on the way.

PasarGuard 6 drops the noise of the hosts and stops reading their Xray fragment and the
Shadowsocks method of each user. This stops one step before that, rewrites the values to
their replacements and goes on. A 5.6 panel does not have that step: there it is a plain
upgrade. Started by ``schema_upgrade.py``; the last line it prints is a report.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PANEL = os.environ.get("PGCLOCK_PANEL", "/code")
sys.path[:0] = [PANEL, HERE]

import sqlalchemy as sa  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

import legacy_settings as legacy  # noqa: E402

DROPS_NOISE = "d6e8a12c9b45"


def in_database(work):
    async def run():
        engine = create_async_engine(os.environ["SQLALCHEMY_DATABASE_URL"])
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def features() -> dict:
    """What this panel version reads from where."""
    def fields(module: str, model: str) -> set[str] | None:
        try:
            return set(getattr(importlib.import_module(module), model).model_fields)
        except Exception:  # noqa: BLE001 - an older panel is laid out differently
            return None

    shadowsocks = fields("app.models.proxy", "ShadowsocksSettings")
    return {
        "ss_method_on_inbound": shadowsocks is not None and "method" not in shadowsocks,
        "hysteria": "hysteria" in (fields("app.models.proxy", "ProxyTable") or ()),
        "mtproto": "mtproto" in (fields("app.models.proxy", "ProxyTable") or ()),
        "external_links": "external_links" in (fields("app.models.settings", "Subscription") or ()),
    }


def revisions(conn) -> list[str]:
    if not sa.inspect(conn).has_table("alembic_version"):
        return []
    return [row[0] for row in conn.execute(sa.text("SELECT version_num FROM alembic_version"))]


def _decoded(value):
    try:
        return json.loads(value) if isinstance(value, (str, bytes)) else value
    except ValueError:
        return None


def _table(name: str, *columns: str, json_columns: tuple = ()):
    kind = sa.JSON(none_as_null=True)
    return sa.table(name, *map(sa.column, columns), *(sa.column(c, kind) for c in json_columns))


def carry(conn, methods: bool) -> dict:
    """Rewrite the old settings. Safe to run again: what is there already is kept."""
    from app.models.host import FinalMask, dump_final_mask_for_xray

    cores = _table("core_configs", "id", json_columns=("config",))
    configs = {r.id: _decoded(r.config) for r in conn.execute(sa.select(cores))}
    configs = {k: v for k, v in configs.items() if isinstance(v, dict)}
    masks = legacy.inbound_masks(configs.values())
    hosts = _table(
        "hosts", "id", "remark", "inbound_tag",
        json_columns=("fragment_settings", "noise_settings", "final_mask_settings"),
    )
    lost = []
    for host in conn.execute(sa.select(hosts)).fetchall():
        mask, incomplete = legacy.final_mask(
            _decoded(host.fragment_settings), _decoded(host.noise_settings),
            _decoded(host.final_mask_settings), masks.get(host.inbound_tag),
        )
        if mask:
            try:
                mask = dump_final_mask_for_xray(FinalMask.model_validate(mask))
            except ValueError:
                mask, incomplete = None, True
        if mask:
            conn.execute(sa.update(hosts).where(hosts.c.id == host.id).values(final_mask_settings=mask))
        if incomplete:
            lost.append(str(host.remark))
    report = {"mask_lost": lost}
    if methods:
        members: dict[str, set[int]] = {}
        for tag, user_id in conn.execute(sa.text(legacy.MEMBERS_SQL)):
            members.setdefault(tag, set()).add(user_id)
        users = _table("users", "id", "username", json_columns=("proxy_settings",))
        changed, others = legacy.one_method_per_inbound(configs, members, {
            r.id: (r.username, legacy.user_method(_decoded(r.proxy_settings)))
            for r in conn.execute(sa.select(users))
        } if members else {})
        for core_id in changed:
            conn.execute(sa.update(cores).where(cores.c.id == core_id).values(config=configs[core_id]))
        report["ss_changed"] = {"count": len(others), "names": others[:5]}
    return report


def main(target: str) -> None:
    os.chdir(PANEL)
    config = Config("alembic.ini")
    scripts = ScriptDirectory.from_config(config)
    known = {r.revision for r in scripts.walk_revisions()}
    now = in_database(revisions)
    report = {"features": features()}
    # An unknown revision goes to alembic as it is: its error is handled by the caller.
    if DROPS_NOISE in known and now and known.issuperset(now):
        passed = {r.revision for one in now for r in scripts.iterate_revisions(one, "base")}
        if DROPS_NOISE not in passed:
            command.upgrade(config, scripts.get_revision(DROPS_NOISE).down_revision)
            report.update(in_database(lambda conn: carry(conn, report["features"]["ss_method_on_inbound"])))
    command.upgrade(config, target)
    print("PGCLOCK-UPGRADE " + json.dumps(report), flush=True)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "head")
