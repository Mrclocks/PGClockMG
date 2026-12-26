"""Install and manage the native PGClockMG pg-redirect service (no GitHub downloads)."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import sys
from pathlib import Path

from app.config import BASE_DIR, PASARGUARD_ENV, TOOLS_DIR

# POSIX paths as strings so Windows-hosted unit tests don't rewrite separators
INSTALL_ROOT = "/opt/pg-redirect"
CONFIG_DIR = "/etc/pg-redirect"
SERVICE_NAME = "pg-redirect"
SERVICE_FILE = f"/etc/systemd/system/{SERVICE_NAME}.service"
SERVICE_USER = "pgredirect"


def bundled_pg_redirect_src() -> Path | None:
    """Locate tools/pg_redirect shipped with the wizard."""
    candidates = [
        TOOLS_DIR / "pg_redirect",
        BASE_DIR / "tools" / "pg_redirect",
        Path(__file__).resolve().parents[2] / "tools" / "pg_redirect",
    ]
    for path in candidates:
        if (path / "__main__.py").is_file() and (path / "server.py").is_file():
            return path
    return None


def _ensure_pg_redirect_importable(src: Path | None = None) -> None:
    root = (src or bundled_pg_redirect_src())
    if not root:
        return
    parent = str(root.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)


def _load_pem_pair(cert: str, key: str) -> tuple[str, str] | None:
    """Load cert/key from PEM text or filesystem paths (incl. PasarGuard remaps).

    Returns ``None`` when no usable pair exists — never an empty tuple, which is
    truthy and used to stop the TLS fallback chain (→ plain-HTTP redirect for
    old ``https://`` links).
    """
    cert = (cert or "").strip()
    key = (key or "").strip()
    if not cert or not key:
        return None
    # Embedded PEM in .env — never pass to Path()/stat()
    if "BEGIN" in cert and "BEGIN" in key:
        return cert, key
    if len(cert) > 512 or len(key) > 512 or "\n" in cert or "\n" in key:
        return None
    cp: Path | None = None
    kp: Path | None = None
    try:
        from app.services.env_migration import _resolve_ssl_cert_path

        cp = _resolve_ssl_cert_path(cert)
        kp = _resolve_ssl_cert_path(key)
    except Exception:
        cp = kp = None
    cp = cp or Path(cert)
    kp = kp or Path(key)
    try:
        if cp.is_file() and kp.is_file():
            cert_pem = cp.read_text(encoding="utf-8", errors="ignore")
            key_pem = kp.read_text(encoding="utf-8", errors="ignore")
            if "BEGIN" in cert_pem and "BEGIN" in key_pem:
                return cert_pem, key_pem
    except OSError:
        return None
    return None


def generate_self_signed_pem(
    common_name: str,
    work_dir: Path,
    *,
    san_hosts: list[str] | None = None,
) -> tuple[str, str] | None:
    """Create a short-lived self-signed cert so https://IP:subPort still handshakes.

    ``san_hosts`` may list extra DNS/IP names (Hiddify subscription domains) so
    clients hitting old hostnames still complete TLS after pg-redirect takes :443.
    """
    cn = (common_name or "127.0.0.1").strip() or "127.0.0.1"
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    cert_path = work_dir / "pg-redirect-self.crt"
    key_path = work_dir / "pg-redirect-self.key"
    openssl = shutil.which("openssl")
    if not openssl:
        return None

    def _is_ipv4(value: str) -> bool:
        return value.replace(".", "").isdigit() and value.count(".") == 3

    hosts: list[str] = []
    for h in [cn, *(san_hosts or [])]:
        h = (h or "").strip().lower().rstrip(".")
        if h and h not in hosts:
            hosts.append(h)
    if not hosts:
        hosts = ["127.0.0.1"]

    san_parts: list[str] = []
    for i, h in enumerate(hosts, start=1):
        kind = "IP" if _is_ipv4(h) else "DNS"
        san_parts.append(f"{kind}.{i} = {h}")
    san_block = "\n".join(san_parts)
    # CN must be a single name; prefer first DNS-looking host
    cn_final = next((h for h in hosts if not _is_ipv4(h)), hosts[0])

    conf = work_dir / "pg-redirect-openssl.cnf"
    conf.write_text(
        f"""[req]
distinguished_name = req_distinguished_name
x509_extensions = v3_req
prompt = no
[req_distinguished_name]
CN = {cn_final}
[v3_req]
subjectAltName = @alt_names
[alt_names]
{san_block}
""",
        encoding="utf-8",
    )
    cmd = [
        openssl, "req", "-x509", "-nodes", "-newkey", "rsa:2048",
        "-keyout", str(key_path), "-out", str(cert_path),
        "-days", "3650", "-config", str(conf), "-extensions", "v3_req",
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)
    except Exception:
        # Older openssl without -extensions / config SAN
        try:
            subprocess.run(
                [
                    openssl, "req", "-x509", "-nodes", "-newkey", "rsa:2048",
                    "-keyout", str(key_path), "-out", str(cert_path),
                    "-days", "3650", "-subj", f"/CN={cn_final}",
                ],
                check=True, capture_output=True, text=True, timeout=60,
            )
        except Exception:
            return None
    if not cert_path.is_file() or not key_path.is_file():
        return None
    return (
        cert_path.read_text(encoding="utf-8", errors="ignore"),
        key_path.read_text(encoding="utf-8", errors="ignore"),
    )


def resolve_redirect_tls(
    *,
    cert_path: str = "",
    key_path: str = "",
    env_text: str = "",
    common_name: str = "",
    work_dir: Path | None = None,
    want_ssl: bool = False,
    san_hosts: list[str] | None = None,
    prefer_given: bool = False,
) -> tuple[str, str, str]:
    """Resolve TLS material for pg-redirect.

    Prefer **PasarGuard** certs first so ``https://IP:subPort`` presents the same
    certificate clients already see on the panel (avoids random self-signed /
    stale x-ui paths after migrate). Fallback order:

    1. PasarGuard ``UVICORN_SSL_*``
    2. Files under PasarGuard ``certs/``
    3. The given old-panel paths (if still on disk)
    4. Self-signed (only when ``want_ssl``) with optional SAN hosts

    Returns ``(cert_pem, key_pem, source_label)``.
    """
    if prefer_given:
        # The caller matched this pair to the host name in the old links.
        pair = _load_pem_pair(cert_path, key_path)
        if pair:
            return pair[0], pair[1], "old-link-certificate"

    text = env_text or ""
    if not text and PASARGUARD_ENV.exists():
        try:
            text = PASARGUARD_ENV.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            text = ""
    if text:
        from app.services.env_migration import read_env_var

        pg_cert = (read_env_var(text, "UVICORN_SSL_CERTFILE") or "").strip()
        pg_key = (read_env_var(text, "UVICORN_SSL_KEYFILE") or "").strip()
        pair = _load_pem_pair(pg_cert, pg_key)
        if pair:
            return pair[0], pair[1], "pasarguard-uvicorn-ssl"

    try:
        from app.services.env_migration import _find_ssl_pair_under_certs

        found = _find_ssl_pair_under_certs()
        if found:
            c, k = found
            return (
                c.read_text(encoding="utf-8", errors="ignore"),
                k.read_text(encoding="utf-8", errors="ignore"),
                "pasarguard-certs-dir",
            )
    except Exception:
        pass

    pair = _load_pem_pair(cert_path, key_path)
    if pair:
        return pair[0], pair[1], "x-ui-cert-files"

    if want_ssl and work_dir is not None:
        generated = generate_self_signed_pem(
            common_name or (san_hosts[0] if san_hosts else "127.0.0.1"),
            Path(work_dir),
            san_hosts=san_hosts,
        )
        if generated:
            return generated[0], generated[1], "self-signed"

    return "", "", ""


def _as_pem_pair(ssl_cert: str, ssl_key: str) -> tuple[str, str]:
    """Accept either PEM text or filesystem paths (never Path() on PEM blobs)."""
    cert = (ssl_cert or "").strip()
    key = (ssl_key or "").strip()
    if not cert or not key:
        return "", ""
    # PEM may be embedded in .env (PasarGuard) — must not treat as a path.
    if "BEGIN" in cert and "BEGIN" in key:
        return cert, key
    # Only probe short path-like strings; long blobs are never filenames.
    if len(cert) > 512 or len(key) > 512 or "\n" in cert or "\n" in key:
        return "", ""
    try:
        cp, kp = Path(cert), Path(key)
        if cp.is_file() and kp.is_file():
            return (
                cp.read_text(encoding="utf-8", errors="ignore"),
                kp.read_text(encoding="utf-8", errors="ignore"),
            )
    except OSError:
        return "", ""
    return "", ""


def build_runtime_config(
    *,
    listen_port: int,
    redirect_base: str,
    panel: str = "x-ui",
    ssl_cert: str = "",
    ssl_key: str = "",
    pasarguard_env: str = "",
    extra_ports: list[int] | None = None,
) -> dict:
    cert_pem, key_pem = _as_pem_pair(ssl_cert, ssl_key)
    from app.config import PASARGUARD_ENV

    env_path = (pasarguard_env or str(PASARGUARD_ENV)).strip() or "/opt/pasarguard/.env"

    _ensure_pg_redirect_importable()
    from pg_redirect.config import build_config_dict

    return build_config_dict(
        listen_port=listen_port,
        redirect_base=redirect_base,
        panel=panel,
        ssl_cert_pem=cert_pem,
        ssl_key_pem=key_pem,
        pasarguard_env=env_path,
        extra_ports=extra_ports,
    )


def _certificate_names(pem: str) -> list[str]:
    import tempfile

    from app.services.certificates import cert_info

    with tempfile.NamedTemporaryFile("w", suffix=".pem") as fh:
        fh.write(pem)
        fh.flush()
        return sorted(cert_info(Path(fh.name))["names"])


def listeners_of(cfg: dict) -> list[dict]:
    """``[{"port", "certs": [{"cert", "key", "names"}]}]`` of a config of any version."""
    if cfg.get("listeners"):
        return json.loads(json.dumps(cfg["listeners"]))
    ssl = cfg.get("ssl") or {}
    certs = []
    if ssl.get("enabled") and ssl.get("cert") and ssl.get("key"):
        certs = [{"cert": ssl["cert"], "key": ssl["key"], "names": _certificate_names(ssl["cert"])}]
    return [{"port": p, "certs": certs} for p in _ports_from_config(cfg)]


def use_listeners(cfg: dict, listeners: list[dict]) -> dict:
    """``cfg`` with these listeners; the first one also fills the fields older versions read."""
    first = listeners[0]
    cert = (first["certs"] or [{}])[0]
    return {
        **cfg, "listeners": listeners, "port": first["port"], "extra_ports": [x["port"] for x in listeners[1:]],
        "ssl": {"enabled": bool(cert), "cert": cert.get("cert", ""), "key": cert.get("key", "")},
    }


def merge_listeners(new: list[dict], old: list[dict], log=lambda _m: None) -> list[dict]:
    """Keep the ports of an earlier import open. On a shared port both certificates are served."""
    merged = {x["port"]: {**x, "certs": list(x["certs"])} for x in new}
    for x in old:
        mine = merged.setdefault(x["port"], x)
        if mine is x:
            continue
        if bool(mine["certs"]) != bool(x["certs"]):
            log(f"Port {x['port']} served {'https' if x['certs'] else 'http'} links before; the new links win")
        elif x["certs"]:
            known = {c["cert"] for c in mine["certs"]}
            mine["certs"] += [c for c in x["certs"] if c["cert"] not in known]
    return list(merged.values())


def needs_privileged_bind(ports: list[int] | tuple[int, ...] | None) -> bool:
    """True when any listen port is in the privileged range (<1024), e.g. Hiddify :443."""
    for raw in ports or []:
        try:
            port = int(raw)
        except (TypeError, ValueError):
            continue
        if 1 <= port < 1024:
            return True
    return False


def _systemd_unit(
    user: str = SERVICE_USER,
    group: str | None = None,
    *,
    need_privileged_bind: bool = False,
) -> str:
    """Build systemd unit text.

    Hiddify listens on :443. An unprivileged ``User=pgredirect`` cannot bind
    ports <1024 (EACCES), so privileged installs run as root and also declare
    CAP_NET_BIND_SERVICE. Unprivileged ports (typical 3x-ui ~2096) keep the
    dedicated ``pgredirect`` user unchanged.
    """
    if need_privileged_bind:
        user = "root"
        grp = "root"
        caps = (
            "AmbientCapabilities=CAP_NET_BIND_SERVICE\n"
            "CapabilityBoundingSet=CAP_NET_BIND_SERVICE\n"
        )
    else:
        grp = group or user
        caps = ""
    return f"""[Unit]
Description=PGClockMG subscription URL redirect (pg-redirect)
After=network.target

[Service]
Type=simple
User={user}
Group={grp}
{caps}WorkingDirectory={INSTALL_ROOT}
Environment=PYTHONPATH={INSTALL_ROOT}
ExecStart=/usr/bin/python3 -m pg_redirect --config {CONFIG_DIR}/config.json --map {CONFIG_DIR}/mapping.json
Restart=always
RestartSec=3s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""


def _install_user_snippet() -> str:
    """Bash that resolves a runtime user without requiring useradd on PATH."""
    return f'''
# Prefer dedicated system user; fall back when useradd/adduser missing (minimal images).
_nologin_shell() {{
  for s in /usr/sbin/nologin /sbin/nologin /bin/false; do
    [[ -x "$s" ]] && {{ echo "$s"; return; }}
  done
  echo /bin/false
}}
_try_create_user() {{
  local u="$1" home="$2" sh
  sh="$(_nologin_shell)"
  id "$u" >/dev/null 2>&1 && return 0
  if [[ -x /usr/sbin/useradd ]]; then
    /usr/sbin/useradd --system --home "$home" --shell "$sh" "$u" && return 0
  fi
  if command -v useradd >/dev/null 2>&1; then
    useradd --system --home "$home" --shell "$sh" "$u" && return 0
  fi
  if command -v adduser >/dev/null 2>&1; then
    # Debian/Ubuntu
    adduser --system --home "$home" --shell "$sh" --no-create-home --group "$u" 2>/dev/null && return 0
    # Alpine / BusyBox
    adduser -S -D -H -h "$home" -s "$sh" "$u" 2>/dev/null && return 0
  fi
  return 1
}}
_resolve_svc_group() {{
  local u="$1"
  if [[ "$u" == "nobody" ]]; then
    if getent group nogroup >/dev/null 2>&1; then echo nogroup; return; fi
    if getent group nobody >/dev/null 2>&1; then echo nobody; return; fi
  fi
  if getent group "$u" >/dev/null 2>&1; then echo "$u"; return; fi
  id -gn "$u" 2>/dev/null || echo "$u"
}}
SVC_USER="{SERVICE_USER}"
if ! id "$SVC_USER" >/dev/null 2>&1; then
  _try_create_user "$SVC_USER" "{INSTALL_ROOT}" || true
fi
if ! id "$SVC_USER" >/dev/null 2>&1; then
  if id nobody >/dev/null 2>&1; then
    SVC_USER=nobody
    echo "pg-redirect: using nobody (useradd/adduser unavailable)"
  else
    SVC_USER=root
    echo "pg-redirect: using root (no unprivileged user available)"
  fi
fi
SVC_GROUP="$(_resolve_svc_group "$SVC_USER")"
echo "pg-redirect runtime user=$SVC_USER group=$SVC_GROUP"
'''


async def install_pg_redirect(
    migrator,
    mapping_file: Path,
    *,
    listen_port: int,
    redirect_base: str,
    panel: str = "x-ui",
    ssl_cert: str = "",
    ssl_key: str = "",
    extra_ports: list[int] | None = None,
    config_override: dict | None = None,
    plain_ports: set[int] | None = None,
    more_certs: list[tuple[Path, Path]] | None = None,
    keep_earlier: bool = False,
    config_dir: str | Path = CONFIG_DIR,
) -> tuple[bool, str]:
    """Install/update native pg-redirect from bundled sources. No network required.

    ``config_override``: use this runtime config as-is (restore from backup).
    ``more_certs``: certificates of further host names in the old links.
    ``plain_ports``: ports that speak plain HTTP although a certificate is given.
    ``keep_earlier``: the links and ports of the installed service stay next to the new ones.
    When the new service does not start, the previous one is put back.
    Never stops other services: the caller has made sure the listen ports are free or
    already held by pg-redirect.
    """
    mapping = Path(mapping_file)
    if not mapping.is_file():
        return False, "mapping file missing"

    src = bundled_pg_redirect_src()
    if not src:
        return False, "bundled tools/pg_redirect not found — reinstall PGClockMG"

    _ensure_pg_redirect_importable(src)
    try:
        from pg_redirect.mapping import normalize_mapping_file

        normalize_mapping_file(mapping, redirect_base=redirect_base)
    except Exception as e:
        migrator.job.log(f"mapping normalize note: {e}")

    extras: list[int] = []
    for p in extra_ports or []:
        try:
            pi = int(p)
        except (TypeError, ValueError):
            continue
        if 1 <= pi <= 65535 and pi != int(listen_port) and pi not in extras:
            extras.append(pi)

    if config_override:
        cfg = {**config_override, "pasarguard_env": str(PASARGUARD_ENV)}
        wanted = [int(listen_port), *extras]
        known = {x["port"]: x for x in listeners_of(cfg)}
        cfg = use_listeners(cfg, [known.get(p) or {"port": p, "certs": []} for p in wanted])
    else:
        cfg = build_runtime_config(
            listen_port=listen_port,
            redirect_base=redirect_base,
            panel=panel,
            ssl_cert=ssl_cert,
            ssl_key=ssl_key,
            extra_ports=extras,
        )
        listeners = listeners_of(cfg)
        for x in listeners:
            if x["port"] in (plain_ports or ()):
                x["certs"] = []
            elif x["certs"]:
                pems = [p for p in (_load_pem_pair(str(c), str(k)) for c, k in more_certs or []) if p]
                x["certs"] = [*x["certs"], *(
                    {"cert": c, "key": k, "names": _certificate_names(c)} for c, k in pems if c != x["certs"][0]["cert"]
                )]
        cfg = use_listeners(cfg, listeners)
    if keep_earlier:
        try:
            earlier = json.loads((Path(config_dir) / "config.json").read_text(encoding="utf-8"))
            links = json.loads((Path(config_dir) / "mapping.json").read_text(encoding="utf-8"))
            from pg_redirect.mapping import merge_mappings

            merged = merge_mappings(links, json.loads(mapping.read_text(encoding="utf-8")))
            cfg = use_listeners(cfg, merge_listeners(listeners_of(cfg), listeners_of(earlier), migrator.job.log))
            mapping.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
            migrator.job.log(f"Old links of the earlier import stay: {len(merged['mappings'])} in total")
        except FileNotFoundError:
            pass  # first import
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return False, f"the links of the earlier import could not be read, so nothing was replaced: {exc}"
    extras = list(cfg["extra_ports"])
    work_cfg = mapping.parent / "pg-redirect-config.json"
    work_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    ssl_on = bool(cfg.get("ssl", {}).get("enabled"))
    migrator.job.log(
        f"pg-redirect config: port={listen_port}"
        + (f"+{extras}" if extras else "")
        + f" redirect_base={redirect_base} ssl={ssl_on}"
    )

    all_ports = [int(listen_port), *extras]
    privileged = needs_privileged_bind(all_ports)
    if privileged:
        migrator.job.log(
            "pg-redirect: privileged listen port detected "
            f"({[p for p in all_ports if p < 1024]}) — service will run as root "
            "so bind on :443 succeeds (3x-ui unprivileged ports unchanged)"
        )

    unit_path = mapping.parent / "pg-redirect.service"
    # Placeholders replaced on the server after resolving the runtime user.
    # For privileged ports the unit is already rooted; sed still no-ops harmlessly.
    unit_path.write_text(
        _systemd_unit(
            "__USER__",
            "__GROUP__",
            need_privileged_bind=privileged,
        ),
        encoding="utf-8",
    )

    probes = [(x["port"], bool(x["certs"])) for x in cfg["listeners"]]
    user_snippet = _install_user_snippet()
    priv_override = ""
    if privileged:
        priv_override = '''
# Ports <1024 cannot be bound by User=pgredirect (EACCES). Force root.
SVC_USER=root
SVC_GROUP=root
echo "pg-redirect: forcing runtime user=root for privileged listen port"
'''

    script = f'''set -euo pipefail
if [[ "$(id -u)" -ne 0 ]]; then
  echo "pg-redirect install requires root" >&2
  exit 1
fi
command -v python3 >/dev/null || {{ echo "python3 missing" >&2; exit 1; }}
command -v systemctl >/dev/null || {{ echo "systemctl missing" >&2; exit 1; }}

# Until everything works, the previous service can come back.
PREV="$(mktemp -d)"
WAS_ACTIVE="$(systemctl is-active {SERVICE_NAME} 2>/dev/null || true)"
PARTS=("{INSTALL_ROOT}/pg_redirect" "{CONFIG_DIR}/mapping.json" "{CONFIG_DIR}/config.json" "{SERVICE_FILE}")
for n in "${{!PARTS[@]}}"; do
  if [[ -e "${{PARTS[$n]}}" ]]; then cp -a "${{PARTS[$n]}}" "$PREV/$n"; fi
done
finish() {{
  code=$?
  if [[ $code -ne 0 ]]; then
    if [[ -e "$PREV/0" && -e "$PREV/1" && -e "$PREV/2" && -e "$PREV/3" ]]; then
      for n in "${{!PARTS[@]}}"; do
        rm -rf "${{PARTS[$n]}}"
        cp -a "$PREV/$n" "${{PARTS[$n]}}"
      done
      systemctl daemon-reload || true
      if [[ "$WAS_ACTIVE" == active ]]; then systemctl restart {SERVICE_NAME} || true; fi
      echo "pg-redirect: the previous service was put back" >&2
    else
      systemctl disable --now {SERVICE_NAME} >/dev/null 2>&1 || true
    fi
  fi
  rm -rf "$PREV"
  exit $code
}}
trap finish EXIT

SRC="{src}"
install -d -m 0755 "{INSTALL_ROOT}"
rm -rf "{INSTALL_ROOT}/pg_redirect"
cp -a "$SRC" "{INSTALL_ROOT}/pg_redirect"
test -f "{INSTALL_ROOT}/pg_redirect/__main__.py"

{user_snippet}
{priv_override}

install -d -m 0750 "{CONFIG_DIR}"
cp -f "{mapping}" "{CONFIG_DIR}/mapping.json"
cp -f "{work_cfg}" "{CONFIG_DIR}/config.json"
chown -R "$SVC_USER:$SVC_GROUP" "{INSTALL_ROOT}" "{CONFIG_DIR}"
chmod 0640 "{CONFIG_DIR}/mapping.json" "{CONFIG_DIR}/config.json"

sed -e "s/__USER__/${{SVC_USER}}/g" -e "s/__GROUP__/${{SVC_GROUP}}/g" \\
  "{unit_path}" > "{SERVICE_FILE}"
chmod 0644 "{SERVICE_FILE}"
echo "pg-redirect unit file identity:"
grep -E '^(User|Group|AmbientCapabilities|CapabilityBoundingSet)=' "{SERVICE_FILE}" || true

timeout 10 systemctl disable --now redirect-server 2>/dev/null || true
systemctl daemon-reload
systemctl enable {SERVICE_NAME}
systemctl restart {SERVICE_NAME}
sleep 1
if ! systemctl is-active --quiet {SERVICE_NAME}; then
  echo "pg-redirect failed to start:" >&2
  systemctl status {SERVICE_NAME} --no-pager -l || true
  journalctl -u {SERVICE_NAME} -n 100 --no-pager || true
  echo "Processes still listening on :{int(listen_port)}:" >&2
  timeout 3 ss -lntp 2>/dev/null | grep -E ":{int(listen_port)}\\b" || true
  exit 1
fi
echo "pg-redirect runtime User=$(systemctl show -p User --value {SERVICE_NAME} 2>/dev/null || true)"

python3 - <<PY
import socket, ssl, sys
req = b"GET /healthz HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\nConnection: close\\r\\n\\r\\n"
for port, ssl_on in {probes!r}:
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        if ssl_on:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname="127.0.0.1")
        sock.sendall(req)
        data = sock.recv(256).decode("iso-8859-1", "replace")
        sock.close()
        if "200" not in data.split("\\r\\n", 1)[0]:
            print("healthz bad response on port", port, data[:120], file=sys.stderr)
            sys.exit(1)
        print("pg-redirect healthz ok on port", port, "ssl=", ssl_on)
    except Exception as e:
        print("healthz failed on port", port, e, file=sys.stderr)
        sys.exit(1)
PY

# The links come from outside: open the ports in a firewall that is switched on.
for port in {" ".join(str(p) for p, _tls in probes)}; do
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "^Status: active"; then
    ufw allow "$port/tcp" >/dev/null 2>&1 || true
  elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --add-port="$port/tcp" >/dev/null 2>&1 || true
    firewall-cmd --permanent --add-port="$port/tcp" >/dev/null 2>&1 || true
  fi
done

echo "pg-redirect active on port {int(listen_port)} as $SVC_USER"
'''

    ok, out = await migrator._run_cmd(["bash", "-c", script], timeout=180)
    if ok:
        migrator.job.log(
            "pg-redirect installed — old subscription paths → PasarGuard /sub/{token}"
        )
        return True, ""
    detail = (out or "")[-1200:]
    # Surface the real bind failure clearly for Hiddify operators
    low = detail.lower()
    if "permission denied" in low or "errno 13" in low or "eacces" in low:
        detail += (
            " — cannot bind privileged port as unprivileged user; "
            "pg-redirect must run as root (or with CAP_NET_BIND_SERVICE) on :443."
        )
    migrator.job.log(f"pg-redirect install failed: {detail}")
    return False, detail


async def pg_redirect_is_active(migrator) -> bool:
    _ok, out = await migrator._run_cmd(
        ["bash", "-c", f"systemctl is-active {SERVICE_NAME} 2>/dev/null || true"],
        timeout=15,
    )
    return "active" in (out or "").split()


# ---------------------------------------------------------------------------
# Self-test: prove old subscription links still reach PasarGuard (read-only).
# ---------------------------------------------------------------------------

# PasarGuard ``/sub/{token}/{client_type}`` values (ConfigFormat).
_PG_CLIENT_TYPES = (
    "links", "links_base64", "xray", "wireguard", "sing_box",
    "clash", "clash_meta", "outline",
)
_SELFTEST_UA = "v2rayNG/1.10.0"


def _mask_sub_path(path: str) -> str:
    """Hide most of the subscription id in logs/UI (``/sub/abcd…``)."""
    parts = (path or "").rstrip("/").rsplit("/", 1)
    if len(parts) != 2 or not parts[1]:
        return path
    sid = parts[1]
    return f"{parts[0]}/{sid[:4]}…" if len(sid) > 6 else path


def _token_base_path(path: str) -> str:
    """``/sub/TOKEN/xray`` → ``/sub/TOKEN``; ``/sub/TOKEN`` unchanged."""
    p = (path or "").rstrip("/")
    head, _, last = p.rpartition("/")
    if head and last in _PG_CLIENT_TYPES:
        return head
    return p


def _http_get(
    url: str,
    *,
    headers: dict | None = None,
    timeout: float = 8.0,
    verify: bool = True,
    connect_host: str | None = None,
) -> dict:
    """Single GET without following redirects. Never raises.

    Returns ``{status, headers, body, error, cert_error}``.
    """
    import http.client
    import ssl as _ssl
    from urllib.parse import urlsplit

    out = {"status": 0, "headers": {}, "body": b"", "error": "", "cert_error": False}
    try:
        parts = urlsplit(url)
        host = parts.hostname or "127.0.0.1"
        https = parts.scheme == "https"
        port = parts.port or (443 if https else 80)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        dial = connect_host or host
        if https:
            ctx = _ssl.create_default_context()
            if not verify:
                ctx.check_hostname = False
                ctx.verify_mode = _ssl.CERT_NONE
            conn = http.client.HTTPSConnection(
                dial, port, timeout=timeout, context=ctx,
            )
        else:
            conn = http.client.HTTPConnection(dial, port, timeout=timeout)
        hdrs = {"Host": f"{host}:{port}" if parts.port else host, "Connection": "close"}
        hdrs.update(headers or {})
        try:
            conn.request("GET", target, headers=hdrs)
            resp = conn.getresponse()
            out["status"] = int(resp.status)
            out["headers"] = {k.lower(): v for k, v in resp.getheaders()}
            out["body"] = resp.read(4096)
        finally:
            conn.close()
    except _ssl.SSLCertVerificationError as e:
        out["error"] = f"certificate not trusted: {e.verify_message or e}"
        out["cert_error"] = True
    except Exception as e:  # noqa: BLE001 - report any network failure
        out["error"] = f"{e.__class__.__name__}: {e}"
    return out


def _panel_get(url: str, *, headers: dict | None = None, timeout: float = 8.0) -> dict:
    """GET a PasarGuard URL: verified TLS first, then unverified, then via localhost."""
    res = _http_get(url, headers=headers, timeout=timeout, verify=True)
    res["cert_trusted"] = None
    if url.startswith("https://") and res["status"]:
        res["cert_trusted"] = True
    if res["cert_error"]:
        res = dict(_http_get(url, headers=headers, timeout=timeout, verify=False), cert_trusted=False)
    if not res["status"]:
        # Public name unreachable from this host (NAT / DNS) — try loopback.
        local = _http_get(
            url, headers=headers, timeout=timeout, verify=False, connect_host="127.0.0.1",
        )
        if local["status"]:
            local["cert_trusted"] = res.get("cert_trusted")
            local["via_localhost"] = True
            return local
    return res


def _load_mapping_rows(mapping_file: Path) -> list[tuple[str, str]]:
    """``[(old_path, new_path)]`` from a pg-redirect mapping file (deduped)."""
    _ensure_pg_redirect_importable()
    from pg_redirect.mapping import path_only

    data = json.loads(Path(mapping_file).read_text(encoding="utf-8"))
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    for _key, entry in (data.get("mappings") or {}).items():
        if not isinstance(entry, dict):
            continue
        new = path_only(entry.get("new_subscription_url") or "")
        olds = [entry.get("old_subscription_url") or ""]
        extra = entry.get("old_paths")
        if isinstance(extra, (list, tuple)):
            olds.extend(str(x) for x in extra if x)
        for old in olds:
            if not old:
                continue
            op = path_only(old)
            if op in seen or op == "/" or new == "/":
                continue
            seen.add(op)
            rows.append((op, new))
    return rows


def _shared_users(mapping_file: Path) -> int:
    """Users that share an old link with another one."""
    entries = (json.loads(mapping_file.read_text(encoding="utf-8")).get("mappings") or {}).values()
    return sum(max(0, len(e.get("new_subscription_urls") or []) - 1) for e in entries if isinstance(e, dict))


def _pick_sample(rows: list[tuple[str, str]], size: int) -> list[tuple[str, str]]:
    base = [r for r in rows if _token_base_path(r[1]) == r[1].rstrip("/")]
    fmt = [r for r in rows if r not in base]
    if size <= 0:
        return []
    picked: list[tuple[str, str]] = []
    if len(base) <= size:
        picked = list(base)
    else:
        step = len(base) / float(size)
        picked = [base[int(i * step)] for i in range(size)]
    if fmt:
        picked.append(fmt[0])  # one JSON/Clash row proves the format route too
    return picked


def run_redirect_selftest(
    mapping_file: Path,
    *,
    listen_port: int,
    ssl_on: bool,
    sample_size: int = 12,
    wait_panel_sec: float = 90.0,
    budget_sec: float = 150.0,
    request_timeout: float = 8.0,
) -> dict:
    """Request old links on the local redirect port and follow them to PasarGuard.

    Read-only: issues GET requests only. Never raises.
    """
    import time

    result: dict = {
        "ran": False, "ok": False, "mapped": 0, "format_rows": 0, "sampled": 0,
        "redirect_ok": 0, "panel_ok": 0, "failures": [], "browser_page": None,
        "panel_cert_trusted": None, "error": "",
    }
    try:
        rows = _load_mapping_rows(Path(mapping_file))
    except Exception as e:  # noqa: BLE001
        result["error"] = f"mapping unreadable: {e}"
        return result
    result["ran"] = True
    result["format_rows"] = sum(
        1 for r in rows if _token_base_path(r[1]) != r[1].rstrip("/")
    )
    result["mapped"] = len(rows) - result["format_rows"] + _shared_users(Path(mapping_file))
    if not rows:
        result["error"] = "mapping is empty"
        return result

    scheme = "https" if ssl_on else "http"
    redirect_root = f"{scheme}://127.0.0.1:{int(listen_port)}"
    sample = _pick_sample(rows, sample_size)
    started = time.monotonic()
    browser_checked = False
    panel_waited = False  # wait for a just-restarted panel once, on the first panel probe

    for old, new in sample:
        if time.monotonic() - started > budget_sec:
            break
        result["sampled"] += 1
        masked = _mask_sub_path(old)
        # As a browser: a link several users share is answered directly to other programs.
        red = _http_get(redirect_root + old, headers={"Accept": "text/html"}, timeout=request_timeout, verify=False)
        location = (red["headers"] or {}).get("location", "")
        if red["status"] not in (301, 302, 307, 308) or not location:
            reason = red["error"] or f"redirect HTTP {red['status'] or 'no response'}"
            result["failures"].append({"path": masked, "reason": reason})
            continue
        from urllib.parse import urlsplit

        loc = urlsplit(location)
        if (loc.path or "").rstrip("/") != new.rstrip("/"):
            result["failures"].append({"path": masked, "reason": "redirect target mismatch"})
            continue
        result["redirect_ok"] += 1

        origin = f"{loc.scheme}://{loc.netloc}"
        base = origin + _token_base_path(loc.path)
        deadline = 0.0 if panel_waited else time.monotonic() + wait_panel_sec
        panel_waited = True
        while True:
            res = _panel_get(base + "/info", timeout=request_timeout)
            if res["status"] == 404:
                # Older panels without /info: fetch the subscription itself.
                res = _panel_get(
                    base, headers={"User-Agent": _SELFTEST_UA}, timeout=request_timeout,
                )
            retry = (not res["status"] or res["status"] >= 500)
            if not retry or time.monotonic() >= deadline:
                break
            time.sleep(3)
        if res.get("cert_trusted") is not None and result["panel_cert_trusted"] is not False:
            result["panel_cert_trusted"] = bool(res["cert_trusted"])
        if res["status"] == 200:
            result["panel_ok"] += 1
        else:
            reason = res["error"] or f"panel HTTP {res['status']}"
            result["failures"].append({"path": masked, "reason": reason})
            continue

        if not browser_checked:
            browser_checked = True
            page = _panel_get(
                base, headers={"Accept": "text/html,application/xhtml+xml"},
                timeout=request_timeout,
            )
            ctype = (page["headers"] or {}).get("content-type", "")
            result["browser_page"] = bool(page["status"] == 200 and "html" in ctype.lower())

    result["ok"] = bool(
        result["sampled"]
        and not result["failures"]
        and result["panel_ok"] == result["sampled"]
    )
    return result


def selftest_messages(result: dict, *, source_clients: int | None = None) -> dict:
    """Human summary + warnings (en/fa/ru) for a self-test result."""
    summary = {"en": [], "fa": [], "ru": []}
    warns = {"en": [], "fa": [], "ru": []}
    if not result or not result.get("ran"):
        err = (result or {}).get("error") or "not run"
        warns["en"].append(f"Old-link self-test did not run ({err}).")
        warns["fa"].append(f"تست خودکار لینک‌های قدیمی اجرا نشد ({err}).")
        warns["ru"].append(f"Самопроверка старых ссылок не выполнена ({err}).")
        return {"summary": summary, "warnings": warns}

    mapped = int(result.get("mapped") or 0)
    sampled = int(result.get("sampled") or 0)
    ok = int(result.get("panel_ok") or 0)
    summary["en"].append(f"Old-link self-test: {ok}/{sampled} sampled links reach PasarGuard ({mapped} links mapped).")
    summary["fa"].append(f"تست خودکار لینک‌های قدیمی: {ok} از {sampled} لینک نمونه سالم به پاسارگارد می‌رسند ({mapped} لینک ثبت شده).")
    summary["ru"].append(f"Самопроверка: {ok}/{sampled} проверенных старых ссылок доходят до PasarGuard (всего {mapped}).")
    fmt = int(result.get("format_rows") or 0)
    if fmt:
        summary["en"].append(f"JSON/Clash old links also mapped: {fmt}.")
        summary["fa"].append(f"لینک‌های JSON/Clash قدیمی هم ثبت شدند: {fmt}.")
        summary["ru"].append(f"Также перенесены JSON/Clash ссылки: {fmt}.")
    if result.get("browser_page"):
        summary["en"].append("Opening an old link in a browser shows the PasarGuard subscription page with the new link.")
        summary["fa"].append("باز کردن لینک قدیمی در مرورگر، صفحه‌ی ساب پاسارگارد را با لینک جدید نشان می‌دهد.")
        summary["ru"].append("Старая ссылка в браузере открывает страницу подписки PasarGuard с новой ссылкой.")

    if source_clients and mapped < int(source_clients):
        miss = int(source_clients) - mapped
        warns["en"].append(f"{miss} of {source_clients} 3x-ui clients have no old-link mapping (no subId in 3x-ui).")
        warns["fa"].append(f"{miss} از {source_clients} کلاینت 3x-ui لینک قدیمی ثبت‌شده ندارند (subId در 3x-ui نداشتند).")
        warns["ru"].append(f"У {miss} из {source_clients} клиентов 3x-ui нет старой ссылки (нет subId).")
    failures = result.get("failures") or []
    if failures:
        detail = "; ".join(list(dict.fromkeys(str(f.get("reason")) for f in failures))[:3])
        warns["en"].append(f"Old-link self-test: {len(failures)} sampled link(s) failed — {detail}")
        warns["fa"].append(f"تست خودکار: {len(failures)} لینک نمونه کار نکرد — {detail}")
        warns["ru"].append(f"Самопроверка: {len(failures)} ссылок не работают — {detail}")
    if result.get("panel_cert_trusted") is False:
        warns["en"].append("PasarGuard HTTPS certificate is not trusted (self-signed or wrong domain) — many clients will refuse the redirected link.")
        warns["fa"].append("گواهی HTTPS پاسارگارد معتبر نیست (self-signed یا دامنه‌ی اشتباه) — بسیاری از کلاینت‌ها لینک ریدایرکت‌شده را رد می‌کنند.")
        warns["ru"].append("HTTPS-сертификат PasarGuard не доверенный — многие клиенты отклонят перенаправленную ссылку.")
    return {"summary": summary, "warnings": warns}


# ---------------------------------------------------------------------------
# Backup / restore of pg-redirect (old subscription links survive a restore).
# ---------------------------------------------------------------------------

BACKUP_DIR_NAME = "pg-redirect"
_BACKUP_FILES = ("config.json", "mapping.json")


def collect_pg_redirect_for_backup(staging: Path, *, config_dir: str | Path = CONFIG_DIR) -> list[str]:
    """Copy live pg-redirect config + mapping into ``staging/pg-redirect/``.

    Returns the copied file names (empty when pg-redirect is not installed).
    """
    src = Path(config_dir)
    if not all((src / name).is_file() for name in _BACKUP_FILES):
        return []
    dest = Path(staging) / BACKUP_DIR_NAME
    dest.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for name in _BACKUP_FILES:
        shutil.copy2(src / name, dest / name)
        copied.append(name)
    return copied


def find_pg_redirect_in_backup(root: Path) -> Path | None:
    """Locate the ``pg-redirect`` folder (with both files) inside an extracted backup."""
    root = Path(root)
    def _ok(cand: Path) -> bool:
        return cand.is_dir() and all((cand / n).is_file() for n in _BACKUP_FILES)

    direct = root / BACKUP_DIR_NAME
    if _ok(direct):
        return direct
    for cand in root.rglob(BACKUP_DIR_NAME):
        if _ok(cand):
            return cand
    return None


def _ports_from_config(cfg: dict) -> list[int]:
    ports: list[int] = []
    for raw in [cfg.get("port"), *(cfg.get("extra_ports") or [])]:
        try:
            p = int(raw)
        except (TypeError, ValueError):
            continue
        if 1 <= p <= 65535 and p not in ports:
            ports.append(p)
    return ports


def _live_pg_redirect_ports(config_dir: str | Path = CONFIG_DIR) -> list[int]:
    try:
        cfg = json.loads((Path(config_dir) / "config.json").read_text(encoding="utf-8"))
        return _ports_from_config(cfg) if isinstance(cfg, dict) else []
    except (OSError, ValueError):
        return []


def _port_busy_local(port: int) -> bool:
    """True when a TCP listener already holds ``port`` on this host.

    Direct bind test — does not depend on ``ss``/``lsof`` (old ``ss`` builds
    lack ``-H`` and would make a busy port look free). ``SO_REUSEADDR`` keeps
    TIME_WAIT leftovers from counting as busy; a real listener still blocks
    the bind. Anything unexpected (e.g. no permission) counts as busy, so we
    never kill an unknown program.
    """
    import errno
    import socket

    for family, addr in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue  # e.g. IPv6 disabled
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                try:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                except OSError:
                    pass
            sock.bind((addr, int(port)))
        except OSError as e:
            if family == socket.AF_INET6 and e.errno in (
                errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT,
            ):
                continue
            return True
        finally:
            sock.close()
    return False


async def _foreign_port_holders(migrator, ports: list[int]) -> dict[int, str]:
    """Ports held by something other than pg-redirect → short description."""
    ours: set[int] = set()
    if await pg_redirect_is_active(migrator):
        # Ports the running pg-redirect already listens on: reinstall only restarts it.
        ours = set(_live_pg_redirect_ports())
    busy: dict[int, str] = {}
    for port in ports:
        if int(port) in ours or not _port_busy_local(int(port)):
            continue
        # Busy: describe the holder for the message (best effort, no -H flag).
        _ok, out = await migrator._run_cmd(
            ["bash", "-c",
             f"timeout 5 ss -lntp 2>/dev/null | grep -E ':{int(port)}\\b' | head -1 || true"],
            timeout=15,
        )
        line = (out or "").strip()
        busy[int(port)] = (line.splitlines()[0][:200] if line else "in use")
    return busy


def _restore_msgs(level: str, en: str, fa: str, ru: str) -> dict:
    return {"level": level, "en": en, "fa": fa, "ru": ru}


_NAMES_SCRIPT = """
import asyncio, json, os, sys
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
async def main():
    engine = create_async_engine(os.environ["SQLALCHEMY_DATABASE_URL"])
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT id, username FROM users WHERE id IN (%s)"))
        print("NAMES " + json.dumps({str(i): n for i, n in rows}))
    await engine.dispose()
asyncio.run(main())
"""


async def _names_in_panel(migrator, ids: list[int]) -> dict[str, str]:
    """User id → name, asked inside the running panel container (every database engine)."""
    from app.services.pasarguard_ops import compose_file_prefix, panel_compose_service

    ok, output = await migrator._run_cmd(
        ["docker", "compose", *compose_file_prefix(), "exec", "-T", "-w", "/code", panel_compose_service(),
         "python", "-c", _NAMES_SCRIPT % ",".join(map(str, ids))],
        cwd=str(PASARGUARD_ENV.parent), timeout=120,
    )
    line = next((x for x in (output or "").splitlines() if x.startswith("NAMES ")), "")
    if not ok or not line:
        raise RuntimeError(f"the users could not be read: {(output or '')[-200:]}")
    return json.loads(line[6:])


async def retire_links_of_other_users(migrator, config_dir: str | Path = "") -> dict:
    """After a restore without old links: stop the service when its links are not for these users.

    A link leads to a user by number. When another database takes the place of the one the
    links were made for, the same numbers belong to other people.
    """
    out: dict = {"present": False, "messages": []}
    mapping = Path(config_dir or CONFIG_DIR) / "mapping.json"
    if not mapping.is_file():
        return out
    entries = json.loads(mapping.read_text(encoding="utf-8")).get("mappings") or {}
    # "earlier:ali" is a link of an earlier import; ":" is not allowed in a user name.
    known = {
        int(e["user_id"]): str(name).rpartition(":")[2]
        for name, e in entries.items() if isinstance(e, dict) and str(e.get("user_id") or "").isdigit()
    }
    if not known:
        return out
    sample = dict(list(known.items())[:500])
    now = await _names_in_panel(migrator, list(sample))
    wrong = [n for i, n in sample.items() if str(i) in now and now[str(i)] != n]
    if len(wrong) * 2 < len(sample):  # a few users may have been renamed
        return out
    ok, output = await migrator._run_cmd(["systemctl", "disable", "--now", SERVICE_NAME], timeout=60)
    migrator.job.log(f"pg-redirect stopped, its links belong to other users ({len(wrong)} of {len(sample)}): {ok} {output[-120:]}")
    # Out of the way, or the next backup would carry these links along and switch them on again.
    aside = mapping.parent.with_name(f"{mapping.parent.name}.unused-{int(time.time())}")
    mapping.parent.rename(aside)
    out["present"] = True
    out["messages"].append(_restore_msgs(
        "warn",
        "The service for old links on this server was switched off: its links were made for the users this restore "
        "replaced and would have opened the subscriptions of other people. Its files are now in " + str(aside) + ".",
        "سرویس لینک‌های قدیمی روی این سرور خاموش شد: لینک‌هایش برای کاربرانی ساخته شده بود که این ریستور جایگزینشان کرد "
        "و اشتراک افراد دیگر را باز می‌کرد. فایل‌هایش در " + str(aside) + " هست.",
        "Служба старых ссылок на этом сервере отключена: её ссылки созданы для пользователей, которых заменило "
        "восстановление, и открывали бы подписки других людей. Файлы теперь в " + str(aside) + ".",
    ))
    return out


def _base_of_this_server(cfg: dict) -> dict:
    """An address in the backup belongs to the old server; a domain stays."""
    import ipaddress
    from urllib.parse import urlsplit

    from app.services.public_ip import is_public, public_ip

    base = str(cfg.get("redirect_base") or cfg.get("redirect_domain") or "")
    host = urlsplit(base).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return {"redirect_base": base, "redirect_domain": base}
    here = public_ip()
    if is_public(here) and ":" not in host:
        base = base.replace(f"//{host}", f"//{here}", 1)
    return {"redirect_base": base, "redirect_domain": base}


def _expired_names(cfg: dict) -> list[str]:
    import tempfile
    import time

    from app.services.certificates import cert_info

    names: set[str] = set()
    with tempfile.TemporaryDirectory() as folder:
        for text in {c["cert"] for x in listeners_of(cfg) for c in x["certs"]}:
            path = Path(folder, "cert.pem")
            path.write_text(text, encoding="utf-8")
            found = cert_info(path)
            if found["expires"] and found["expires"] < time.time():
                names |= found["names"]
    return sorted(names)


async def restore_pg_redirect_from_backup(
    migrator,
    root: Path,
    work_dir: Path,
    *,
    run_selftest: bool = True,
) -> dict:
    """Reinstall + enable pg-redirect from a backup, fully automatic. Never raises.

    Safety: never stops other services or kills processes on a busy port —
    if a listen port is held by something else, the step is skipped with a
    clear message instead.
    """
    out: dict = {"present": False, "installed": False, "messages": []}
    try:
        src = find_pg_redirect_in_backup(Path(root))
        if not src:
            return out
        out["present"] = True
        migrator.job.log("Backup contains pg-redirect (old subscription links) — restoring it automatically…")

        cfg = json.loads((src / "config.json").read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise ValueError("pg-redirect config.json is not an object")
        ports = _ports_from_config(cfg)
        if not ports:
            raise ValueError("pg-redirect config.json has no valid port")
        out["port"] = ports[0]

        work = Path(work_dir) / "pg-redirect-restore"
        work.mkdir(parents=True, exist_ok=True)
        mapping = work / "mapping.json"
        shutil.copy2(src / "mapping.json", mapping)
        json.loads(mapping.read_text(encoding="utf-8"))  # must parse

        busy = await _foreign_port_holders(migrator, ports)
        ports = [p for p in ports if p not in busy]
        if busy:
            detail = "; ".join(f":{p} → {line}" for p, line in busy.items())
            migrator.job.log(f"pg-redirect: port busy: {detail}")
            out["error"] = f"port busy: {detail}"
            out["messages"].append(_restore_msgs(
                "warn",
                f"Old subscription links on port {', '.join(map(str, busy))} were NOT restored: it is used by another program on this server. Free it and run the restore again. ({detail})",
                f"لینک‌های اشتراک قدیمی روی پورت {', '.join(map(str, busy))} بازگردانی نشدند: این پورت روی این سرور دست برنامه‌ی دیگری است. پورت را آزاد کنید و ریستور را دوباره اجرا کنید. ({detail})",
                f"Старые ссылки подписки на порту {', '.join(map(str, busy))} НЕ восстановлены: он занят другой программой. Освободите его и повторите восстановление. ({detail})",
            ))
            if not ports:
                return out
            out["port"] = ports[0]

        cfg = {**cfg, **_base_of_this_server(cfg)}
        ok, err = await install_pg_redirect(
            migrator,
            mapping,
            listen_port=ports[0],
            redirect_base=str(cfg.get("redirect_base") or ""),
            panel=str(cfg.get("panel") or ""),
            extra_ports=ports[1:],
            config_override=cfg,
        )
        out["installed"] = bool(ok)
        if not ok:
            out["error"] = err
            out["messages"].append(_restore_msgs(
                "warn",
                f"Old subscription links were NOT restored: pg-redirect failed to start ({(err or '')[-200:]}). Panel data was restored normally.",
                f"لینک‌های اشتراک قدیمی بازگردانی نشدند: سرویس pg-redirect اجرا نشد ({(err or '')[-200:]}). اطلاعات پنل به‌طور عادی ریستور شد.",
                f"Старые ссылки НЕ восстановлены: pg-redirect не запустился ({(err or '')[-200:]}). Данные панели восстановлены.",
            ))
            return out

        p = ports[0]
        out["messages"].append(_restore_msgs(
            "ok",
            f"Old subscription links restored automatically (pg-redirect active on port {p}, starts on boot).",
            f"لینک‌های اشتراک قدیمی خودکار بازگردانی شدند (pg-redirect روی پورت {p} فعال است و بعد از ریبوت هم خودش بالا می‌آید).",
            f"Старые ссылки подписки восстановлены автоматически (pg-redirect активен на порту {p}, запускается при загрузке).",
        ))
        out["messages"].append(_restore_msgs(
            "info",
            "Old links that use a domain work after its DNS points to this server; links that use the old server IP only work if this server has the same IP.",
            "لینک‌های قدیمی که دامنه دارند بعد از تنظیم DNS روی این سرور کار می‌کنند؛ لینک‌هایی که با IP سرور قبلی ساخته شده‌اند فقط وقتی کار می‌کنند که این سرور همان IP را داشته باشد.",
            "Старые ссылки с доменом работают после смены DNS на этот сервер; ссылки с IP старого сервера — только при том же IP.",
        ))

        if names := _expired_names(cfg):
            out["messages"].append(_restore_msgs(
                "warn",
                f"The certificate of the old links ({', '.join(names)}) has expired. Renew it on this server with certbot "
                "or acme.sh; it is taken over within a day, and old links open again.",
                f"سرتیفیکیت لینک‌های قدیمی ({', '.join(names)}) منقضی شده است. روی همین سرور با certbot یا acme.sh "
                "تمدیدش کنید؛ ظرف یک روز خودکار جایگزین می‌شود و لینک‌ها دوباره باز می‌شوند.",
                f"Срок сертификата старых ссылок ({', '.join(names)}) истёк. Обновите его на этом сервере через certbot "
                "или acme.sh; в течение суток он подставится сам, и ссылки снова откроются.",
            ))

        if run_selftest:
            import asyncio

            main = next(x for x in listeners_of(cfg) if x["port"] == p)
            ssl_on = bool(main["certs"])
            res = await asyncio.to_thread(
                run_redirect_selftest, mapping, listen_port=p, ssl_on=ssl_on,
            )
            out["selftest"] = res
            msgs = selftest_messages(res)
            for lang_key in ("summary", "warnings"):
                level = "ok" if lang_key == "summary" and res.get("ok") else (
                    "info" if lang_key == "summary" else "warn"
                )
                bucket = msgs.get(lang_key) or {}
                for i, en in enumerate(bucket.get("en") or []):
                    out["messages"].append(_restore_msgs(
                        level, en,
                        (bucket.get("fa") or [en])[i] if i < len(bucket.get("fa") or []) else en,
                        (bucket.get("ru") or [en])[i] if i < len(bucket.get("ru") or []) else en,
                    ))
        for m in out["messages"]:
            migrator.job.log(f"[pg-redirect restore] {m['en']}")
    except Exception as e:  # noqa: BLE001 - never break a finished restore
        out["error"] = str(e)
        migrator.job.log(f"pg-redirect restore skipped: {e}")
        if out.get("present"):
            out["messages"].append(_restore_msgs(
                "warn",
                f"Old subscription links were NOT restored: {e}",
                f"لینک‌های اشتراک قدیمی بازگردانی نشدند: {e}",
                f"Старые ссылки подписки НЕ восстановлены: {e}",
            ))
    return out
