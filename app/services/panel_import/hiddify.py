"""Hiddify Manager: users and their old links.

Hiddify builds its inbounds from templates on every apply, so there are none to copy.
Users join the installed PasarGuard, whose own users and inbounds stay as they are.
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from app.services.panel_import.landing import Landing, _int, valid_uuid
from app.services.panel_import.source_db import SourceDb

MERGES = True  # keep the users and inbounds PasarGuard already has
GROUP = "Hiddify"
_GB = 1024**3
_RESETS = {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year"}
# What comes after /{path}/{uuid}/ in the links Hiddify hands out → PasarGuard client type.
SUFFIXES = {
    "": "", "sub": "", "sub64": "links_base64", "all.txt": "", "sub.txt": "", "auto": "", "new": "",
    "xray": "xray", "v2ray": "xray", "full-xray.json": "xray", "streisand": "",
    "singbox": "sing_box", "sfa": "sing_box", "singbox.json": "sing_box", "full-singbox.json": "sing_box",
    "clash": "clash", "clash/all.yml": "clash", "clash/normal/all.yml": "clash", "full-clash.yml": "clash",
    "clashmeta": "clash_meta", "clash/meta/all.yml": "clash_meta", "full-clashmeta.yml": "clash_meta",
}


def matches(src: SourceDb) -> bool:
    if src.has("users", "hconfigs"):  # JSON export
        return True
    return src.has("user", "str_config", "domain") and "uuid" in src.tables["user"]


def _settings(src: SourceDb) -> dict[str, str]:
    table = "hconfigs" if src.has("hconfigs") else "str_config"
    found: dict[str, str] = {}
    for row in src.rows(table):  # the main server comes first; children follow
        if row.get("key") and row.get("value") not in (None, ""):
            found.setdefault(str(row["key"]), str(row["value"]))
    return found


def _bases(cfg: dict[str, str]) -> list[str]:
    paths = [cfg.get(k, "").strip("/ ") for k in ("proxy_path_client", "proxy_path")]
    return list(dict.fromkeys(p for p in paths if p)) or [""]


def _hosts(src: SourceDb) -> list[str]:
    """Domains of the links, the most likely one first. REALITY domains are decoys."""
    rows = [
        r for r in src.rows("domains" if src.has("domains") else "domain")
        if r.get("domain") and "reality" not in str(r.get("mode")) and "*" not in str(r["domain"])
    ]
    order = {"sub_link_only": 0, "direct": 1}
    rows.sort(key=lambda r: 0 if r.get("sub_link_only") else order.get(str(r.get("mode")), 2))
    return list(dict.fromkeys(str(r["domain"]).strip().lower() for r in rows))


def listen(src: SourceDb, _env: dict) -> dict:
    cfg = _settings(src)
    ports = [443, *(int(p) for p in re.findall(r"\d+", cfg.get("tls_ports", "")) if 0 < int(p) < 65536)]
    ports = list(dict.fromkeys(ports))
    hosts = _hosts(src)
    return {
        "port": ports[0], "extra_ports": ports[1:], "path": f"/{_bases(cfg)[0]}/", "domain": (hosts or [""])[0],
        "more_domains": hosts[1:],
        "public": "", "cert": "", "key": "", "https": True,
    }


def certificate_files(src: SourceDb, folder: Path) -> None:
    """Newer versions keep certificates in the database; write them where others look."""
    names = {r.get("id"): r.get("domain") for r in src.rows("domain")}
    for n, row in enumerate(src.rows("tls_store")):
        cert, key = str(row.get("certificate") or ""), str(row.get("private_key") or "")
        if "BEGIN CERTIFICATE" not in cert or "PRIVATE KEY" not in key:
            continue
        host = re.sub(r"[^\w.-]", "_", str(row.get("domain") or names.get(row.get("domain_id")) or n))
        target = folder / host
        target.mkdir(parents=True, exist_ok=True)
        (target / "fullchain.pem").write_text(cert, encoding="utf-8")
        (target / "privkey.pem").write_text(key, encoding="utf-8")
        (target / "privkey.pem").chmod(0o600)


def _start(value: object) -> dt.datetime | None:
    try:
        day = dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
    return dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc) if day.year > 1970 else None


def _bytes(row: dict, name: str) -> int:
    if name in row:
        return _int(row[name])
    try:
        return int(float(row.get(f"{name}_GB") or 0) * _GB)
    except (TypeError, ValueError):
        return 0


def convert(src: SourceDb, out: Landing, _files: dict) -> dict:
    cfg = _settings(src)
    bases = _bases(cfg)
    if bases == [""]:
        out.note("no_link_path")
    have = out.by_uuid()
    group = out.group(GROUP, list(out.tags))
    users = 0
    for u in src.rows("users" if src.has("users", "hconfigs") else "user", "id"):
        uid = valid_uuid(u.get("uuid"))
        name = str(u.get("name") or "").strip()
        if not uid:
            out.note("bad_uuid", name)
            continue
        if _int(u.get("deleted")):
            out.note("removed_user", name)
            continue
        users += 1
        paths = [f"/{base}/{uid}".replace("//", "/") for base in bases]
        if uid in have:  # a second run: only the links are needed
            out.links.append({**have[uid], "paths": paths, "typed": {}})
            out.note("already_here", name)
            continue
        days, start = _int(u.get("package_days")), _start(u.get("start_date"))
        reset = _RESETS.get(str(u.get("mode")), "no_reset")
        out.user(
            name, [group], uid=uid, trojan=u.get("trojan_password") or uid, ss_password=uid,
            status="disabled" if not u.get("enable", True) else "on_hold" if not start and days > 0 else "active",
            used=_bytes(u, "current_usage"), limit=_bytes(u, "usage_limit"), reset=reset,
            last_reset=_start(u.get("last_reset_time")) if reset != "no_reset" else None,
            expire=start + dt.timedelta(days=days) if start and days > 0 else None, hold_seconds=days * 86400,
            note=u.get("comment"), old_paths=paths,
        )
    return {"users": users, "suffixes": SUFFIXES}
