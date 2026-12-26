"""Bring the TLS files an xray config points at into PasarGuard's certs folder.

The panel container only sees /var/lib/pasarguard, so a pair anywhere else (certbot,
acme.sh, another panel's folder) makes the whole core refuse to start. Every pair is
checked (key belongs to certificate) before it is used, looked up by path first and by
domain name second. When it cannot be found at all, a self-signed stand-in keeps the
other inbounds alive and the result says which domain still needs its real certificate.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import ssl
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from app.config import PASARGUARD_DATA

CONTAINER_CERTS = "/var/lib/pasarguard/certs"
KNOWN_ROOTS = (
    Path("/etc/letsencrypt/live"),
    Path("/root/.acme.sh"),
    Path("/root/cert"),
    Path("/var/lib/marzban/certs"),
    Path("/var/lib/marzneshin/certs"),
    Path("/var/lib/rebecca/certs"),
    Path("/opt/hiddify-manager/ssl"),
    Path("/opt/remnawave/nginx"),
    Path("/usr/local/s-ui/cert"),
)
_CERT_SUFFIXES = {".pem", ".crt", ".cer", ".cert"}
_KEY_SUFFIXES = {".pem", ".key"}
_MAX_FILE = 256 * 1024


def pair_ok(cert: Path, key: Path) -> bool:
    """Both files are readable PEM and the key belongs to the certificate."""
    try:
        if not (0 < cert.stat().st_size <= _MAX_FILE and 0 < key.stat().st_size <= _MAX_FILE):
            return False
        # A callable password stops OpenSSL from prompting on an encrypted key.
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=lambda: "")
        return True
    except (OSError, ssl.SSLError, ValueError):
        return False


def cert_info(cert: Path) -> dict[str, Any]:
    """{"names": set of domains/IPs, "expires": unix time, "self_signed": bool} – empty when unreadable."""
    try:
        data = ssl._ssl._test_decode_cert(str(cert))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - private helper: any failure means "unknown"
        return {"names": set(), "expires": 0, "self_signed": False}
    names = {str(v).lower() for _k, v in data.get("subjectAltName", ())}
    names |= {
        str(v).lower() for rdn in data.get("subject", ()) for k, v in rdn if k == "commonName"
    }
    try:
        expires = ssl.cert_time_to_seconds(data["notAfter"])
    except (KeyError, ValueError):
        expires = 0
    self_signed = bool(data.get("subject")) and data.get("subject") == data.get("issuer")
    return {"names": names, "expires": expires, "self_signed": self_signed}


def _covers(names: set[str], domain: str) -> bool:
    return domain in names or "*." + domain.partition(".")[2] in names


def covers(cert: Path, domain: str) -> bool:
    return _covers(cert_info(cert)["names"], domain)


def iter_pairs(roots: Iterable[Path]) -> Iterator[tuple[Path, Path]]:
    """Every matching certificate/key pair in the folders below ``roots``."""
    for root in roots:
        if not root.is_dir():
            continue
        for folder, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in ("archive", "node_modules"))
            if folder.count(os.sep) - str(root).count(os.sep) > 4:
                dirs[:] = []
            paths = [Path(folder) / f for f in sorted(files)]
            certs = [p for p in paths if p.suffix.lower() in _CERT_SUFFIXES]
            keys = [p for p in paths if p.suffix.lower() in _KEY_SUFFIXES]
            # fullchain first: a leaf alone breaks clients that lack the intermediate.
            certs.sort(key=lambda p: ("full" not in p.name.lower(), p.name))
            for key in keys:
                for cert in certs:
                    if cert != key and pair_ok(cert, key):
                        yield cert, key
                        break


def find_pair(domain: str, roots: Iterable[Path]) -> tuple[Path, Path] | None:
    """The longest-valid pair issued for ``domain`` (wildcards count).

    A self-signed one, often valid for ten years, never wins over a real one.
    """
    best: tuple[tuple[bool, float], tuple[Path, Path]] | None = None
    for cert, key in iter_pairs(roots):
        info = cert_info(cert)
        rank = (not info["self_signed"], info["expires"])
        if _covers(info["names"], domain) and (best is None or rank > best[0]):
            best = (rank, (cert, key))
    return best[1] if best else None


def _on_host(path: str) -> Path:
    """Container path of the PasarGuard data folder → path on this machine."""
    prefix = "/var/lib/pasarguard/"
    return PASARGUARD_DATA / path[len(prefix):] if path.startswith(prefix) else Path(path)


def locate(path: str, roots: Iterable[Path]) -> list[Path]:
    """Places a file named in a source config may be: its own path, then the upload."""
    text = (path or "").strip()
    if not text or "\x00" in text:
        return []
    found = [_on_host(text)] if text.startswith("/") else []
    parts = Path(text).parts[1:] if text.startswith("/") else Path(text).parts
    if ".." in parts:
        return []
    for root in roots:
        if not root.is_dir():
            continue
        # Longest matching tail first: certs/a.com/key.pem before key.pem.
        for start in range(len(parts)):
            tail = "/".join(parts[start:])
            hits = sorted(p for p in root.rglob(parts[-1]) if p.as_posix().endswith("/" + tail))
            if hits:
                found.extend(hits)
                break
    return [p for p in found if p.is_file()]


def certificate_entries(node: Any) -> Iterator[tuple[dict, str]]:
    """(certificate entry, server name) for every TLS block in an xray config."""
    if isinstance(node, dict):
        certs = node.get("certificates")
        if isinstance(certs, list):
            name = str(node.get("serverName") or "")
            for item in certs:
                if isinstance(item, dict):
                    yield item, name
        for value in node.values():
            yield from certificate_entries(value)
    elif isinstance(node, list):
        for value in node:
            yield from certificate_entries(value)


def _slug(domain: str) -> str:
    text = re.sub(r"[^a-z0-9.-]+", "-", domain.lower().lstrip("*.")).strip(".-")
    return text[:120] or "inbound"


def install_pair(cert: Path, key: Path, domain: str, certs_root: Path) -> tuple[str, str]:
    """Copy a pair to certs/<domain>/ and return the paths the container sees."""
    slug = _slug(domain)
    folder = certs_root / slug
    target = folder / "fullchain.pem"
    if folder.is_file() or (
        target.is_file() and target.resolve() != cert.resolve()
        and target.read_bytes() != cert.read_bytes()
    ):
        slug += "-" + hashlib.sha256(cert.read_bytes()).hexdigest()[:8]
        folder = certs_root / slug
        target = folder / "fullchain.pem"
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o755)
    for src, dst, mode in ((cert, target, 0o644), (key, folder / "privkey.pem", 0o600)):
        if not (dst.exists() and dst.resolve() == src.resolve()):
            shutil.copyfile(src, dst)
        os.chmod(dst, mode)
    return f"{CONTAINER_CERTS}/{slug}/fullchain.pem", f"{CONTAINER_CERTS}/{slug}/privkey.pem"


def _self_signed(domain: str) -> tuple[Path, Path] | None:
    from app.services.redirect_ops import generate_self_signed_pem

    work = Path(tempfile.mkdtemp(prefix="pgclock-cert-"))
    pem = generate_self_signed_pem(domain, work)
    if not pem:
        return None
    return work / "pg-redirect-self.crt", work / "pg-redirect-self.key"


def transfer(
    config: dict,
    *,
    upload_roots: Iterable[Path] = (),
    certs_root: Path | None = None,
    log: Callable[[str], None] = lambda _m: None,
    known_roots: Iterable[Path] = KNOWN_ROOTS,
) -> dict[str, list[str]]:
    """Make every certificate path in ``config`` valid inside the panel container.

    Changes ``config`` in place. Returns the domains per outcome: ``ok`` (already in
    place), ``copied``, ``replaced`` (another certificate of the same domain was used),
    ``self_signed`` and ``expired``.
    """
    certs_root = certs_root or PASARGUARD_DATA / "certs"
    upload_roots = [r for r in upload_roots if r]
    report: dict[str, list[str]] = {
        "ok": [], "copied": [], "replaced": [], "self_signed": [], "expired": [],
    }
    done: dict[tuple[str, str], tuple[str, str]] = {}

    def note(kind: str, domain: str) -> None:
        if domain not in report[kind]:
            report[kind].append(domain)

    for entry, server_name in certificate_entries(config):
        cert_ref, key_ref = entry.get("certificateFile"), entry.get("keyFile")
        if not cert_ref or not key_ref:
            continue  # inline PEM travels with the config
        ref = (str(cert_ref), str(key_ref))
        if ref in done:
            entry["certificateFile"], entry["keyFile"] = done[ref]
            continue
        pair = next(
            (
                (c, k)
                for c in locate(ref[0], upload_roots) for k in locate(ref[1], upload_roots)
                if pair_ok(c, k)
            ),
            None,
        )
        names = cert_info(pair[0])["names"] if pair else set()
        domain = server_name.lower().strip() or next(iter(sorted(names)), "")
        if not domain:
            hint = re.search(r"([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?:_ecc)?/[^/]+$", ref[0].lower())
            domain = hint.group(1) if hint else "inbound"
        kind = "copied"
        if pair is None:
            pair = find_pair(domain, [*upload_roots, certs_root, *known_roots])
            # The stand-in of an earlier import is still only a stand-in.
            kind = "self_signed" if pair and cert_info(pair[0])["self_signed"] else "replaced"
        made = None
        if pair is None:
            pair = made = _self_signed(domain)
            kind = "self_signed"
        if pair is None:
            log(f"Certificate for {domain} is missing and no stand-in could be made")
            continue
        inside = all(
            p.startswith("/var/lib/pasarguard/") and _on_host(p).is_file() for p in ref
        )
        if inside and kind == "copied" and pair[0].resolve() == _on_host(ref[0]).resolve():
            note("ok", domain)
            done[ref] = ref
        else:
            done[ref] = install_pair(pair[0], pair[1], domain, certs_root)
            note(kind, domain)
            log(f"Certificate for {domain}: {kind} → {done[ref][0]}")
        if made:
            shutil.rmtree(made[0].parent, ignore_errors=True)
        elif cert_info(pair[0])["expires"] and cert_info(pair[0])["expires"] < time.time():
            note("expired", domain)
        entry["certificateFile"], entry["keyFile"] = done[ref]
    return report
