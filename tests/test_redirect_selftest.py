"""Old-link self-test: real pg-redirect server → fake PasarGuard (loopback only)."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from app.services.redirect_ops import (  # noqa: E402
    _mask_sub_path,
    _pick_sample,
    _token_base_path,
    run_redirect_selftest,
    selftest_messages,
)
from pg_redirect.base_url import clear_base_cache  # noqa: E402
from pg_redirect.config import ServerConfig, SslConfig  # noqa: E402
from pg_redirect.mapping import load_path_index  # noqa: E402
from pg_redirect.server import RedirectApp  # noqa: E402

GOOD = {"TOKA", "TOKB"}


class _FakePG(BaseHTTPRequestHandler):
    def log_message(self, *_a):  # quiet
        pass

    def do_GET(self):  # noqa: N802
        parts = self.path.strip("/").split("/")
        # /sub/TOKEN[/info|/xray]
        token = parts[1] if len(parts) > 1 else ""
        if parts[0] != "sub" or token not in GOOD:
            self.send_response(404)
            self.end_headers()
            return
        if "text/html" in (self.headers.get("Accept") or ""):
            body, ctype = b"<html>sub page</html>", "text/html; charset=utf-8"
        else:
            body, ctype = b"{}", "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start_fake_pg() -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakePG)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _write_mapping(path: Path, rows: dict) -> Path:
    path.write_text(json.dumps({"mappings": rows}), encoding="utf-8")
    return path


def _run_with_redirect(mapping: Path, pg_port: int, **kw) -> dict:
    clear_base_cache()

    async def main():
        cfg = ServerConfig(
            host="127.0.0.1", port=0,
            redirect_base=f"http://127.0.0.1:{pg_port}",
            pasarguard_env=str(mapping.parent / "missing.env"),
            ssl=SslConfig(),
        )
        app = RedirectApp(cfg, load_path_index(mapping))
        server = await asyncio.start_server(app.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await asyncio.to_thread(
                run_redirect_selftest, mapping, listen_port=port, ssl_on=False,
                wait_panel_sec=0, **kw,
            )
        finally:
            server.close()
            await server.wait_closed()

    return asyncio.run(main())


def test_selftest_all_links_ok(tmp_path):
    pg, pg_port = _start_fake_pg()
    try:
        mp = _write_mapping(tmp_path / "m.json", {
            "a": {"old_subscription_url": "/sub/aaaa1111", "new_subscription_url": "/sub/TOKA"},
            "b": {"old_subscription_url": "/sub/bbbb2222", "new_subscription_url": "/sub/TOKB"},
            "a#fmt:json": {"old_subscription_url": "/json/aaaa1111", "new_subscription_url": "/sub/TOKA/xray"},
        })
        res = _run_with_redirect(mp, pg_port)
    finally:
        pg.shutdown()
    assert res["ran"] and res["ok"], res
    assert res["mapped"] == 2 and res["format_rows"] == 1
    assert res["sampled"] == 3 and res["panel_ok"] == 3
    assert res["browser_page"] is True
    msgs = selftest_messages(res, source_clients=2)
    assert "3/3" in msgs["summary"]["en"][0]
    assert not msgs["warnings"]["en"]


def test_selftest_reports_bad_token_and_unmapped(tmp_path):
    pg, pg_port = _start_fake_pg()
    try:
        mp = _write_mapping(tmp_path / "m.json", {
            "a": {"old_subscription_url": "/sub/aaaa1111", "new_subscription_url": "/sub/TOKA"},
            "z": {"old_subscription_url": "/sub/zzzz9999", "new_subscription_url": "/sub/REVOKED"},
        })
        res = _run_with_redirect(mp, pg_port)
    finally:
        pg.shutdown()
    assert res["ran"] and not res["ok"]
    assert res["panel_ok"] == 1
    assert len(res["failures"]) == 1
    assert res["failures"][0]["reason"] == "panel HTTP 404"
    assert res["failures"][0]["path"] == "/sub/zzzz…"
    msgs = selftest_messages(res, source_clients=5)
    joined = " ".join(msgs["warnings"]["en"])
    assert "3 of 5" in joined and "failed" in joined


def test_selftest_panel_down(tmp_path):
    mp = _write_mapping(tmp_path / "m.json", {
        "a": {"old_subscription_url": "/sub/aaaa1111", "new_subscription_url": "/sub/TOKA"},
    })
    # Port 9 (discard) on loopback: nothing listens → connection refused.
    res = _run_with_redirect(mp, 9, request_timeout=2)
    assert res["redirect_ok"] == 1 and res["panel_ok"] == 0 and not res["ok"]


def test_selftest_redirect_down_never_raises(tmp_path):
    mp = _write_mapping(tmp_path / "m.json", {
        "a": {"old_subscription_url": "/sub/aaaa1111", "new_subscription_url": "/sub/TOKA"},
    })
    res = run_redirect_selftest(mp, listen_port=9, ssl_on=False, request_timeout=2)
    assert res["ran"] and not res["ok"]
    assert res["redirect_ok"] == 0 and res["failures"]


def test_selftest_bad_mapping_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    res = run_redirect_selftest(bad, listen_port=9, ssl_on=False)
    assert res["ran"] is False and res["error"]
    msgs = selftest_messages(res)
    assert msgs["warnings"]["fa"]


def test_helpers():
    assert _token_base_path("/sub/T/xray") == "/sub/T"
    assert _token_base_path("/sub/T/clash_meta/") == "/sub/T"
    assert _token_base_path("/sub/T") == "/sub/T"
    assert _mask_sub_path("/sub/abcdefgh") == "/sub/abcd…"
    rows = [(f"/sub/{i}", f"/sub/T{i}") for i in range(100)] + [("/json/1", "/sub/T1/xray")]
    picked = _pick_sample(rows, 10)
    assert len(picked) == 11 and picked[-1] == ("/json/1", "/sub/T1/xray")
