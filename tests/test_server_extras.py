"""Extra compose files and the node of the same server, in backup and restore."""

import hashlib
import os
import tarfile
import zipfile

import httpx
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


GEO = os.urandom(5000)


@pytest.fixture
def heavy(tmp_path, monkeypatch):
    """Two nodes with their own core, geo files, logs and generated config."""
    nodes = []
    for name in ("node-a", "node-b"):
        node, data = tmp_path / "opt" / name, tmp_path / "lib" / name
        for folder in (node, data / "certs", data / "xray-core", data / "assets", data / "generated"):
            folder.mkdir(parents=True)
        (node / "docker-compose.yml").write_text("services: {node: {image: 'pasarguard/node:latest'}}")
        (node / ".env").write_text(f"API_KEY=k\nXRAY_EXECUTABLE_PATH= /var/lib/{name}/xray-core/xray\n")
        core = data / "xray-core/xray"
        core.write_text("#!/bin/sh\necho 'Xray 26.1.2 (Xray, Penetrates Everything.)'\n")
        core.chmod(0o755)
        (data / "xray-core/geoip.dat").write_bytes(b"of the release")
        (data / "assets/geosite.dat").write_bytes(GEO)
        (data / "certs/ssl_key.pem").write_text("KEY")
        (data / "generated/xray.json").write_text("{}")
        for log in ("access.log", "access.log.1", "error.log-20260101.gz"):
            (data / log).write_text("x")
        nodes.append((node, data))
    monkeypatch.setattr(extras, "PASARGUARD_DIR", tmp_path / "opt/pasarguard")
    monkeypatch.setattr(extras, "node_folders", lambda opt=None: iter(nodes))
    monkeypatch.setattr(extras, "_docker", lambda *_a, **_k: (True, ""))

    def backup():
        box = tmp_path / "backup"
        box.mkdir()
        extras.collect(box, print, [])
        return box
    return tmp_path, backup


def _names(box, node):
    with tarfile.open(box / f"nodes/{node}.node.tar") as tar:
        return {m.name.replace(f"data/{node}/", "") for m in tar if m.isfile()}


def test_node_backup_leaves_out_what_can_be_had_again(heavy):
    _tmp, backup = heavy
    box = backup()
    light = {".env", "docker-compose.yml", "certs/ssl_key.pem", "pgclockmg-node.json"}
    assert _names(box, "node-a") == light | {"assets/geosite.dat"}
    assert _names(box, "node-b") == light  # the same geo file is stored once


def test_node_gets_its_core_and_shared_geo_back(heavy, monkeypatch):
    tmp, backup = heavy
    box, asked = backup(), []

    def fetch(version, target):
        asked.append(version)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("core")
    monkeypatch.setattr(extras, "_fetch_core", fetch)
    out = extras.restore_nodes(box, print, opt=tmp / "opt2", data_root=tmp / "lib2")
    assert out["started"] == ["node-a", "node-b"] and asked == ["26.1.2"] * 2 and "image_core" not in out
    for name in out["started"]:
        assert (tmp / f"lib2/{name}/assets/geosite.dat").read_bytes() == GEO
        assert (tmp / f"lib2/{name}/xray-core/xray").is_file()
        assert read_env_var((tmp / f"opt2/{name}/.env").read_text(), "XRAY_EXECUTABLE_PATH")
        assert not (tmp / f"opt2/{name}/pgclockmg-node.json").exists()
    # The nodes are still as they were backed up: nothing to report.
    assert extras.restore_nodes(box, print, opt=tmp / "opt")["different"] == []


@pytest.mark.parametrize("error", [httpx.ConnectError("blocked"), ImportError("socksio")])
def test_node_without_download_uses_the_core_of_its_image(heavy, monkeypatch, error):
    tmp, backup = heavy
    box = backup()

    def fail(*_a):
        raise error
    monkeypatch.setattr(extras, "_fetch_core", fail)
    out = extras.restore_nodes(box, print, opt=tmp / "opt2", data_root=tmp / "lib2")
    assert out["image_core"] == out["started"] == ["node-a", "node-b"]
    env = (tmp / "opt2/node-a/.env").read_text()
    assert "API_KEY=k\n# XRAY_EXECUTABLE_PATH= /var" in env and not read_env_var(env, "XRAY_EXECUTABLE_PATH")
    assert set(extras.messages([], out)) == {"en", "fa", "ru"}


def test_core_that_cannot_be_had_again_stays_in_the_backup(heavy):
    tmp, backup = heavy
    (tmp / "lib/node-a/xray-core/xray").write_text("#!/bin/sh\necho custom build\n")
    (tmp / "opt/node-b/docker-compose.yml").write_text("services: {node: {environment: {XRAY_EXECUTABLE_PATH: /x}}}")
    box = backup()
    assert "xray-core/xray" in _names(box, "node-a") and "xray-core/xray" in _names(box, "node-b")


def test_geo_files_next_to_the_core_stay_when_the_node_uses_them(heavy):
    tmp, backup = heavy
    with (tmp / "opt/node-a/.env").open("a") as env:
        env.write("XRAY_ASSETS_PATH = /var/lib/node-a/xray-core\n")
    names = _names(backup(), "node-a")
    assert "xray-core/geoip.dat" in names and "xray-core/xray" not in names


@pytest.mark.parametrize("good", [True, False])
def test_downloaded_core_is_checked(tmp_path, monkeypatch, good):
    packed = tmp_path / "x.zip"
    with zipfile.ZipFile(packed, "w") as zf:
        zf.writestr("xray", "#!/bin/sh\necho 'Xray 26.1.2 (x)'\n")
    body = packed.read_bytes()
    digest = hashlib.sha256(body).hexdigest() if good else "0" * 64

    def reply(request):
        return httpx.Response(200, content=f"SHA2-256= {digest}\n" if request.url.path.endswith(".dgst") else body)
    client = httpx.Client
    monkeypatch.setattr(extras.httpx, "Client", lambda **_k: client(transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(extras.platform, "machine", lambda: "x86_64")
    target = tmp_path / "lib/xray-core/xray"
    if good:
        extras._fetch_core("26.1.2", target)
        assert os.access(target, os.X_OK)
    else:
        with pytest.raises(ValueError, match="checksum"):
            extras._fetch_core("26.1.2", target)
        assert not target.exists()
    assert [p.name for p in target.parent.iterdir()] == (["xray"] if good else [])


def test_damaged_note_of_a_node_does_not_stop_the_restore(tmp_path):
    note = tmp_path / "note.json"
    for text in ("[]", "{", '{"xray": 1, "same": [1]}', '{"same": {"a": 1, "b": {"node": "x"}}}'):
        note.write_text(text)
        meta = extras._read_meta(note)
        assert not meta.get("xray") and not meta.get("same")


@pytest.mark.parametrize("name, is_log", [
    ("access.log", True), ("access.log.1", True), ("error.log-20260101.gz", True), ("a.log.old", True),
    ("my.log.pem", False), ("panel.log-in.example.com.pem", False), ("geosite.dat", False),
])
def test_only_logs_count_as_logs(name, is_log):
    assert bool(extras._LOG_FILE.search(name)) is is_log
