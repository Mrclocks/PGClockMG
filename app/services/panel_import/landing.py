"""Write a PasarGuard database (SQLite, current schema) from another panel's data."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from app.services.native_migration.legacy_settings import (
    DEFAULT_SS_METHOD, SS_METHODS, final_mask, inbound_masks,
)
from app.services.native_migration.schema_upgrade import settle_ss_methods

PROTOCOLS = ("vmess", "vless", "trojan", "shadowsocks")
HYSTERIA = "hysteria"  # version 2; newer PasarGuard versions have it
SS_MIN_PASSWORD = 22  # shorter ones make the panel answer 500 on /sub
VISION = "xtls-rprx-vision"
_FINGERPRINTS = {
    "chrome", "firefox", "safari", "ios", "android", "edge", "360", "qq", "random",
    "randomized", "randomizednoalpn", "unsafe",
}


def as_json(value: Any, default: Any = None) -> Any:
    """Decode a JSON column that may already be decoded, bytes, empty or broken."""
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def served_links(port: int, tls: bool, path: str, public: dict[str, str], typed: dict[str, str]) -> dict:
    """Every address old links may have, for a panel with its own subscription server.

    ``public``: client type ("" for the normal one) → the address the panel put in the
    links instead, usually of a web server in front of it.
    """
    scheme = {port: tls}
    paths, typed = [path], dict(typed)
    for client, url in public.items():
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        secure = parts.scheme == "https"
        try:
            at = parts.port or (443 if secure else 80)
        except ValueError:
            continue
        scheme[at] = scheme.get(at, False) or secure
        below = parts.path.strip("/")
        if client:
            typed.setdefault(below, client)
        elif below not in paths:
            paths.append(below)
    return {
        "port": port, "https": scheme[port], "path": path, "paths": paths,
        "typed": {p: c for p, c in typed.items() if p not in paths},
        "extra_ports": [p for p in scheme if p != port], "plain_ports": [p for p, s in scheme.items() if not s],
    }


def link_paths(served: dict, name: str) -> tuple[list[str], dict[str, str]]:
    """``old_paths`` and ``typed_paths`` of one user."""
    def join(folder: str) -> str:
        return f"/{folder}/{name}" if folder else f"/{name}"

    return [join(p) for p in served["paths"]], {join(p): c for p, c in served["typed"].items()}


def set_vision_flow(config: dict) -> None:
    """Offer XTLS Vision on every VLESS inbound that can carry it (raw TCP with TLS/REALITY)."""
    for inbound in config.get("inbounds") or []:
        stream = inbound.get("streamSettings") or {}
        if (
            inbound.get("protocol") == "vless"
            and stream.get("network", "tcp") in ("tcp", "raw")
            and stream.get("security") in ("tls", "reality")
            and (stream.get("tcpSettings") or stream.get("rawSettings") or {}).get("header", {}).get("type", "none") == "none"
        ):
            inbound.setdefault("settings", {}).setdefault("flow", VISION)


def sql_time(value: Any) -> str | None:
    """Unix seconds, ISO text or datetime → the text form SQLAlchemy stores (UTC)."""
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)):
        try:
            value = dt.datetime.fromtimestamp(value, dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = re.sub(r" [+-]\d{4} \w+$", "", value.strip()).replace("Z", "+00:00")
        text = re.sub(r"\.(\d{6})\d+", r".\1", text)
        try:
            value = dt.datetime.fromisoformat(text)
        except ValueError:
            return None
    if not isinstance(value, dt.datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def valid_uuid(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return None


def derived(seed: str, purpose: str) -> bytes:
    """Stable bytes for a credential the source does not have, so a re-run repeats them."""
    return hashlib.sha256(f"pgclock:{purpose}:{seed}".encode()).digest()


def subscription_token(user_id: int, secret: str) -> str:
    """The panel's own v3 subscription token."""
    def b64(raw: bytes) -> str:
        return base64.b64encode(raw, altchars=b"-_").decode().rstrip("=")

    data = b64(f"v3,{int(user_id)},{int(time.time()) + 1}".encode())
    return f"{data}.{b64(hmac.new(secret.encode(), data.encode(), hashlib.sha256).digest())}"


_LATIN = {
    **dict(zip("اآبپتثجحخدذرزژسشصضطظعغفقکكگلمنوهیيئة", (
        "a a b p t s j h kh d z r z zh s sh s z t z a gh f gh k k g l m n v h y y y h").split())), "چ": "ch",
    **dict(zip("абвгдеёжзийклмнопрстуфхцчшщыэюя", (
        "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh sch y e yu ya").split())),
}


def panel_username(name: str) -> str:
    """PasarGuard puts the name in a header of the subscription and answers with an error
    when that is not possible (Persian, Cyrillic, emoji). Such names are written in Latin."""
    if name.isascii():
        return name
    out = "".join(_LATIN.get(c, _LATIN.get(c.lower(), c)) for c in unicodedata.normalize("NFKC", name))
    out = "".join(str(unicodedata.digit(c, "")) or c for c in out)
    out = unicodedata.normalize("NFKD", out).encode("ascii", "ignore").decode()
    out = re.sub(r"[^A-Za-z0-9@.-]+", "_", out)
    out = re.sub(r"([-_@.])[-_@.]+", r"\1", out).strip("-_@.")
    return out if len(out) >= 3 else f"user_{out}".rstrip("_")


class Landing:
    """One open target database plus everything worth telling the operator."""

    def __init__(
        self, path: Path, *, merge: bool = False, server_ip: str = "", features: dict | None = None,
    ):
        """``merge`` keeps the users and inbounds that are already in the database.

        ``features`` is what the installed panel version supports (panel_upgrade.py).
        """
        self.server_ip = server_ip or "{SERVER_IP}"
        self.features = features or {}
        self.path = Path(path)
        self.db = sqlite3.connect(str(self.path))
        self.db.row_factory = sqlite3.Row
        self.now = sql_time(time.time())
        self._columns: dict[str, set[str]] = {}
        self._names: dict[str, set[str]] = {"users": set(), "admins": set(), "groups": set(), "cores": set()}
        self._masks: dict[str, dict] = {}
        self.tags: dict[str, int] = {}
        self.protocols = (*PROTOCOLS, HYSTERIA) if self.features.get("hysteria") else PROTOCOLS
        self.links: list[dict] = []
        self.notes: Counter[str] = Counter()
        self.samples: dict[str, list[str]] = {}
        # A new panel comes with a sample core; its inbounds would sit next to ours.
        self.merge = merge
        if merge:
            self.tags = {r["tag"]: r["id"] for r in self.db.execute("SELECT id, tag FROM inbounds")}
            self._names["users"] = {r[0].casefold() for r in self.db.execute("SELECT username FROM users")}
            self._names["groups"] = {r[0].casefold() for r in self.db.execute("SELECT name FROM groups")}
        else:
            for table in ("inbounds_groups_association", "hosts", "inbounds", "core_configs"):
                self.db.execute(f"DELETE FROM {table}")
        self._kept_admins = {
            r["username"].casefold(): r["id"] for r in self.db.execute("SELECT id, username FROM admins")
        }
        self._names["admins"].update(self._kept_admins)

    def finish(self) -> None:
        """Existing nodes run the first imported core that has work to do."""
        if self.merge:
            self.db.commit()
            return
        for row in self.db.execute("SELECT id, config FROM core_configs ORDER BY id").fetchall():
            if json.loads(row["config"])["inbounds"]:
                self.db.execute("UPDATE nodes SET core_config_id=?", (row["id"],))
                break
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def note(self, code: str, item: Any = "") -> None:
        """Count something that could not be carried over one-to-one, with examples."""
        self.notes[code] += 1
        kept = self.samples.setdefault(code, [])
        if item and len(kept) < 5:
            kept.append(str(item)[:80])

    def columns(self, table: str) -> set[str]:
        if table not in self._columns:
            self._columns[table] = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
        return self._columns[table]

    def insert(self, table: str, **values: Any) -> int:
        """Insert the columns this panel version has; JSON is encoded here."""
        known = self.columns(table)
        row = {
            k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            for k, v in values.items() if k in known
        }
        cur = self.db.execute(
            f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
            list(row.values()),
        )
        return int(cur.lastrowid)

    def unique(self, kind: str, name: Any, limit: int, fallback: str) -> str:
        """A name that is unique without regard to case, the way MySQL compares it."""
        base = re.sub(r"[\x00-\x1f]", "", str(name or "")).strip()
        base = base.replace("/", "-")[:limit] or fallback  # names are part of API paths
        name, n, used = base, 1, self._names[kind]
        while name.casefold() in used:
            n += 1
            tail = f"_{n}"
            name = base[: limit - len(tail)] + tail
        used.add(name.casefold())
        return name

    def by_uuid(self) -> dict[str, dict]:
        """Users already here, by VLESS id."""
        found = {}
        for row in self.db.execute("SELECT id, username, proxy_settings FROM users"):
            uid = ((as_json(row["proxy_settings"], {}) or {}).get("vless") or {}).get("id")
            if uid:
                found[str(uid)] = {"id": row["id"], "username": row["username"]}
        return found

    # ── configuration ────────────────────────────────────────────────

    def core(self, name: str, config: dict) -> tuple[int, dict[str, str]]:
        """Store an xray config. Returns its id and old tag → stored tag."""
        renamed: dict[str, str] = {}
        inbounds = [x for x in config.get("inbounds") or [] if isinstance(x, dict) and not _is_api(x)]
        # The node adds its own API and statistics.
        config = {k: v for k, v in config.items() if k not in ("api", "stats", "policy")}
        # Neither Xray nor the panel accepts Hysteria without TLS, and one bad inbound stops the core.
        for bad in [x for x in inbounds if x.get("protocol") == HYSTERIA
                    and (x.get("streamSettings") or {}).get("security") != "tls"]:
            inbounds.remove(bad)
            self.note("unsupported_inbound", f"{bad.get('tag')} (hysteria without TLS)")
        config["inbounds"] = inbounds
        routing = config.get("routing")
        if isinstance(routing, dict):
            config["routing"] = {**routing, "rules": [
                r for r in routing.get("rules") or []
                if isinstance(r, dict) and str(r.get("outboundTag")).lower() not in ("api", "api_outbound")
            ]}
        config.setdefault("outbounds", [{"protocol": "freedom", "tag": "DIRECT"}])
        for n, inbound in enumerate(inbounds, 1):
            old = str(inbound.get("tag") or f"{inbound.get('protocol', 'inbound')}-{inbound.get('port', n)}")
            tag, k = old.replace(",", "-").replace("<=>", "-")[:250], 1
            while tag in self.tags or tag in renamed.values():
                k += 1
                tag = f"{old[:245]}_{k}"
            renamed[old], inbound["tag"] = tag, tag
            reality = (inbound.get("streamSettings") or {}).get("realitySettings")
            if isinstance(reality, dict) and not reality.get("privateKey"):
                reality["privateKey"] = _x25519_private_key()
            settings = inbound.get("settings")
            if not isinstance(settings, dict):
                settings = inbound["settings"] = {}
            if inbound.get("protocol") in self.protocols:
                settings["clients"] = []
                if inbound["protocol"] == "vless" and settings.get("decryption", "none") == "none":
                    settings["decryption"] = "none"
                    settings.pop("encryption", None)
        if any(old != new for old, new in renamed.items()):
            for rule in (config.get("routing") or {}).get("rules") or []:
                if isinstance(rule, dict) and isinstance(rule.get("inboundTag"), list):
                    rule["inboundTag"] = [renamed.get(t, t) for t in rule["inboundTag"]]
        core_id = self.insert(
            "core_configs", created_at=self.now, config=config, type="xray", sort_order=0,
            name=self.unique("cores", name, 256, "imported"),
            exclude_inbound_tags="", fallbacks_inbound_tags="",
        )
        self._masks.update(inbound_masks([config]))
        for inbound in inbounds:
            if inbound.get("protocol") in self.protocols:
                self.tags[inbound["tag"]] = self.insert("inbounds", tag=inbound["tag"])
        return core_id, renamed

    def set_flow(self, tags: Iterable[str], flow: str = VISION) -> None:
        """The panel keeps the vless flow per inbound, not per user."""
        wanted = set(tags)
        for row in self.db.execute("SELECT id, config FROM core_configs").fetchall():
            config = json.loads(row["config"])
            hits = [x for x in config["inbounds"] if x["tag"] in wanted and x["protocol"] == "vless"]
            for inbound in hits:
                inbound["settings"]["flow"] = flow
            if hits:
                self.db.execute(
                    "UPDATE core_configs SET config=? WHERE id=?",
                    (json.dumps(config, ensure_ascii=False), row["id"]),
                )

    def settle_ss_methods(self) -> None:
        """For panels where each user had a Shadowsocks method, when PasarGuard has one per inbound."""
        if self.features.get("ss_method_on_inbound"):
            for name in settle_ss_methods(self.db):
                self.note("ss_method_changed", name)

    def host(self, tag: str, remark: Any, address: Any, port: Any = None, **extra: Any) -> int | None:
        if tag not in self.tags:
            return None
        # PasarGuard itself would write 127.0.0.1 for the placeholder.
        addresses = (",".join(_split(address)) or "{SERVER_IP}").replace("{SERVER_IP}", self.server_ip)[:256]
        noise, mask = extra.get("noise_settings"), None
        if "noise_settings" not in self.columns("hosts"):
            mask, lost = final_mask(extra.get("fragment_settings"), noise, inbound=self._masks.get(tag))
            if lost:
                self.note("host_mask_dropped", remark or tag)
        security = str(extra.get("security") or "inbound_default").lower()
        fingerprint = str(extra.get("fingerprint") or "none").lower()
        alpn = ",".join(a for a in _split(extra.get("alpn")) if a in ("h2", "h3", "http/1.1"))
        row = {
            "remark": str(remark or tag)[:256], "address": addresses,
            "port": _port(port), "inbound_tag": tag,
            "sni": ",".join(_split(extra.get("sni")))[:1000],
            "host": ",".join(_split(extra.get("host")))[:1000],
            "path": str(extra["path"])[:256] if extra.get("path") else None,
            "security": security if security in ("tls", "none") else "inbound_default",
            "alpn": alpn if len(alpn) <= 14 else "h2,http/1.1",
            "fingerprint": fingerprint if fingerprint in _FINGERPRINTS else "none",
            "allowinsecure": 1 if extra.get("allowinsecure") else None,
            "is_disabled": int(bool(extra.get("is_disabled"))),
            "random_user_agent": int(bool(extra.get("random_user_agent"))),
            "use_sni_as_host": int(bool(extra.get("use_sni_as_host"))),
            "priority": self.db.execute("SELECT count(*)+1 FROM hosts").fetchone()[0],
            "status": "", "fragment_settings": extra.get("fragment_settings"),
            "noise_settings": noise, "final_mask_settings": mask,
            "pinned_peer_cert_sha256": extra.get("pinned_peer_cert_sha256") or None,
        }
        return self.insert("hosts", **row)

    def group(self, name: Any, tags: Iterable[str], *, disabled: bool = False) -> int:
        if self.merge:  # a second run uses the group of the first
            row = self.db.execute("SELECT id FROM groups WHERE name=?", (str(name),)).fetchone()
            if row:
                return int(row["id"])
        gid = self.insert(
            "groups", name=self.unique("groups", name, 64, "group"), is_disabled=int(disabled),
        )
        for tag in sorted({t for t in tags if t in self.tags}):
            self.insert("inbounds_groups_association", inbound_id=self.tags[tag], group_id=gid)
        return gid

    # ── people ───────────────────────────────────────────────────────

    def admin(self, username: Any, hashed_password: Any, *, owner: bool = False, **extra: Any) -> int | None:
        """Only bcrypt hashes work here; anything else cannot log in and is skipped.

        An admin of the same name in the installed panel is kept as it is.
        """
        kept = self._kept_admins.get(str(username or "").strip().casefold())
        if kept:
            self.note("admin_kept", username)
            return kept
        if not re.match(r"^\$2[abxy]\$\d\d\$.{53}$", str(hashed_password or "")):
            self.note("admin_password_unusable", username)
            return None
        roles = {bool(r["is_owner"]): r["id"] for r in self.db.execute(
            "SELECT id, is_owner FROM admin_roles ORDER BY id DESC")}
        has_owner = self.db.execute(
            "SELECT 1 FROM admins a JOIN admin_roles r ON r.id=a.role_id WHERE r.is_owner"
        ).fetchone()
        operator = self.db.execute("SELECT id FROM admin_roles WHERE name='operator'").fetchone()
        second = self.db.execute("SELECT id FROM admin_roles WHERE name='administrator'").fetchone()
        if owner:
            role = roles.get(True, 1) if not has_owner else (second["id"] if second else roles.get(False, 1))
        else:
            role = operator["id"] if operator else roles.get(False, 1)
        return self.insert(
            "admins", username=self.unique("admins", username, 34, "admin"),
            hashed_password=str(hashed_password), role_id=role,
            **{"created_at": self.now, "used_traffic": 0, "status": "active", **extra},
        )

    def user(
        self, username: Any, groups: Iterable[int], *, uid: Any = None, trojan: Any = None,
        ss_password: Any = None, ss_method: Any = None, hysteria: Any = None, vmess_id: Any = None, flow: str = "",
        status: str = "active", used: Any = 0, limit: Any = None, reset: str = "no_reset",
        expire: Any = None, hold_seconds: Any = None, lifetime: Any = None, last_reset: Any = None,
        old_paths: Iterable[str] = (), typed_paths: dict[str, str] | None = None, **extra: Any,
    ) -> int:
        """Create a user. ``old_paths`` are the subscription paths it had before and
        ``typed_paths`` those that always answered in one client's format."""
        asked = str(username or "").strip()
        name = self.unique("users", panel_username(asked), 128, "user")
        if asked and name != asked:
            self.note("renamed_user", f"{asked} → {name}")
            extra["note"] = " – ".join(x for x in (asked, str(extra.get("note") or "")) if x)
        vless = valid_uuid(uid) or str(uuid.UUID(bytes=derived(name, "uuid")[:16], version=4))
        password = str(trojan or "") or derived(name, "trojan").hex()[:32]
        ss = str(ss_password or "") or password
        if len(ss) < SS_MIN_PASSWORD:
            if ss_password:
                self.note("ss_password_extended", name)
            ss = (ss + derived(ss, "ss").hex())[:32]
        method = str(ss_method or "").lower()
        proxy = {
            "vmess": {"id": valid_uuid(vmess_id) or vless},
            "vless": {"id": vless, "flow": flow if flow == VISION else ""},
            "trojan": {"password": password[:128]},
            "shadowsocks": {
                "password": ss[:128],
                "method": method if method in SS_METHODS else DEFAULT_SS_METHOD,
            },
        }
        if self.features.get("hysteria"):
            proxy["hysteria"] = {"auth": str(hysteria or "") or derived(vless, "hysteria").hex()[:32]}
        if self.features.get("mtproto"):
            proxy["mtproto"] = {"secret": derived(vless, "mtproto").hex()[:32]}
        used, limit = max(0, _int(used)), max(0, _int(limit)) or None
        expire_at = sql_time(expire)
        hold = _int(hold_seconds)
        if status == "on_hold" and hold <= 0:
            status = "active"
        if status == "active":
            if limit and used >= limit:
                status = "limited"
            elif expire_at and expire_at <= self.now:
                status = "expired"
        user_id = self.insert("users", **{
            "username": name, "status": status, "used_traffic": used, "data_limit": limit,
            "data_limit_reset_strategy": reset if reset in ("day", "week", "month", "year") else "no_reset",
            "expire": None if status == "on_hold" else expire_at,
            "on_hold_expire_duration": hold if status == "on_hold" else None,
            "proxy_settings": proxy, "last_status_change": self.now,
            **extra,
            "created_at": sql_time(extra.get("created_at")) or self.now,
            "note": str(extra["note"])[:500] if extra.get("note") else None,
        })
        for gid in dict.fromkeys(groups):
            self.insert("users_groups_association", user_id=user_id, groups_id=gid)
        # The panel counts the next periodic reset from the newest of these rows.
        if _int(lifetime) > used or (last_reset and reset != "no_reset"):
            self.insert(
                "user_usage_logs", user_id=user_id, used_traffic_at_reset=max(0, _int(lifetime) - used),
                reset_at=sql_time(last_reset) or self.now,
            )
        paths = [p for p in dict.fromkeys(old_paths) if p]
        if paths:
            self.links.append({"id": user_id, "username": name, "paths": paths, "typed": typed_paths or {}})
        return user_id

    # ── result ───────────────────────────────────────────────────────

    def counts(self) -> dict[str, int]:
        return {
            t: self.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in ("users", "admins", "groups", "inbounds", "hosts", "core_configs", "nodes")
        }

    def link_mapping(
        self, client_suffixes: dict[str, str] | None = None, query_formats: dict[str, dict] | None = None,
        *, sub_path: str = "sub", tokens: dict | None = None, passthrough: Iterable[str] = (),
    ) -> dict:
        """Old subscription path → new one, in the form pg-redirect reads.

        ``sub_path`` is where the installed panel serves subscriptions. ``tokens`` are links
        only the old panel's key can check (see SignedIds in pg_redirect), and below the
        ``passthrough`` paths are links PasarGuard understands itself.
        """
        secret = self.db.execute("SELECT secret_key FROM jwt LIMIT 1").fetchone()[0]

        def new(user_id: int) -> str:
            return f"/{sub_path}/{subscription_token(user_id, secret)}"

        mappings: dict[str, dict] = {}
        by_path: dict[str, dict] = {}
        for link in self.links:
            shared = by_path.get(link["paths"][0])
            if shared:  # one old link for several users
                shared.setdefault("new_subscription_urls", [shared["new_subscription_url"]]).append(new(link["id"]))
                continue
            mappings[link["username"]] = by_path[link["paths"][0]] = {
                "user_id": link["id"],
                "old_subscription_url": link["paths"][0],
                "old_paths": link["paths"][1:],
                "typed_paths": link["typed"],
                "new_subscription_url": new(link["id"]),
            }
        out = {"client_suffixes": client_suffixes or {}, "query_formats": query_formats or {}, "mappings": mappings}
        if tokens and tokens.get("users"):
            out["signed_ids"] = [{
                "prefix": tokens["prefix"], "secret": tokens["secret"],
                "users": {str(old): [revision, new(user_id)] for old, (revision, user_id) in tokens["users"].items()},
            }]
        if passthrough:
            out["passthrough"] = [{"from": p, "to": sub_path} for p in dict.fromkeys(passthrough) if p]
        return out


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _is_api(inbound: dict) -> bool:
    return str(inbound.get("tag") or "").lower() in ("api", "api_inbound") and inbound.get("protocol") not in (*PROTOCOLS, HYSTERIA)


def _x25519_private_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


def _port(value: Any) -> int | None:
    port = _int(value)
    return port if 1 <= port <= 65535 else None


def _split(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        text = str(value or "")
        items = as_json(text, None) if text.startswith("[") else None
        items = items if isinstance(items, list) else text.split(",")
    return [s for s in (str(i).strip() for i in items) if s and s.lower() != "none"]
