"""3x-ui and x-ui → PasarGuard, without the external converter.

Reads both layouts: clients inside ``inbounds.settings`` and the newer ``clients`` +
``client_inbounds`` tables. Inbounds keep their complete stream settings (TLS, REALITY,
transport), and credentials are copied, never generated.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json

from app.services.panel_import.landing import (
    HYSTERIA, VISION, Landing, _int, as_json, link_paths, served_links, sql_time,
)
from app.services.panel_import.source_db import SourceDb

NAME = "3x-ui"
DAY = 86400


def matches(src: SourceDb) -> bool:
    return src.has("inbounds", "settings") and {"stream_settings", "settings", "port"} <= src.tables["inbounds"]


def settings_of(src: SourceDb) -> dict[str, str]:
    return {str(r["key"]): str(r["value"] or "") for r in src.rows("settings")}


def _stream(raw: dict) -> tuple[dict, dict]:
    """xray stream settings, and what x-ui kept inside them for its own links."""
    stream = json.loads(json.dumps(raw))
    own: dict = {"external": stream.pop("externalProxy", None) or []}
    for name in ("tlsSettings", "realitySettings"):
        block = stream.get(name)
        if not isinstance(block, dict):
            continue
        if stream.get("security") != name[:-8]:
            stream.pop(name)
            continue
        client = block.pop("settings", None) or {}
        own["fingerprint"] = client.get("fingerprint") or block.get("fingerprint")
        own["allow_insecure"] = client.get("allowInsecure") or block.get("allowInsecure")
        if name == "realitySettings":
            block["shortIds"] = block.get("shortIds") or [""]
            if client.get("mldsa65Verify") and block.get("mldsa65Seed"):
                block["mldsa65Verify"] = client["mldsa65Verify"]
    return stream, own


def _hysteria_v2(inbound: dict) -> None:
    """Xray only runs version 2, which 3x-ui itself writes into both places at start."""
    inbound["settings"]["version"] = 2
    transport = inbound["streamSettings"].get("hysteriaSettings")
    if isinstance(transport, dict):
        transport["version"] = 2


def _template(src: SourceDb, settings: dict[str, str], out: Landing) -> dict:
    """Outbounds and routing of the old panel, without the parts that only served it."""
    template = as_json(settings.get("xrayTemplateConfig"), {}) or {}
    outbounds = [o for o in template.get("outbounds") or [] if isinstance(o, dict)]
    for r in src.rows("outbounds", "sort"):
        extra = {
            "sendThrough": r.get("send_through"), "settings": as_json(r.get("settings")),
            "streamSettings": as_json(r.get("stream_settings")), "mux": as_json(r.get("mux")),
        }
        outbounds.append({"protocol": r["protocol"], "tag": r["tag"], **{k: v for k, v in extra.items() if v}})
    routing = template.get("routing") if isinstance(template.get("routing"), dict) else {}
    rules = [
        *(routing.get("rules") or []),
        *(as_json(r.get("raw_json")) for r in src.rows("routing_rules", "sort")),
    ]
    tags = {o.get("tag") for o in outbounds} | {b.get("tag") for b in routing.get("balancers") or []}
    kept = []
    for rule in rules:
        if not isinstance(rule, dict) or "api" in (rule.get("inboundTag") or []) or rule.get("outboundTag") == "api":
            continue
        if "ext:" in json.dumps(rule):
            out.note("routing_rule_needs_file", ", ".join((rule.get("domain") or rule.get("ip") or [])[:2]))
            continue
        if (rule.get("outboundTag") or rule.get("balancerTag")) in tags:
            kept.append(rule)
    seen, unique = set(), []
    for o in outbounds:
        if o.get("tag") not in seen:
            seen.add(o.get("tag"))
            unique.append(o)
    result = {
        "log": {"loglevel": "warning"},
        "outbounds": unique or [{"protocol": "freedom", "tag": "direct"}, {"protocol": "blackhole", "tag": "blocked"}],
        "routing": {**{k: v for k, v in routing.items() if k != "rules"}, "rules": kept},
    }
    if isinstance(template.get("dns"), dict):
        result["dns"] = template["dns"]
    return result


_CYCLES = {"daily": "day", "weekly": "week", "monthly": "month"}


def _quota_cycle(client: dict, inbounds: list[dict]) -> tuple[str, int]:
    """How often the used traffic goes back to zero, by the client's own setting or an inbound's."""
    if client["cycle"] not in ("", "never"):
        return client["cycle"], client["cycle_day"]
    for i in inbounds:
        if i["id"] not in client["inbounds"] or i.get("preserve_client_traffic"):
            continue
        if str(i.get("traffic_reset") or "never") != "never":  # the reset of an inbound covers its clients
            return str(i["traffic_reset"]), _int(i.get("traffic_reset_day"))
    return "", 0


def _cycle_began(cycle: str, day: int) -> float:
    """The last midnight on which 3x-ui reset the traffic."""
    now = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if cycle == "weekly":  # between Saturday and Sunday
        now -= dt.timedelta(days=(now.weekday() + 1) % 7)
    elif cycle == "monthly":
        def due(month: dt.datetime) -> dt.datetime:
            return month.replace(day=min(max(day, 1), calendar.monthrange(month.year, month.month)[1]))

        now = due(now) if due(now) <= now else due(now.replace(day=1) - dt.timedelta(days=1))
    return now.timestamp()


def _clients(src: SourceDb, inbounds: list[dict]) -> dict[str, dict]:
    """email → one client with its inbound ids and per-protocol credentials."""
    by_email: dict[str, dict] = {}
    traffic = {str(t["email"]): t for t in src.rows("client_traffics")}

    def add(email: str, inbound: dict | None, c: dict) -> None:
        entry = by_email.setdefault(email, {
            "email": email, "inbounds": [], "creds": {}, "flow": "",
            "enable": bool(c.get("enable", True)), "expiry": _int(c.get("expiryTime")), "total": _int(c.get("totalGB")),
            "sub": str(c.get("subId") or ""), "reset": _int(c.get("reset")), "reset_max": _int(c.get("reset_max")),
            "monthly": _int(c.get("resetDay")), "weekly": _int(c.get("resetWeekday")),
            "cycle": str(c.get("trafficReset") or ""), "cycle_day": _int(c.get("trafficResetDay")),
            "ip": _int(c.get("limitIp")), "hwid": _int(c.get("limitHwid")), "note": c.get("comment") or "",
            "created": _int(c.get("created_at")), "traffic": traffic.get(email) or {},
        })
        if not inbound:
            return
        proto = inbound["protocol"]
        if inbound["id"] not in entry["inbounds"]:
            entry["inbounds"].append(inbound["id"])
        secret = c.get("password" if proto in ("trojan", "shadowsocks") else "auth" if proto == HYSTERIA else "id")
        entry["creds"].setdefault(proto, str(secret or ""))
        entry["flow"] = entry["flow"] or str(c.get("flow") or "")

    if src.has("clients", "client_inbounds") and "email" in src.tables["clients"]:
        inbound_of = {i["id"]: i for i in inbounds}
        rows = {c["id"]: c for c in src.rows("clients", "id")}
        links = list(src.rows("client_inbounds"))
        linked = {link["client_id"] for link in links}
        for link in [*links, *({"client_id": n} for n in rows if n not in linked)]:
            c, inbound = rows.get(link["client_id"]), inbound_of.get(link.get("inbound_id"))
            if c and c.get("email"):
                add(str(c["email"]).strip(), inbound, {
                    "id": c.get("uuid"), "password": c.get("password"), "auth": c.get("auth"), "enable": c.get("enable"),
                    "flow": link.get("flow_override") or c.get("flow"), "expiryTime": c.get("expiry_time"),
                    "totalGB": c.get("total_gb"), "subId": c.get("sub_id"), "reset": c.get("reset"),
                    "reset_max": c.get("reset_max"), "resetDay": c.get("reset_day"),
                    "resetWeekday": c.get("reset_weekday"), "trafficReset": c.get("traffic_reset"),
                    "trafficResetDay": c.get("traffic_reset_day"),
                    "limitIp": c.get("limit_ip"), "limitHwid": c.get("limit_hwid"),
                    "comment": c.get("comment"), "created_at": c.get("created_at"),
                })
    # Older layout, and anything the new tables do not know yet.
    for inbound in inbounds:
        for c in (as_json(inbound["settings"], {}) or {}).get("clients") or []:
            if isinstance(c, dict) and str(c.get("email") or "").strip():
                email = str(c["email"]).strip()
                if email not in by_email or inbound["id"] not in by_email[email]["inbounds"]:
                    add(email, inbound, c)
    return by_email


def listen(src: SourceDb, env: dict) -> dict:
    """Where the old subscription server answered, and the paths of its other formats."""
    s = settings_of(src)
    tls = bool(s.get("subCertFile") and s.get("subKeyFile"))
    typed = {}
    for name, client in (("Json", "xray"), ("Clash", "clash_meta")):
        path = (s.get(f"sub{name}Path") or "").strip("/")
        if path or s.get(f"sub{name}Enable", "").lower() == "true":
            typed[path or name.lower()] = client
    main = (s.get("subPath") or "/sub/").strip("/") or "sub"
    public = {
        client: s.get(name) or "" for client, name in (("", "subURI"), ("xray", "subJsonURI"), ("clash_meta", "subClashURI"))
    }
    return {
        **served_links(_int(s.get("subPort")) or 2096, tls, main, public, typed),
        "domain": s.get("subDomain") or "", "public": public[""],
        "cert": (tls and s.get("subCertFile")) or s.get("webCertFile") or "",
        "key": (tls and s.get("subKeyFile")) or s.get("webKeyFile") or "",
    }


def convert(src: SourceDb, out: Landing, files: dict) -> dict:
    settings = settings_of(src)
    base = _template(src, settings, out)
    inbounds, left_out, cores = [], [], {}
    own_of: dict[int, dict] = {}
    for r in src.rows("inbounds", "id"):
        r["protocol"] = str(r["protocol"]).lower().replace("hysteria2", HYSTERIA)
        r["tag"] = str(r.get("tag") or f"inbound-{r['port']}")
        if r["protocol"] not in out.protocols:
            out.note("unsupported_inbound", f"{r.get('remark') or r['tag']} ({r['protocol']})")
            left_out.append(r)
            continue
        stream, own_of[r["id"]] = _stream(as_json(r["stream_settings"], {}) or {})
        inbound = {
            "tag": r["tag"], "listen": str(r.get("listen") or "0.0.0.0"), "port": _int(r["port"]),
            "protocol": r["protocol"], "settings": as_json(r["settings"], {}) or {}, "streamSettings": stream,
        }
        if r["protocol"] == HYSTERIA:
            _hysteria_v2(inbound)
        sniffing = as_json(r.get("sniffing"))
        if isinstance(sniffing, dict):
            inbound["sniffing"] = sniffing
        inbounds.append(r)
        # Inbounds of another node, or switched-off ones, must not open ports here.
        cores.setdefault((not r.get("enable", 1), _int(r.get("node_id"))), []).append((r["id"], inbound))
    tag_of: dict[int, str] = {}
    for (off, node), items in sorted(cores.items(), key=lambda kv: kv[0]):
        name = "x-ui" + (f" node {node}" if node else "") + (" (disabled inbounds)" if off else "")
        _cid, renamed = out.core(name, {**json.loads(json.dumps(base)), "inbounds": [i for _id, i in items]})
        # Tags may repeat between nodes: match by position, not by name.
        tag_of.update({row_id: inbound["tag"] for row_id, inbound in items if inbound["tag"] in out.tags})

    left_out += [r for r in inbounds if r["id"] not in tag_of]
    inbounds = [r for r in inbounds if r["id"] in tag_of]
    address = str(files.get("address") or "")
    managed: dict[int, list[dict]] = {}
    for h in src.rows("hosts", "sort_order"):
        managed.setdefault(h.get("inbound_id"), []).append(h)
    for r in inbounds:
        tag, own, off = tag_of[r["id"]], own_of[r["id"]], not r.get("enable", 1)
        remark = str(r.get("remark") or r["tag"])
        common = {"fingerprint": own.get("fingerprint"), "allowinsecure": own.get("allow_insecure"), "is_disabled": off}
        if managed.get(r["id"]):
            for h in managed[r["id"]]:
                security = str(h.get("security") or "same").lower()
                out.host(tag, h.get("remark") or remark, h.get("address") or address, h.get("port") or r["port"], **{
                    **common, "security": "inbound_default" if security == "same" else security,
                    "path": h.get("path"), "sni": as_json(h.get("snis")) or h.get("sni"), "host": h.get("host_header"),
                    "alpn": h.get("alpn"), "fingerprint": h.get("fingerprint") or own.get("fingerprint"),
                    "allowinsecure": h.get("allow_insecure") or own.get("allow_insecure"),
                    "is_disabled": off or h.get("is_disabled") or h.get("is_hidden"),
                    "pinned_peer_cert_sha256": h.get("pinned_peer_cert_sha256"),
                })
            continue
        proxies = [p for p in own["external"] if isinstance(p, dict) and p.get("dest")]
        for p in proxies:
            force = str(p.get("forceTls") or "same").lower()
            out.host(
                tag, f"{remark} {p.get('remark') or ''}".strip(), p["dest"], p.get("port") or r["port"],
                security="inbound_default" if force == "same" else force, **common,
            )
        if not proxies:
            share = str(r.get("share_addr") or "") or address
            out.host(tag, remark, share, r["port"], **common)

    served = listen(src, {})
    clients = _clients(src, [*inbounds, *left_out])
    group_of: dict[tuple, int] = {}
    vision: set[str] = set()
    admin = None
    for a in src.rows("users", "id"):
        made = out.admin(a["username"], a["password"], owner=admin is None)
        admin = admin or made
    for email, c in clients.items():
        ids = tuple(sorted(n for n in c["inbounds"] if n in tag_of))
        if not ids:
            out.note("user_without_inbound", email)
        if ids not in group_of:
            names = [next(str(i.get("remark") or i["tag"]) for i in inbounds if i["id"] == n) for n in ids]
            group_of[ids] = out.group(" + ".join(names) or "x-ui (no inbound)", [tag_of[n] for n in ids])
        if c["flow"] == VISION:
            vision |= {tag_of[n] for n in ids}
        t, creds = c["traffic"], c["creds"]
        used = _int(t.get("up")) + _int(t.get("down"))
        # The live counter row wins: renewals move its expiry, not the client's.
        expiry = _int(t.get("expiry_time")) or c["expiry"]
        limit = c["total"] or _int(t.get("total"))
        days, reset, last_reset = c["reset"] or _int(t.get("reset")), "no_reset", None
        if c["weekly"] or _int(t.get("reset_weekday")):  # renews on a fixed day of the week or month
            days = 7
        elif c["monthly"] or _int(t.get("reset_day")):
            days = 30
        if days > 0:
            reset = {1: "day", 7: "week", 365: "year"}.get(days) or ("month" if 28 <= days <= 31 else "no_reset")
            if reset == "no_reset" or c["reset_max"]:
                reset = "no_reset"
                out.note("reset_period_dropped", f"{email}: {days}d")
            elif expiry > 0:
                # Auto-renew = a quota that refills every period and never runs out of time.
                last_reset, expiry = expiry / 1000 - days * DAY, 0
        cycle, cycle_day = _quota_cycle(c, inbounds)
        if cycle in _CYCLES:
            reset, last_reset = _CYCLES[cycle], _cycle_began(cycle, cycle_day)
        elif cycle:
            out.note("reset_period_dropped", f"{email}: {cycle}")
        ended = 0 < expiry and (sql_time(expiry / 1000) or "") <= out.now
        enabled = c["enable"] and (t.get("enable") in (None, 1, True) or (limit and used >= limit) or ended)
        spent = (limit and used >= limit) or ended  # the panel itself switched it off
        hold = -expiry // 1000 if expiry < 0 else 0
        paths, typed = link_paths(served, c["sub"]) if c["sub"] else ([], {})
        ss = next((as_json(i["settings"], {}) for i in inbounds if i["id"] in ids and i["protocol"] == "shadowsocks"), {})
        if str((ss or {}).get("method") or "").startswith("2022"):
            out.note("ss2022_password_changes", email)
        out.user(
            email, [group_of[ids]], uid=creds.get("vless") or creds.get("vmess"), vmess_id=creds.get("vmess"),
            trojan=creds.get("trojan") or creds.get("shadowsocks"), ss_password=creds.get("shadowsocks"),
            hysteria=creds.get(HYSTERIA),
            ss_method=(ss or {}).get("method"), flow=c["flow"], used=used, limit=limit,
            status="on_hold" if hold and enabled else "active" if enabled or spent else "disabled",
            expire=expiry / 1000 if expiry > 0 else None, hold_seconds=hold, reset=reset, last_reset=last_reset,
            admin_id=admin, note=c["note"], hwid_limit=c["hwid"] or None, old_paths=paths, typed_paths=typed,
            created_at=c["created"] / 1000 if c["created"] else None,
            online_at=sql_time(_int(t.get("last_online")) / 1000),
        )
        if c["ip"]:
            out.note("ip_limit_dropped", email)
    if vision:
        out.set_flow(vision)
    return {"users": len(clients), "suffixes": {}}
