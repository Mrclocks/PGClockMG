"""Old https:// subscription links: never plain HTTP, Certbot covers the old domain."""

from __future__ import annotations

import asyncio
from pathlib import Path

import app.services.migrators.xui as xui
import app.services.redirect_ops as ro
from app.services.migrators.base import MigrationJob


def test_load_pem_pair_missing_files_is_none(tmp_path):
    # Regression: used to return ("", "") — a truthy tuple that stopped the
    # TLS fallback chain and left old https:// links on plain HTTP.
    assert ro._load_pem_pair(str(tmp_path / "no.crt"), str(tmp_path / "no.key")) is None
    assert ro._load_pem_pair("", "") is None


def test_load_pem_pair_reads_files(tmp_path):
    c, k = tmp_path / "c.pem", tmp_path / "k.pem"
    c.write_text("-----BEGIN CERTIFICATE-----\nx\n", encoding="utf-8")
    k.write_text("-----BEGIN PRIVATE KEY-----\ny\n", encoding="utf-8")
    pair = ro._load_pem_pair(str(c), str(k))
    assert pair and "BEGIN CERTIFICATE" in pair[0]


def test_resolve_tls_falls_back_to_self_signed_when_env_cert_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.env_migration._find_ssl_pair_under_certs", lambda *a, **k: None,
    )
    env = (
        "UVICORN_SSL_CERTFILE=/var/lib/pasarguard/certs/gone/fullchain.pem\n"
        "UVICORN_SSL_KEYFILE=/var/lib/pasarguard/certs/gone/privkey.pem\n"
    )
    cert, key, src = ro.resolve_redirect_tls(
        env_text=env, common_name="203.0.113.5", work_dir=tmp_path, want_ssl=True,
    )
    assert src == "self-signed"
    assert "BEGIN CERTIFICATE" in cert and "PRIVATE KEY" in key


def test_xui_sub_hostname():
    assert xui.xui_sub_hostname({"domain": "https://Sub.Example.com:2096/sub/"}) == "sub.example.com"
    assert xui.xui_sub_hostname({"domain": "sub.example.com"}) == "sub.example.com"
    assert xui.xui_sub_hostname({"domain": "1.2.3.4"}) == ""
    assert xui.xui_sub_hostname({"domain": ""}) == ""
    assert xui.xui_sub_hostname(None) == ""


def test_host_points_to_this_server(monkeypatch):
    table = {"old.example.com": {"203.0.113.5"}, "new.example.com": {"203.0.113.5"},
             "elsewhere.example.com": {"198.51.100.9"}}
    monkeypatch.setattr(xui, "_resolve_ipv4", lambda h: table.get(h, set()))
    monkeypatch.setattr(xui, "detect_public_ip", lambda: "10.0.0.2")  # behind NAT
    assert xui.host_points_to_this_server("old.example.com", also_like="new.example.com")
    assert not xui.host_points_to_this_server("elsewhere.example.com", also_like="new.example.com")
    assert not xui.host_points_to_this_server("missing.example.com")
    monkeypatch.setattr(xui, "detect_public_ip", lambda: "198.51.100.9")
    assert xui.host_points_to_this_server("elsewhere.example.com")


def _certbot_domains(tmp_path, monkeypatch, old_host: str, points_here: bool) -> list[str]:
    import app.services.subscription_prefix as sp

    seen: dict = {}

    def fake_issue(domains, **_k):
        seen["domains"] = list(domains)
        return {"ok": False, "domains": domains, "error": "test"}

    monkeypatch.setattr(sp, "try_certbot_issue", fake_issue)
    monkeypatch.setattr(sp, "write_subscription_prefix_env", lambda base: False)
    monkeypatch.setattr(sp, "apply_subscription_prefix_sqlite", lambda *a, **k: False)
    monkeypatch.setattr(xui, "PASARGUARD_ENV", tmp_path / "missing.env")
    monkeypatch.setattr(xui, "host_points_to_this_server", lambda *a, **k: points_here)
    mig = xui.XuiMigrator(MigrationJob(job_id="p4"), {})
    mig._apply_redirect_public_base(
        {"redirect_domain": "new.example.com", "redirect_port": 8000,
         "redirect_scheme": "https", "enable_certbot": True},
        tmp_path / "db.sqlite3", "sqlite", old_sub_host=old_host,
    )
    return seen["domains"]


def test_certbot_adds_old_domain_only_when_it_points_here(tmp_path, monkeypatch):
    assert _certbot_domains(tmp_path, monkeypatch, "old.example.com", True) == [
        "new.example.com", "old.example.com",
    ]
    assert _certbot_domains(tmp_path, monkeypatch, "old.example.com", False) == ["new.example.com"]
    assert _certbot_domains(tmp_path, monkeypatch, "", True) == ["new.example.com"]


def test_https_links_never_installed_as_plain_http(tmp_path, monkeypatch):
    """want_tls + no cert anywhere → never call install with empty TLS."""
    calls: list[dict] = []

    async def fake_install(_m, _mapping, **kw):
        calls.append(kw)
        return True, ""

    monkeypatch.setattr(ro, "install_pg_redirect", fake_install)
    monkeypatch.setattr(ro, "resolve_redirect_tls", lambda **k: ("", "", ""))
    monkeypatch.setattr(
        ro, "generate_self_signed_pem",
        lambda *a, **k: ("-----BEGIN CERTIFICATE-----", "-----BEGIN PRIVATE KEY-----"),
    )
    monkeypatch.setattr(xui, "PASARGUARD_ENV", tmp_path / "missing.env")
    mapping = tmp_path / "m.json"
    mapping.write_text('{"mappings": {}}', encoding="utf-8")
    mig = xui.XuiMigrator(MigrationJob(job_id="p4b"), {})
    ok, _err = asyncio.run(mig._install_redirect_server(
        mapping, listen_port=2096, redirect_domain="https://x:8000",
        ssl_wanted=True, work_dir=tmp_path,
    ))
    assert ok
    assert len(calls) == 1 and calls[0]["ssl_cert"].startswith("-----BEGIN")
    assert mig._redirect_tls_src == "self-signed"


def test_plain_http_links_stay_http(tmp_path, monkeypatch):
    calls: list[dict] = []

    async def fake_install(_m, _mapping, **kw):
        calls.append(kw)
        return True, ""

    monkeypatch.setattr(ro, "install_pg_redirect", fake_install)
    monkeypatch.setattr(xui, "PASARGUARD_ENV", tmp_path / "missing.env")
    mapping = tmp_path / "m.json"
    mapping.write_text('{"mappings": {}}', encoding="utf-8")
    mig = xui.XuiMigrator(MigrationJob(job_id="p4c"), {})
    ok, _ = asyncio.run(mig._install_redirect_server(
        mapping, listen_port=2096, redirect_domain="https://x:8000", ssl_wanted=False,
        work_dir=tmp_path,
    ))
    assert ok and calls[0]["ssl_cert"] == "" and mig._redirect_tls_src == "none"
