"""Load and validate pg-redirect server configuration."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SslConfig:
    enabled: bool = False
    cert: str = ""
    key: str = ""
    names: list[str] = field(default_factory=list)


@dataclass
class Listener:
    """One port. Without certificates it speaks plain HTTP."""

    port: int
    certs: list[SslConfig] = field(default_factory=list)


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 2096
    extra_ports: list[int] | None = None
    redirect_base: str = ""
    panel: str = ""
    pasarguard_env: str = "/opt/pasarguard/.env"
    ssl: SslConfig | None = None
    listeners: list[Listener] = field(default_factory=list)

    @property
    def redirect_domain(self) -> str:
        """Alias used by older PasarGuard-style configs."""
        return self.redirect_base

    def all_ports(self) -> list[int]:
        return list(dict.fromkeys([int(self.port), *(self.extra_ports or [])]))

    def all_listeners(self) -> list[Listener]:
        """Configs of older versions have one certificate for every port."""
        if self.listeners:
            return self.listeners
        certs = [self.ssl] if self.ssl and self.ssl.enabled else []
        return [Listener(p, certs) for p in self.all_ports()]


def valid_port(value: object) -> int | None:
    try:
        port = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _ports(raw: object, *, but: int) -> list[int]:
    found = (valid_port(p) for p in raw) if isinstance(raw, (list, tuple)) else ()
    return [p for p in dict.fromkeys(found) if p and p != but]


def _certificate(raw: object) -> SslConfig | None:
    if not isinstance(raw, dict):
        return None
    cert, key = str(raw.get("cert") or "").strip(), str(raw.get("key") or "").strip()
    if not cert or not key:
        return None
    return SslConfig(True, cert, key, [str(n).lower() for n in raw.get("names") or []])


def _listeners(raw: object) -> list[Listener]:
    found: dict[int, Listener] = {}
    for item in raw if isinstance(raw, list) else ():
        port = valid_port(item.get("port")) if isinstance(item, dict) else None
        if not port:
            continue
        certs = [c for c in map(_certificate, item.get("certs") or []) if c]
        if item.get("certs") and not certs:
            raise ValueError(f"port {port} has no usable certificate")
        found[port] = Listener(port, certs)
    return list(found.values())


def load_config(path: str | Path) -> ServerConfig:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("config root must be an object")
    port = valid_port(data.get("port") or 2096)
    if not port:
        raise ValueError(f"invalid port: {data.get('port')}")
    base = (data.get("redirect_base") or data.get("redirect_domain") or "").strip().rstrip("/")
    ssl_raw = data.get("ssl") if isinstance(data.get("ssl"), dict) else {}
    ssl = _certificate(ssl_raw) if ssl_raw.get("enabled") else None
    return ServerConfig(
        host=(data.get("host") or "0.0.0.0").strip() or "0.0.0.0",
        port=port,
        extra_ports=_ports(data.get("extra_ports"), but=port) or None,
        redirect_base=base,
        panel=str(data.get("panel") or ""),
        pasarguard_env=(data.get("pasarguard_env") or "").strip() or "/opt/pasarguard/.env",
        ssl=ssl or SslConfig(),
        listeners=_listeners(data.get("listeners")),
    )


def build_config_dict(
    *,
    listen_port: int,
    redirect_base: str,
    panel: str = "x-ui",
    ssl_cert_pem: str = "",
    ssl_key_pem: str = "",
    host: str = "0.0.0.0",
    pasarguard_env: str = "/opt/pasarguard/.env",
    extra_ports: list[int] | None = None,
) -> dict:
    ssl_enabled = bool(ssl_cert_pem and ssl_key_pem)
    base = (redirect_base or "").rstrip("/")
    return {
        "host": host,
        "port": int(listen_port),
        "extra_ports": _ports(extra_ports, but=int(listen_port)),
        "redirect_base": base,
        "redirect_domain": base,
        "pasarguard_env": pasarguard_env or "/opt/pasarguard/.env",
        "panel": panel,
        "ssl": {
            "enabled": ssl_enabled,
            "cert": ssl_cert_pem if ssl_enabled else "",
            "key": ssl_key_pem if ssl_enabled else "",
        },
    }
