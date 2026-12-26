"""Old links are sent to an address the panel really answers on."""
import pytest

import app.services.migrators.import_base as base_mod
import app.services.subscription_prefix as sp
from app.services.migrators import panel_import
from app.services.migrators.base import MigrationJob

CERT = 'UVICORN_SSL_CERTFILE="/c.pem"\nUVICORN_SSL_KEYFILE="/k.pem"\n'


@pytest.mark.parametrize("env, params, wanted", [
    ("UVICORN_PORT=8000\n", {}, "http://203.0.113.5:8000"),
    ("UVICORN_PORT=8443\n" + CERT, {}, "https://203.0.113.5:8443"),
    ('SUBSCRIPTION_URL_PREFIX="https://sub.example.com"\n', {}, "https://sub.example.com"),
    ("UVICORN_PORT=9000\n", {"redirect_domain": "new.example.com"}, "http://new.example.com:9000"),
    ("", {"redirect_domain": "new.example.com", "redirect_port": 443}, "https://new.example.com:443"),
    ("", {"redirect_domain": "https://new.example.com:8443"}, "https://new.example.com:8443"),
    ("", {"enable_certbot": True}, "https://203.0.113.5:8000"),
])
def test_base(tmp_path, monkeypatch, env, params, wanted):
    path = tmp_path / ".env"
    path.write_text(env)
    monkeypatch.setattr(base_mod, "PASARGUARD_ENV", path)
    monkeypatch.setattr("app.services.pg_access._server_ip", lambda: "203.0.113.5")
    monkeypatch.setattr(sp, "write_subscription_prefix_env", lambda _b: True)
    monkeypatch.setattr(sp, "apply_subscription_prefix_sqlite", lambda *_a, **_k: False)
    monkeypatch.setattr(sp, "try_certbot_issue", lambda d, **_k: {"ok": True, "domains": d})
    mig = panel_import.PanelImportMigrator(MigrationJob(), {})
    assert mig._apply_redirect_public_base(params, tmp_path / "x", "sqlite")["base"] == wanted


@pytest.mark.parametrize("env, base, local", [
    ("", "http://1.2.3.4:8000", True), (CERT, "https://1.2.3.4:8000", False), ("", "https://behind.proxy", False),
])
def test_a_panel_without_certificate_is_reported(tmp_path, monkeypatch, env, base, local):
    path = tmp_path / ".env"
    path.write_text(env)
    monkeypatch.setattr(panel_import, "PASARGUARD_ENV", path)
    assert panel_import.PanelImportMigrator._panel_local_only(base) is local
