"""Extra compose files and the node of the same server, in backup and restore."""

import os
import zipfile

import pytest

from app.services import public_ip, server_extras as extras
from app.services.env_migration import (
    finalize_pasarguard_env_after_restore, merge_marzban_env_into_pasarguard, mysql_app_user, read_env_var,
)

COMPOSE = "services:\n  pasarguard:\n    image: pasarguard/panel:latest\n  mysql:\n    image: mysql:8\n"


@pytest.fixture
def server(tmp_path, monkeypatch):
    """/opt of the old server with a panel and a node; ``new`` is an empty server."""
    panel, node, data = tmp_path / "opt/pasarguard", tmp_path / "opt/pg-node", tmp_path / "lib/pg-node"
    for folder in (panel, node, data / "certs"):
        folder.mkdir(parents=True)
    (panel / "docker-compose.yml").write_text(COMPOSE)
    (panel / "docker-compose.override.yml").write_text("services:\n  pasarguard:\n    environment: {A: b}\n")
    (node / "docker-compose.yml").write_text("services:\n  node:\n    image: pasarguard/node:latest\n")
    (node / ".env").write_text("API_KEY=k\n")
    (data / "certs/ssl_cert.pem").write_text("CERT")
    monkeypatch.setattr(extras, "PASARGUARD_DIR", panel)
    monkeypatch.setattr(extras, "node_folders", lambda opt=None: iter([(node, data)]))
    monkeypatch.setattr(extras, "_docker", lambda *_a, **_k: (True, ""))
    box = tmp_path / "backup"
    box.mkdir()
    extras.collect(box, lambda _m: None, [])
    return tmp_path, box, panel


def test_node_comes_back_on_an_empty_server(server):
    tmp, box, _panel = server
    out = extras.restore_nodes(box, print, opt=tmp / "opt2", data_root=tmp / "lib2")
    assert out == {"started": ["pg-node"], "not_started": [], "different": []}
    assert (tmp / "opt2/pg-node/.env").read_text() == "API_KEY=k\n"
    assert (tmp / "lib2/pg-node/certs/ssl_cert.pem").read_text() == "CERT"
    assert not list(box.rglob(".env")) and not list(box.rglob("*.pem"))  # cannot pass for the panel's


def test_existing_node_is_not_replaced(server):
    tmp, box, _panel = server
    assert extras.restore_nodes(box, print)["different"] == []  # the same node
    (tmp / "opt/pg-node/.env").write_text("API_KEY=other\n")
    out = extras.restore_nodes(box, print)
    assert out["different"] == ["pg-node"] and extras.messages([], out)["fa"]
    assert (tmp / "opt/pg-node/.env").read_text() == "API_KEY=other\n"


@pytest.mark.parametrize("body, used", [
    ("services:\n  pasarguard:\n    volumes: ['/a:/a']\n", True),
    ("services:\n  mysql:\n    volumes: ['/a:/a']\n", False),
    ("services:\n  pasarguard:\n    image: pasarguard/panel:v1\n", False),
    ("services:\n  other: {environment: {A: b}}\n", False),
    ("services:\n  pasarguard: {environment: {A: b}}\nnetworks: {x: {external: true}}\n", False),
])
def test_override_is_only_used_when_it_fits(server, body, used):
    _tmp, box, panel = server
    (panel / "docker-compose.override.yml").unlink()
    (box / "docker-compose.override.yml").write_text(body)
    kept = extras.restore_compose_extras(box, print)
    assert (panel / "docker-compose.override.yml").exists() is used
    assert bool(kept) is not used
    assert (panel / "docker-compose.override.yml.from-backup").exists() is not used


def test_node_is_found_by_its_image(tmp_path):
    for name, image in (("a", "pasarguard/node:v1"), ("b", "nginx"), ("c", "x/pasarguard/nodes")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "docker-compose.yml").write_text(f"services: {{s: {{image: '{image}'}}}}")
    assert [f.name for f, _d in extras.node_folders(tmp_path)] == ["a"]


def test_old_files_do_not_break_the_zip(tmp_path):
    from app.services.backup_engine import _write_zip

    (tmp_path / "in").mkdir()
    (tmp_path / "in/f").write_text("x")
    os.utime(tmp_path / "in/f", (0, 0))
    _write_zip(tmp_path / "in", tmp_path / "z.zip")
    assert zipfile.ZipFile(tmp_path / "z.zip").namelist() == ["f"]


def test_marzban_settings_reach_pasarguard():
    old = ('XRAY_SUBSCRIPTION_PATH="vip"\nXRAY_SUBSCRIPTION_URL_PREFIX=https://s.example.com\nSUB_PROFILE_TITLE=T\n'
           "USE_CUSTOM_JSON_DEFAULT=True\nNOTIFY_DAYS_LEFT=3,7\nCUSTOM_TEMPLATES_DIRECTORY=/var/lib/marzban/templates/\n"
           "CLASH_SUBSCRIPTION_TEMPLATE=clash/my.yml\nSUDO_PASSWORD=secret\n")
    env = merge_marzban_env_into_pasarguard("UVICORN_PORT = 8000\n", old, "sqlite")
    assert read_env_var(env, "XRAY_SUBSCRIPTION_PATH") == "vip"
    assert read_env_var(env, "XRAY_SUBSCRIPTION_URL_PREFIX") == "https://s.example.com"
    assert read_env_var(env, "CUSTOM_TEMPLATES_DIRECTORY") == "/var/lib/pasarguard/templates/"
    for key in ("SUB_PROFILE_TITLE", "USE_CUSTOM_JSON_DEFAULT", "NOTIFY_DAYS_LEFT", "CLASH_SUBSCRIPTION_TEMPLATE"):
        assert read_env_var(env, key), key
    assert not read_env_var(env, "SUDO_PASSWORD")


def test_mysql_root_never_becomes_the_panel_user():
    env = "DB_USER=root\nDB_NAME=pasarguard\nSQLALCHEMY_DATABASE_URL=mysql+asyncmy://pasarguard:x@127.0.0.1/pasarguard\n"
    for target in ("mysql", "mariadb"):
        text = finalize_pasarguard_env_after_restore(env, target, "pw", env, db_user="root")
        assert read_env_var(text, "DB_USER") == "pasarguard"
    assert mysql_app_user("alice", env) == "alice"
    assert mysql_app_user(None, "") == "pasarguard"


def test_private_address_is_not_the_public_one(monkeypatch):
    monkeypatch.setattr(public_ip, "_found", {})
    monkeypatch.setattr(public_ip, "local_ip", lambda: "10.0.0.5")
    monkeypatch.setattr(public_ip, "_ask_outside", lambda: "8.8.4.4")
    assert public_ip.public_ip() == "8.8.4.4"
    monkeypatch.setattr(public_ip, "_found", {})
    monkeypatch.setattr(public_ip, "_ask_outside", lambda: "")
    assert public_ip.public_ip() == "10.0.0.5"
    monkeypatch.setattr(public_ip, "local_ip", lambda: "9.9.9.9")
    assert public_ip.public_ip() == "9.9.9.9"
