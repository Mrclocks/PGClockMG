"""Daily: take renewed certificates over into the copies PGClockMG made.

Certbot and acme.sh renew their own files. pg-redirect keeps the certificate in its config
(it may not read /etc/letsencrypt), and the panel container only sees its data folder, so
both would present the old certificate until it expires. Runs on its own: stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import ssl
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Iterable, Iterator

ROOTS = (Path("/etc/letsencrypt/live"), Path("/root/.acme.sh"), Path("/root/cert"))
SOON = 30 * 86400
_MAX_FILE = 256 * 1024


def info(cert: Path) -> tuple[set[str], float, bool]:
    """(names, end of validity, self-signed); no names when the file cannot be read."""
    try:
        data = ssl._ssl._test_decode_cert(str(cert))  # type: ignore[attr-defined]
        ends = ssl.cert_time_to_seconds(data["notAfter"])
    except Exception:  # noqa: BLE001 - private helper: any failure means "unknown"
        return set(), 0, False
    names = {str(v).lower() for _k, v in data.get("subjectAltName", ())}
    names |= {str(v).lower() for rdn in data.get("subject", ()) for k, v in rdn if k == "commonName"}
    return names, ends, data.get("subject") == data.get("issuer")


def pair_ok(cert: Path, key: Path) -> bool:
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=lambda: "")
        return True
    except (OSError, ssl.SSLError, ValueError):
        return False


def pairs(roots: Iterable[Path]) -> Iterator[tuple[Path, Path]]:
    for root in roots:
        for folder, dirs, files in os.walk(root) if root.is_dir() else ():
            dirs[:] = [d for d in dirs if d not in ("archive", "backup")]
            paths = [Path(folder, f) for f in sorted(files)]
            paths = [p for p in paths if p.is_file() and p.stat().st_size <= _MAX_FILE]
            certs = sorted(
                (p for p in paths if p.suffix in (".pem", ".cer", ".crt")), key=lambda p: "full" not in p.name)
            for key in (p for p in paths if p.suffix in (".pem", ".key")):
                match = next((c for c in certs if c != key and pair_ok(c, key)), None)
                if match:
                    yield match, key


def covers(names: set[str], wanted: set[str]) -> bool:
    return bool(wanted) and all(n in names or "*." + n.partition(".")[2] in names for n in wanted)


def better(cert: Path, roots: Iterable[Path], now: float) -> tuple[Path, Path] | None:
    """A pair for the same names that is valid longer, once ``cert`` is close to its end."""
    names, ends, own = info(cert)
    names = {n for n in names if any(c.isalpha() for c in n)}  # addresses are never in a public certificate
    if not names or (not own and ends - now > SOON):
        return None
    found = []
    for new, key in pairs(roots):
        new_names, new_ends, new_own = info(new)
        if covers(new_names, names) and not new_own and new_ends > now and (own or new_ends > ends):
            found.append((new_ends, new, key))
    return max(found)[1:] if found else None


def _replace(path: Path, text: str) -> None:
    """Swap the file in one step; owner and mode stay."""
    old = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, old.st_mode & 0o777)
    os.chown(tmp, old.st_uid, old.st_gid)
    os.replace(tmp, path)


def renew_redirect(config: Path, roots: Iterable[Path], now: float) -> list[str]:
    """Names whose certificate in the pg-redirect config was replaced."""
    if not config.is_file():
        return []
    data = json.loads(config.read_text(encoding="utf-8"))
    blocks = [data.get("ssl"), *(c for x in data.get("listeners") or [] for c in x.get("certs") or [])]
    done: dict[str, tuple[Path, Path] | None] = {}
    changed: set[str] = set()
    with tempfile.TemporaryDirectory() as folder:
        for block in blocks:
            if not isinstance(block, dict) or not block.get("cert"):
                continue
            if block["cert"] not in done:
                current = Path(folder, "current.pem")
                current.write_text(block["cert"], encoding="utf-8")
                done[block["cert"]] = better(current, roots, now)
            pair = done[block["cert"]]
            if pair:
                names = info(pair[0])[0]
                block.update(cert=pair[0].read_text(encoding="utf-8"), key=pair[1].read_text(encoding="utf-8"))
                if "names" in block:
                    block["names"] = sorted(names)
                changed |= names
    if changed:
        _replace(config, json.dumps(data, indent=2))
    return sorted(changed)


def renew_panel(certs: Path, roots: Iterable[Path], now: float) -> list[str]:
    """Names whose copy in the panel's certificate folder was replaced."""
    changed: set[str] = set()
    for cert, key in list(pairs([certs])):
        if cert.is_symlink() or key.is_symlink():
            continue  # already follows the original
        pair = better(cert, roots, now)
        if pair:
            _replace(key, pair[1].read_text(encoding="utf-8"))
            _replace(cert, pair[0].read_text(encoding="utf-8"))
            changed |= info(cert)[0]
    return sorted(changed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/pg-redirect/config.json"))
    parser.add_argument("--certs", type=Path, default=Path("/var/lib/pasarguard/certs"))
    parser.add_argument("--root", type=Path, action="append", help="where renewed certificates are")
    parser.add_argument("--restart-redirect", default="")
    parser.add_argument("--restart-panel", default="")
    args = parser.parse_args(argv)
    roots, now, code = args.root or list(ROOTS), time.time(), 0
    for what, names, restart in (
        ("panel", renew_panel(args.certs, roots, now), args.restart_panel),
        ("pg-redirect", renew_redirect(args.config, [*roots, args.certs], now), args.restart_redirect),
    ):
        if names:
            print(f"{what}: new certificate for {', '.join(names)}")
            if restart:
                code = subprocess.run(shlex.split(restart), check=False).returncode or code
    return code


if __name__ == "__main__":
    raise SystemExit(main())
