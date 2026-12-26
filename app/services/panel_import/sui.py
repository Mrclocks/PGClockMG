"""S-UI → PasarGuard. sing-box inbounds are rewritten as xray inbounds."""

from __future__ import annotations

from app.services.panel_import.landing import (
    HYSTERIA, PROTOCOLS, VISION, Landing, _int, as_json, link_paths, served_links, sql_time,
)
from app.services.panel_import.source_db import SourceDb

NAME = "s-ui"


def matches(src: SourceDb) -> bool:
    return src.has("clients", "inbounds", "tls") and {"config", "inbounds"} <= src.tables["clients"]


def _transport(options: dict) -> dict | None:
    """sing-box transport → xray stream settings; None when xray cannot do it."""
    t = options.get("transport") or {}
    kind = str(t.get("type") or "tcp")
    headers = t.get("headers") or {}
    host = t.get("host") or headers.get("Host") or headers.get("host") or ""
    host = host[0] if isinstance(host, list) and host else host or ""
    path = t.get("path") or "/"
    if kind == "tcp":
        return {"network": "tcp"}
    if kind == "ws":
        ws = {"path": path, "headers": {"Host": host} if host else {}}
        if _int(t.get("max_early_data")):
            ws["path"] = f"{path}{'&' if '?' in path else '?'}ed={_int(t['max_early_data'])}"
        return {"network": "ws", "wsSettings": ws}
    if kind == "grpc":
        return {"network": "grpc", "grpcSettings": {"serviceName": t.get("service_name") or ""}}
    if kind == "httpupgrade":
        return {"network": "httpupgrade", "httpupgradeSettings": {"path": path, "host": host}}
    if kind == "xhttp":
        extra = {k: v for k, v in t.items() if k in ("mode",)}
        return {"network": "xhttp", "xhttpSettings": {"path": path, "host": host, **extra}}
    return None  # sing-box's plain HTTP and QUIC transports have no xray counterpart


def _security(tls: dict) -> dict:
    if not tls.get("enabled"):
        return {"security": "none"}
    reality = tls.get("reality") or {}
    name = str(tls.get("server_name") or "")
    if reality.get("enabled"):
        shake = reality.get("handshake") or {}
        dest = shake.get("server") or name or "www.google.com"
        ids = reality.get("short_id") or [""]
        return {"security": "reality", "realitySettings": {
            "dest": f"{dest}:{_int(shake.get('server_port')) or 443}", "serverNames": [name or dest],
            "privateKey": str(reality.get("private_key") or ""), "shortIds": ids if isinstance(ids, list) else [ids],
        }}
    entry = {}
    if tls.get("certificate") and tls.get("key"):
        entry = {
            "certificate": tls["certificate"] if isinstance(tls["certificate"], list) else str(tls["certificate"]).splitlines(),
            "key": tls["key"] if isinstance(tls["key"], list) else str(tls["key"]).splitlines(),
        }
    else:
        base = f"/etc/letsencrypt/live/{name or 'inbound'}"
        entry = {
            "certificateFile": str(tls.get("certificate_path") or f"{base}/fullchain.pem"),
            "keyFile": str(tls.get("key_path") or f"{base}/privkey.pem"),
        }
    settings = {"serverName": name, "certificates": [entry]}
    alpn = tls.get("alpn")
    if alpn:
        settings["alpn"] = alpn if isinstance(alpn, list) else [alpn]
    return {"security": "tls", "tlsSettings": settings}


def _hysteria(options: dict, tls: dict) -> dict | None:
    """Hysteria 2 stream settings; None when xray cannot do the same."""
    security = _security(tls)
    obfs = options.get("obfs") or {}
    if security["security"] != "tls" or options.get("realm") or (obfs and obfs.get("type") != "salamander"):
        return None
    security["tlsSettings"]["alpn"] = ["h3"]
    stream = {"network": HYSTERIA, "hysteriaSettings": {"version": 2}, **security}
    if obfs.get("password"):
        stream["finalmask"] = {"udp": [{"type": "salamander", "settings": {"password": str(obfs["password"])}}]}
    return stream


def _inbound(row: dict, tls: dict, protocols: tuple[str, ...]) -> dict | None:
    options = as_json(row["options"], {}) or {}
    if row["type"] == "hysteria2":
        stream = _hysteria(options, tls) if HYSTERIA in protocols else None
        return stream and _xray(row, options, HYSTERIA, {"version": 2, "clients": []}, stream)
    stream = _transport(options)
    if row["type"] not in PROTOCOLS or stream is None:
        return None
    settings: dict = {"clients": []}
    if row["type"] == "shadowsocks":
        method = str(options.get("method") or "")
        settings.update({"network": "tcp,udp", "method": method})
        if method.startswith("2022"):
            if not method.startswith("2022-blake3-aes"):
                return None
            settings["password"] = str(options.get("password") or "")
    return _xray(row, options, row["type"], settings, {**stream, **_security(tls)})


def _xray(row: dict, options: dict, protocol: str, settings: dict, stream: dict) -> dict:
    listen = str(options.get("listen") or "::")
    return {
        "tag": row["tag"], "listen": "0.0.0.0" if listen in ("::", "") else listen,
        "port": _int(options.get("listen_port")), "protocol": protocol, "settings": settings,
        "streamSettings": stream,
        "sniffing": {"enabled": True, "destOverride": ["http", "tls"]},
    }


def listen(src: SourceDb, env: dict) -> dict:
    """Where the old subscription server answered."""
    s = {r["key"]: str(r["value"] or "") for r in src.rows("settings")}
    cert, key = s.get("subCertFile") or "", s.get("subKeyFile") or ""
    path = (s.get("subPath") or "/sub/").strip("/") or "sub"
    return {
        **served_links(_int(s.get("subPort")) or 2096, bool(cert and key), path, {"": s.get("subURI") or ""}, {}),
        "domain": s.get("subDomain") or "", "public": s.get("subURI") or "", "cert": cert, "key": key,
    }


def convert(src: SourceDb, out: Landing, files: dict) -> dict:
    tls_of = {t["id"]: t for t in src.rows("tls")}
    inbounds, rows = [], []
    for r in src.rows("inbounds", "id"):
        tls = as_json((tls_of.get(r.get("tls_id")) or {}).get("server"), {}) or {}
        built = _inbound(r, tls, out.protocols)
        if built is None:
            out.note("unsupported_inbound", f"{r['tag']} ({r['type']})")
            continue
        inbounds.append(built)
        rows.append(r)
    # Switched-off inbounds go to a core no node uses, so they open no port.
    for name, on in (("s-ui", True), ("s-ui (disabled inbounds)", False)):
        part = [i for i, r in zip(inbounds, rows) if bool(r.get("enable", 1)) is on]
        if part or on:
            out.core(name, {
                "log": {"loglevel": "warning"}, "inbounds": part, "routing": {"rules": []},
                "outbounds": [{"protocol": "freedom", "tag": "DIRECT"}, {"protocol": "blackhole", "tag": "BLOCK"}],
            })

    served = listen(src, {})
    share = str(files.get("address") or served["domain"] or "")
    tag_of, raw_tls = {}, set()
    for r, built in zip(rows, inbounds):
        tag = tag_of[r["id"]] = built["tag"]
        stream = built["streamSettings"]
        if r["type"] == "vless" and stream["network"] == "tcp" and stream["security"] != "none":
            raw_tls.add(tag)
        client = as_json((tls_of.get(r.get("tls_id")) or {}).get("client"), {}) or {}
        finger = (client.get("utls") or {}).get("fingerprint")
        for a in as_json(r.get("addrs"), []) or [{}]:
            own = a.get("tls") if isinstance(a.get("tls"), dict) else {}
            out.host(
                tag, f"{r['tag']}{a.get('remark') or ''}", a.get("server") or share, a.get("server_port") or built["port"],
                sni=own.get("server_name"), fingerprint=finger, is_disabled=not r.get("enable", 1),
                allowinsecure=own.get("insecure") or client.get("insecure"),
            )

    group_of: dict[tuple, int] = {}
    vision = False
    total = 0
    for c in src.rows("clients", "id"):
        total += 1
        config = as_json(c["config"], {}) or {}
        ids = tuple(sorted(i for i in as_json(c["inbounds"], []) or [] if i in tag_of))
        if ids not in group_of:
            tags = [tag_of[i] for i in ids]
            group_of[ids] = out.group(" + ".join(tags) or "s-ui (no inbound)", tags)
        if not ids:
            out.note("user_without_inbound", c["name"])
        used = _int(c.get("up")) + _int(c.get("down"))
        days, enabled = _int(c.get("reset_days")), bool(c["enable"])
        # "Delayed start" counts its days from the first connection.
        waiting = enabled and bool(c.get("delay_start")) and not used and days > 0
        flow = str((config.get("vless") or {}).get("flow") or "")
        vision = vision or flow == VISION
        reset = "no_reset"
        if c.get("auto_reset") and days:
            reset = "day" if days == 1 else "week" if days == 7 else "month" if 28 <= days <= 31 else "year" if days >= 365 else "no_reset"
            if reset == "no_reset":
                out.note("reset_period_dropped", f"{c['name']}: {days}d")
        limit, expiry = _int(c.get("volume")), _int(c.get("expiry"))
        by_quota = limit and used >= limit
        ended = expiry and (sql_time(expiry) or "") <= out.now
        out.user(
            c["name"], [group_of[ids]], uid=(config.get("vless") or {}).get("uuid"),
            vmess_id=(config.get("vmess") or {}).get("uuid"), trojan=(config.get("trojan") or {}).get("password"),
            ss_password=(config.get("shadowsocks") or {}).get("password") if any(
                r["type"] == "shadowsocks" for r in rows) else None,
            ss_method=next((as_json(r["options"], {}).get("method") for r in rows if r["type"] == "shadowsocks"), None),
            hysteria=(config.get("hysteria2") or {}).get("password"), flow=flow, used=used, limit=limit,
            # The panel switches a client off when quota or time runs out.
            status="on_hold" if waiting else "active" if enabled or by_quota or ended else "disabled",
            reset=reset, expire=None if waiting else expiry, hold_seconds=days * 86400,
            lifetime=max(used, _int(c.get("total_up")) + _int(c.get("total_down"))),
            created_at=c.get("created_at"), note=c.get("desc"), old_paths=link_paths(served, c["name"])[0],
        )
    if vision and raw_tls:
        out.set_flow(raw_tls)
    for n, a in enumerate(src.rows("users", "id")):
        out.admin(a["username"], a["password"], owner=n == 0)
    return {
        "users": total, "suffixes": {},
        "query_formats": {"format": {"json": "sing_box", "clash": "clash_meta"}},
    }
