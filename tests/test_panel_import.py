"""Importers for other panels: what lands in the PasarGuard database."""

import datetime as dt
import json
import sqlite3
import time
from pathlib import Path

import pytest

from app.services.detect_upload import identify_database, identify_folder
from app.services.panel_import import IMPORTERS, identify, live, marzneshin, rebecca
from app.services.panel_import.landing import VISION, Landing, sql_time
from app.services.panel_import.source_db import SourceDb, open_sqlite

HASH = "$2b$12$" + "a" * 53
NOW = time.time()

SCHEMA = """
CREATE TABLE admin_roles (id INTEGER PRIMARY KEY, name TEXT, is_owner INTEGER);
INSERT INTO admin_roles VALUES (1,'owner',1),(2,'administrator',0),(3,'operator',0);
CREATE TABLE admins (id INTEGER PRIMARY KEY, username TEXT, hashed_password TEXT, role_id INT, created_at TEXT,
  used_traffic INT, status TEXT);
CREATE TABLE core_configs (id INTEGER PRIMARY KEY, created_at TEXT, name TEXT, config TEXT, type TEXT,
  sort_order INT, exclude_inbound_tags TEXT, fallbacks_inbound_tags TEXT);
CREATE TABLE inbounds (id INTEGER PRIMARY KEY, tag TEXT UNIQUE);
CREATE TABLE hosts (id INTEGER PRIMARY KEY, remark TEXT, address TEXT, port INT, inbound_tag TEXT, sni TEXT, host TEXT,
  path TEXT, security TEXT, alpn TEXT, fingerprint TEXT, allowinsecure INT, is_disabled INT, random_user_agent INT,
  use_sni_as_host INT, priority INT, status TEXT, fragment_settings TEXT, noise_settings TEXT);
CREATE TABLE groups (id INTEGER PRIMARY KEY, name TEXT, is_disabled INT);
CREATE TABLE inbounds_groups_association (inbound_id INT, group_id INT);
CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, status TEXT, used_traffic INT, data_limit INT,
  data_limit_reset_strategy TEXT, expire TEXT, on_hold_expire_duration INT, on_hold_timeout TEXT, proxy_settings TEXT,
  last_status_change TEXT, created_at TEXT, note TEXT, admin_id INT, hwid_limit INT, online_at TEXT);
CREATE TABLE users_groups_association (user_id INT, groups_id INT);
CREATE TABLE user_usage_logs (id INTEGER PRIMARY KEY, user_id INT, used_traffic_at_reset INT, reset_at TEXT);
CREATE TABLE nodes (id INTEGER PRIMARY KEY, name TEXT, core_config_id INT);
CREATE TABLE jwt (id INTEGER PRIMARY KEY, secret_key TEXT);
INSERT INTO jwt VALUES (1,'secret');
"""


@pytest.fixture
def target(tmp_path):
    path = tmp_path / "target.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
    landing = Landing(path)
    yield landing
    landing.close()


def _source(path: Path, script: str) -> SourceDb:
    with sqlite3.connect(path) as db:
        db.executescript(script)
    return open_sqlite(path)


def _users(landing: Landing) -> dict[str, dict]:
    rows = {r["username"]: dict(r) for r in landing.db.execute("SELECT * FROM users")}
    for row in rows.values():
        row["proxy"] = json.loads(row["proxy_settings"])
        row["groups"] = {
            g for (g,) in landing.db.execute(
                "SELECT g.name FROM users_groups_association a JOIN groups g ON g.id=a.groups_id WHERE a.user_id=?",
                (row["id"],))
        }
    return rows


def _core(landing: Landing, n: int = 0) -> dict:
    return json.loads(landing.db.execute("SELECT config FROM core_configs ORDER BY id").fetchall()[n]["config"])


# ── 3x-ui ────────────────────────────────────────────────────────────

XUI_TABLES = """
CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password TEXT);
CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT);
CREATE TABLE inbounds (id INTEGER PRIMARY KEY, remark TEXT, enable INT, listen TEXT, port INT, protocol TEXT,
  settings TEXT, stream_settings TEXT, tag TEXT, sniffing TEXT);
CREATE TABLE client_traffics (id INTEGER PRIMARY KEY, inbound_id INT, enable INT, email TEXT, up INT, down INT,
  expiry_time INT, total INT, reset INT);
"""
UUID = "5bc8fbbc-bde5-4099-8164-d8399f767c45"
GB = 1024**3


def _xui(tmp_path: Path, clients: list[dict], stream: dict, *, protocol="vless", settings=None, extra="",
         enable=1, port=443) -> SourceDb:
    path = tmp_path / "x-ui.db"
    with sqlite3.connect(path) as db:
        db.executescript(XUI_TABLES + extra)
        db.execute("INSERT INTO users VALUES (1,'boss',?)", (HASH,))
        for k, v in (settings or {}).items():
            db.execute("INSERT INTO settings (key,value) VALUES (?,?)", (k, v))
        body = {"clients": clients, "decryption": "none"}
        db.execute("INSERT INTO inbounds VALUES (1,'Main',?,'',?,?,?,?,'in-1','{}')",
                   (enable, port, protocol, json.dumps(body), json.dumps(stream)))
    return open_sqlite(path)


def _client(email="a", **over) -> dict:
    return {"id": UUID, "email": email, "enable": True, "expiryTime": 0, "totalGB": 0, "subId": f"sub-{email}",
            "flow": "", "reset": 0, "limitIp": 0, **over}


def test_xui_keeps_tls_reality_and_flow(tmp_path, target):
    src = _xui(tmp_path, [_client(flow=VISION)], {
        "network": "tcp", "security": "reality", "tlsSettings": {"certificates": []},
        "externalProxy": [{"dest": "cdn.example", "port": 8443, "remark": "cdn", "forceTls": "same"}],
        "realitySettings": {"privateKey": "K", "dest": "x.com:443", "serverNames": ["x.com"], "shortIds": ["ab"],
                            "settings": {"publicKey": "P", "fingerprint": "firefox"}},
    })
    IMPORTERS["3x-ui"].convert(src, target, {"address": "1.2.3.4"})
    inbound = _core(target)["inbounds"][0]
    reality = inbound["streamSettings"]["realitySettings"]
    assert reality["privateKey"] == "K" and "settings" not in reality
    assert "externalProxy" not in inbound["streamSettings"] and "tlsSettings" not in inbound["streamSettings"]
    assert inbound["settings"] == {"clients": [], "decryption": "none", "flow": VISION}
    host = target.db.execute("SELECT * FROM hosts").fetchone()
    assert (host["address"], host["port"], host["fingerprint"]) == ("cdn.example", 8443, "firefox")
    user = _users(target)["a"]
    assert user["proxy"]["vless"] == {"id": UUID, "flow": VISION} and user["groups"] == {"Main"}


def test_xui_tls_certificates_stay_in_the_config(tmp_path, target):
    pair = {"certificateFile": "/root/cert/a.com/fullchain.pem", "keyFile": "/root/cert/a.com/privkey.pem"}
    src = _xui(tmp_path, [_client()], {
        "network": "ws", "security": "tls", "wsSettings": {"path": "/w"},
        "tlsSettings": {"serverName": "a.com", "certificates": [pair], "settings": {"allowInsecure": True}},
    })
    IMPORTERS["3x-ui"].convert(src, target, {})
    stream = _core(target)["inbounds"][0]["streamSettings"]
    assert stream["tlsSettings"]["certificates"] == [pair] and stream["wsSettings"] == {"path": "/w"}
    host = target.db.execute("SELECT * FROM hosts").fetchone()
    assert host["address"] == "{SERVER_IP}" and host["allowinsecure"] == 1


@pytest.mark.parametrize("client, traffic, status, check", [
    ({"enable": False}, None, "disabled", {}),
    ({"expiryTime": -30 * 86400000}, None, "on_hold", {"on_hold_expire_duration": 30 * 86400, "expire": None}),
    ({"expiryTime": int(NOW * 1000) - 5000}, None, "expired", {}),
    ({"totalGB": GB}, (0, GB, GB), "limited", {"data_limit": GB, "used_traffic": 2 * GB}),
    ({"totalGB": GB, "expiryTime": int((NOW + 86400) * 1000)}, None, "active", {"data_limit": GB}),
])
def test_xui_user_states(tmp_path, target, client, traffic, status, check):
    extra = "INSERT INTO client_traffics VALUES (1,1,{},'a',{},{},0,0,0);".format(*traffic) if traffic else ""
    IMPORTERS["3x-ui"].convert(_xui(tmp_path, [_client(**client)], {"network": "tcp"}, extra=extra), target, {})
    user = _users(target)["a"]
    assert user["status"] == status
    assert {k: user[k] for k in check} == check


def test_xui_auto_renew_becomes_a_monthly_quota(tmp_path, target):
    expiry = int((NOW + 10 * 86400) * 1000)
    src = _xui(tmp_path, [_client(reset=30, totalGB=GB, expiryTime=expiry)], {"network": "tcp"})
    IMPORTERS["3x-ui"].convert(src, target, {})
    user = _users(target)["a"]
    assert (user["data_limit_reset_strategy"], user["expire"]) == ("month", None)
    reset_at = target.db.execute("SELECT reset_at FROM user_usage_logs").fetchone()[0]
    assert reset_at == sql_time(expiry / 1000 - 30 * 86400)  # next reset on the old renewal day


def test_xui_client_tables_with_several_inbounds(tmp_path, target):
    extra = f"""
    CREATE TABLE clients (id INTEGER PRIMARY KEY, email TEXT, sub_id TEXT, uuid TEXT, password TEXT, flow TEXT,
      enable INT, expiry_time INT, total_gb INT, reset INT, limit_hwid INT);
    CREATE TABLE client_inbounds (client_id INT, inbound_id INT, flow_override TEXT);
    INSERT INTO clients VALUES (7,'multi','s1','{UUID}','tr0jan-password','',1,0,0,0,3);
    INSERT INTO inbounds VALUES (2,'Second',1,'',8443,'trojan','{{}}','{{"network":"tcp"}}','in-2','');
    INSERT INTO client_inbounds VALUES (7,1,''),(7,2,'');
    """
    IMPORTERS["3x-ui"].convert(_xui(tmp_path, [], {"network": "tcp"}, extra=extra), target, {})
    user = _users(target)["multi"]
    assert user["groups"] == {"Main + Second"} and user["hwid_limit"] == 3
    assert user["proxy"]["vless"]["id"] == UUID and user["proxy"]["trojan"]["password"] == "tr0jan-password"
    linked = target.db.execute("SELECT count(*) FROM inbounds_groups_association").fetchone()[0]
    assert linked == 2


def test_xui_disabled_inbound_opens_no_port_on_the_nodes(tmp_path, target):
    target.db.execute("INSERT INTO nodes VALUES (1,'n',99)")
    extra = "INSERT INTO inbounds VALUES (2,'Off',0,'',8443,'trojan','{}','{}','in-2','');"
    IMPORTERS["3x-ui"].convert(_xui(tmp_path, [_client()], {"network": "tcp"}, extra=extra), target, {})
    target.finish()
    assert [i["tag"] for i in _core(target, 0)["inbounds"]] == ["in-1"]
    assert [i["tag"] for i in _core(target, 1)["inbounds"]] == ["in-2"]
    assert target.db.execute("SELECT core_config_id FROM nodes").fetchone()[0] == 1


def test_xui_links_of_every_format(tmp_path, target):
    src = _xui(tmp_path, [_client()], {"network": "tcp"},
               settings={"subPath": "/x/", "subJsonEnable": "true", "subClashPath": "/cl/", "subPort": "2097"})
    module = IMPORTERS["3x-ui"]
    module.convert(src, target, {})
    entry = target.link_mapping()["mappings"]["a"]
    assert entry["old_subscription_url"] == "/x/sub-a"
    assert entry["typed_paths"] == {"/json/sub-a": "xray", "/cl/sub-a": "clash_meta"}
    assert module.listen(src, {})["port"] == 2097


def test_short_shadowsocks_password_is_extended_and_reported(tmp_path, target):
    src = _xui(tmp_path, [{**_client(), "password": "short"}], {"network": "tcp"}, protocol="shadowsocks")
    IMPORTERS["3x-ui"].convert(src, target, {})
    secret = _users(target)["a"]["proxy"]["shadowsocks"]["password"]
    assert secret.startswith("short") and len(secret) >= 22
    assert target.notes["ss_password_extended"] == 1


# ── S-UI ─────────────────────────────────────────────────────────────

def test_sui_inbounds_become_xray_inbounds(tmp_path, target):
    tls = json.dumps({"enabled": True, "server_name": "a.com", "certificate_path": "/c.pem", "key_path": "/k.pem"})
    options = json.dumps({"listen": "::", "listen_port": 443, "transport": {"type": "ws", "path": "/w"}})
    config = json.dumps({"vless": {"uuid": UUID, "flow": ""}, "trojan": {"password": "pw"}})
    src = _source(tmp_path / "s-ui.db", f"""
    CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT);
    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password TEXT);
    INSERT INTO users VALUES (1,'boss','{HASH}');
    CREATE TABLE tls (id INTEGER PRIMARY KEY, name TEXT, server TEXT, client TEXT);
    INSERT INTO tls VALUES (1,'t','{tls}','{{}}');
    CREATE TABLE inbounds (id INTEGER PRIMARY KEY, type TEXT, tag TEXT, enable INT, tls_id INT, addrs TEXT, options TEXT);
    INSERT INTO inbounds VALUES (1,'vless','v',1,1,'[{{"server":"h.com","server_port":8443}}]','{options}'),
      (2,'hysteria2','h',1,1,'[]','{{}}');
    CREATE TABLE clients (id INTEGER PRIMARY KEY, enable INT, name TEXT, config TEXT, inbounds TEXT, volume INT,
      expiry INT, down INT, up INT, delay_start INT, auto_reset INT, reset_days INT);
    INSERT INTO clients VALUES (1,1,'wait','{config}','[1]',100,0,0,0,1,0,30),
      (2,0,'full','{config}','[1,2]',100,0,60,60,0,1,7);
    """)
    assert identify(src) == "s-ui"
    IMPORTERS["s-ui"].convert(src, target, {})
    inbound, = _core(target)["inbounds"]
    assert inbound["streamSettings"]["wsSettings"]["path"] == "/w" and inbound["port"] == 443
    assert inbound["streamSettings"]["tlsSettings"]["certificates"] == [
        {"certificateFile": "/c.pem", "keyFile": "/k.pem"}]
    users = _users(target)
    assert users["wait"]["status"] == "on_hold" and users["wait"]["on_hold_expire_duration"] == 30 * 86400
    assert users["full"]["status"] == "limited" and users["full"]["data_limit_reset_strategy"] == "week"
    assert target.notes["unsupported_inbound"] == 1
    assert target.db.execute("SELECT address, port FROM hosts").fetchone()[:] == ("h.com", 8443)


# ── Marzneshin, Rebecca, Remnawave ───────────────────────────────────

def test_marzneshin_credentials():
    # Values printed by the panel itself (xxh128 of the key).
    assert marzneshin.credentials("abc") == ("06b05ab6-733a-6185-78af-5f94892f3950", "06b05ab6733a618578af5f94892f3950")
    assert marzneshin.credentials(UUID.replace("-", ""), "plain") == (UUID, UUID.replace("-", ""))


def test_rebecca_key_passwords_differ_per_protocol():
    assert rebecca.password("k", "trojan") != rebecca.password("k", "shadowsocks")
    assert len(rebecca.password("k", "trojan")) == 32


def test_marzneshin_without_config_file_rebuilds_inbounds(tmp_path, target):
    summary = json.dumps({"port": 443, "network": "tcp", "tls": "reality", "sni": ["x.com"], "sid": ["ab"], "flow": VISION})
    src = _source(tmp_path / "db.sqlite3", f"""
    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, key TEXT, enabled INT, activated INT, removed INT,
      expire_strategy TEXT, expire_date TEXT, usage_duration INT, data_limit INT, used_traffic INT,
      lifetime_used_traffic INT, data_limit_reset_strategy TEXT);
    INSERT INTO users VALUES (1,'u','abc',1,1,0,'NEVER',NULL,NULL,100,5,50,'month'),
      (2,'w','abd',1,1,0,'START_ON_FIRST_USE',NULL,3600,NULL,0,0,'no_reset'),
      (3,'gone','abe',1,1,1,'NEVER',NULL,NULL,NULL,0,0,'no_reset');
    CREATE TABLE services (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO services VALUES (1,'vip');
    CREATE TABLE inbounds (id INTEGER PRIMARY KEY, protocol TEXT, tag TEXT, config TEXT, node_id INT);
    INSERT INTO inbounds VALUES (1,'VLESS','r','{summary}',1);
    CREATE TABLE inbounds_services (inbound_id INT, service_id INT); INSERT INTO inbounds_services VALUES (1,1);
    CREATE TABLE users_services (user_id INT, service_id INT); INSERT INTO users_services VALUES (1,1),(2,1),(3,1);
    CREATE TABLE hosts (id INTEGER PRIMARY KEY, remark TEXT, address TEXT, port INT, inbound_id INT);
    INSERT INTO hosts VALUES (1,'h','h.com',NULL,1),(2,'lost','l.com',NULL,NULL);
    """)
    assert identify(src) == "marzneshin"
    result = IMPORTERS["marzneshin"].convert(src, target, {"xray": [], "env": {}})
    users = _users(target)
    assert result["users"] == 2 and set(users) == {"u", "w"}
    assert users["u"]["groups"] == {"vip"} and users["u"]["data_limit_reset_strategy"] == "month"
    assert (users["w"]["status"], users["w"]["on_hold_expire_duration"]) == ("on_hold", 3600)
    reality = _core(target)["inbounds"][0]["streamSettings"]["realitySettings"]
    assert len(reality["privateKey"]) == 43 and reality["shortIds"] == ["ab"]
    assert target.notes["inbound_rebuilt"] == target.notes["host_without_inbound"] == target.notes["removed_user"] == 1
    lifetime = target.db.execute("SELECT used_traffic_at_reset FROM user_usage_logs").fetchone()[0]
    assert lifetime == 45


def test_existing_admin_is_kept_and_new_one_is_not_owner(target):
    target.db.execute("INSERT INTO admins (id,username,role_id) VALUES (5,'Root',1)")
    again = Landing(target.path) if target.db.commit() is None else None
    assert again.admin("root", HASH, owner=True) == 5
    new = again.admin("second", HASH, owner=True)
    assert again.db.execute("SELECT role_id FROM admins WHERE id=?", (new,)).fetchone()[0] == 2
    assert again.admin("argon", "$argon2id$x", owner=True) is None
    again.close()


def test_names_that_differ_only_in_case_stay_unique(target):
    group = target.group("g", [])
    for name in ("Ali", "ali"):
        target.user(name, [group])
    assert set(_users(target)) == {"Ali", "ali_2"} and target.notes["renamed_user"] == 1


# ── detection ────────────────────────────────────────────────────────

def test_identify_dump_and_pick_the_file_with_users(tmp_path):
    (tmp_path / "old.sql").write_text(
        "-- MariaDB dump 10.19\nCREATE TABLE `services` (\n  `id` int NOT NULL,\n  PRIMARY KEY (`id`)\n) ENGINE=InnoDB;\n"
        "CREATE TABLE `inbounds_services` (\n  `a` int\n);\nCREATE TABLE `users_services` (\n  `a` int\n);\n"
        "CREATE TABLE `users` (\n  `id` int,\n  `key` varchar(64)\n);\nINSERT INTO `users` VALUES\n(1,'a'),\n(2,'b');\n" + "-" * 50)
    hit = identify_database(tmp_path / "old.sql")
    assert (hit["panel"], hit["engine"], hit["users"]) == ("marzneshin", "mariadb", 2)
    _xui(tmp_path, [_client()], {"network": "tcp"},
         extra="INSERT INTO client_traffics (email) VALUES ('a'),('b'),('c');").close()
    assert identify_folder(tmp_path)["panel"] == "3x-ui"
    assert identify_database(Path(__file__)) is None


def test_live_install_is_found_by_its_files(tmp_path, monkeypatch):
    monkeypatch.setitem(live.INSTALLS, "s-ui", live.Install(sqlite=(str(tmp_path / "s-ui.db"),)))
    assert not live.is_installed("s-ui")
    _source(tmp_path / "s-ui.db", "CREATE TABLE a (b INT);").close()
    assert live.live_sqlite("s-ui") == tmp_path / "s-ui.db"


def test_sql_time_accepts_what_the_panels_store():
    want = "2026-01-02 03:04:05.000000"
    utc = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)
    for value in (utc, utc.timestamp(), "2026-01-02T03:04:05Z", "2026-01-02 06:34:05+03:30", "2026-01-02 03:04:05 +0000 UTC"):
        assert sql_time(value) == want
    assert sql_time(0) is sql_time("") is sql_time("nonsense") is None


@pytest.mark.parametrize("panel", list(IMPORTERS))
def test_upload_slots_of_imported_panels(panel, monkeypatch):
    from app.panels import PANELS
    from app.services import upload_requirements as req

    engine = PANELS[panel].supported_source_dbs[0]
    monkeypatch.setattr(req, "is_installed", lambda _p: False)
    needed = req.get_upload_requirements(panel, engine)
    assert needed["upload_mode"] == "required"
    assert {"bundle_zip", "database"} <= {s["id"] for s in needed["slots"]}
    monkeypatch.setattr(req, "is_installed", lambda _p: True)
    assert req.get_upload_requirements(panel, engine)["upload_mode"] == "optional"


def test_analysis_trusts_the_tables_not_the_file_name(tmp_path):
    from app.services.backup_analyzer import analyze_upload_directory

    upload = tmp_path / "up"
    upload.mkdir()
    _xui(tmp_path, [_client()], {"network": "tcp"},
         extra="INSERT INTO client_traffics (email) VALUES ('a');").close()
    (tmp_path / "x-ui.db").rename(upload / "my-backup.db")
    found = analyze_upload_directory(upload)
    assert (found["panel_hint"], found["detected_source_db"], found["database"]["users"]) == ("3x-ui", "sqlite", 1)


def test_vision_flow_only_where_it_can_run():
    from app.services.panel_import.landing import set_vision_flow

    def inbound(security, network="tcp", **more):
        return {"protocol": "vless", "streamSettings": {"security": security, "network": network, **more}}

    http = {"tcpSettings": {"header": {"type": "http"}}}
    config = {"inbounds": [inbound("reality"), inbound("tls", "raw"), inbound("none"), inbound("tls", "ws"),
                           inbound("tls", **http)]}
    set_vision_flow(config)
    assert [i.get("settings", {}).get("flow") for i in config["inbounds"]] == [VISION, VISION, None, None, None]


# ── every client, every link ─────────────────────────────────────────

@pytest.fixture
def modern(tmp_path):
    """A PasarGuard that knows Hysteria 2."""
    path = tmp_path / "modern.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
    landing = Landing(path, features={"hysteria": True})
    yield landing
    landing.close()


HY_STREAM = {
    "network": "hysteria", "security": "tls", "hysteriaSettings": {"version": 1, "auth": "x"},
    "tlsSettings": {"certificates": [{"certificateFile": "/c.pem", "keyFile": "/k.pem"}]},
    "finalmask": {"udp": [{"type": "salamander", "settings": {"password": "obfs"}}]},
}


def test_xui_hysteria_keeps_password_and_obfuscation(tmp_path, modern):
    src = _xui(tmp_path, [_client(id=None, auth="old-auth")], HY_STREAM, protocol="hysteria2")
    IMPORTERS["3x-ui"].convert(src, modern, {})
    inbound, = _core(modern)["inbounds"]
    assert inbound["protocol"] == "hysteria" and inbound["settings"]["version"] == 2
    assert inbound["streamSettings"]["hysteriaSettings"]["version"] == 2
    assert inbound["streamSettings"]["finalmask"] == HY_STREAM["finalmask"]
    user = _users(modern)["a"]
    assert user["proxy"]["hysteria"] == {"auth": "old-auth"} and user["groups"] == {"Main"}


def test_hysteria_without_tls_is_left_out(tmp_path, modern):
    src = _xui(tmp_path, [_client(auth="p")], {"network": "hysteria"}, protocol="hysteria")
    IMPORTERS["3x-ui"].convert(src, modern, {})
    assert modern.notes["unsupported_inbound"] == 1 and modern.notes["user_without_inbound"] == 1
    assert _users(modern)["a"]["groups"] == {"x-ui (no inbound)"}
    assert not any(_core(modern)["inbounds"])


def test_xui_clients_without_a_supported_inbound_still_move(tmp_path, target):
    extra = f"""
    CREATE TABLE clients (id INTEGER PRIMARY KEY, email TEXT, sub_id TEXT, uuid TEXT, password TEXT, enable INT);
    CREATE TABLE client_inbounds (client_id INT, inbound_id INT);
    INSERT INTO clients VALUES (1,'free','s9','{UUID}','',1);
    """
    src = _xui(tmp_path, [_client(auth="p")], HY_STREAM, protocol="hysteria", extra=extra)
    result = IMPORTERS["3x-ui"].convert(src, target, {})
    assert result["users"] == 2 and set(_users(target)) == {"a", "free"}
    assert target.notes["user_without_inbound"] == 2
    assert target.link_mapping()["mappings"]["free"]["old_subscription_url"] == "/sub/s9"


def test_xui_shared_sub_id_opens_every_client(tmp_path, target):
    clients = [_client("a", subId="both"), _client("b", subId="both"), _client("c")]
    IMPORTERS["3x-ui"].convert(_xui(tmp_path, clients, {"network": "tcp"}), target, {})
    mappings = target.link_mapping(sub_path="mine")["mappings"]
    assert set(mappings) == {"a", "c"}
    urls = mappings["a"]["new_subscription_urls"]
    assert len(set(urls)) == 2 and mappings["a"]["new_subscription_url"] == urls[0]
    assert all(u.startswith("/mine/") for u in urls) and "new_subscription_urls" not in mappings["c"]


def test_xui_links_behind_a_web_server(tmp_path, target):
    src = _xui(tmp_path, [_client()], {"network": "tcp"}, settings={
        "subPort": "2096", "subURI": "https://sub.example.com/vip/", "subJsonURI": "https://sub.example.com:8443/j/"})
    module = IMPORTERS["3x-ui"]
    served = module.listen(src, {})
    assert (served["port"], served["https"], served["extra_ports"]) == (2096, False, [443, 8443])
    assert served["plain_ports"] == [2096]
    module.convert(src, target, {})
    entry = target.link_mapping()["mappings"]["a"]
    assert [entry["old_subscription_url"], *entry["old_paths"]] == ["/sub/sub-a", "/vip/sub-a"]
    assert entry["typed_paths"] == {"/j/sub-a": "xray"}


def test_sui_hysteria(tmp_path, modern):
    tls = json.dumps({"enabled": True, "server_name": "a.com", "certificate_path": "/c.pem", "key_path": "/k.pem"})
    good = json.dumps({"listen_port": 443, "obfs": {"type": "salamander", "password": "ob"}})
    config = json.dumps({"hysteria2": {"password": "hy-pw"}, "vless": {"uuid": UUID}})
    src = _source(tmp_path / "s-ui.db", f"""
    CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT);
    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password TEXT);
    CREATE TABLE tls (id INTEGER PRIMARY KEY, name TEXT, server TEXT, client TEXT);
    INSERT INTO tls VALUES (1,'t','{tls}','{{}}');
    CREATE TABLE inbounds (id INTEGER PRIMARY KEY, type TEXT, tag TEXT, tls_id INT, addrs TEXT, options TEXT);
    INSERT INTO inbounds VALUES (1,'hysteria2','h',1,'[]','{good}'),(2,'hysteria2','bare',0,'[]','{{"listen_port":444}}');
    CREATE TABLE clients (id INTEGER PRIMARY KEY, enable INT, name TEXT, config TEXT, inbounds TEXT, volume INT,
      expiry INT, down INT, up INT);
    INSERT INTO clients VALUES (1,1,'u','{config}','[1]',0,0,0,0);
    """)
    IMPORTERS["s-ui"].convert(src, modern, {})
    inbound, = _core(modern)["inbounds"]
    stream = inbound["streamSettings"]
    assert inbound["protocol"] == "hysteria" and stream["security"] == "tls" and stream["tlsSettings"]["alpn"] == ["h3"]
    assert stream["finalmask"]["udp"] == [{"type": "salamander", "settings": {"password": "ob"}}]
    assert _users(modern)["u"]["proxy"]["hysteria"] == {"auth": "hy-pw"} and modern.notes["unsupported_inbound"] == 1


def test_remnawave_links_below_the_prefix_of_the_page():
    from app.services.panel_import import remnawave

    served = remnawave.listen(None, {"SUB_PUBLIC_DOMAIN": "sub.example.com/vip/"})
    assert (served["path"], served["domain"]) == ("vip", "sub.example.com")


def test_rebecca_links_of_every_kind(tmp_path, target):
    src = _source(tmp_path / "rebecca.db", f"""
    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, credential_key TEXT, status TEXT, service_id INT,
      used_traffic INT, data_limit INT, expire INT, subadress TEXT, subscription_revision INT);
    INSERT INTO users VALUES (40,'ali','{UUID.replace("-", "")}','active',1,0,NULL,NULL,'custom-link',3);
    CREATE TABLE services (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO services VALUES (1,'vip');
    CREATE TABLE service_hosts (service_id INT, host_id INT);
    CREATE TABLE subscription_settings (id INTEGER PRIMARY KEY, subscription_path TEXT);
    INSERT INTO subscription_settings VALUES (1,'mysub');
    CREATE TABLE jwt (id INTEGER PRIMARY KEY, secret_key TEXT, subscription_secret_key TEXT);
    INSERT INTO jwt VALUES (1,'admin','links');
    """)
    result = IMPORTERS["rebecca"].convert(src, target, {})
    data = target.link_mapping(result["suffixes"], tokens=result["tokens"], passthrough=result["passthrough"])
    entry = data["mappings"]["ali"]
    paths = {entry["old_subscription_url"], *entry["old_paths"]}
    assert {f"/mysub/ali/{UUID}", f"/mysub/{UUID}", "/mysub/custom-link", "/mysub/ali/custom-link"} <= paths
    assert target.db.execute("SELECT id FROM users").fetchall()[0][0] == 40  # links of older versions carry it
    signed, = data["signed_ids"]
    assert (signed["prefix"], signed["secret"]) == ("mysub", "links")
    assert signed["users"] == {"40": [3, entry["new_subscription_url"]]}
    assert data["passthrough"] == [{"from": "mysub", "to": "sub"}]
    assert target.db.execute("SELECT secret_key FROM jwt").fetchone()[0] == "links"


def test_early_rebecca_keeps_the_protocols_of_each_user(tmp_path, target):
    core = json.dumps({"outbounds": [{"protocol": "freedom"}], "inbounds": [
        {"tag": "a", "port": 1, "protocol": "vless", "settings": {"clients": []}},
        {"tag": "b", "port": 2, "protocol": "vless", "settings": {"clients": []}},
        {"tag": "c", "port": 3, "protocol": "trojan", "settings": {"clients": []}}]})
    src = _source(tmp_path / "rebecca.db", f"""
    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, credential_key TEXT, status TEXT, service_id INT);
    INSERT INTO users VALUES (1,'all',NULL,'active',NULL),(2,'one',NULL,'active',NULL),(3,'new','{UUID}','active',NULL);
    CREATE TABLE services (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE service_hosts (service_id INT, host_id INT);
    CREATE TABLE xray_config (id INTEGER PRIMARY KEY, data TEXT); INSERT INTO xray_config VALUES (1,'{core}');
    CREATE TABLE proxies (id INTEGER PRIMARY KEY, user_id INT, type TEXT, settings TEXT);
    INSERT INTO proxies VALUES (1,1,'VLESS','{{}}'),(2,1,'Trojan','{{}}'),(3,2,'VLESS','{{}}');
    CREATE TABLE exclude_inbounds_association (proxy_id INT, inbound_tag TEXT);
    INSERT INTO exclude_inbounds_association VALUES (3,'b');
    """)
    IMPORTERS["rebecca"].convert(src, target, {})
    tags = {name: {r[0] for r in target.db.execute(
        "SELECT i.tag FROM users u JOIN users_groups_association ug ON ug.user_id=u.id "
        "JOIN inbounds_groups_association ig ON ig.group_id=ug.groups_id JOIN inbounds i ON i.id=ig.inbound_id "
        "WHERE u.username=?", (name,))} for name in ("all", "one", "new")}
    assert tags == {"all": {"a", "b", "c"}, "one": {"a"}, "new": {"a", "b", "c"}}


def test_xui_calendar_renewal_and_quota_cycles(tmp_path, target):
    import datetime as dt
    import time

    later = int(time.time() * 1000) + 5 * 86_400_000
    src = _xui(tmp_path, [
        _client("monthly", resetDay=31, expiryTime=later), _client("weekly", resetWeekday=1, expiryTime=later),
        _client("daily", trafficReset="daily", expiryTime=later), _client("hourly", trafficReset="hourly"),
        _client("inbound"), _client("never", trafficReset="never", expiryTime=later),
    ], {"network": "tcp"})
    IMPORTERS["3x-ui"].convert(src, target, {})
    users = _users(target)
    assert {n: u["data_limit_reset_strategy"] for n, u in users.items()} == {
        "monthly": "month", "weekly": "week", "daily": "day", "hourly": "no_reset", "inbound": "no_reset", "never": "no_reset"}
    assert {n for n, u in users.items() if u["expire"]} == {"daily", "never"}  # renewals never run out of time
    began = target.db.execute(
        "SELECT reset_at FROM user_usage_logs l JOIN users u ON u.id=l.user_id WHERE u.username='daily'").fetchone()[0]
    assert began[:19] == dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d 00:00:00")


def test_xui_inbound_reset_covers_its_clients():
    from app.services.panel_import import xui

    client = {"cycle": "never", "cycle_day": 0, "inbounds": [1]}
    assert xui._quota_cycle(client, [{"id": 2, "traffic_reset": "daily"}, {"id": 1, "traffic_reset": "monthly", "traffic_reset_day": 5}]) == ("monthly", 5)
    assert xui._quota_cycle(client, [{"id": 1, "traffic_reset": "monthly", "preserve_client_traffic": 1}]) == ("", 0)
