"""Hiddify import: users of a JSON export join the installed panel."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from app.services.backup_analyzer import analyze_upload_directory
from app.services.panel_import import hiddify, identify
from app.services.panel_import.landing import Landing
from app.services.panel_import.source_db import open_json, open_sqlite
from tests.test_panel_import import SCHEMA, _users

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from pg_redirect.mapping import load_path_index  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "hiddify_sample_backup.json"
UUIDS = [f"5bc8fbbc-bde5-4099-8164-d8399f767c4{n}" for n in range(6)]


@pytest.fixture
def panel_db(tmp_path):
    """A PasarGuard that already has an inbound and a user."""
    path = tmp_path / "pg.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("INSERT INTO inbounds VALUES (1,'main')")
        db.execute("INSERT INTO core_configs (id,name,config) VALUES (1,'core','{\"inbounds\":[]}')")
        db.execute("INSERT INTO users (id,username,proxy_settings) VALUES (1,'Ali','{}')")
    return path


def _export(tmp_path, users, **configs) -> Path:
    cfg = {"proxy_path_client": "AbC", "proxy_path": "Xyz", **configs}
    path = tmp_path / "export.json"
    path.write_text(json.dumps({
        "users": users, "hconfigs": [{"key": k, "value": v} for k, v in cfg.items()],
        "domains": [{"domain": "decoy.com", "mode": "special_reality_tcp"}, {"domain": "cdn.com", "mode": "cdn"},
                    {"domain": "sub.com", "mode": "sub_link_only"}],
    }), encoding="utf-8")
    return path


def _user(n, **over):
    return {"uuid": UUIDS[n], "name": f"u{n}", "enable": True, "package_days": 30, "start_date": "2099-01-01",
            "usage_limit_GB": 1.5, "current_usage_GB": 0.5, "mode": "no_reset", **over}


def _import(path, panel_db):
    out = Landing(panel_db, merge=True)
    result = hiddify.convert(open_json(path), out, {})
    out.finish()
    return out, result


def test_states_resets_and_existing_data(tmp_path, panel_db):
    path = _export(tmp_path, [
        _user(0, name="ali", mode="monthly", last_reset_time="2026-12-20"), _user(1, start_date=None),
        _user(2, enable=False), _user(3, start_date="2020-01-01"), _user(4, deleted=True),
        _user(5, name="علی / vip", mode="weekly", current_usage_GB=2),
    ])
    out, result = _import(path, panel_db)
    users = _users(out)
    assert result["users"] == 5 and set(users) == {"Ali", "ali_2", "u1", "u2", "u3", "aly_vip"}
    assert {n: u["status"] for n, u in users.items() if n != "Ali"} == {
        "ali_2": "active", "u1": "on_hold", "u2": "disabled", "u3": "expired", "aly_vip": "limited"}
    first = users["ali_2"]
    assert first["proxy"]["vless"]["id"] == first["proxy"]["trojan"]["password"] == UUIDS[0]
    assert (first["data_limit"], first["used_traffic"]) == (3 * 1024**3 // 2, 1024**3 // 2)
    assert (first["data_limit_reset_strategy"], users["aly_vip"]["data_limit_reset_strategy"]) == ("month", "week")
    assert first["groups"] == {"Hiddify"} and users["u1"]["on_hold_expire_duration"] == 30 * 86400
    assert out.notes["removed_user"] == 1
    # PasarGuard answers a subscription of a non-Latin name with an error; the name is kept in the note
    assert users["aly_vip"]["note"].startswith("علی / vip")
    # what was there before is untouched, and the new group reaches its inbound
    assert out.db.execute("SELECT count(*) FROM core_configs").fetchone()[0] == 1
    assert out.db.execute("SELECT inbound_id FROM inbounds_groups_association").fetchone()[0] == 1


def test_second_run_adds_nobody_twice(tmp_path, panel_db):
    path = _export(tmp_path, [_user(0), _user(1)])
    _import(path, panel_db)[0].close()
    out, result = _import(path, panel_db)
    assert len(_users(out)) == 3 and out.notes["already_here"] == result["users"] == 2
    assert len(out.link_mapping()["mappings"]) == 2
    assert out.db.execute("SELECT count(*) FROM groups").fetchone()[0] == 1


def test_every_old_link_opens_in_the_right_format(tmp_path, panel_db):
    out, result = _import(_export(tmp_path, [_user(0)]), panel_db)
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps(out.link_mapping(result["suffixes"])), encoding="utf-8")
    index = load_path_index(mapping)
    new = index.find(f"/AbC/{UUIDS[0]}/")
    assert new.startswith("/sub/")
    for tail, client in {
        "": "", "sub/": "", "all.txt": "", "singbox/": "/sing_box", "clash/meta/all.yml": "/clash_meta",
        "full-xray.json": "/xray", "sub64": "/links_base64",
    }.items():
        assert index.find(f"/AbC/{UUIDS[0]}/{tail}") == new + client
        assert index.find(f"/Xyz/{UUIDS[0]}/{tail}") == new + client
    assert index.find(f"/AbC/{UUIDS[1]}/") is None


def test_listen_prefers_the_link_domain(tmp_path):
    old = hiddify.listen(open_json(_export(tmp_path, [], tls_ports="443,2083")), {})
    assert (old["domain"], old["port"], old["extra_ports"], old["path"], old["https"]) == (
        "sub.com", 443, [2083], "/AbC/", True)


def test_sql_dump_layout_and_stored_certificates(tmp_path, panel_db):
    path = tmp_path / "hiddify.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(f"""
        CREATE TABLE user (id INT, uuid TEXT, name TEXT, usage_limit INT, current_usage INT, package_days INT,
          start_date TEXT, mode TEXT, enable INT, deleted INT);
        INSERT INTO user VALUES (1,'{UUIDS[0]}','a',1000,10,30,'2099-01-01','daily',1,0);
        CREATE TABLE str_config (child_id INT, key TEXT, value TEXT);
        INSERT INTO str_config VALUES (0,'proxy_path_client','AbC');
        CREATE TABLE domain (id INT, domain TEXT, mode TEXT); INSERT INTO domain VALUES (4,'h.com','direct');
        CREATE TABLE tls_store (domain_id INT, certificate TEXT, private_key TEXT);
        INSERT INTO tls_store VALUES (4,'-----BEGIN CERTIFICATE-----','-----BEGIN PRIVATE KEY-----'),(5,'','');
        """)
    src = open_sqlite(path)
    assert identify(src) == "hiddify"
    out = Landing(panel_db, merge=True)
    assert hiddify.convert(src, out, {})["users"] == 1
    user = _users(out)["a"]
    assert (user["data_limit"], user["used_traffic"], user["data_limit_reset_strategy"]) == (1000, 10, "day")
    hiddify.certificate_files(src, tmp_path / "tls")
    assert sorted(p.name for p in (tmp_path / "tls" / "h.com").iterdir()) == ["fullchain.pem", "privkey.pem"]
    assert len(list((tmp_path / "tls").iterdir())) == 1


def test_sample_export_is_recognised_and_imported(tmp_path, panel_db):
    folder = tmp_path / "upload"
    folder.mkdir()
    (folder / "2026_08_04.json").write_bytes(FIXTURE.read_bytes())
    found = analyze_upload_directory(folder)
    assert (found["panel_hint"], found["backup_ok"], found["database"]["users"]) == ("hiddify", True, 12)
    _out, result = _import(FIXTURE, panel_db)
    assert result["users"] == 12


def test_needs_privileged_bind_for_hiddify_ports():
    from app.services.redirect_ops import needs_privileged_bind, _systemd_unit

    assert needs_privileged_bind([443]) is True
    assert needs_privileged_bind([443, 2083]) is True
    assert needs_privileged_bind([80, 3443]) is True
    # Typical 3x-ui subscription port — must NOT force root
    assert needs_privileged_bind([2096]) is False
    assert needs_privileged_bind([2096, 2083]) is False
    assert needs_privileged_bind([]) is False

    priv = _systemd_unit(need_privileged_bind=True)
    assert "User=root" in priv
    assert "Group=root" in priv
    assert "AmbientCapabilities=CAP_NET_BIND_SERVICE" in priv
    assert "CapabilityBoundingSet=CAP_NET_BIND_SERVICE" in priv

    unpriv = _systemd_unit("__USER__", "__GROUP__", need_privileged_bind=False)
    assert "User=__USER__" in unpriv
    assert "AmbientCapabilities=" not in unpriv
    assert "User=root" not in unpriv
