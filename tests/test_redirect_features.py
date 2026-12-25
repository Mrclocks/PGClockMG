"""pg-redirect: several ports and certificates, shared links, signed links, two imports, safe install."""

import asyncio
import base64
import hashlib
import hmac
import http.client
import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from app.services import cert_renewal, redirect_ops

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from pg_redirect import bundle, renew, server  # noqa: E402
from pg_redirect.base_url import clear_base_cache, resolve_from_env_text  # noqa: E402
from pg_redirect.config import build_config_dict, load_config  # noqa: E402
from pg_redirect.mapping import load_path_index, merge_mappings  # noqa: E402

needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl is not installed")


def _index(tmp_path, data):
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps(data))
    return load_path_index(path)


def _user(old, new, **more):
    return {"old_subscription_url": old, "new_subscription_url": new, **more}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _authority(folder: Path) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    cert, key = folder / "ca.crt", folder / "ca.key"
    if not cert.exists():
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-keyout", key, "-out", cert, "-days", "3650", "-subj", "/CN=Test CA"], check=True, capture_output=True)
    return cert, key


def _certificate(folder: Path, name: str, days: int = 90) -> tuple[Path, Path]:
    """Signed by a CA of its own, as a public one would be."""
    ca, ca_key = _authority(folder.parent / "ca")
    folder.mkdir(parents=True, exist_ok=True)
    cert, key, req, ext = (folder / n for n in ("fullchain.pem", "privkey.pem", "r.csr", "ext"))
    ext.write_text(f"subjectAltName=DNS:{name}")
    subprocess.run(
        ["openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key,
         "-out", req, "-subj", f"/CN={name}"], check=True, capture_output=True)
    subprocess.run(
        ["openssl", "x509", "-req", "-in", req, "-CA", ca, "-CAkey", ca_key, "-set_serial", str(time.time_ns()),
         "-days", str(days), "-extfile", ext, "-out", cert], check=True, capture_output=True)
    return cert, key


# ── links ────────────────────────────────────────────────────────────

def _signed(secret: str, body: str) -> str:
    text = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    mac = hmac.new(secret.encode(), text.encode(), hashlib.sha256).digest()
    return f"{text}.{base64.urlsafe_b64encode(mac).decode().rstrip('=')}"


def test_signed_links_of_the_old_panel(tmp_path):
    index = _index(tmp_path, {
        "client_suffixes": {"sing-box": "sing_box"},
        "signed_ids": [{"prefix": "sub", "secret": "k", "users": {"7": [2, "/sub/NEW"]}}],
    })
    good = _signed("k", "v4,7,1700000000,2")
    assert index.find(f"/sub/{good}") == "/sub/NEW"
    assert index.find(f"/sub/{good}/sing-box") == "/sub/NEW/sing_box"
    for bad in (
        _signed("other", "v4,7,1700000000,2"), _signed("k", "v4,7,1700000000,1"), _signed("k", "v4,8,1700000000,2"),
        _signed("k", "v3,7,1700000000,2"), good[:-1], "x", "ü.ü",
    ):
        assert index.find(f"/sub/{bad}") is None


def test_links_the_new_panel_understands_itself(tmp_path):
    index = _index(tmp_path, {
        "client_suffixes": {"clash-meta": "clash_meta"}, "passthrough": [{"from": "old", "to": "sub"}],
        "mappings": {"a": _user("/old/a", "/sub/A")},
    })
    assert index.find("/old/a") == "/sub/A"
    assert index.find("/old/TOKEN") == "/sub/TOKEN"
    assert index.find("/old/TOKEN/clash-meta") == "/sub/TOKEN/clash_meta"
    assert index.find("/older/TOKEN") is None and index.find("/old/") is None


def test_two_imports_keep_the_links_of_both(tmp_path):
    first = {"client_suffixes": {"clash": "clash"}, "mappings": {
        "ali": _user("/a/1", "/sub/A1", old_paths=["/a/one"]), "gone": _user("/same", "/sub/OLD"),
    }}
    second = {"client_suffixes": {"clash": "clash_meta"}, "mappings": {
        "ali": _user("/b/1", "/sub/B1"), "new": _user("/same", "/sub/NEW"),
    }}
    third = {"client_suffixes": {}, "mappings": {"c": _user("/c/1", "/sub/C1")}}
    index = _index(tmp_path, merge_mappings(merge_mappings(first, second), third))
    assert index.find("/a/1/clash") == "/sub/A1/clash" and index.find("/a/one") == "/sub/A1"
    assert index.find("/b/1/clash") == "/sub/B1/clash_meta" and index.find("/c/1") == "/sub/C1"
    assert index.find("/c/1/clash") is None and index.find("/same") == "/sub/NEW"


# ── shared links ─────────────────────────────────────────────────────

def _answer(body, kind="text/plain", **headers):
    return bundle.Answer(200, {"content-type": kind, **headers}, body if isinstance(body, bytes) else body.encode())


def test_join_share_links():
    plain = bundle.join([_answer("vless://a\nvless://b"), _answer("vless://b\nvless://c")])
    assert plain.body == b"vless://a\nvless://b\nvless://c"
    encoded = bundle.join([_answer(base64.b64encode(t)) for t in (b"vless://a", b"vless://c")])
    assert base64.b64decode(encoded.body) == b"vless://a\nvless://c"


def test_join_configs_of_clients():
    def box(server):
        return json.dumps({"outbounds": [
            {"type": "selector", "tag": "proxy", "outbounds": ["DE"]},
            {"type": "vless", "tag": "DE", "server": server}, {"type": "direct", "tag": "direct"},
        ]})

    joined = json.loads(bundle.join([_answer(box("1.1.1.1")), _answer(box("2.2.2.2"))]).body)
    assert [o["tag"] for o in joined["outbounds"]] == ["proxy", "DE", "direct", "DE (2)"]
    assert joined["outbounds"][0]["outbounds"] == ["DE", "DE (2)"]

    xray = [_answer(json.dumps([{"remarks": n, "outbounds": [{"protocol": "vless"}]}])) for n in "ab"]
    assert [c["remarks"] for c in json.loads(bundle.join(xray).body)] == ["a", "b"]


def test_join_clash():
    yaml = pytest.importorskip("yaml")

    def clash(server):
        return yaml.safe_dump({"proxies": [{"name": "DE", "server": server}],
                               "proxy-groups": [{"name": "all", "type": "select", "proxies": ["DE"]}]})

    joined = yaml.safe_load(bundle.join([_answer(clash("a")), _answer(clash("b"))]).body)
    assert [p["server"] for p in joined["proxies"]] == ["a", "b"]
    assert joined["proxy-groups"][0]["proxies"] == ["DE", "DE (2)"]


def test_join_gives_up_on_pages_and_sums_the_traffic():
    assert bundle.join([]) is None
    assert bundle.join([_answer("<html>", "text/html"), _answer("<html>", "text/html")]) is None
    assert bundle.join([_answer("vless://a"), _answer("???")]) is None
    assert bundle.join_usage(["upload=1; download=2; total=10; expire=50", "upload=0; download=3; total=5; expire=40"]) \
        == "upload=1; download=5; total=15; expire=40"
    assert "total=0" in bundle.join_usage(["total=10", "total=0"])


class _Panel(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):  # noqa: N802
        type(self).seen.append((self.path, self.headers.get("User-Agent"), self.headers.get("Host")))
        body = f"vless://{self.path.split('/')[2]}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Subscription-Userinfo", "upload=0; download=5; total=10; expire=0")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def panel():
    _Panel.seen = []
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Panel)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


class _Service:
    """The real server in a process of its own."""

    def __init__(self, folder: Path, config: dict, mapping: dict):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "c.json").write_text(json.dumps(config))
        (folder / "m.json").write_text(json.dumps(mapping))
        code = f"from pg_redirect.server import run_from_files; run_from_files({str(folder / 'c.json')!r}, {str(folder / 'm.json')!r})"
        self.process = subprocess.Popen(
            [sys.executable, "-c", code], cwd=Path(server.__file__).parents[1], stderr=subprocess.DEVNULL)
        for port in [x["port"] for x in config.get("listeners") or [config]]:
            for _ in range(100):
                with socket.socket() as s:
                    if s.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.05)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.process.terminate()
        self.process.wait(10)


def _get(port, path, **headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path, headers={k.replace("_", "-"): v for k, v in headers.items()})
    reply = conn.getresponse()
    return reply.status, reply.headers, reply.read().decode()


def test_shared_link_serves_every_user(tmp_path, panel):
    env = tmp_path / ".env"
    env.write_text(f"UVICORN_PORT={panel}\nSUBSCRIPTION_URL_PREFIX=https://sub.example.com\n")
    port = _free_port()
    config = build_config_dict(listen_port=port, redirect_base="https://sub.example.com", pasarguard_env=str(env))
    mapping = {"mappings": {
        "a": _user("/sub/shared", "/sub/A", new_subscription_urls=["/sub/A", "/sub/B"],
                   typed_paths={"/json/shared": "xray"}),
        "c": _user("/sub/alone", "/sub/C"),
    }}
    with _Service(tmp_path / "s", config, mapping):
        status, headers, body = _get(port, "/sub/shared", User_Agent="v2rayNG/1")
        assert (status, body) == (200, "vless://A\nvless://B")
        assert headers["Subscription-Userinfo"].startswith("upload=0; download=10; total=20")
        assert {s[1:] for s in _Panel.seen} == {("v2rayNG/1", "sub.example.com")}
        assert _get(port, "/json/shared")[0] == 200 and _Panel.seen[-1][0].endswith("/xray")
        status, headers, _body = _get(port, "/sub/shared", Accept="text/html")
        assert (status, headers["Location"]) == (301, "https://sub.example.com/sub/A")
        assert _get(port, "/sub/alone")[0] == 301


def test_shared_link_redirects_when_the_panel_is_down(tmp_path):
    env, port = tmp_path / ".env", _free_port()
    env.write_text(f"UVICORN_PORT={_free_port()}\nSUBSCRIPTION_URL_PREFIX=http://127.0.0.1:{_free_port()}\n")
    config = build_config_dict(listen_port=port, redirect_base="", pasarguard_env=str(env))
    mapping = {"mappings": {"a": _user("/sub/s", "/sub/A", new_subscription_urls=["/sub/A", "/sub/B"])}}
    with _Service(tmp_path / "s", config, mapping):
        assert _get(port, "/sub/s")[0] == 301


# ── ports and certificates ───────────────────────────────────────────

def _pem(pair):
    return {"cert": pair[0].read_text(), "key": pair[1].read_text()}


@needs_openssl
def test_every_port_has_its_own_certificates(tmp_path):
    one, two = _certificate(tmp_path / "one", "one.example"), _certificate(tmp_path / "two", "two.example")
    tls, plain = _free_port(), _free_port()
    config = redirect_ops.use_listeners(
        build_config_dict(listen_port=tls, redirect_base="http://x"),
        [{"port": tls, "certs": [{**_pem(one), "names": ["one.example"]}, {**_pem(two), "names": ["two.example"]}]},
         {"port": plain, "certs": []}],
    )
    assert config["ssl"]["enabled"] and config["extra_ports"] == [plain]
    with _Service(tmp_path / "s", config, {"mappings": {"a": _user("/a", "/sub/A")}}):
        for name, expected in (("one.example", one), ("two.example", two), ("else.example", one)):
            context = ssl.create_default_context()
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            with socket.create_connection(("127.0.0.1", tls)) as raw, context.wrap_socket(raw, server_hostname=name) as s:
                assert s.getpeercert(True) == ssl.PEM_cert_to_DER_cert(expected[0].read_text())
        assert _get(plain, "/a")[0] == 301


def test_old_config_files_still_load(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({
        "port": 2096, "extra_ports": [80, "x", 99999], "ssl": {"enabled": True, "cert": "C", "key": "K"}}))
    assert [(x.port, x.certs[0].cert) for x in load_config(path).all_listeners()] == [(2096, "C"), (80, "C")]


def test_merged_listeners():
    a, b = {"cert": "A", "key": "a", "names": []}, {"cert": "B", "key": "b", "names": []}
    lines = []
    merged = redirect_ops.merge_listeners(
        [{"port": 443, "certs": [a]}, {"port": 80, "certs": []}],
        [{"port": 443, "certs": [a, b]}, {"port": 80, "certs": [b]}, {"port": 2096, "certs": []}], lines.append)
    assert merged == [{"port": 443, "certs": [a, b]}, {"port": 80, "certs": []}, {"port": 2096, "certs": []}]
    assert len(lines) == 1


def test_private_address_never_replaces_the_known_public_one():
    clear_base_cache()
    env = "UVICORN_PORT=8000\n"
    assert "203.0.113.5" in resolve_from_env_text(env, "http://203.0.113.5:8000")


# ── install ──────────────────────────────────────────────────────────

FAKE_SYSTEMCTL = """#!/bin/bash
D="{root}"; U="$D/pg-redirect.service"; P="$D/pid"
alive() {{ [ -f "$P" ] && kill -0 $(cat "$P") 2>/dev/null; }}
stop() {{ [ -f "$P" ] && kill $(cat "$P") 2>/dev/null; rm -f "$P"; }}
echo "$*" >> "$D/calls"
case "$*" in
  "disable --now pg-redirect") stop;;
  "restart pg-redirect") stop; for i in 1 2 3 4 5 6; do sleep .1; done
    x=$(grep ^ExecStart= "$U" | cut -d= -f2-); cd "$D/opt"
    PYTHONPATH="$D/opt" setsid nohup $x > "$D/log" 2>&1 & echo $! > "$P"; sleep .8;;
  *is-active*) alive && {{ [[ "$*" == *quiet* ]] || echo active; }} || exit 3;;
esac
"""


class _Job:
    def __init__(self):
        self.lines = []

    def log(self, line):
        self.lines.append(line)


class _Migrator:
    def __init__(self):
        self.job = _Job()

    async def _run_cmd(self, cmd, cwd=None, timeout=600, **_kw):
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return run.returncode == 0, run.stdout + run.stderr


@pytest.fixture
def machine(tmp_path, monkeypatch):
    if os.geteuid() != 0:
        pytest.skip("the installer needs root")
    root = tmp_path / "host"
    (root / "bin").mkdir(parents=True)
    fake = root / "bin" / "systemctl"
    fake.write_text(FAKE_SYSTEMCTL.format(root=root))
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{root / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setattr(redirect_ops, "INSTALL_ROOT", str(root / "opt"))
    monkeypatch.setattr(redirect_ops, "CONFIG_DIR", str(root / "etc"))
    monkeypatch.setattr(redirect_ops, "SERVICE_FILE", str(root / "pg-redirect.service"))
    monkeypatch.setattr(redirect_ops, "needs_privileged_bind", lambda _ports: True)  # no system user for a test
    yield root
    subprocess.run([str(fake), "disable", "--now", "pg-redirect"], check=False)


def _install(root, tmp_path, name, mapping, port, **more):
    work = tmp_path / name
    work.mkdir()
    (work / "m.json").write_text(json.dumps({"mappings": mapping}))
    return asyncio.run(redirect_ops.install_pg_redirect(
        _Migrator(), work / "m.json", listen_port=port, redirect_base="http://new.example",
        config_dir=root / "etc", **more))


def test_second_import_keeps_the_first_and_a_failure_changes_nothing(machine, tmp_path):
    first, second = _free_port(), _free_port()
    ok, error = _install(machine, tmp_path, "one", {"a": _user("/a", "/sub/A")}, first)
    assert ok, error
    ok, error = _install(machine, tmp_path, "two", {"b": _user("/b", "/sub/B")}, second, keep_earlier=True)
    assert ok, error
    for port in (first, second):
        assert [_get(port, p)[0] for p in ("/a", "/b", "/c")] == [301, 301, 404]

    with socket.socket() as taken:
        taken.bind(("0.0.0.0", 0))
        taken.listen()
        ok, _error = _install(machine, tmp_path, "three", {"c": _user("/c", "/sub/C")}, taken.getsockname()[1])
        assert not ok
    assert [_get(first, p)[0] for p in ("/a", "/b", "/c")] == [301, 301, 404]


def test_failed_first_install_leaves_no_service_running(machine, tmp_path):
    with socket.socket() as taken:
        taken.bind(("0.0.0.0", 0))
        taken.listen()
        ok, _error = _install(machine, tmp_path, "one", {"a": _user("/a", "/sub/A")}, taken.getsockname()[1])
    assert not ok and "disable --now pg-redirect" in (machine / "calls").read_text()


@pytest.mark.parametrize(("names", "stopped"), [
    ({"1": "ali", "2": "sara"}, False), ({"1": "ali2", "2": "sara"}, False), ({"1": "x", "2": "y"}, True), ({}, False),
])
def test_links_never_open_the_users_of_another_database(tmp_path, names, stopped):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "mapping.json").write_text(json.dumps({"mappings": {
        "ali": _user("/a", "/sub/A", user_id=1), "earlier:sara": _user("/b", "/sub/B", user_id=2),
        "zed": _user("/c", "/sub/C", user_id=3),
    }}))
    calls = []

    class Fake(_Migrator):
        async def _run_cmd(self, cmd, **_kw):
            calls.append(cmd)
            return True, "warning\nNAMES " + json.dumps(names)

    out = asyncio.run(redirect_ops.retire_links_of_other_users(Fake(), etc))
    assert out["present"] is stopped and any("disable" in c for c in calls) is stopped
    assert etc.exists() is not stopped


# ── renewed certificates ─────────────────────────────────────────────

@needs_openssl
def test_renewed_certificate_is_taken_over(tmp_path):
    old = _certificate(tmp_path / "old", "sub.example", days=5)
    other = _certificate(tmp_path / "other", "other.example", days=5)
    live = tmp_path / "live"
    new = _certificate(live / "sub.example", "sub.example", days=80)
    config = tmp_path / "config.json"
    config.write_text(json.dumps(redirect_ops.use_listeners({}, [
        {"port": 443, "certs": [{**_pem(old), "names": ["sub.example"]}, {**_pem(other), "names": ["other.example"]}]},
    ])))
    config.chmod(0o640)
    copies = tmp_path / "certs" / "sub.example"
    copies.mkdir(parents=True)
    for name, source in zip(("fullchain.pem", "privkey.pem"), old):
        shutil.copy(source, copies / name)

    args = ["--config", str(config), "--certs", str(tmp_path / "certs"), "--root", str(live),
            "--restart-redirect", f"touch {tmp_path / 'redirect'}", "--restart-panel", f"touch {tmp_path / 'panel'}"]
    assert renew.main(args) == 0
    data = json.loads(config.read_text())
    assert data["ssl"] == {"enabled": True, **_pem(new)}
    certs = data["listeners"][0]["certs"]
    assert certs[0]["cert"] == new[0].read_text() and certs[1]["cert"] == other[0].read_text()
    assert config.stat().st_mode & 0o777 == 0o640
    assert renew.pair_ok(copies / "fullchain.pem", copies / "privkey.pem")
    assert (copies / "fullchain.pem").read_text() == new[0].read_text()
    assert (tmp_path / "redirect").exists() and (tmp_path / "panel").exists()

    (tmp_path / "redirect").unlink()
    assert renew.main(args) == 0 and not (tmp_path / "redirect").exists()


@needs_openssl
def test_certificate_with_time_left_is_not_touched(tmp_path):
    cert, _key = _certificate(tmp_path / "mine", "a.example", days=60)
    _certificate(tmp_path / "live" / "a.example", "a.example", days=80)
    assert renew.better(cert, [tmp_path / "live"], time.time()) is None


def test_renewal_units_are_complete():
    units = cert_renewal.units("/bin/true")
    assert "ExecStart=/bin/true" in units["pgclock-certs.service"]
    assert "OnCalendar=daily" in units["pgclock-certs.timer"] and "timers.target" in units["pgclock-certs.timer"]


@needs_openssl
def test_self_signed_panel_certificate_is_marked_as_private(tmp_path):
    from app.services.subscription_prefix import write_ssl_env_paths

    env = tmp_path / ".env"
    for pair, kind in ((_authority(tmp_path / "own"), "private"), (_certificate(tmp_path / "a", "a.example"), "public")):
        assert write_ssl_env_paths(*pair, env_path=env)
        assert f"UVICORN_SSL_CA_TYPE={kind}" in env.read_text().replace(" ", "").replace('"', "")


def test_every_module_of_the_service_is_in_the_repository():
    root = Path(__file__).resolve().parents[1]
    if not (root / ".git").exists():
        pytest.skip("not a git checkout")
    known = subprocess.run(["git", "ls-files", "tools/pg_redirect"], cwd=root, capture_output=True, text=True)
    if known.returncode:
        pytest.skip("git is not usable here")
    names = {p.name for p in (root / "tools" / "pg_redirect").glob("*.py")}
    assert names == {Path(line).name for line in known.stdout.split()}
