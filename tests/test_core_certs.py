"""Certificates that cores use must survive a move to another server."""
import json
import sqlite3
from pathlib import Path

from app.services import core_certs, core_certs_panel as panel


def core(cert, key):
    return {"inbounds": [{"tag": "in1", "streamSettings": {"security": "tls", "tlsSettings": {
        "certificates": [{"certificateFile": str(cert), "keyFile": str(key)}]}}}]}


def test_paths_are_found_in_every_kind_of_dump(tmp_path):
    text = json.dumps(core("/etc/letsencrypt/live/a.com/fullchain.pem", "/etc/letsencrypt/live/a.com/privkey.pem"))
    want = {"/etc/letsencrypt/live/a.com/fullchain.pem", "/etc/letsencrypt/live/a.com/privkey.pem"}
    pg, my, lite = tmp_path / "pg.sql", tmp_path / "my.sql", tmp_path / "db.sqlite3"
    pg.write_text(f"COPY public.core_configs (id, config) FROM stdin;\n1\t{text}\n\\.\n")
    my.write_text("INSERT INTO `core_configs` VALUES (1,'" + text.replace('"', '\\"') + "');\n")
    with sqlite3.connect(lite) as db:
        db.execute("CREATE TABLE core_configs (config)")
        db.execute("INSERT INTO core_configs VALUES (?)", (text,))
    assert [core_certs.referenced_paths(p) for p in (pg, my, lite)] == [want] * 3


def test_outside_files_travel_and_paths_follow(tmp_path, monkeypatch):
    live = tmp_path / "etc/live/a.com"
    live.mkdir(parents=True)
    for name in ("fullchain.pem", "privkey.pem"):
        (live / name).write_text(name)
    dump = tmp_path / "d.sql"
    config = core(live / "fullchain.pem", live / "privkey.pem")
    dump.write_text(json.dumps(config))
    staging = tmp_path / "staging"
    assert len(core_certs.collect_outside(dump, staging)) == 2

    for name in ("fullchain.pem", "privkey.pem"):
        (live / name).unlink()  # the new server does not have them
    monkeypatch.setattr(panel, "CERTS", staging / "certs")
    monkeypatch.setattr(panel, "OUTSIDE", staging / "certs/outside")
    report = {"moved": [], "placeholder": []}
    assert panel.repair(config, "c", report)
    cert = config["inbounds"][0]["streamSettings"]["tlsSettings"]["certificates"][0]
    assert Path(cert["keyFile"]).read_text() == "privkey.pem"
    assert len(report["moved"]) == 1 and not report["placeholder"]
    assert not panel.repair(config, "c", {"moved": [], "placeholder": []})  # nothing left to do


def test_certificates_kept_on_the_node_are_left_alone():
    config = core("/node/cert.pem", "/node/key.pem")
    config["inbounds"][0]["streamSettings"]["tlsSettings"]["certificates"][0]["serveOnNode"] = True
    assert not panel.repair(config, "c", {"moved": [], "placeholder": []})
