"""Host side of ``panel_upgrade.py``: how to start it, and what it reported."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.services.env_migration import read_env_var
from app.services.native_migration import legacy_settings as legacy

_HERE = Path(__file__).parent
MOUNTS = [
    part for name in ("panel_upgrade.py", "legacy_settings.py")
    for part in ("-v", f"{_HERE / name}:/pgclock/{name}:ro")
]
SCRIPT = "/pgclock/panel_upgrade.py"
# The panel step that drops the noise of the hosts (PasarGuard 6).
DROPS_NOISE = "d6e8a12c9b45"


def keep_report(job, output: str) -> None:
    """Remember what the upgrade said; a later run on an empty database adds nothing to it."""
    for line in reversed((output or "").splitlines()):
        if "PGCLOCK-UPGRADE " in line:
            try:
                new = json.loads(line.split("PGCLOCK-UPGRADE ", 1)[1])
            except ValueError:
                return
            job.schema_report = {**report_of(job), **new}
            return


def report_of(job) -> dict:
    found = getattr(job, "schema_report", None)
    return found if isinstance(found, dict) else {}


def feature(job, name: str) -> bool:
    return bool((report_of(job).get("features") or {}).get(name))


def settle_ss_methods(db: sqlite3.Connection) -> list[str]:
    """One Shadowsocks method per inbound in a SQLite panel database; users it does not suit."""
    configs = {i: json.loads(raw) for i, raw in db.execute("SELECT id, config FROM core_configs")}
    members: dict[str, set[int]] = {}
    for tag, user_id in db.execute(legacy.MEMBERS_SQL):
        members.setdefault(tag, set()).add(user_id)
    users = {
        i: (name, legacy.user_method(json.loads(raw or "{}")))
        for i, name, raw in db.execute("SELECT id, username, proxy_settings FROM users")
    }
    changed, others = legacy.one_method_per_inbound(configs, members, users)
    for core_id in changed:
        db.execute("UPDATE core_configs SET config=? WHERE id=?",
                   (json.dumps(configs[core_id], ensure_ascii=False), core_id))
    return others


def warnings(job, env: str) -> dict[str, list[str]]:
    """What the operator has to know after the upgrade, by language; empty when nothing."""
    from app.services.migrators.panel_import import WARNINGS

    report, out = report_of(job), {}

    def add(code: str, **values) -> None:
        for lang, text in WARNINGS[code].items():
            out.setdefault(lang, []).append(text.format(**values))

    if lost := report.get("mask_lost"):
        add("host_mask_dropped", count=len(lost), items=", ".join(lost[:5]))
    ss = report.get("ss_changed") or {}
    if ss.get("count"):
        add("ss_method_changed", count=ss["count"], items=", ".join(ss["names"]))
    if feature(job, "external_links") and (read_env_var(env, "EXTERNAL_CONFIG") or "").strip():
        add("external_config_moved")
    return out
