import atexit
import functools
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from app.services import certificates as C


@functools.cache
def _issuer():
    folder = Path(tempfile.mkdtemp(prefix="pgclock-ca-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    _self_signed(folder, "Test CA")
    return folder / "fullchain.pem", folder / "privkey.pem"


def make_pair(folder, cn, cert="fullchain.pem", key="privkey.pem", days="30"):
    folder.mkdir(parents=True, exist_ok=True)
    ca, ca_key = _issuer()
    subprocess.run(
        ["openssl", "req", "-x509", "-CA", str(ca), "-CAkey", str(ca_key), "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
         "-keyout", str(folder / key), "-out", str(folder / cert), "-days", days,
         "-subj", f"/CN={cn}", "-addext", f"subjectAltName=DNS:{cn}"],
        check=True, capture_output=True,
    )
    return folder / cert, folder / key


def config(cert, key, name=""):
    return {"inbounds": [{"streamSettings": {"tlsSettings": {
        "serverName": name, "certificates": [{"certificateFile": str(cert), "keyFile": str(key)}]}}}]}


def entry(cfg):
    return next(C.certificate_entries(cfg))[0]


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "PASARGUARD_DATA", tmp_path / "pg")
    monkeypatch.setattr("app.services.env_migration.PASARGUARD_DATA", tmp_path / "pg")
    return tmp_path / "pg"


def run(cfg, tmp_path, uploads=()):
    return C.transfer(cfg, upload_roots=uploads, known_roots=[tmp_path / "known"])


def test_pair_outside_the_container_is_copied(tmp_path, data):
    cert, key = make_pair(tmp_path / "etc" / "a.com", "a.com")
    cfg = config(cert, key)
    assert run(cfg, tmp_path)["copied"] == ["a.com"]
    assert entry(cfg)["certificateFile"] == "/var/lib/pasarguard/certs/a.com/fullchain.pem"
    assert C.pair_ok(data / "certs/a.com/fullchain.pem", data / "certs/a.com/privkey.pem")
    assert (data / "certs/a.com/privkey.pem").stat().st_mode & 0o777 == 0o600


def test_valid_pair_in_place_is_left_alone(tmp_path, data):
    make_pair(data / "certs" / "x", "a.com", "c.pem", "k.pem")
    cfg = config("/var/lib/pasarguard/certs/x/c.pem", "/var/lib/pasarguard/certs/x/k.pem")
    assert run(cfg, tmp_path)["ok"] == ["a.com"]
    assert entry(cfg)["certificateFile"].endswith("/x/c.pem")


def test_file_from_the_upload_wins_by_longest_path(tmp_path, data):
    up = tmp_path / "up"
    make_pair(up / "certs" / "b.com", "b.com")
    make_pair(up / "certs" / "a.com", "a.com")
    cfg = config("/var/lib/other/certs/b.com/fullchain.pem", "/var/lib/other/certs/b.com/privkey.pem")
    assert run(cfg, tmp_path, [up])["copied"] == ["b.com"]


def test_two_certificates_of_one_domain_do_not_overwrite_each_other(tmp_path, data):
    a = make_pair(tmp_path / "1", "a.com")
    b = make_pair(tmp_path / "2", "a.com")
    cfg = {"inbounds": [config(*a), config(*b)]}
    run(cfg, tmp_path)
    paths = [e["certificateFile"] for e, _ in C.certificate_entries(cfg)]
    assert len(set(paths)) == 2


def test_mismatched_key_falls_back_to_the_right_pair_of_that_domain(tmp_path, data):
    cert, _ = make_pair(tmp_path / "etc", "a.com")
    _, wrong = make_pair(tmp_path / "other", "z.com")
    make_pair(tmp_path / "known" / "a.com", "a.com")
    cfg = config(cert, wrong, "a.com")
    assert run(cfg, tmp_path)["replaced"] == ["a.com"]


def test_missing_certificate_gets_a_stand_in_and_is_reported(tmp_path, data):
    cfg = config("/etc/letsencrypt/live/gone.com/fullchain.pem", "/etc/letsencrypt/live/gone.com/privkey.pem")
    assert run(cfg, tmp_path)["self_signed"] == ["gone.com"]
    assert C.pair_ok(data / "certs/gone.com/fullchain.pem", data / "certs/gone.com/privkey.pem")


def test_stand_in_is_reported_again_and_never_beats_a_real_certificate(tmp_path, data):
    lost = ("/etc/letsencrypt/live/gone.com/fullchain.pem", "/etc/letsencrypt/live/gone.com/privkey.pem")
    run(config(*lost), tmp_path)
    assert run(config(*lost), tmp_path)["self_signed"] == ["gone.com"]
    assert (data / "certs/gone.com/privkey.pem").is_file()
    real = make_pair(tmp_path / "known" / "x", "gone.com", days="5")
    assert C.find_pair("gone.com", [data / "certs", tmp_path / "known"]) == real


def test_stand_in_of_an_inbound_is_not_the_old_panels_certificate(tmp_path, data, monkeypatch):
    from app.services.migrators import panel_import as pi

    monkeypatch.setattr(pi, "PASARGUARD_DATA", data)
    monkeypatch.setattr(C, "KNOWN_ROOTS", ())
    _self_signed(data / "certs/sub.a.com", "sub.a.com")
    migrator = pi.PanelImportMigrator.__new__(pi.PanelImportMigrator)
    old = {"domain": "sub.a.com", "more_domains": ["sub.a.com"]}
    assert not migrator._old_link_certificate(old, []) and not migrator._more_certificates(old, [])
    # One the old panel itself used counts, although the stand-in is there too.
    _self_signed(tmp_path / "old", "sub.a.com")
    assert migrator._old_link_certificate(old, [tmp_path / "old"])[0].is_relative_to(tmp_path / "old")


@pytest.mark.parametrize("found", [True, False])
def test_marzban_certificate_outside_the_certs_folder(tmp_path, data, monkeypatch, found):
    """PasarGuard does not start while .env names a file that is not there."""
    from types import SimpleNamespace

    from app.services.env_migration import read_env_var
    from app.services.migrators import marzban as mz

    env = tmp_path / "env"
    env.write_text('XRAY_SUBSCRIPTION_URL_PREFIX="https://sub.a.com"\nUVICORN_SSL_CERTFILE="/var/lib/pasarguard/cert.pem"\n'
                   'UVICORN_SSL_KEYFILE="/var/lib/pasarguard/key.pem"\n')
    monkeypatch.setattr(mz, "PASARGUARD_ENV", env)
    monkeypatch.setattr(mz, "PASARGUARD_DATA", data)
    monkeypatch.setattr(C, "KNOWN_ROOTS", ())
    upload = tmp_path / "upload"
    if found:
        make_pair(upload, "sub.a.com", cert="cert.pem", key="key.pem")
    migrator = mz.MarzbanMigrator.__new__(mz.MarzbanMigrator)
    migrator.job = SimpleNamespace(log=lambda _m: None)
    migrator._settle_panel_certificate([upload])
    cert = read_env_var(env.read_text(), "UVICORN_SSL_CERTFILE")
    assert migrator._panel_certificate_lost is not found
    if found:
        assert cert == "/var/lib/pasarguard/certs/sub.a.com/fullchain.pem"
        assert C.pair_ok(data / "certs/sub.a.com/fullchain.pem", data / "certs/sub.a.com/privkey.pem")
    else:
        assert not cert


def test_non_certificate_files_are_never_copied(tmp_path, data):
    secret = tmp_path / "shadow"
    secret.write_text("root:x")
    cfg = config(secret, secret, "a.com")
    run(cfg, tmp_path)
    assert all(b"root:x" not in p.read_bytes() for p in data.rglob("*") if p.is_file())


def test_wildcard_covers_subdomain(tmp_path, data):
    make_pair(tmp_path / "known" / "w", "*.a.com")
    cfg = config("/gone/c.pem", "/gone/k.pem", "vpn.a.com")
    assert run(cfg, tmp_path)["replaced"] == ["vpn.a.com"]


def test_env_never_mixes_files_of_two_certificates(data):
    """certs/ of several domains: the key must belong to the chosen certificate."""
    from app.services.env_migration import align_ssl_env_to_disk, read_env_var

    make_pair(data / "certs" / "a.com", "a.com", days="10", key="a.key")
    make_pair(data / "certs" / "b.com", "b.com", days="90")
    text = (
        'UVICORN_SSL_CERTFILE="/etc/letsencrypt/live/a.com/fullchain.pem"\n'
        'UVICORN_SSL_KEYFILE="/etc/letsencrypt/live/a.com/privkey.pem"\n'
    )
    out = align_ssl_env_to_disk(text)
    assert read_env_var(out, "UVICORN_SSL_CERTFILE") == "/var/lib/pasarguard/certs/a.com/fullchain.pem"
    assert read_env_var(out, "UVICORN_SSL_KEYFILE") == "/var/lib/pasarguard/certs/a.com/a.key"


def test_env_loses_ssl_when_the_key_is_wrong(data):
    from app.services.env_migration import align_ssl_env_to_disk

    make_pair(data / "certs" / "a.com", "a.com")
    make_pair(data / "x", "b.com")
    (data / "x" / "privkey.pem").replace(data / "certs" / "a.com" / "privkey.pem")
    base = "/var/lib/pasarguard/certs/a.com"
    out = align_ssl_env_to_disk(f'UVICORN_SSL_CERTFILE="{base}/fullchain.pem"\nUVICORN_SSL_KEYFILE="{base}/privkey.pem"\n')
    assert "UVICORN_SSL" not in out


def _self_signed(folder, name):
    import subprocess

    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj", f"/CN={name}",
                    "-keyout", str(folder / "privkey.pem"), "-out", str(folder / "fullchain.pem")],
                   check=True, capture_output=True)


def test_self_signed_inbound_certificate_never_becomes_the_panels(tmp_path, monkeypatch):
    from app.services import env_migration as em

    monkeypatch.setattr(em, "PASARGUARD_DATA", tmp_path)
    _self_signed(tmp_path / "certs/inbound", "inbound")
    assert "UVICORN_SSL_CERTFILE=" not in em.align_ssl_env_to_disk('UVICORN_PORT="8000"\n')
    # The panel's own self-signed one stays, declared the way the panel accepts it.
    own = "/var/lib/pasarguard/certs/inbound"
    text = em.align_ssl_env_to_disk(
        f'UVICORN_SSL_CERTFILE="{own}/fullchain.pem"\nUVICORN_SSL_KEYFILE="{own}/privkey.pem"\nUVICORN_SSL_CA_TYPE="public"\n')
    assert em.read_env_var(text, "UVICORN_SSL_CA_TYPE") == "private"


def test_crash_loop_on_certificate_is_not_a_running_upgrade():
    from app.services.pasarguard_ops import _alembic_bootstrap_active

    log = ("INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.\n"
           "Traceback (most recent call last):\n  in validate_cert_and_key\n"
           "ValueError: The certificate is self-signed and not issued by a trusted CA.\n"
           "INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.\n")
    assert not _alembic_bootstrap_active(log, started_at=0, now=5)


def test_a_file_name_shared_by_two_domains_is_never_guessed(data):
    from app.services.env_migration import _resolve_ssl_cert_path

    for name in ("a.com", "b.com"):
        make_pair(data / "certs" / name, name)
    assert _resolve_ssl_cert_path("/etc/letsencrypt/live/b.com/privkey.pem") == data / "certs/b.com/privkey.pem"
    assert not _resolve_ssl_cert_path("/etc/letsencrypt/live/c.com/privkey.pem").is_file()


def test_restore_gives_no_certificate_to_a_panel_that_had_none(data):
    """Else the panel turns to https while every link and proxy still uses http."""
    from app.services.env_migration import sanitize_ssl_env

    make_pair(data / "certs" / "a.com", "a.com")
    assert "UVICORN_SSL" not in sanitize_ssl_env('UVICORN_PORT="8000"\n')


def test_redirect_follows_the_panel_to_https():
    from tools.pg_redirect.base_url import resolve_from_env_text

    tls = 'UVICORN_SSL_CERTFILE="/c"\nUVICORN_SSL_KEYFILE="/k"\n'
    env = 'UVICORN_PORT = 8000\nSUBSCRIPTION_URL_PREFIX="{}"\n'
    assert resolve_from_env_text(env.format("http://1.2.3.4:8000") + tls) == "https://1.2.3.4:8000"
    assert resolve_from_env_text(env.format("http://1.2.3.4:8000")) == "http://1.2.3.4:8000"
    assert resolve_from_env_text(env.format("http://a.com") + tls) == "http://a.com"  # a proxy in front
