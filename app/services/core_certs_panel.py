"""Runs inside the panel image: make every certificate path of every core usable.

One unreadable certificate stops the whole core, and the panel then drops the
inbounds of that core. Prints one JSON line: {"moved": [...], "placeholder": [...]}.
"""

import asyncio
import datetime
import json
import os
from pathlib import Path

CERTS = Path("/var/lib/pasarguard/certs")
OUTSIDE = CERTS / "outside"  # where a restore puts files the old server kept elsewhere


def replacement(path: str) -> Path | None:
    copy = OUTSIDE / path.lstrip("/")
    if copy.is_file():
        return copy
    wanted = Path(path)
    # <domain>/fullchain.pem: the folder name says whose certificate it is
    same = [p for p in CERTS.rglob(wanted.name) if p.parent.name == wanted.parent.name] if CERTS.is_dir() else []
    return same[0] if len(same) == 1 else None


def placeholder(cert: dict) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    name = Path(cert.get("certificateFile") or cert.get("keyFile")).parent.name
    name = name if "." in name else "missing.invalid"
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name[:64])])
    now = datetime.datetime.now(datetime.timezone.utc)
    made = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False).sign(key, hashes.SHA256())
    )
    folder = CERTS / "placeholder" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "fullchain.pem").write_bytes(made.public_bytes(serialization.Encoding.PEM))
    (folder / "privkey.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (folder / "privkey.pem").chmod(0o600)
    cert["certificateFile"] = str(folder / "fullchain.pem")
    cert.pop("certificate", None)
    if cert.get("usage") != "verify":  # a CA that checks clients has no key
        cert["keyFile"] = str(folder / "privkey.pem")
        cert.pop("key", None)


def repair(config: dict, core: str, report: dict) -> bool:
    changed = False
    for inbound in config.get("inbounds") or []:
        stream = inbound.get("streamSettings") if isinstance(inbound, dict) else None
        tls = (stream or {}).get("tlsSettings") or {}
        for cert in tls.get("certificates") or []:
            if cert.get("serveOnNode") or not (cert.get("certificateFile") or cert.get("keyFile")):
                continue
            # Either half may be inline PEM, and a client CA has no key at all.
            named = [k for k in ("certificateFile", "keyFile") if cert.get(k)]
            if all(os.path.isfile(cert[k]) for k in named):
                continue
            old = cert.get("certificateFile") or cert.get("keyFile")
            found = {k: replacement(cert[k]) for k in named}
            if all(found.values()):
                cert.update({k: str(p) for k, p in found.items()})
                report["moved"].append({"core": core, "inbound": inbound.get("tag"), "from": old,
                                        "to": cert[named[0]]})
            else:
                placeholder(cert)
                report["placeholder"].append({"core": core, "inbound": inbound.get("tag"), "path": old})
            changed = True
    return changed


async def main() -> None:
    from sqlalchemy import select, update
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.db.models import CoreConfig

    table = CoreConfig.__table__
    report = {"moved": [], "placeholder": []}
    engine = create_async_engine(os.environ["SQLALCHEMY_DATABASE_URL"])
    async with engine.begin() as db:
        for row in (await db.execute(select(table.c.id, table.c.name, table.c.config))).all():
            config = row.config if isinstance(row.config, dict) else json.loads(row.config or "{}")
            if repair(config, row.name, report):
                await db.execute(update(table).where(table.c.id == row.id).values(config=config))
    await engine.dispose()
    print("CORE_CERTS " + json.dumps(report), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
