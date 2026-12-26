"""Tests for 3x-ui DB resolution (bundle workspace vs file vs zip)."""

import asyncio
import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.migrators.import_base import (
    normalize_subscription_mapping,
    _subscription_path_only,
)
from app.services.migrators.base import MigrationJob
from app.services.migrators.panel_import import PanelImportMigrator


def _make_xui_db(path: Path, clients: int = 1, inbounds: int = 1) -> Path:
    """Legacy 3x-ui layout with the columns the migrator actually reads."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE inbounds ("
        "id INTEGER PRIMARY KEY, remark TEXT, port INTEGER, protocol TEXT, "
        "tag TEXT, settings TEXT, stream_settings TEXT)"
    )
    conn.execute(
        "CREATE TABLE client_traffics (id INTEGER PRIMARY KEY, email TEXT, inbound_id INTEGER)"
    )
    for i in range(inbounds):
        conn.execute(
            "INSERT INTO inbounds VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                i + 1,
                f"in{i}",
                2000 + i,
                "vless",
                f"inbound-{i + 1}",
                json.dumps({"clients": []}),
                json.dumps({"network": "tcp", "security": "none"}),
            ),
        )
    for i in range(clients):
        conn.execute(
            "INSERT INTO client_traffics VALUES (?, ?, ?)",
            (i + 1, f"u{i}@t.com", 1),
        )
    conn.commit()
    conn.close()
    return path


def _make_pg_sqlite(path: Path, users: int = 1, inbounds: int = 1, core_configs: int = 1) -> Path:
    """PasarGuard-shaped SQLite with the columns post-migrate steps touch."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, proxy_settings TEXT, admin_id INTEGER)"
    )
    conn.execute(
        "CREATE TABLE admins (id INTEGER PRIMARY KEY, username TEXT, hashed_password TEXT)"
    )
    conn.execute(
        "CREATE TABLE hosts (id INTEGER PRIMARY KEY, remark TEXT, address TEXT, port INTEGER, "
        "inbound_tag TEXT, security TEXT, fingerprint TEXT, priority INTEGER, is_disabled INTEGER, "
        "random_user_agent INTEGER, use_sni_as_host INTEGER, status TEXT, path TEXT, sni TEXT, "
        "host TEXT, alpn TEXT)"
    )
    conn.execute("CREATE TABLE inbounds (id INTEGER PRIMARY KEY, tag TEXT)")
    conn.execute("CREATE TABLE core_configs (id INTEGER PRIMARY KEY, config TEXT)")
    for table in ("nodes", "groups"):
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for i in range(users):
        conn.execute(
            "INSERT INTO users (id, username, proxy_settings) VALUES (?, ?, ?)",
            (i + 1, f"u{i}@t.com", json.dumps({})),
        )
    for i in range(inbounds):
        conn.execute(
            "INSERT INTO inbounds (id, tag) VALUES (?, ?)", (i + 1, f"inbound-{i + 1}")
        )
    for i in range(core_configs):
        conn.execute(
            "INSERT INTO core_configs (id, config) VALUES (?, ?)",
            (i + 1, json.dumps({"inbounds": []})),
        )
    if users or inbounds:
        conn.execute("INSERT INTO groups VALUES (1)")
    conn.commit()
    conn.close()
    return path


def test_normalize_subscription_mapping_strips_query():
    """Clients hit /sub/{subId}; upstream mapping used /sub/{id}?name={id} → 404."""
    with tempfile.TemporaryDirectory() as tmp:
        mapping = Path(tmp) / "m.json"
        mapping.write_text(
            json.dumps({
                "mappings": {
                    "u1": {
                        "old_subscription_url": "/sub/abc123?name=abc123",
                        "new_subscription_url": "/sub/newtoken",
                    },
                    "u2": {
                        "old_subscription_url": "https://x.example:2096/sub/zz?name=zz",
                        "new_subscription_url": "sub/other",
                    },
                }
            }),
            encoding="utf-8",
        )
        normalize_subscription_mapping(mapping)
        data = json.loads(mapping.read_text(encoding="utf-8"))
        assert data["mappings"]["u1"]["old_subscription_url"] == "/sub/abc123"
        assert data["mappings"]["u2"]["old_subscription_url"] == "/sub/zz"
        assert data["mappings"]["u2"]["new_subscription_url"] == "/sub/other"
        assert _subscription_path_only("/sub/a?name=a") == "/sub/a"


def test_install_redirect_uses_native_pg_redirect():
    """Wizard installs bundled pg-redirect (no GitHub binary download)."""
    async def _run():
        job = MigrationJob(job_id="redir1")
        migrator = PanelImportMigrator(job, {})
        seen = []

        async def _fake_cmd(self, cmd, cwd=None, timeout=600):
            seen.append(cmd)
            return True, "ok"

        with tempfile.TemporaryDirectory() as tmp:
            mapping = Path(tmp) / "subscription_url_mapping.json"
            mapping.write_text(
                json.dumps({
                    "mappings": {
                        "a": {
                            "old_subscription_url": "/sub/tok?name=tok",
                            "new_subscription_url": "/sub/new",
                        }
                    }
                }),
                encoding="utf-8",
            )
            tools = Path(tmp) / "tools"
            pkg = tools / "pg_redirect"
            # Minimal stub package so bundled_pg_redirect_src finds something;
            # install script is mocked via _run_cmd.
            real = Path(__file__).resolve().parents[1] / "tools" / "pg_redirect"
            import shutil
            shutil.copytree(real, pkg)

            with patch("app.services.redirect_ops.TOOLS_DIR", tools), \
                 patch("app.services.redirect_ops.BASE_DIR", Path(tmp)), \
                 patch.object(PanelImportMigrator, "_run_cmd", _fake_cmd):
                ok, err = await migrator._install_redirect_server(
                    mapping,
                    listen_port=2096,
                    redirect_domain="http://10.0.0.1:8000",
                )
            assert ok and not err
            blob = " ".join(
                c if isinstance(c, str) else " ".join(c) for c in seen
            )
            assert "pg-redirect" in blob
            assert "/opt/pg-redirect" in blob
            assert "github.com/PasarGuard/migrations/releases" not in blob
            data = json.loads(mapping.read_text(encoding="utf-8"))
            assert data["mappings"]["a"]["old_subscription_url"] == "/sub/tok"
            cfg = json.loads(
                (mapping.parent / "pg-redirect-config.json").read_text(encoding="utf-8")
            )
            assert cfg["port"] == 2096
            assert cfg["redirect_base"] == "http://10.0.0.1:8000"

    asyncio.run(_run())


def test_install_redirect_http_when_xui_had_no_sub_tls():
    """Old http://sub links: plain HTTP even if PasarGuard URL is https://."""
    async def _run():
        job = MigrationJob(job_id="redir2")
        migrator = PanelImportMigrator(job, {})
        installs = []

        async def _fake_install(migrator, mapping, **kwargs):
            installs.append(kwargs)
            return True, ""

        with tempfile.TemporaryDirectory() as tmp:
            mapping = Path(tmp) / "subscription_url_mapping.json"
            mapping.write_text(
                json.dumps({
                    "mappings": {
                        "a": {
                            "old_subscription_url": "/sub/tok",
                            "new_subscription_url": "/sub/new",
                        }
                    }
                }),
                encoding="utf-8",
            )
            with patch(
                "app.services.redirect_ops.install_pg_redirect", _fake_install,
            ):
                ok, err = await migrator._install_redirect_server(
                    mapping,
                    listen_port=2096,
                    redirect_domain="https://10.0.0.1:8000",
                    ssl_cert="/root/cert/ip/fullchain.pem",
                    ssl_key="/root/cert/ip/privkey.pem",
                    ssl_wanted=False,
                )
            assert ok and not err
            assert len(installs) == 1
            assert not installs[0].get("ssl_cert")
            assert not installs[0].get("ssl_key")

    asyncio.run(_run())


def test_install_redirect_retries_self_signed_when_https_required():
    """When old links need HTTPS, never silent-HTTP; retry self-signed instead."""
    async def _run():
        job = MigrationJob(job_id="redir3")
        migrator = PanelImportMigrator(job, {})
        installs = []

        async def _fake_install(migrator, mapping, **kwargs):
            installs.append(kwargs)
            # Never a plain-HTTP attempt when old links are https://
            assert kwargs.get("ssl_cert") == "SELF_CERT"
            return True, ""

        async def _fake_active(_migrator):
            return False

        with tempfile.TemporaryDirectory() as tmp:
            mapping = Path(tmp) / "subscription_url_mapping.json"
            mapping.write_text(
                json.dumps({
                    "mappings": {
                        "a": {
                            "old_subscription_url": "/sub/tok",
                            "new_subscription_url": "/sub/new",
                        }
                    }
                }),
                encoding="utf-8",
            )
            with patch(
                "app.services.redirect_ops.install_pg_redirect", _fake_install,
            ), patch(
                "app.services.redirect_ops.pg_redirect_is_active", _fake_active,
            ), patch(
                "app.services.redirect_ops.resolve_redirect_tls",
                return_value=("", "", ""),
            ), patch(
                "app.services.redirect_ops.generate_self_signed_pem",
                return_value=("SELF_CERT", "SELF_KEY"),
            ):
                ok, err = await migrator._install_redirect_server(
                    mapping,
                    listen_port=2096,
                    redirect_domain="https://10.0.0.1:8000",
                    ssl_wanted=True,
                    work_dir=Path(tmp),
                )
            assert ok and not err
            # No cert anywhere → straight to self-signed (no empty-TLS install first)
            assert len(installs) == 1
            assert installs[0]["ssl_cert"] == "SELF_CERT"

    asyncio.run(_run())


def test_resolve_redirect_tls_prefers_pasarguard_over_xui():
    from app.services.redirect_ops import resolve_redirect_tls

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        pg_cert = root / "pg.crt"
        pg_key = root / "pg.key"
        xui_cert = root / "xui.crt"
        xui_key = root / "xui.key"
        pg_cert.write_text("-----BEGIN CERTIFICATE-----\nPG\n-----END CERTIFICATE-----\n")
        pg_key.write_text("-----BEGIN PRIVATE KEY-----\nPGK\n-----END PRIVATE KEY-----\n")
        xui_cert.write_text("-----BEGIN CERTIFICATE-----\nXUI\n-----END CERTIFICATE-----\n")
        xui_key.write_text("-----BEGIN PRIVATE KEY-----\nXUIK\n-----END PRIVATE KEY-----\n")
        env = (
            f"UVICORN_SSL_CERTFILE={pg_cert}\n"
            f"UVICORN_SSL_KEYFILE={pg_key}\n"
        )
        cert, key, src = resolve_redirect_tls(
            cert_path=str(xui_cert),
            key_path=str(xui_key),
            env_text=env,
            want_ssl=True,
            work_dir=root,
        )
        assert src == "pasarguard-uvicorn-ssl"
        assert "PG" in cert
        assert "PGK" in key


def test_build_runtime_config_accepts_embedded_pem():
    """PasarGuard may store fullchain PEM in UVICORN_SSL_* — must not Path().is_file() it."""
    from app.services.redirect_ops import build_runtime_config

    # Long-ish PEM blob (Errno 36 repro when treated as filename)
    cert = "-----BEGIN CERTIFICATE-----\n" + ("A" * 4000) + "\n-----END CERTIFICATE-----\n"
    key = "-----BEGIN PRIVATE KEY-----\n" + ("B" * 2000) + "\n-----END PRIVATE KEY-----\n"
    cfg = build_runtime_config(
        listen_port=2096,
        redirect_base="https://10.0.0.1:8000",
        ssl_cert=cert,
        ssl_key=key,
    )
    assert cfg["ssl"]["enabled"] is True
    assert cfg["ssl"]["cert"].startswith("-----BEGIN CERTIFICATE-----")
    assert "AAAA" in cfg["ssl"]["cert"]


def test_normalize_target_db_aliases():
    from app.services.pasarguard_ops import normalize_target_db, mysql_client_bins

    assert normalize_target_db("postgres") == "postgresql"
    assert normalize_target_db("timescale") == "timescaledb"
    assert normalize_target_db("maria") == "mariadb"
    assert normalize_target_db("MySQL") == "mysql"
    assert mysql_client_bins("mariadb", "mariadb")[0] == "mariadb"
    assert mysql_client_bins("mysql", "mysql")[0] == "mysql"


def test_convert_landed_sqlite_syncs_mysql_and_finalizes_env():
    """Regression: panel Access denied pasarguard after copy-as-root."""
    asyncio.run(_assert_convert_for_target("mysql"))


def test_convert_landed_sqlite_for_all_server_engines():
    """sqlite→mysql/mariadb/postgresql/timescaledb all finalize .env + sync roles."""
    for engine in ("mysql", "mariadb", "postgresql", "timescaledb"):
        asyncio.run(_assert_convert_for_target(engine))


async def _assert_convert_for_target(target_db: str, *, diverge_pg_secrets: bool = False):
    with tempfile.TemporaryDirectory() as tmp:
        pg_dir = Path(tmp) / "opt" / "pasarguard"
        data = Path(tmp) / "var" / "lib" / "pasarguard"
        pg_dir.mkdir(parents=True)
        data.mkdir(parents=True)
        land = data / "db.sqlite3"
        land.write_bytes(b"x")

        if target_db in ("mysql", "mariadb"):
            install_env = (
                f"SQLALCHEMY_DATABASE_URL="
                f'"mysql+asyncmy://pasarguard:appsecret@127.0.0.1:3306/pasarguard"\n'
                "DB_USER=pasarguard\n"
                "DB_PASSWORD=appsecret\n"
                "DB_NAME=pasarguard\n"
                "MYSQL_ROOT_PASSWORD=rootsecret\n"
            )
            url_needle = "mysql+asyncmy://"
            secret = "rootsecret"
            port = "3306"
            admin_user = "root"
        else:
            # When POSTGRES_PASSWORD != DB_PASSWORD, sync + finalize must both
            # use POSTGRES_PASSWORD (was a restart-loop bug if sync used DB_PASSWORD).
            db_pwd = "appsecret" if diverge_pg_secrets else "pgsecret"
            pg_pwd = "rootsecret" if diverge_pg_secrets else "pgsecret"
            install_env = (
                f"SQLALCHEMY_DATABASE_URL="
                f'"postgresql+asyncpg://pasarguard:{db_pwd}@127.0.0.1:5432/pasarguard"\n'
                "DB_USER=pasarguard\n"
                f"DB_PASSWORD={db_pwd}\n"
                "DB_NAME=pasarguard\n"
                "POSTGRES_USER=postgres\n"
                f"POSTGRES_PASSWORD={pg_pwd}\n"
            )
            url_needle = "postgresql+asyncpg://"
            secret = pg_pwd
            port = "5432"
            admin_user = "postgres"

        (pg_dir / ".env").write_text(install_env, encoding="utf-8")

        job = MigrationJob(job_id=f"conv-{target_db}")
        migrator = PanelImportMigrator(job, {"target_db": target_db})
        calls = {
            "mysql_sync": 0,
            "pg_sync": 0,
            "cross": 0,
            "cross_tgt": None,
            "pg_sync_password": None,
        }

        async def _fake_cross(migrator, path, src, tgt):
            calls["cross"] += 1
            calls["cross_tgt"] = tgt
            migrator.params = {
                "target_db": tgt,
                "_resolved_target_conn": {
                    "user": admin_user,
                    "password": secret,
                    "database": "pasarguard",
                    "host": "127.0.0.1",
                    "port": port,
                    "db_type": tgt,
                },
            }

        async def _fake_mysql_sync(migrator, db_type, admin, **kw):
            calls["mysql_sync"] += 1
            assert db_type == target_db
            assert kw.get("app_user") == "pasarguard"
            assert kw.get("password") == secret

        async def _fake_pg_sync(migrator, db_type, admin, env_text=None, **kw):
            calls["pg_sync"] += 1
            assert db_type == target_db
            calls["pg_sync_password"] = kw.get("password")
            assert kw.get("password") == secret, (
                "PG role sync must use the same password finalize writes "
                f"(got {kw.get('password')!r}, want {secret!r})"
            )

        async def _fake_resolve(migrator, db_type, env_text=None):
            return {
                "user": admin_user,
                "password": secret,
                "database": "pasarguard",
                "db_type": db_type,
            }

        with patch("app.services.migrators.import_base.PASARGUARD_DIR", pg_dir), \
             patch("app.services.migrators.import_base.PASARGUARD_DATA", data), \
             patch("app.services.migrators.import_base.PASARGUARD_ENV", pg_dir / ".env"), \
             patch("app.services.migrators.import_base.run_cross_db_migration", _fake_cross), \
             patch(
                 "app.services.db_auth.resolve_live_admin_connection",
                 _fake_resolve,
             ), \
             patch(
                 "app.services.db_auth.sync_mysql_roles_to_password",
                 _fake_mysql_sync,
             ), \
             patch(
                 "app.services.db_auth.sync_postgres_roles_to_app_password",
                 _fake_pg_sync,
             ):
            await migrator._convert_landed_sqlite_to_target(
                land, target_db, install_env,
            )

        assert calls["cross"] == 1
        assert calls["cross_tgt"] == target_db
        if target_db in ("mysql", "mariadb"):
            assert calls["mysql_sync"] == 1
            assert calls["pg_sync"] == 0
        else:
            assert calls["pg_sync"] == 1
            assert calls["mysql_sync"] == 0
            assert calls["pg_sync_password"] == secret
        env_now = (pg_dir / ".env").read_text(encoding="utf-8")
        assert url_needle in env_now
        assert "pasarguard" in env_now
        assert secret in env_now
        assert not land.exists()
        assert list(data.glob("db.sqlite3.pre-convert-*.bak"))


def test_convert_landed_sqlite_pg_diverged_secrets_align():
    """POSTGRES_PASSWORD != DB_PASSWORD must not desync role vs panel URL."""
    asyncio.run(_assert_convert_for_target("postgresql", diverge_pg_secrets=True))
    asyncio.run(_assert_convert_for_target("timescaledb", diverge_pg_secrets=True))


def test_abort_if_post_convert_gaps():
    job = MigrationJob(job_id="gaps")
    m = PanelImportMigrator(job, {"target_db": "postgresql"})
    try:
        m._abort_if_post_convert_gaps({"users": 3, "inbounds": 0, "core_configs": 1})
        raise AssertionError("expected inbounds abort")
    except RuntimeError as e:
        assert "inbounds=0" in str(e)
    try:
        m._abort_if_post_convert_gaps({"users": 3, "inbounds": 1, "core_configs": 0})
        raise AssertionError("expected core_configs abort")
    except RuntimeError as e:
        assert "core_configs=0" in str(e)
    m._abort_if_post_convert_gaps({"users": 3, "inbounds": 1, "core_configs": 1})


def test_run_cmd_shell_string_uses_subprocess_shell():
    """Regression: db_auth MySQL probe passes shell strings; must not char-split exec."""
    async def _run():
        job = MigrationJob(job_id="shell1")
        migrator = PanelImportMigrator(job, {})

        class FakeProc:
            returncode = 0
            stdout = None

            def __init__(self):
                self._done = False

            async def wait(self):
                return 0

            def kill(self):
                pass

        calls = {"shell": 0, "exec": 0}

        async def fake_shell(cmd, **kwargs):
            calls["shell"] += 1
            assert isinstance(cmd, str)
            assert "docker compose exec" in cmd
            proc = FakeProc()

            class Out:
                async def read(self, _size=-1):
                    return b""

            proc.stdout = Out()
            return proc

        async def fake_exec(*args, **kwargs):
            calls["exec"] += 1
            raise AssertionError("shell string must not use create_subprocess_exec")

        with patch("asyncio.create_subprocess_shell", fake_shell), \
             patch("asyncio.create_subprocess_exec", fake_exec):
            ok, _ = await migrator._run_cmd(
                'cd "/opt/pasarguard" && docker compose exec -T mysql mysql -u root -p"x" -N -e "SELECT 1"',
                timeout=5,
            )
        assert ok
        assert calls["shell"] == 1
        assert calls["exec"] == 0
        # Must not log character-spaced command
        assert not any("$ c d" in line for line in job.logs)

    asyncio.run(_run())
