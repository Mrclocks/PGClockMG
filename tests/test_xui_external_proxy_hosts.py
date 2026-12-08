"""3x-ui External Proxy entries → one PasarGuard host each (same address/port/TLS)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.services.migrators.xui import (
    seed_hosts_from_xui_inbounds,
    xui_external_proxies,
)

PG_SCHEMA = """
CREATE TABLE inbounds (id INTEGER PRIMARY KEY, tag TEXT);
CREATE TABLE hosts (
    id INTEGER PRIMARY KEY,
    remark VARCHAR(256) NOT NULL,
    address VARCHAR(256) NOT NULL,
    port INTEGER,
    inbound_tag VARCHAR(256),
    sni VARCHAR(1000),
    host VARCHAR(1000),
    security VARCHAR(15) DEFAULT 'inbound_default' NOT NULL,
    alpn VARCHAR(14) DEFAULT '',
    fingerprint VARCHAR(16) DEFAULT 'none' NOT NULL,
    is_disabled BOOLEAN,
    path VARCHAR(256),
    random_user_agent BOOLEAN DEFAULT '0' NOT NULL,
    use_sni_as_host BOOLEAN DEFAULT '0' NOT NULL,
    priority INTEGER NOT NULL,
    status VARCHAR(60) DEFAULT ''
);
"""


def _dbs(tmp: Path, inbounds: list[tuple[int, str, int, dict]]) -> tuple[Path, Path]:
    xui = tmp / "x-ui.db"
    conn = sqlite3.connect(xui)
    conn.execute(
        "CREATE TABLE inbounds (id INTEGER PRIMARY KEY, remark TEXT, port INTEGER, "
        "protocol TEXT, tag TEXT, stream_settings TEXT)"
    )
    for iid, tag, port, stream in inbounds:
        conn.execute(
            "INSERT INTO inbounds VALUES (?, ?, ?, 'vless', ?, ?)",
            (iid, f"R{iid}", port, tag, json.dumps(stream)),
        )
    conn.commit()
    conn.close()

    pg = tmp / "pg.db"
    conn = sqlite3.connect(pg)
    conn.executescript(PG_SCHEMA)
    for iid, tag, _p, _s in inbounds:
        conn.execute("INSERT INTO inbounds VALUES (?, ?)", (iid, tag))
    conn.commit()
    conn.close()
    return xui, pg


def _hosts(pg: Path) -> list[dict]:
    conn = sqlite3.connect(pg)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM hosts ORDER BY priority")]
    finally:
        conn.close()


WS_TLS = {
    "network": "ws", "security": "tls",
    "wsSettings": {"path": "/ws", "headers": {"Host": "cdn.example.com"}},
    "tlsSettings": {"serverName": "cdn.example.com", "alpn": ["h2", "http/1.1"]},
}


def test_external_proxy_parsing_skips_bad_entries():
    eps = xui_external_proxies({"externalProxy": [
        {"forceTls": "same", "dest": "a.example.com", "port": 443, "remark": "CDN"},
        {"dest": "", "port": 443},
        "junk",
        {"dest": "b.example.com", "port": "bad"},
        {"dest": "c.example.com", "port": 70000},
    ]})
    assert [e["dest"] for e in eps] == ["a.example.com", "b.example.com", "c.example.com"]
    assert eps[1]["port"] is None and eps[2]["port"] is None
    assert xui_external_proxies({}) == [] and xui_external_proxies(None) == []


def test_one_host_per_external_proxy(tmp_path):
    stream = dict(WS_TLS, externalProxy=[
        {"forceTls": "same", "dest": "cdn1.example.com", "port": 443, "remark": "CF"},
        {"forceTls": "none", "dest": "plain.example.com", "port": 80, "remark": ""},
        {"forceTls": "tls", "dest": "cdn2.example.com", "port": 0, "remark": "B"},
    ])
    xui, pg = _dbs(tmp_path, [
        (1, "in-1", 2053, stream),
        (2, "in-2", 8443, WS_TLS),  # no external proxy → server address as before
    ])
    info = seed_hosts_from_xui_inbounds(pg, xui, share_address="srv.example.com")
    assert info["seeded"] == 4 and info["from_external_proxy"] == 3

    hosts = _hosts(pg)
    h1, h2, h3, h4 = hosts
    assert (h1["address"], h1["port"], h1["remark"]) == ("cdn1.example.com", 443, "R1 CF")
    assert h1["security"] == "tls" and h1["sni"] == "cdn.example.com" and h1["path"] == "/ws"
    # forceTls none → plain host, no TLS leftovers
    assert (h2["address"], h2["port"], h2["remark"]) == ("plain.example.com", 80, "R1")
    assert h2["security"] == "none" and h2["sni"] is None and h2["alpn"] == ""
    # port 0 → inbound port; forceTls tls
    assert (h3["address"], h3["port"], h3["security"]) == ("cdn2.example.com", 2053, "tls")
    # Inbound without external proxy unchanged
    assert (h4["address"], h4["port"], h4["inbound_tag"]) == ("srv.example.com", 8443, "in-2")


def test_without_external_proxy_behaviour_unchanged(tmp_path):
    xui, pg = _dbs(tmp_path, [(1, "in-1", 2053, WS_TLS)])
    info = seed_hosts_from_xui_inbounds(pg, xui, share_address="srv.example.com")
    assert info["seeded"] == 1 and info["from_external_proxy"] == 0
    (h,) = _hosts(pg)
    assert h["address"] == "srv.example.com" and h["port"] == 2053 and h["remark"] == "R1"


def test_existing_hosts_never_touched(tmp_path):
    stream = dict(WS_TLS, externalProxy=[{"dest": "cdn1.example.com", "port": 443}])
    xui, pg = _dbs(tmp_path, [(1, "in-1", 2053, stream)])
    conn = sqlite3.connect(pg)
    conn.execute(
        "INSERT INTO hosts (remark, address, port, inbound_tag, priority) "
        "VALUES ('keep', 'mine.example.com', 1, 'in-1', 1)"
    )
    conn.commit()
    conn.close()
    info = seed_hosts_from_xui_inbounds(pg, xui, share_address="srv.example.com")
    assert info["seeded"] == 0 and info["reason"] == "already-present"
    assert [h["address"] for h in _hosts(pg)] == ["mine.example.com"]
