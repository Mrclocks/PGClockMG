"""Remnawave → PasarGuard (PostgreSQL). Config profiles become cores, squads groups."""

from __future__ import annotations

from urllib.parse import urlsplit

from app.services.panel_import.landing import VISION, Landing, as_json, sql_time
from app.services.panel_import.source_db import SourceDb

NAME = "remnawave"
SUFFIXES = {
    "json": "xray", "xray-json": "xray", "v2ray-json": "xray", "singbox": "sing_box", "sing-box": "sing_box",
    "clash": "clash", "mihomo": "clash_meta", "stash": "clash_meta", "info": "info",
}
RESETS = {"DAY": "day", "WEEK": "week", "MONTH": "month", "MONTH_ROLLING": "month"}
NEVER_YEAR = 2099  # the panel has no "unlimited", operators pick this year


def matches(src: SourceDb) -> bool:
    return src.has("users", "config_profiles", "internal_squads") and "short_uuid" in src.tables["users"]


def listen(src: SourceDb, env: dict) -> dict:
    """The operator's reverse proxy serves the links on the public domain."""
    public = str(env.get("SUB_PUBLIC_DOMAIN") or env.get("SUBSCRIPTION_PUBLIC_DOMAIN") or "").strip("/")
    public = public if "://" in public else f"https://{public}"
    parts = urlsplit(public)
    return {
        "port": parts.port or 443, "path": parts.path.strip("/"), "domain": parts.hostname or "", "public": public,
        "cert": "", "key": "", "https": True,
    }


def convert(src: SourceDb, out: Landing, files: dict) -> dict:
    stored: dict[tuple[str, str], str] = {}
    for p in src.rows("config_profiles", "view_position"):
        config = as_json(p["config"], {}) or {}
        _cid, renamed = out.core(p["name"], config)
        for old, new in renamed.items():
            stored[(str(p["uuid"]), old)] = new
    tag_of, flows = {}, set()
    for i in src.rows("config_profile_inbounds"):
        tag = stored.get((str(i["profile_uuid"]), i["tag"]))
        if tag in out.tags:
            tag_of[str(i["uuid"])] = tag
            raw = as_json(i.get("raw_inbound"), {}) or {}
            stream = raw.get("streamSettings") or {}
            # Remnawave itself gives vision to every raw-TCP vless inbound with TLS or REALITY.
            if (
                str(i["type"]) == "vless" and stream.get("network", "tcp") in ("tcp", "raw")
                and stream.get("security") in ("tls", "reality")
                and (raw.get("settings") or {}).get("flow", VISION) == VISION
            ):
                flows.add(tag)
        else:
            out.note("unsupported_inbound", f"{i['tag']} ({i['type']})")
    if flows:
        out.set_flow(flows)

    for h in src.rows("hosts", "view_position"):
        tag = tag_of.get(str(h.get("config_profile_inbound_uuid") or h.get("inbound_uuid")))
        if not tag:
            out.note("host_without_inbound", h["remark"])
            continue
        layer = str(h.get("security_layer") or "DEFAULT").lower()
        out.host(
            tag, h["remark"], h["address"], h["port"], path=h.get("path"), sni=h.get("sni"), host=h.get("host"),
            alpn=h.get("alpn"), fingerprint=h.get("fingerprint"), allowinsecure=h.get("allow_insecure"),
            security="inbound_default" if layer == "default" else layer,
            is_disabled=h.get("is_disabled") or h.get("is_hidden"),
            pinned_peer_cert_sha256=h.get("pinned_peer_cert_sha256"),
        )

    squad_tags: dict[str, set[str]] = {}
    for r in src.rows("internal_squad_inbounds"):
        if str(r["inbound_uuid"]) in tag_of:
            squad_tags.setdefault(str(r["internal_squad_uuid"]), set()).add(tag_of[str(r["inbound_uuid"])])
    group_of = {
        str(s["uuid"]): out.group(s["name"], squad_tags.get(str(s["uuid"]), ()))
        for s in src.rows("internal_squads", "view_position")
    }
    # Members point at the user's numeric id today and at its uuid in older versions.
    member: dict[str, list[int]] = {}
    for r in src.rows("internal_squad_members"):
        user = str(r.get("user_id") or r.get("user_uuid"))
        if str(r["internal_squad_uuid"]) in group_of:
            member.setdefault(user, []).append(group_of[str(r["internal_squad_uuid"])])
    traffic = {
        str(r.get("id") or r.get("t_id") or r.get("user_uuid")): r for r in src.rows("user_traffic")
    }

    # The subscription page may run below a path of its own (CUSTOM_SUB_PREFIX).
    env = files.get("env") or {}
    folders = [listen(src, env)["path"], str(env.get("CUSTOM_SUB_PREFIX") or "").strip("/"), "", "api/sub", "sub"]
    total = 0
    for u in src.rows("users", "created_at"):
        total += 1
        ids = [str(u[k]) for k in ("id", "t_id", "uuid") if u.get(k) is not None]
        usage = next((traffic[i] for i in ids if i in traffic), u)
        far = u.get("expire_at")
        status = str(u["status"]).split(".")[-1].lower()
        out.user(
            u["username"], [g for i in ids for g in member.get(i, [])], uid=u["vless_uuid"],
            trojan=u["trojan_password"], ss_password=u["ss_password"], hysteria=u["vless_uuid"], flow=VISION if flows else "",
            status=status if status in ("active", "disabled", "limited", "expired") else "active",
            used=usage.get("used_traffic_bytes"), limit=u.get("traffic_limit_bytes"),
            reset=RESETS.get(str(u.get("traffic_limit_strategy")).split(".")[-1], "no_reset"),
            expire=None if getattr(far, "year", 0) >= NEVER_YEAR else far,
            lifetime=usage.get("lifetime_used_traffic_bytes"), last_reset=u.get("last_traffic_reset_at"), note=u.get("description"),
            hwid_limit=u.get("hwid_device_limit"), created_at=u.get("created_at"),
            online_at=sql_time(usage.get("online_at")), sub_revoked_at=sql_time(u.get("sub_revoked_at")),
            old_paths=[f"/{folder}/{u['short_uuid']}".replace("//", "/") for folder in folders],
        )
        if str(u.get("traffic_limit_strategy")).endswith("MONTH_ROLLING"):
            out.note("rolling_month_reset", u["username"])
    for a in src.rows("admin"):
        out.note("admin_password_unusable", a["username"])
    return {"users": total, "suffixes": SUFFIXES}
