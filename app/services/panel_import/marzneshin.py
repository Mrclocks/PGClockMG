"""Marzneshin → PasarGuard.

Every credential is derived from the user's key, services become groups, and the xray
config comes from xray_config.json. Without that file the inbounds are rebuilt from
what the panel stored about them (REALITY then gets a new key pair).
"""

from __future__ import annotations

import re
import uuid
from urllib.parse import urlsplit

import xxhash

from app.services.panel_import.landing import PROTOCOLS, VISION, Landing, _int, as_json, sql_time
from app.services.panel_import.source_db import SourceDb

NAME = "marzneshin"
SUFFIXES = {
    "sing-box": "sing_box", "clash-meta": "clash_meta", "clash": "clash", "xray": "xray",
    "links": "links", "base64-links": "links_base64", "v2ray": "links_base64",
    "info": "info", "usage": "usage",
}


def matches(src: SourceDb) -> bool:
    return src.has("users", "services", "inbounds_services", "users_services")


def credentials(key: str, algorithm: str = "xxh128") -> tuple[str, str]:
    """(uuid, password) the way Marzneshin derives them from a user's key."""
    if algorithm == "plain":
        return str(uuid.UUID(key)), key
    digest = xxhash.xxh128(key.encode()).digest()
    return str(uuid.UUID(bytes=digest)), digest.hex()


def _rebuilt_inbound(row: dict, info: dict) -> dict:
    """An xray inbound from the summary Marzneshin keeps (no file was available)."""
    net = str(info.get("network") or "tcp")
    path = info.get("path") or ""
    hosts = info.get("host") or []
    host = hosts[0] if hosts else ""
    stream: dict = {"network": net, "security": str(info.get("tls") or "none")}
    if net == "ws":
        stream["wsSettings"] = {"path": path or "/", "headers": {"Host": host} if host else {}}
    elif net == "grpc":
        stream["grpcSettings"] = {"serviceName": path}
    elif net in ("httpupgrade", "splithttp", "xhttp"):
        stream[f"{net}Settings"] = {"path": path or "/", "host": host}
    names = info.get("sni") or []
    if stream["security"] == "tls":
        name = names[0] if names else ""
        ref = f"/var/lib/marzneshin/certs/{name or 'inbound'}"
        stream["tlsSettings"] = {
            "serverName": name,
            "certificates": [{"certificateFile": f"{ref}/fullchain.pem", "keyFile": f"{ref}/privkey.pem"}],
        }
    elif stream["security"] == "reality":
        stream["realitySettings"] = {
            "serverNames": names or ["www.google.com"], "dest": f"{names[0] if names else 'www.google.com'}:443",
            "privateKey": "", "shortIds": info.get("sid") or [""],
        }
    settings: dict = {"clients": []}
    if row["protocol"] == "shadowsocks":
        settings["network"] = "tcp,udp"
    return {
        "tag": row["tag"], "listen": "0.0.0.0", "port": int(info.get("port") or 0) or 443,
        "protocol": row["protocol"], "settings": settings, "streamSettings": stream,
    }


def listen(src: SourceDb, env: dict) -> dict:
    """The panel itself serves the links, on its own port."""
    cert, key = env.get("UVICORN_SSL_CERTFILE") or "", env.get("UVICORN_SSL_KEYFILE") or ""
    stored = as_json(src.one("settings").get("subscription"), {}) or {}
    public = str(stored.get("url_prefix") or env.get("SUBSCRIPTION_URL_PREFIX") or "")
    return {
        "port": urlsplit(public).port or (443 if public.startswith("https") else _int(env.get("UVICORN_PORT")) or 8000),
        "path": "sub", "domain": urlsplit(public).hostname or "", "public": public,
        "cert": cert, "key": key, "https": bool(cert and key) or public.startswith("https"),
    }


def convert(src: SourceDb, out: Landing, files: dict) -> dict:
    """``files``: xray configs (list) and env (dict) found next to the database."""
    rows = [
        {**r, "protocol": str(r["protocol"]).split(".")[-1].lower(), "info": as_json(r.get("config"), {}) or {}}
        for r in src.rows("inbounds", "id")
    ]
    known = [r for r in rows if r["protocol"] in PROTOCOLS]
    for r in rows:
        if r not in known:
            out.note("unsupported_inbound", f"{r['tag']} ({r['protocol']})")

    tag_of: dict[int, str] = {}
    configs = [c for c in files.get("xray") or [] if c.get("inbounds")]
    in_file: dict[str, str] = {}
    for n, config in enumerate(configs, 1):
        _cid, renamed = out.core("marzneshin" if n == 1 else f"marzneshin-{n}", config)
        for old, new in renamed.items():
            in_file.setdefault(old, new)
    missing: dict[str, dict] = {}
    for r in known:
        if r["tag"] not in in_file:
            missing.setdefault(r["tag"], _rebuilt_inbound(r, r["info"]))
    if missing:
        _cid, renamed = out.core("marzneshin-rebuilt" if configs else "marzneshin", {
            "log": {"loglevel": "warning"}, "inbounds": list(missing.values()), "routing": {"rules": []},
        })
        in_file.update(renamed)
        for tag in missing:
            out.note("inbound_rebuilt", tag)
    for r in known:
        if in_file.get(r["tag"]) in out.tags:
            tag_of[r["id"]] = in_file[r["tag"]]

    vision: set[str] = {tag_of[r["id"]] for r in known if r["id"] in tag_of and r["info"].get("flow") == VISION}
    seen: set[tuple] = set()
    chained = {r["host_id"] for r in src.rows("host_chains")}
    for h in src.rows("hosts", "id"):
        tag = tag_of.get(h.get("inbound_id"))
        if not tag:
            out.note("host_without_inbound", h["remark"])
            continue
        # The same tag on several nodes is one inbound here, so its hosts may repeat.
        key = (tag, h["remark"], h["address"], h.get("port"), h.get("path"), h.get("sni"), h.get("host"))
        if key in seen:
            continue
        seen.add(key)
        if h["id"] in chained:
            out.note("host_chain_dropped", h["remark"])
        if h.get("flow") == VISION:
            vision.add(tag)
        fragment = as_json(h.get("fragment"))
        noises = as_json(h.get("udp_noises"))
        out.host(
            tag, h["remark"], h["address"], h.get("port"), path=h.get("path"), sni=h.get("sni"),
            host=h.get("host"), security=_enum(h.get("security")), alpn=h.get("alpn"),
            fingerprint=_enum(h.get("fingerprint")), allowinsecure=h.get("allowinsecure"),
            is_disabled=h.get("is_disabled"),
            fragment_settings={"xray": {k: str(fragment[k]) for k in ("packets", "length", "interval")}}
            if isinstance(fragment, dict) and {"packets", "length", "interval"} <= fragment.keys() else None,
            noise_settings=_noises(noises),
        )
    if vision:
        out.set_flow(vision)

    service_tags: dict[int, set[str]] = {}
    for r in src.rows("inbounds_services"):
        if r["inbound_id"] in tag_of:
            service_tags.setdefault(r["service_id"], set()).add(tag_of[r["inbound_id"]])
    group_of = {
        s["id"]: out.group(s.get("name") or f"service-{s['id']}", service_tags.get(s["id"], ()))
        for s in src.rows("services", "id")
    }
    admin_of = {
        a["id"]: out.admin(
            a["username"], a["hashed_password"], owner=bool(a.get("is_sudo")),
            status="active" if a.get("enabled", 1) else "disabled",
        )
        for a in sorted(src.rows("admins"), key=lambda a: (not a.get("is_sudo"), a["id"]))
    }
    member: dict[int, list[int]] = {}
    for r in src.rows("users_services"):
        if r["service_id"] in group_of:
            member.setdefault(r["user_id"], []).append(group_of[r["service_id"]])

    algorithm = str((files.get("env") or {}).get("AUTH_GENERATION_ALGORITHM") or "xxh128").strip("\"' ").lower()
    total = 0
    for u in src.rows("users", "id"):
        if u.get("removed"):
            out.notes["removed_user"] += 1
            continue
        total += 1
        try:
            uid, password = credentials(u["key"], algorithm)
        except ValueError:
            uid, password = credentials(u["key"])
        strategy = _enum(u.get("expire_strategy"))
        # ``activated`` is true while waiting as well: the first connection changes the strategy.
        waiting = strategy == "start_on_first_use"
        status = "disabled" if not u.get("enabled", 1) else "on_hold" if waiting else "active"
        out.user(
            u["username"], member.get(u["id"], []), uid=uid, trojan=password, ss_password=password,
            flow=VISION if vision else "", status=status, used=u.get("used_traffic"),
            limit=u.get("data_limit"), reset=_enum(u.get("data_limit_reset_strategy")),
            expire=None if strategy == "never" or waiting else u.get("expire_date"),
            hold_seconds=u.get("usage_duration"), lifetime=u.get("lifetime_used_traffic"),
            last_reset=u.get("traffic_reset_at"),
            on_hold_timeout=sql_time(u.get("activation_deadline")) if status == "on_hold" else None,
            admin_id=admin_of.get(u.get("admin_id")), created_at=u.get("created_at"), note=u.get("note"),
            online_at=sql_time(u.get("online_at")), sub_revoked_at=sql_time(u.get("sub_revoked_at")),
            old_paths=[f"/sub/{u['username']}/{u['key']}"],
        )
        if int(u.get("ip_limit") or 0) > 0:
            out.note("ip_limit_dropped", u["username"])
    return {"users": total, "suffixes": SUFFIXES}


def _enum(value: object) -> str:
    """Enum columns hold the member name (any case) or, on some engines, its value."""
    return re.sub(r"^.*\.", "", str(value or "")).lower()


def _noises(noises: object) -> dict | None:
    if not isinstance(noises, list):
        return None
    good = [
        {"type": str(n.get("type")), "packet": str(n.get("packet")), "delay": str(n.get("delay") or "10")}
        for n in noises
        if isinstance(n, dict) and str(n.get("type")) in ("rand", "str", "base64", "hex") and n.get("packet")
    ]
    return {"xray": good} if good else None
