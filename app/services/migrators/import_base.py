"""3x-ui → PasarGuard migration using official PasarGuard/migrations tool.

Always converts to SQLite first. If target_db is not sqlite, runs two-phase
engine to copy head→head into the requested engine.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
from pathlib import Path
from urllib.parse import urlparse

from app.config import PASARGUARD_DIR, PASARGUARD_DATA, PASARGUARD_ENV, BACKUP_DIR
from app.services.public_ip import public_ip
from app.services.migrators.base import BaseMigrator
from app.services.pasarguard_ops import safe_start_pasarguard, normalize_target_db
from app.services.native_migration import run_cross_db_migration
from app.services.env_migration import (
    env_points_to_db,
    finalize_pasarguard_env_after_restore,
    parse_sqlalchemy_url,
    read_env_var,
)

XUI_AUTH_HEAL_ENV = "PG_XUI_AUTH_HEAL"


def xui_auth_heal_enabled() -> bool:
    """Kill switch for the x-ui PostgreSQL auth repair (roles + PgBouncer)."""
    return os.environ.get(XUI_AUTH_HEAL_ENV, "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def parse_container_env(text: str) -> dict[str, str]:
    """Parse ``docker inspect`` environment output; later values win (runtime order)."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if key:
            out[key] = value
    return out


def pgbouncer_env_mismatch(
    container_env: dict[str, str],
    *,
    user: str,
    password: str,
    database: str,
) -> list[str]:
    """Credential keys where a running PgBouncer disagrees with the panel URL.

    PgBouncer builds its userlist from ``DB_USER``/``DB_PASSWORD`` when the
    container is *created*, and ``docker compose restart`` never re-reads .env.
    A stale container then rejects the panel with ``password authentication
    failed`` on port 6432 even though PostgreSQL itself accepts the password.
    Keys the image does not define are ignored (custom PgBouncer setups).
    """
    expected = {"DB_USER": user, "DB_PASSWORD": password, "DB_NAME": database}
    stale: list[str] = []
    for key, want in expected.items():
        if not want:
            continue
        have = container_env.get(key)
        if have is None or have == want:
            continue
        stale.append(key)
    return stale


def pg_probe_result(ok: bool, output: str) -> str:
    """Classify a TCP login probe as ``ok``, ``auth-failed`` or ``unusable``.

    A probe that cannot reach PostgreSQL at all (port not published, image
    without psql, docker error) must never be read as a wrong password —
    otherwise the wizard would rewrite role passwords over a broken probe.
    """
    if ok:
        return "ok"
    low = (output or "").lower()
    if "password authentication failed" in low or "no password supplied" in low:
        return "auth-failed"
    return "unusable"


# Postmaster start time is readable by any role and identical for every session
# of one server, so it tells two PostgreSQL instances apart; epoch keeps the text
# free of DateStyle/TimeZone differences between the two clients we compare.
PG_FINGERPRINT_SQL = "SELECT extract(epoch from pg_postmaster_start_time())::bigint"


def pg_auth_context_sql(role: str) -> str:
    """One line of ``password_encryption|stored verifier|host hba method``."""
    literal = (role or "").replace("'", "''")
    return (
        "SELECT current_setting('password_encryption') || '|' || "
        "coalesce((SELECT CASE WHEN rolpassword LIKE 'SCRAM-SHA-256%' THEN 'scram-sha-256' "
        "WHEN rolpassword LIKE 'md5%' THEN 'md5' ELSE 'other' END "
        f"FROM pg_authid WHERE rolname = '{literal}'), 'unknown') || '|' || "
        # pg_hba is first-match-wins, so read the first catch-all host rule.
        "coalesce((SELECT auth_method FROM pg_hba_file_rules WHERE type = 'host' "
        "AND address IN ('all', '0.0.0.0/0', '::/0') "
        "ORDER BY line_number LIMIT 1), 'unknown')"
    )


# Every command here shares one pipe for stdout and stderr, so docker warnings and
# image-pull chatter land in the same text as the query result: match the answer's
# own shape instead of trusting the first line.
_PG_CONTEXT_LINE = re.compile(r"^[a-z0-9-]+\|[a-z0-9-]+\|[a-z0-9-]+$")


def parse_pg_auth_context(text: str) -> dict[str, str]:
    """Parse the auth-context line; empty dict when PostgreSQL answered nothing."""
    for raw in (text or "").splitlines():
        line = raw.strip().lower()
        if _PG_CONTEXT_LINE.match(line):
            encryption, verifier, hba = line.split("|")
            return {"encryption": encryption, "verifier": verifier, "hba": hba}
    return {}


def _ordered(values: list[str | None]) -> list[str]:
    """Non-empty values without duplicates, first occurrence wins."""
    out: list[str] = []
    for value in values:
        if value and value not in out:
            out.append(value)
    return out


def pg_fingerprint_value(text: str) -> str:
    """The postmaster epoch out of psql output, ignoring docker's own noise."""
    for raw in reversed((text or "").splitlines()):
        line = raw.strip()
        if line.isdigit():
            return line
    return ""


def required_password_encryption(ctx: dict[str, str]) -> str:
    """Encoding a role password must be stored in to satisfy the host hba rule."""
    hba = (ctx.get("hba") or "").lower()
    return hba if hba in ("scram-sha-256", "md5") else ""


def password_storage_mismatch(ctx: dict[str, str]) -> bool:
    """True when the stored verifier can never satisfy the host hba rule.

    A password stored as md5 cannot answer a ``scram-sha-256`` challenge (and
    vice versa), so PostgreSQL replies ``password authentication failed`` even
    though the password is correct. Nothing inside the container reveals this:
    the image's own ``host all all 127.0.0.1/32 trust`` line accepts everything.
    """
    required = required_password_encryption(ctx)
    verifier = (ctx.get("verifier") or "").lower()
    if not required or verifier in ("", "unknown"):
        return False
    return verifier != required


def parse_published_port(text: str, container_port: str = "5432/tcp") -> tuple[str, str]:
    """Host address docker actually publishes for a container port.

    The wizard must not assume 127.0.0.1:5432 is the panel's database: on a host
    where that port belongs to someone else, alembic authenticates against a
    stranger — and the schema reset would wipe it.
    """
    try:
        ports = json.loads(text or "{}") or {}
    except (ValueError, TypeError):
        return "", ""
    fallback = ("", "")
    for binding in ports.get(container_port) or []:
        if not isinstance(binding, dict):
            continue
        host_ip = str(binding.get("HostIp") or "").strip()
        host_port = str(binding.get("HostPort") or "").strip()
        if not host_port:
            continue
        if host_ip in ("", "0.0.0.0", "::", "[::]"):
            host_ip = "127.0.0.1"
        if host_ip == "127.0.0.1":
            return host_ip, host_port
        if not fallback[1]:
            fallback = (host_ip, host_port)
    return fallback


def pg_endpoint_candidates(host: str, port: str) -> list[tuple[str, str]]:
    """Addresses to try, loopback first because that is what alembic connects to."""
    endpoints: list[tuple[str, str]] = []
    for candidate in (("127.0.0.1", port), (host, port), ("127.0.0.1", "5432")):
        if candidate[0] and candidate[1] and candidate not in endpoints:
            endpoints.append(candidate)
    return endpoints


def containers_publishing_port(ps_output: str, port: str) -> list[str]:
    """Container names that publish ``port`` on the host, per ``docker ps``."""
    names: list[str] = []
    needle = f":{port}->"
    for line in (ps_output or "").splitlines():
        name, _, ports = line.partition("\t")
        if needle in ports and name.strip():
            names.append(name.strip())
    return names


def describe_password_source(env_text: str, password: str) -> str:
    """Name the .env key a password came from (never log the secret itself)."""
    for key in ("POSTGRES_PASSWORD", "DB_PASSWORD"):
        if password and read_env_var(env_text, key) == password:
            return key
    url_pwd = parse_sqlalchemy_url(
        read_env_var(env_text, "SQLALCHEMY_DATABASE_URL") or "", env_text,
    ).get("password")
    if password and password == url_pwd:
        return "SQLALCHEMY_DATABASE_URL"
    return "docker-compose"


def logs_show_pg_auth_failure(text: str) -> bool:
    """True when panel logs died on PostgreSQL credentials (not schema/data)."""
    low = (text or "").lower()
    return any(
        marker in low
        for marker in (
            "password authentication failed",
            "sasl authentication failed",
            "invalidpassworderror",
        )
    )


def _subscription_path_only(url: str) -> str:
    """Path used by redirect-server lookup (must match ``r.URL.Path``, no query)."""
    raw = (url or "").strip()
    if not raw:
        return "/"
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        path = parsed.path or "/"
    else:
        path = raw.split("?", 1)[0]
    if not path.startswith("/"):
        path = "/" + path
    return path or "/"


def normalize_subscription_mapping(mapping_path: Path) -> dict:
    """Fix official mapping so redirect-server can match client requests.

    Upstream writes ``/sub/{subId}?name={subId}`` but browsers/clients request
    ``/sub/{subId}`` (query is not part of ``URL.Path``) → permanent 404.
    """
    path = Path(mapping_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    mappings = data.get("mappings") or {}
    fixed = 0
    for _key, entry in mappings.items():
        if not isinstance(entry, dict):
            continue
        old = entry.get("old_subscription_url") or ""
        new = entry.get("new_subscription_url") or ""
        old_n = _subscription_path_only(old)
        if old_n != old:
            entry["old_subscription_url"] = old_n
            fixed += 1
        if new and not new.startswith("http"):
            new_n = _subscription_path_only(new)
            if new_n != new:
                entry["new_subscription_url"] = new_n
                fixed += 1
    data["url_formats"] = {
        "old_format": "/sub/{subId}",
        "new_format": "/sub/{token}",
    }
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    data["_normalized_entries"] = fixed
    return data


def detect_public_ip() -> str:
    return public_ip()


def _resolve_ipv4(host: str) -> set[str]:
    try:
        return {
            info[4][0]
            for info in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        }
    except (OSError, UnicodeError):
        return set()


def host_points_to_this_server(host: str, *, also_like: str = "") -> bool:
    """True when ``host`` resolves to this server (or to the same IP as ``also_like``).

    Used before adding an extra name to Certbot: a name that does not point
    here would make the whole multi-domain request fail.
    """
    ips = _resolve_ipv4(host)
    if not ips:
        return False
    if detect_public_ip() in ips:
        return True
    if also_like:
        ref = _resolve_ipv4(also_like)
        return bool(ref and ips & ref)
    return False


def pasarguard_subscription_base_url(env_text: str | None = None) -> str:
    """Base URL where PasarGuard serves ``/sub/{token}`` (redirect target).

    Prefers domain from PasarGuard .env (SUBSCRIPTION_URL_PREFIX / certs);
    falls back to server IP. pg-redirect also re-reads .env at request time.
    """
    from app.services.pg_access import resolve_pasarguard_public_base

    text = env_text
    if text is None and PASARGUARD_ENV.exists():
        text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
    return resolve_pasarguard_public_base(text)


class ImportBase(BaseMigrator):
    def _apply_redirect_public_base(
        self,
        params: dict,
        land_db: Path,
        target_db: str,
        *,
        old_sub_host: str = "",
    ) -> dict:
        """Write wizard domain/port to .env + settings; optional Certbot (fail-soft).

        ``old_sub_host``: domain of the old 3x-ui subscription links. It is added
        to the Certbot request only when its DNS already points to this server,
        so the old ``https://`` links get a trusted certificate too.
        """
        from app.services.subscription_prefix import (
            apply_subscription_prefix_server_db,
            apply_subscription_prefix_sqlite,
            default_redirect_fields,
            normalize_public_base,
            write_subscription_prefix_env,
        )

        defaults = default_redirect_fields(
            PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            if PASARGUARD_ENV.exists()
            else ""
        )

        def public_base(certificate: bool) -> str:
            # https only when something there really speaks it.
            scheme = params.get("redirect_scheme") or (
                "https" if certificate or str(params.get("redirect_port")) == "443" else defaults.get("scheme")
            )
            return normalize_public_base(
                params.get("redirect_domain"), params.get("redirect_port") or defaults.get("port"), scheme,
                fallback=defaults.get("base"),
            ) or pasarguard_subscription_base_url()

        base = public_base(False)
        certbot = self._ask_certbot(params, base, defaults, old_sub_host) if params.get("enable_certbot") else {
            "attempted": False, "ok": False, "domains": [], "error": "",
        }
        if certbot["ok"]:
            base = public_base(True)
            if not params.get("redirect_domain") and base.startswith("http://"):
                base = "https" + base[4:]

        env_ok = write_subscription_prefix_env(base)
        self.job.log(
            f"Subscription public base → {base} "
            f"(.env {'updated' if env_ok else 'unchanged'})"
        )

        sqlite_ok = apply_subscription_prefix_sqlite(land_db, base, log=self.job.log)
        if sqlite_ok:
            self.job.log("PasarGuard settings.subscription.url_prefix updated (sqlite)")
        if target_db != "sqlite":
            try:
                from app.services.db_credentials import get_target_connection

                conn = get_target_connection(params) or {}
                if apply_subscription_prefix_server_db(target_db, conn, base, log=self.job.log):
                    self.job.log(
                        f"PasarGuard settings.subscription.url_prefix updated ({target_db})"
                    )
            except Exception as e:
                self.job.log(f"settings url_prefix note ({target_db}): {e}")

        return {"base": base, "certbot": certbot}

    def _ask_certbot(self, params: dict, base: str, defaults: dict, old_sub_host: str) -> dict:
        """Certificate for the new address; its paths go to .env. Never stops the job."""
        from app.services.subscription_prefix import try_certbot_issue, write_ssl_env_paths

        certbot: dict = {"attempted": False, "ok": False, "domains": [], "error": ""}
        from urllib.parse import urlparse as _urlparse

        sub_host = _urlparse(base).hostname or defaults.get("domain") or ""
        panel_host = (params.get("panel_domain") or "").strip()
        if panel_host.startswith("http://") or panel_host.startswith("https://"):
            panel_host = _urlparse(panel_host).hostname or ""
        panel_host = (panel_host or "").split(":")[0].strip().lower().rstrip(".")
        domains = [h for h in (sub_host, panel_host) if h]
        old_host = (old_sub_host or "").strip().lower().rstrip(".")
        if old_host and old_host not in domains:
            if host_points_to_this_server(old_host, also_like=sub_host):
                domains.append(old_host)
                self.job.log(f"Certbot: adding old 3x-ui subscription domain {old_host}")
            else:
                self.job.log(
                    f"Certbot: old subscription domain {old_host} does not point to "
                    "this server yet — not added (would fail the whole request)"
                )
        # unique preserve order
        seen: set[str] = set()
        uniq: list[str] = []
        for h in domains:
            if h not in seen:
                seen.add(h)
                uniq.append(h)
        self.job.log(
            "Certbot requested for: "
            + (", ".join(uniq) if uniq else "(none)")
        )
        certbot["attempted"] = True
        certbot["domains"] = uniq
        try:
            result = try_certbot_issue(uniq, work_dir=BACKUP_DIR / "certbot-work")
            certbot["ok"] = bool(result.get("ok"))
            certbot["error"] = result.get("error") or ""
            certbot["domains"] = list(result.get("domains") or uniq)
            if result.get("ok") and result.get("cert") and result.get("key"):
                write_ssl_env_paths(Path(result["cert"]), Path(result["key"]))
                self.job.log(
                    f"Certbot OK — installed at {result['cert']}"
                )
            else:
                self.job.log(
                    "Certbot soft-fail — migration continues. "
                    f"{(result.get('error') or '')[:240]}"
                )
        except Exception as e:
            certbot["ok"] = False
            certbot["error"] = str(e)
            self.job.log(f"Certbot soft-fail — migration continues ({e})")
        return certbot

    async def _install_redirect_server(
        self,
        mapping_file: Path,
        *,
        listen_port: int = 2096,
        redirect_domain: str = "",
        ssl_cert: str = "",
        ssl_key: str = "",
        ssl_wanted: bool = False,
        work_dir: Path | None = None,
        extra_ports: list[int] | None = None,
        prefer_given_certificate: bool = False,
        plain_ports: set[int] | None = None,
        more_certs: list[tuple[Path, Path]] | None = None,
        keep_earlier: bool = False,
    ) -> tuple[bool, str]:
        """Install native pg-redirect so old x-ui /sub links keep working.

        When 3x-ui had subscription TLS configured, old client links are almost
        always ``https://…:subPort/sub/…``. In that case we must speak HTTPS —
        falling back to plain HTTP silently breaks every old link.

        Returns ``(ok, error_detail)``. Uses bundled stdlib service — no GitHub download.
        """
        from app.services.redirect_ops import (
            generate_self_signed_pem,
            install_pg_redirect,
            resolve_redirect_tls,
        )

        mapping = Path(mapping_file)
        if not mapping.is_file():
            self.job.log("Redirect install skipped: mapping file missing")
            return False, "mapping file missing"

        normalize_subscription_mapping(mapping)
        if not redirect_domain:
            redirect_domain = pasarguard_subscription_base_url()

        env_text = ""
        if PASARGUARD_ENV.exists():
            env_text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")

        # Listener scheme must match OLD client links, not PasarGuard's URL:
        # - x-ui had sub certs → https://IP:subPort/sub/... → HTTPS redirect
        # - x-ui had no sub certs → http://IP:subPort/sub/... → plain HTTP
        # (PG being https://…:8000 must NOT force TLS on the old sub port.)
        want_tls = bool(ssl_wanted)
        self._redirect_tls_src = "none" if not want_tls else ""

        cert_pem, key_pem, tls_src = ("", "", "")
        if want_tls:
            cert_pem, key_pem, tls_src = resolve_redirect_tls(
                cert_path=ssl_cert,
                key_path=ssl_key,
                env_text=env_text,
                common_name=detect_public_ip(),
                work_dir=work_dir or mapping.parent,
                want_ssl=True,
                prefer_given=prefer_given_certificate,
            )
            if cert_pem and key_pem:
                self.job.log(f"pg-redirect TLS material: {tls_src}")
                self._redirect_tls_src = tls_src
            else:
                self.job.log(
                    "pg-redirect: old links need HTTPS but no cert found yet — "
                    "will try self-signed after first failure"
                )
        else:
            self.job.log(
                "pg-redirect: x-ui had no subscription TLS — "
                "listening plain HTTP for old http://sub links"
            )

        if want_tls and not (cert_pem and key_pem):
            # Never install plain HTTP for old https:// links — go to self-signed.
            ok, err = False, "no TLS certificate available"
        else:
            ok, err = await install_pg_redirect(
                self,
                mapping,
                listen_port=listen_port,
                redirect_base=redirect_domain,
                panel="x-ui",
                ssl_cert=cert_pem,
                ssl_key=key_pem,
                extra_ports=extra_ports,
                plain_ports=plain_ports,
                more_certs=more_certs,
                keep_earlier=keep_earlier,
            )
        if ok:
            return True, ""

        # If TLS material was bad/unreadable, retry with a fresh self-signed cert.
        if want_tls:
            self.job.log("Retrying pg-redirect with self-signed HTTPS (for old https://sub links)...")
            generated = generate_self_signed_pem(
                detect_public_ip(),
                Path(work_dir or mapping.parent),
            )
            if generated:
                ok2, err2 = await install_pg_redirect(
                    self,
                    mapping,
                    listen_port=listen_port,
                    redirect_base=redirect_domain,
                    panel="x-ui",
                    ssl_cert=generated[0],
                    ssl_key=generated[1],
                    extra_ports=extra_ports,
                    plain_ports=plain_ports,
                    more_certs=more_certs,
                    keep_earlier=keep_earlier,
                )
                if ok2:
                    self.job.log("pg-redirect active with self-signed TLS")
                    self._redirect_tls_src = "self-signed"
                    return True, ""
                err = err2 or err
            else:
                self.job.log("self-signed cert generation failed (openssl missing?)")

            # Do NOT fall back to plain HTTP when clients expect https:// — that
            # "succeeds" install while every old subscription link stays broken.
            self.job.log(
                "pg-redirect HTTPS install failed — refusing HTTP fallback "
                "(old https://IP:subPort/sub/… links would not work)"
            )
            return False, err or "HTTPS redirect required but TLS install failed"

        self.job.log(
            "pg-redirect install failed — check logs above "
            "(common: port still busy, python3/systemd missing, or package not bundled)"
        )
        return False, err or "pg-redirect install failed"

    async def _selftest_old_links(
        self,
        mapping_file: Path,
        *,
        listen_port: int,
    ) -> tuple[dict | None, dict]:
        """Run the read-only old-link self-test; never raises."""
        from app.services.redirect_ops import (
            CONFIG_DIR,
            run_redirect_selftest,
            selftest_messages,
        )

        try:
            ssl_on = False
            cfg_path = Path(CONFIG_DIR) / "config.json"
            if cfg_path.is_file():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                ssl_on = bool((cfg.get("ssl") or {}).get("enabled"))
                listen_port = int(cfg.get("port") or listen_port)
            result = await asyncio.to_thread(
                run_redirect_selftest,
                Path(CONFIG_DIR) / "mapping.json"
                if (Path(CONFIG_DIR) / "mapping.json").is_file() else mapping_file,
                listen_port=int(listen_port),
                ssl_on=ssl_on,
            )
        except Exception as e:  # noqa: BLE001
            result = {"ran": False, "error": str(e)}
        msgs = selftest_messages(
            result, source_clients=getattr(self, "_xui_source_clients", None),
        )
        for line in (msgs.get("summary") or {}).get("en") or []:
            self.job.log(line)
        for line in (msgs.get("warnings") or {}).get("en") or []:
            self.job.log(f"WARNING: {line}")
        return result, msgs

    def _abort_if_post_convert_gaps(self, stats: dict | None) -> None:
        """Refuse success when convert to server DB dropped inbounds/core_configs."""
        stats = stats or {}
        users = int(stats.get("users", 0) or 0)
        inbounds = int(stats.get("inbounds", 0) or 0)
        core_configs = int(stats.get("core_configs", 0) or 0)
        src_clients = int(getattr(self, "_xui_source_clients", 0) or 0)
        if src_clients > 0 and users <= 0:
            raise RuntimeError(
                f"3x-ui convert to server DB copied 0 users (source clients={src_clients}). "
                "Aborting so the panel is not left with config only."
            )
        if users > 0 and inbounds <= 0:
            raise RuntimeError(
                f"3x-ui convert copied users={users} but inbounds=0. "
                "Aborting so the panel is not left without proxies."
            )
        if users > 0 and core_configs <= 0:
            raise RuntimeError(
                f"3x-ui convert copied users={users} but core_configs=0. "
                "Aborting so the panel is not left without xray core config."
            )

    async def _convert_landed_sqlite_to_target(
        self,
        land_db: Path,
        target_db: str,
        install_env_snapshot: str,
    ) -> None:
        """sqlite → server DB with restore-grade MySQL password sync + .env finalize.

        Fixes Access denied for ``pasarguard`` after copy-as-root: align app user
        password and write SQLAlchemy URL from the install snapshot.
        """
        from app.services.db_auth import (
            resolve_live_admin_connection,
            sync_mysql_roles_to_password,
            sync_postgres_roles_to_app_password,
        )
        from app.services.db_credentials import get_target_connection

        env = install_env_snapshot or (
            PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            if PASARGUARD_ENV.exists()
            else ""
        )
        try:
            env = await self._align_pg_credentials_before_cross_db(
                normalize_target_db(target_db), env,
            )
        except Exception as e:
            self.job.log(f"Credential pre-check note: {e}")

        await run_cross_db_migration(self, str(land_db), "sqlite", target_db)
        self._abort_if_post_convert_gaps(getattr(self, "copy_stats", None))

        target_db = normalize_target_db(target_db)
        app_user = (
            read_env_var(env, "DB_USER")
            or read_env_var(env, "MYSQL_USER")
            or read_env_var(env, "POSTGRES_USER")
            or "pasarguard"
        )
        db_name = (
            read_env_var(env, "DB_NAME")
            or read_env_var(env, "MYSQL_DATABASE")
            or read_env_var(env, "POSTGRES_DB")
            or "pasarguard"
        )
        # Prefer engine-native root/admin secret for sync; URL keeps app user.
        # CRITICAL: the same sync_pwd must be used for role ALTER and .env
        # finalize — otherwise panel URL and live SCRAM secrets diverge.
        if target_db in ("mysql", "mariadb"):
            sync_pwd = (
                read_env_var(env, "MYSQL_ROOT_PASSWORD")
                or read_env_var(env, "DB_PASSWORD")
                or read_env_var(env, "MYSQL_PASSWORD")
                or ""
            )
        elif target_db in ("postgresql", "timescaledb"):
            sync_pwd = (
                read_env_var(env, "POSTGRES_PASSWORD")
                or read_env_var(env, "DB_PASSWORD")
                or ""
            )
        else:
            sync_pwd = read_env_var(env, "DB_PASSWORD") or ""
        admin = get_target_connection(self.params) or {}
        if not sync_pwd:
            sync_pwd = admin.get("password") or ""

        if target_db in ("postgresql", "timescaledb"):
            env_pg_pwd = read_env_var(env, "POSTGRES_PASSWORD")
            env_db_pwd = read_env_var(env, "DB_PASSWORD")
            if env_pg_pwd and env_db_pwd and env_pg_pwd != env_db_pwd:
                chosen = "POSTGRES_PASSWORD" if sync_pwd == env_pg_pwd else "DB_PASSWORD"
                self.job.log(
                    "Note: POSTGRES_PASSWORD and DB_PASSWORD differ in .env — "
                    "the official compose only reads DB_PASSWORD; "
                    f"roles and panel URL will be aligned to {chosen}"
                )

        if target_db in ("mysql", "mariadb") and sync_pwd:
            try:
                live = await resolve_live_admin_connection(
                    self, target_db, env_text=env,
                )
            except Exception:
                live = {**admin, "db_type": target_db, "password": sync_pwd}
            await sync_mysql_roles_to_password(
                self,
                target_db,
                live,
                app_user=app_user,
                password=sync_pwd,
                env_text=env,
            )
            self.job.log(
                f"MySQL app user '{app_user}' aligned for panel SQLAlchemy URL"
            )
        elif target_db in ("postgresql", "timescaledb") and sync_pwd:
            try:
                live = await resolve_live_admin_connection(
                    self, target_db, env_text=env,
                )
            except Exception:
                live = {**admin, "db_type": target_db, "password": sync_pwd}
            await sync_postgres_roles_to_app_password(
                self,
                target_db,
                live,
                env_text=env,
                password=sync_pwd,
            )
            self.job.log(
                f"PostgreSQL roles aligned to finalize password "
                f"(user={app_user})"
            )

        if not PASARGUARD_ENV.exists():
            raise RuntimeError(".env PasarGuard یافت نشد بعد از convert")

        text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
        finalized = finalize_pasarguard_env_after_restore(
            text,
            target_db,
            sync_pwd,
            env,
            db_user=app_user,
            db_name=db_name,
        )
        if not env_points_to_db(finalized, target_db):
            raise RuntimeError(
                f".env SQLALCHEMY_DATABASE_URL با موتور هدف {target_db} هم‌خوان نیست"
            )
        # Restore point: keep the pre-migration .env next to the DB backups.
        self._backup_env_once()
        PASARGUARD_ENV.write_text(finalized, encoding="utf-8")
        self.job.log(f".env finalized for {target_db} (user={app_user})")

        if target_db in ("postgresql", "timescaledb"):
            panel_conn = parse_sqlalchemy_url(
                read_env_var(finalized, "SQLALCHEMY_DATABASE_URL") or "", finalized,
            )
            await self._refresh_pgbouncer_credentials(
                target_db,
                user=panel_conn.get("user") or app_user,
                password=panel_conn.get("password") or sync_pwd,
                database=panel_conn.get("database") or db_name,
            )

        # Panel must not keep reading the intermediate SQLite file
        if land_db.exists() and target_db != "sqlite":
            bak = PASARGUARD_DATA / f"db.sqlite3.pre-convert-{self.job.job_id}.bak"
            if bak.exists():
                bak.unlink()
            shutil.move(str(land_db), str(bak))
            self.job.log(f"Moved SQLite aside → {bak.name}")

    def _backup_env_once(self) -> None:
        """Keep the first .env of this job; later rewrites must not clobber it."""
        dest = BACKUP_DIR / f"{PASARGUARD_ENV.name}.bak.{self.job.job_id}"
        if dest.exists():
            return
        try:
            self._backup_file(PASARGUARD_ENV, BACKUP_DIR)
        except OSError as e:
            self.job.log(f".env backup note: {e}")

    async def _wait_pg_ready(self, service: str, attempts: int = 12) -> bool:
        await self._run_cmd(
            ["docker", "compose", "up", "-d", service],
            cwd=str(PASARGUARD_DIR),
            timeout=180,
        )
        for _ in range(attempts):
            ok, _out = await self._run_cmd(
                ["docker", "compose", "exec", "-T", service, "pg_isready", "-q"],
                cwd=str(PASARGUARD_DIR),
                timeout=30,
                quiet=True,
            )
            if ok:
                return True
            await asyncio.sleep(5)
        return False

    async def _service_image(self, service: str) -> str:
        container = await self._compose_container_id(service)
        if not container:
            return ""
        ok, out = await self._run_cmd(
            ["docker", "inspect", "--format", "{{.Config.Image}}", container],
            timeout=30,
            quiet=True,
        )
        if not ok:
            return ""
        for line in reversed((out or "").splitlines()):
            if line.strip():
                return line.strip()
        return ""

    async def _pg_published_endpoint(self, service: str) -> tuple[str, str]:
        """Host address docker publishes for the database container's 5432."""
        container = await self._compose_container_id(service)
        if not container:
            return "", ""
        ok, out = await self._run_cmd(
            [
                "docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}",
                container,
            ],
            timeout=30,
            quiet=True,
        )
        return parse_published_port(out or "") if ok else ("", "")

    async def _port_publishers(self, port: str) -> list[str]:
        ok, out = await self._run_cmd(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
            timeout=30,
            quiet=True,
        )
        return containers_publishing_port(out or "", port) if ok else []

    async def _pg_query_in_container(
        self,
        service: str,
        *,
        user: str,
        password: str,
        sql: str,
        database: str = "postgres",
    ) -> tuple[bool, str]:
        """Run one query through the container's local socket (always trusted)."""
        ok, out = await self._run_cmd(
            [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={password}",
                service, "psql", "-U", user, "-d", database, "-tAc", sql,
            ],
            cwd=str(PASARGUARD_DIR),
            timeout=60,
            quiet=True,
        )
        return ok, (out or "")

    async def _pg_host_login(
        self,
        image: str,
        *,
        host: str,
        port: str,
        user: str,
        password: str,
        database: str = "postgres",
        sql: str = PG_FINGERPRINT_SQL,
    ) -> tuple[str, str]:
        """Log in exactly the way alembic and the data copy do: host → TCP.

        Every probe that runs *inside* the container is worthless for this
        question. Official PostgreSQL images ship a pg_hba whose first host rule
        is ``host all all 127.0.0.1/32 trust``, so a loopback connection there
        accepts any password, while the wizard's connections arrive through
        docker's NAT from the bridge gateway and must pass scram-sha-256.
        """
        if not image:
            return "unusable", "no image resolved for the database service"
        ok, out = await self._run_cmd(
            [
                "docker", "run", "--rm", "--network", "host",
                "--entrypoint", "psql",
                "-e", f"PGPASSWORD={password}",
                image,
                "-h", host, "-p", port, "-U", user, "-d", database, "-tAc", sql,
            ],
            timeout=90,
            quiet=True,
        )
        text = out or ""
        return pg_probe_result(ok, text), text

    async def _pg_auth_context(
        self, service: str, *, user: str, password: str,
    ) -> dict[str, str]:
        """What PostgreSQL stores for a role and what its host rule demands."""
        ok, out = await self._pg_query_in_container(
            service, user=user, password=password, sql=pg_auth_context_sql(user),
        )
        return parse_pg_auth_context(out) if ok else {}

    async def _pg_set_cluster_password_encryption(
        self, service: str, *, user: str, password: str, encryption: str,
    ) -> tuple[bool, str]:
        """Make the cluster store *future* passwords the way its hba rule reads them.

        Session-level ``SET`` would only protect this one statement: PasarGuard's
        own role sync runs its ``ALTER ROLE`` again right before alembic, so a
        wrong cluster default silently re-breaks the password we just repaired.
        """
        ok, out = await self._run_cmd(
            [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={password}",
                service, "psql", "-U", user, "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                "-c", f"ALTER SYSTEM SET password_encryption = '{encryption}'",
                "-c", "SELECT pg_reload_conf()",
            ],
            cwd=str(PASARGUARD_DIR),
            timeout=60,
            quiet=True,
        )
        return ok, (out or "")

    async def _pg_force_role_password(
        self,
        service: str,
        *,
        admin_user: str,
        admin_password: str,
        role: str,
        password: str,
        encryption: str = "",
    ) -> tuple[bool, str]:
        """ALTER ROLE through the trusted socket, without a shell in between.

        The shared sync builds one long ``sh -c`` string and runs psql with
        ``ON_ERROR_STOP=0``, so a password containing shell metacharacters — or a
        permission error — is applied wrong or reported as success. ``encryption``
        pins how the verifier is stored, because a password re-applied in the
        wrong encoding still fails every TCP login.
        """
        role_ident = (role or "").replace('"', '""')
        pwd_literal = (password or "").replace("'", "''")
        sql = ""
        if encryption:
            sql += f"SET password_encryption = '{encryption}'; "
        sql += f"ALTER ROLE \"{role_ident}\" WITH LOGIN PASSWORD '{pwd_literal}';"
        ok, out = await self._run_cmd(
            [
                "docker", "compose", "exec", "-T",
                "-e", f"PGPASSWORD={admin_password}",
                service, "psql", "-U", admin_user, "-d", "postgres",
                "-v", "ON_ERROR_STOP=1", "-c", sql,
            ],
            cwd=str(PASARGUARD_DIR),
            timeout=60,
            quiet=True,
        )
        return ok, (out or "")

    def _normalize_pg_env_passwords(self, env_text: str, password: str) -> str:
        """Point existing POSTGRES_PASSWORD / DB_PASSWORD at the working password.

        Role sync, `.env` finalize and PgBouncer all read these keys; while they
        disagree the panel ends up with a URL no role accepts.
        """
        from app.services.env_migration import _set_env_var_simple

        updated = env_text
        changed: list[str] = []
        for key in ("POSTGRES_PASSWORD", "DB_PASSWORD"):
            current = read_env_var(updated, key)
            if not current or current == password:
                continue
            updated = _set_env_var_simple(updated, key, password)
            changed.append(key)
        if not changed:
            return env_text
        self._backup_env_once()
        PASARGUARD_ENV.write_text(updated, encoding="utf-8")
        self.job.log(
            f"Aligned {', '.join(changed)} in .env with the password the database actually accepts"
        )
        return updated

    async def _align_cluster_password_encryption(
        self, service: str, *, user: str, password: str,
    ) -> dict[str, str]:
        """Report the server's password rules and fix a default that cannot work.

        Returns the parsed auth context so callers can also decide whether the
        role's stored verifier itself has to be re-applied.
        """
        ctx = await self._pg_auth_context(service, user=user, password=password)
        if not ctx:
            return {}
        self.job.log(
            f"PostgreSQL auth setup: password_encryption={ctx.get('encryption')}, "
            f"{user} stored as {ctx.get('verifier')}, host rule requires "
            f"{ctx.get('hba')}"
        )
        encryption = required_password_encryption(ctx)
        if not encryption or ctx.get("encryption") == encryption:
            return ctx
        self.job.log(
            f"New passwords would be stored as {ctx.get('encryption')} while "
            f"connections must pass {encryption} — every later ALTER ROLE, "
            "including PasarGuard's own role sync, would write a password that "
            f"cannot authenticate. Switching the cluster default to {encryption}..."
        )
        ok, out = await self._pg_set_cluster_password_encryption(
            service, user=user, password=password, encryption=encryption,
        )
        if not ok:
            self.job.log(f"Could not set password_encryption: {out.strip()[-300:]}")
        return ctx

    async def _probe_pg_candidates(
        self,
        image: str,
        env_text: str,
        *,
        host: str,
        port: str,
        users: list[str],
        passwords: list[str],
        fingerprint: str,
    ) -> tuple[tuple[str, str] | None, str, str]:
        """Try every .env credential from the host; return (working, unusable, error)."""
        unusable = ""
        last_error = ""
        for user in users:
            for pwd in passwords:
                result, out = await self._pg_host_login(
                    image, host=host, port=port, user=user, password=pwd,
                )
                source = describe_password_source(env_text, pwd)
                seen = pg_fingerprint_value(out)
                # Only positive evidence rejects an endpoint: an answer we could
                # not read must never look like a stranger's database.
                if result == "ok" and fingerprint and seen and seen != fingerprint:
                    self.job.log(
                        f"  {user} / {source} → accepted by {host}:{port}, but that "
                        "server is not the PasarGuard database container (different "
                        "postmaster) — refusing to migrate into it"
                    )
                    last_error = (
                        f"{host}:{port} is a different PostgreSQL server than the "
                        "PasarGuard database container"
                    )
                    continue
                self.job.log(f"  {user} / {source} → {result}")
                if result == "ok":
                    return (user, pwd), "", ""
                if result == "unusable":
                    unusable = out or unusable
                last_error = out or last_error
        return None, unusable, last_error

    async def _align_pg_credentials_before_cross_db(
        self, target_db: str, env_text: str,
    ) -> str:
        """Verify — and if needed repair — the credentials the copy will use.

        Returns the effective .env text so finalize writes the panel URL with the
        same password the roles and PgBouncer end up on.
        """
        if target_db not in ("postgresql", "timescaledb") or not xui_auth_heal_enabled():
            return env_text
        from app.services.db_auth import (
            postgres_admin_users,
            postgres_password_candidates,
            target_database_name,
        )
        from app.services.db_credentials import get_target_connection
        from app.services.pasarguard_ops import resolve_db_service

        self.job.log(
            "Verifying PostgreSQL credentials from the host over TCP "
            "(the exact path alembic and the data copy use)..."
        )
        service = resolve_db_service(target_db)
        if not service:
            self.job.log(
                f"docker-compose has no {target_db} service — skipping credential pre-check"
            )
            return env_text
        if not await self._wait_pg_ready(service):
            self.job.log(f"{service} is not accepting connections — skipping credential pre-check")
            return env_text
        image = await self._service_image(service)

        # The credentials the copy would have used without this pre-check come
        # first: when they work, nothing here touches the database at all.
        try:
            previous = get_target_connection(self.params)
        except Exception:
            previous = {}
        users = _ordered([previous.get("user"), *postgres_admin_users(env_text)])
        passwords = _ordered(
            [previous.get("password"), *postgres_password_candidates(env_text)]
        )
        if not users or not passwords:
            self.job.log("No PostgreSQL credentials found in .env — skipping credential pre-check")
            return env_text
        # Keep the database the copy was already going to write to; only the
        # credentials and the address are in question here.
        database = previous.get("database") or target_database_name(env_text, target_db)

        published_host, published_port = await self._pg_published_endpoint(service)
        if published_port:
            self.job.log(
                f"{service} publishes PostgreSQL on {published_host}:{published_port}"
            )
        else:
            self.job.log(
                f"{service} publishes no host port for 5432 — falling back to 127.0.0.1:5432"
            )
        endpoints = pg_endpoint_candidates(published_host, published_port)

        ok_fp, fp_out = await self._pg_query_in_container(
            service, user=users[0], password=passwords[0], sql=PG_FINGERPRINT_SQL,
        )
        fingerprint = pg_fingerprint_value(fp_out) if ok_fp else ""

        ctx = await self._align_cluster_password_encryption(
            service, user=users[0], password=passwords[0],
        )
        encryption = required_password_encryption(ctx)

        working: tuple[str, str] | None = None
        unusable = ""
        last_error = ""
        host, port = "127.0.0.1", "5432"
        for host, port in endpoints:
            self.job.log(
                f"Credential pre-check on {host}:{port}: {len(users)} user(s) × "
                f"{len(passwords)} password(s) from .env"
            )
            working, unusable, last_error = await self._probe_pg_candidates(
                image, env_text,
                host=host, port=port, users=users, passwords=passwords,
                fingerprint=fingerprint,
            )
            # An unreachable endpoint says nothing about the password; a rejected
            # one is the answer, and trying further addresses would only risk
            # landing on some other machine's PostgreSQL.
            if working or not unusable:
                break

        if working is None and unusable:
            # Probe could not reach PostgreSQL — never treat that as a bad password.
            self.job.log(
                f"Could not verify PostgreSQL credentials over {host}:{port} — "
                f"continuing without changes ({unusable.strip()[-300:]})"
            )
            return env_text

        if working is None:
            user, pwd = users[0], passwords[0]
            if password_storage_mismatch(ctx):
                self.job.log(
                    f"That combination can never authenticate: a {ctx.get('verifier')} "
                    f"verifier cannot answer a {encryption} challenge, which is why "
                    "the password looks correct inside the container and is rejected "
                    f"from the host — re-applying it as {encryption}..."
                )
            else:
                self.job.log(
                    f"No .env password authenticates as {user} over {host}:{port} — "
                    f"aligning the role password before the copy ({last_error.strip()[-200:]})"
                )
            ok, out = await self._pg_force_role_password(
                service,
                admin_user=user,
                admin_password=pwd,
                role=user,
                password=pwd,
                encryption=encryption,
            )
            if not ok:
                self.job.log(f"ALTER ROLE {user} failed: {out.strip()[-300:]}")
            else:
                # Re-verify through the same guard: a server that answers on this
                # port but is not our container must not pass on the second try.
                working, unusable_after, error_after = await self._probe_pg_candidates(
                    image, env_text,
                    host=host, port=port, users=[user], passwords=[pwd],
                    fingerprint=fingerprint,
                )
                if working:
                    self.job.log(f"Role {user} aligned — TCP authentication now succeeds")
                else:
                    last_error = error_after or unusable_after or last_error

        if working is None:
            await self._log_pg_auth_diagnosis(
                service, host=host, port=port, user=users[0], detail=last_error,
            )
            return env_text

        user, pwd = working
        self.job.log(
            f"PostgreSQL TCP auth verified as {user} using "
            f"{describe_password_source(env_text, pwd)} on {host}:{port}"
        )
        self.params["_resolved_target_conn"] = {
            "db_type": target_db,
            "user": user,
            "password": pwd,
            "database": database,
            "host": host,
            "port": port,
        }
        return self._normalize_pg_env_passwords(env_text, pwd)

    async def _log_pg_auth_diagnosis(
        self, service: str, *, host: str, port: str, user: str, detail: str,
    ) -> None:
        """Say why the credentials fail, above the traceback that will follow.

        The migration is left to run its normal course: this check exists to
        explain a failure, never to create one.
        """
        publishers = await self._port_publishers(port)
        lines = [
            f"PostgreSQL at {host}:{port} rejects every known credential for role "
            f"{user}, so alembic is about to fail the same way."
        ]
        if publishers:
            lines.append(f"Host port {port} is published by: {', '.join(publishers)}.")
        else:
            lines.append(
                f"No container publishes host port {port}; the {service} service "
                'needs ports: ["127.0.0.1:5432:5432"] for the wizard to reach it.'
            )
        if detail.strip():
            lines.append(detail.strip()[-400:])
        self.job.log(" ".join(lines))

    async def _compose_container_id(self, service: str) -> str:
        from app.services.pasarguard_ops import extract_docker_container_id

        ok, out = await self._run_cmd(
            ["docker", "compose", "ps", "-q", service],
            cwd=str(PASARGUARD_DIR),
            timeout=30,
            quiet=True,
        )
        if not ok:
            return ""
        return extract_docker_container_id(out or "")

    async def _container_env(self, container: str) -> dict[str, str]:
        ok, out = await self._run_cmd(
            [
                "docker", "inspect", "--format",
                "{{range .Config.Env}}{{println .}}{{end}}", container,
            ],
            timeout=30,
            quiet=True,
        )
        return parse_container_env(out) if ok else {}

    async def _refresh_pgbouncer_credentials(
        self,
        target_db: str,
        *,
        user: str,
        password: str,
        database: str,
    ) -> bool:
        """Recreate PgBouncer only when its baked-in credentials went stale.

        Installs where the container already matches .env keep the existing
        restart-only behaviour — nothing is recreated and nothing is restarted.
        """
        from app.services.env_migration import _compose_has_pgbouncer

        if target_db not in ("postgresql", "timescaledb"):
            return False
        if not xui_auth_heal_enabled():
            self.job.log(
                f"PgBouncer credential refresh disabled ({XUI_AUTH_HEAL_ENV}=0)"
            )
            return False
        if not _compose_has_pgbouncer():
            return False

        container = await self._compose_container_id("pgbouncer")
        if not container:
            self.job.log("PgBouncer container not found — skipping credential refresh")
            return False
        container_env = await self._container_env(container)
        if not container_env:
            self.job.log("Could not read PgBouncer container env — skipping refresh")
            return False

        stale = pgbouncer_env_mismatch(
            container_env, user=user, password=password, database=database,
        )
        if not stale:
            self.job.log("PgBouncer credentials match .env — no recreate needed")
            return False

        self.job.log(
            f"PgBouncer still holds pre-migration credentials ({', '.join(stale)}) — "
            "restart does not re-read .env, recreating it so the panel can authenticate..."
        )
        cwd = str(PASARGUARD_DIR)
        ok_cfg, cfg_out = await self._run_cmd(
            ["docker", "compose", "config", "-q"], cwd=cwd, timeout=60, quiet=True,
        )
        if not ok_cfg:
            self.job.log(
                "docker compose config is not valid — keeping restart-only behaviour: "
                f"{(cfg_out or '')[-200:]}"
            )
            await self._run_cmd(
                ["docker", "compose", "restart", "pgbouncer"], cwd=cwd, timeout=120,
            )
            return False

        ok, out = await self._run_cmd(
            ["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "pgbouncer"],
            cwd=cwd,
            timeout=180,
        )
        if not ok:
            self.job.log(
                f"PgBouncer recreate failed — falling back to restart: {(out or '')[-200:]}"
            )
            await self._run_cmd(
                ["docker", "compose", "restart", "pgbouncer"], cwd=cwd, timeout=120,
            )
            return False

        await asyncio.sleep(5)
        self.job.log("PgBouncer recreated with the credentials now in .env")
        return True

    async def _repair_pg_panel_auth(self, target_db: str) -> bool:
        """Align the PostgreSQL role and PgBouncer with the panel's own URL."""
        from app.services.db_auth import (
            resolve_live_admin_connection,
            sync_postgres_roles_to_app_password,
        )
        from app.services.pasarguard_ops import resolve_db_service

        env = (
            PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
            if PASARGUARD_ENV.exists()
            else ""
        )
        panel_conn = parse_sqlalchemy_url(
            read_env_var(env, "SQLALCHEMY_DATABASE_URL") or "", env,
        )
        password = panel_conn.get("password") or ""
        user = panel_conn.get("user") or read_env_var(env, "DB_USER") or "pasarguard"
        database = (
            panel_conn.get("database") or read_env_var(env, "DB_NAME") or "pasarguard"
        )
        if not password:
            self.job.log("No password in SQLALCHEMY_DATABASE_URL — cannot repair auth")
            return False

        try:
            admin = await resolve_live_admin_connection(self, target_db, env_text=env)
        except Exception as probe_error:
            self.job.log(
                f"Live admin probe failed ({probe_error}) — repairing with panel credentials"
            )
            admin = {
                "db_type": target_db,
                "user": user,
                "password": password,
                "database": database,
                "host": "127.0.0.1",
                "port": "5432",
            }

        service = resolve_db_service(target_db)
        if service:
            # Without this the role sync below re-stores the password in an
            # encoding the server's own host rule cannot accept.
            await self._align_cluster_password_encryption(
                service, user=user, password=password,
            )
        synced = await sync_postgres_roles_to_app_password(
            self, target_db, admin, env_text=env, password=password,
        )
        refreshed = await self._refresh_pgbouncer_credentials(
            target_db, user=user, password=password, database=database,
        )
        return bool(synced or refreshed)

    async def _start_panel(self, target_db: str) -> None:
        """Start the panel; repair PostgreSQL auth once if that is what killed it."""
        try:
            await safe_start_pasarguard(self)
            return
        except Exception as start_error:
            if target_db not in ("postgresql", "timescaledb"):
                raise
            if not xui_auth_heal_enabled():
                raise
            from app.services.pasarguard_ops import fetch_pasarguard_logs

            try:
                logs = await fetch_pasarguard_logs(self, tail=120)
            except Exception as log_error:
                self.job.log(f"Could not read panel logs for auth check: {log_error}")
                raise start_error
            if not logs_show_pg_auth_failure(logs):
                raise
            self.job.log(
                "Panel could not authenticate to PostgreSQL — aligning role password "
                "and PgBouncer credentials, then retrying once..."
            )
            try:
                repaired = await self._repair_pg_panel_auth(target_db)
            except Exception as repair_error:
                self.job.log(f"Auth repair note: {repair_error}")
                raise start_error
            if not repaired:
                raise start_error

        await safe_start_pasarguard(self)

    def _get_panel_url(self) -> str:
        from app.services.pg_access import get_panel_access_info, build_dashboard_url, resolve_dashboard_path
        from app.config import PASARGUARD_ENV

        access = get_panel_access_info()
        if access.get("login_url"):
            return access["login_url"]
        env_text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore") if PASARGUARD_ENV.exists() else ""
        dash = resolve_dashboard_path(env_text) if env_text else "/dashboard/"
        port = access.get("port") or "8000"
        return build_dashboard_url(detect_public_ip(), port, https=True, dashboard_path=dash)
