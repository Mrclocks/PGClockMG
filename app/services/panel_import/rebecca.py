"""Rebecca → PasarGuard (SQLite, MySQL and MariaDB).

Credentials come from the user's ``credential_key``; accounts taken over from Marzban
keep their old ones in ``user_credentials`` (``proxies`` in early versions).
"""

from __future__ import annotations

import hashlib
import uuid
from urllib.parse import urlsplit

from app.services.panel_import.landing import VISION, Landing, _int, as_json, sql_time, valid_uuid
from app.services.panel_import.source_db import SourceDb

NAME = "rebecca"
SUFFIXES = {
    "sing-box": "sing_box", "clash-meta": "clash_meta", "clash": "clash", "v2ray-json": "xray",
    "v2ray": "links_base64", "outline": "outline", "info": "info", "usage": "usage",
}


def matches(src: SourceDb) -> bool:
    return src.has("users", "services", "service_hosts") and "credential_key" in src.tables["users"]


def password(key: str, protocol: str) -> str:
    return hashlib.sha256(f"{protocol}:{key}".encode()).hexdigest()[:32]


def listen(src: SourceDb, env: dict) -> dict:
    """The panel itself serves the links, on its own port."""
    cert, key = env.get("UVICORN_SSL_CERTFILE") or "", env.get("UVICORN_SSL_KEYFILE") or ""
    stored = src.one("subscription_settings")
    public = str(stored.get("subscription_url_prefix") or env.get("SUBSCRIPTION_URL_PREFIX") or "")
    return {
        "port": urlsplit(public).port or (443 if public.startswith("https") else _int(env.get("UVICORN_PORT")) or 8000),
        "path": str(stored.get("subscription_path") or "sub").strip("/") or "sub", "domain": urlsplit(public).hostname or "", "public": public,
        "cert": cert, "key": key, "https": bool(cert and key) or public.startswith("https"),
        "extra_ports": [p for p in as_json(stored.get("subscription_ports"), []) or [] if isinstance(p, int)],
    }


def convert(src: SourceDb, out: Landing, files: dict) -> dict:
    configs = [
        cfg for row in src.rows("xray_config", "id")
        if isinstance(cfg := as_json(row.get("data") or row.get("config")), dict)
    ]
    for node in src.rows("nodes", "id"):
        own = as_json(node.get("xray_config"))
        if str(node.get("xray_config_mode")) == "custom" and isinstance(own, dict) and own.get("inbounds"):
            configs.append(own)
    configs = configs or [c for c in files.get("xray") or [] if c.get("inbounds")]
    stored: dict[str, str] = {}
    protocol_of: dict[str, str] = {}
    for n, config in enumerate(configs, 1):
        # A node's own config repeats the master's inbounds: keep each tag once.
        config = {**config, "inbounds": [
            x for x in config.get("inbounds") or [] if isinstance(x, dict) and x.get("tag") not in stored
        ]}
        if config["inbounds"]:
            _cid, renamed = out.core("rebecca" if n == 1 else f"rebecca-{n}", config)
            stored.update(renamed)
            for x in config["inbounds"]:
                if tag := stored.get(str(x.get("tag"))):
                    protocol_of[tag] = str(x.get("protocol") or "").lower()

    service_hosts: dict[int, set[int]] = {}
    for r in src.rows("service_hosts"):
        service_hosts.setdefault(r["service_id"], set()).add(r["host_id"])
    host_tag: dict[int, str] = {}
    for h in src.rows("hosts", "id"):
        tag = stored.get(str(h.get("inbound_tag")))
        if tag not in out.tags:
            out.note("host_without_inbound", h["remark"])
            continue
        host_tag[h["id"]] = tag
        packets = str(h.get("fragment_setting") or "").split(",")  # length,interval,packets
        out.host(
            tag, h["remark"], as_json(h.get("address_options")) or h["address"], h.get("port"),
            path=h.get("path"), sni=as_json(h.get("sni_options")) or h.get("sni"),
            host=as_json(h.get("host_options")) or h.get("host"), security=h.get("security"),
            alpn=h.get("alpn"), fingerprint=h.get("fingerprint"), allowinsecure=h.get("allowinsecure"),
            is_disabled=h.get("is_disabled"), random_user_agent=h.get("random_user_agent"),
            use_sni_as_host=h.get("use_sni_as_host"), pinned_peer_cert_sha256=h.get("pinned_peer_cert_sha256"),
            fragment_settings={"xray": dict(zip(("length", "interval", "packets"), packets))}
            if len(packets) == 3 and all(packets) else None,
        )

    services = list(src.rows("services", "id"))
    group_of = {
        s["id"]: out.group(
            s["name"], (host_tag[h] for h in service_hosts.get(s["id"], ()) if h in host_tag),
        )
        for s in services
    }
    flow_of = {s["id"]: s.get("flow") for s in services}
    without_service: dict[frozenset[str], int] = {}

    admin_of: dict[int, int | None] = {}
    admins = sorted(
        src.rows("admins"), key=lambda a: (str(a.get("role")) != "full_access", str(a.get("role")) != "sudo", a["id"]),
    )
    for a in admins:
        if str(a.get("status")) == "deleted":
            continue
        admin_of[a["id"]] = out.admin(
            a["username"], a["hashed_password"], owner=str(a.get("role")) in ("full_access", "sudo"),
            status="disabled" if str(a.get("status")) == "disabled" else "active",
            telegram_id=a.get("telegram_id"), data_limit=a.get("data_limit") or None,
            used_traffic=max(0, int(a.get("users_usage") or 0)),
        )

    # Early versions kept, as Marzban, the protocols of each user and the inbounds taken from it.
    excluded: dict[int, set[str]] = {}
    for r in src.rows("exclude_inbounds_association"):
        excluded.setdefault(r["proxy_id"], set()).add(stored.get(str(r["inbound_tag"]), ""))
    chosen: dict[int, set[str]] = {}
    for r in src.rows("proxies", "id"):
        kind = str(r["type"]).split(".")[-1].lower()
        chosen.setdefault(r["user_id"], set()).update(
            tag for tag, protocol in protocol_of.items() if protocol == kind and tag not in excluded.get(r["id"], ())
        )
    legacy: dict[int, dict[str, dict]] = {}
    for table in ("proxies", "user_credentials"):
        for r in src.rows(table, "id"):
            legacy.setdefault(r["user_id"], {})[str(r["type"]).split(".")[-1].lower()] = as_json(r["settings"], {}) or {}
    history: dict[int, list[str]] = {}
    for r in src.rows("user_username_history"):
        history.setdefault(r["user_id"], []).append(r["username"])
    retired = {bytes(r["fingerprint"]) for r in src.rows("user_retired_subscription_keys") if r.get("fingerprint")}
    resets: dict[int, int] = {}
    last_reset: dict[int, str] = {}
    for r in src.rows("user_usage_logs"):
        last_reset[r["user_id"]] = max(last_reset.get(r["user_id"], ""), sql_time(r.get("reset_at")) or "")
        resets[r["user_id"]] = resets.get(r["user_id"], 0) + int(r.get("used_traffic_at_reset") or 0)

    sub_path = str(src.one("subscription_settings").get("subscription_path") or "sub").strip("/") or "sub"
    vision: set[str] = set()
    id_tokens: dict[int, tuple[int, int]] = {}
    total = 0
    for u in src.rows("users", "id"):
        if u["status"] == "deleted":
            out.notes["removed_user"] += 1
            continue
        total += 1
        key = str(u.get("credential_key") or "").replace("-", "").lower()
        kept = legacy.get(u["id"], {})
        uid = valid_uuid(key)
        vless = (kept.get("vless") or {}).get("id") or uid
        flow = str(u.get("flow") or flow_of.get(u.get("service_id")) or (kept.get("vless") or {}).get("flow") or "")
        groups = [group_of[u["service_id"]]] if u.get("service_id") in group_of else []
        if not groups:  # users without a service see every host, or those of their own protocols
            tags = frozenset(chosen.get(u["id"], out.tags))
            if tags not in without_service:
                every = tags >= set(out.tags)
                without_service[tags] = out.group("rebecca" if every else "rebecca " + ", ".join(sorted(tags)), tags)
            groups = [without_service[tags]]
        if flow.startswith(VISION):
            linked = service_hosts.get(u.get("service_id"), host_tag.keys())
            vision |= {host_tag[h] for h in linked if h in host_tag}
        names = [u["username"], *history.get(u["id"], [])]
        keys = [
            k for k in (key and str(uuid.UUID(key)) if uid else key, key, str(u.get("subscription_token") or ""),
                      str(u.get("subadress") or ""))
            if k and hashlib.sha256((valid_uuid(k) or k).replace("-", "").lower().encode()).digest() not in retired
        ]
        paths = [f"/{sub_path}/{n}/{k}" for k in keys for n in names] + [f"/{sub_path}/{k}" for k in keys]
        # The id stays: links of the "v2" and "v3" form carry it and PasarGuard reads them itself,
        # so with another number they would open the subscription of somebody else.
        new_id = out.user(
            u["username"], groups, id=u["id"], uid=vless, vmess_id=(kept.get("vmess") or {}).get("id") or uid,
            trojan=(kept.get("trojan") or {}).get("password") or (password(key, "trojan") if key else None),
            ss_password=(kept.get("shadowsocks") or {}).get("password") or (password(key, "shadowsocks") if key else None),
            ss_method=(kept.get("shadowsocks") or {}).get("method"),
            hysteria=(kept.get("hysteria") or {}).get("auth") or (password(key, "hysteria") if key else None),
            flow=VISION if flow.startswith(VISION) else "",
            status=u["status"] if u["status"] in ("active", "disabled", "on_hold", "limited", "expired") else "active",
            used=u.get("used_traffic"), limit=u.get("data_limit"), reset=str(u.get("data_limit_reset_strategy")),
            expire=u.get("expire"), hold_seconds=u.get("on_hold_expire_duration"),
            on_hold_timeout=sql_time(u.get("on_hold_timeout")), admin_id=admin_of.get(u.get("admin_id")),
            lifetime=int(u.get("used_traffic") or 0) + resets.get(u["id"], 0),
            last_reset=last_reset.get(u["id"]),
            auto_delete_in_days=u.get("auto_delete_in_days"), created_at=u.get("created_at"), note=u.get("note"),
            sub_revoked_at=sql_time(u.get("sub_revoked_at")), old_paths=paths,
        )
        id_tokens[u["id"]] = (int(u.get("subscription_revision") or 0), new_id)
        if int(u.get("ip_limit") or 0) > 0:
            out.note("ip_limit_dropped", u["username"])
        if int(u.get("speed_limit_kbps") or 0) > 0:
            out.note("speed_limit_dropped", u["username"])
    if vision:
        out.set_flow(vision)
    out.settle_ss_methods()

    # Links in Marzban's token form are signed with this key and keep working natively.
    secret = src.one("auth_secrets").get("subscription_secret_key") or src.one("jwt").get("subscription_secret_key")
    secret = secret or src.one("jwt").get("secret_key")
    if secret:
        out.db.execute("UPDATE jwt SET secret_key=?", (str(secret)[:64],))
    return {
        "users": total, "suffixes": SUFFIXES, "passthrough": [sub_path] if secret else [],
        "tokens": {"prefix": sub_path, "secret": str(secret or ""), "users": id_tokens},
    }
