"""Password-protected copies of a backup, for places outside this server.

The result is an ordinary AES-256 zip that holds the backup zip, so 7-Zip or
WinRAR can open it too.
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

CHUNK = 1024 * 1024


class WrongPassword(ValueError):
    pass


def encrypt_copy(source: Path, password: str, dest: Path) -> Path:
    import pyzipper

    with pyzipper.AESZipFile(dest, "w", compression=pyzipper.ZIP_STORED, encryption=pyzipper.WZ_AES,
                             allowZip64=True) as zf:
        zf.setpassword(password.encode("utf-8"))
        with source.open("rb") as src, zf.open(source.name, "w", force_zip64=True) as out:
            shutil.copyfileobj(src, out, CHUNK)
    dest.chmod(0o600)
    return dest


def is_encrypted(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return any(info.flag_bits & 1 for info in zf.infolist())
    except (OSError, zipfile.BadZipFile):
        return False


def decrypt(path: Path, password: str, dest: Path) -> Path:
    """Write the zip inside ``path`` to ``dest``; other protected zips are repacked without a password."""
    import pyzipper

    try:
        with pyzipper.AESZipFile(path) as zf:
            zf.setpassword(password.encode("utf-8"))
            members = [i for i in zf.infolist() if not i.is_dir()]
            if len(members) == 1 and members[0].filename.lower().endswith(".zip"):
                with zf.open(members[0]) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out, CHUNK)
            else:
                with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as out:
                    for info in members:
                        with zf.open(info) as src, out.open(info.filename, "w", force_zip64=True) as target:
                            shutil.copyfileobj(src, target, CHUNK)
    except (RuntimeError, zipfile.BadZipFile) as exc:  # wrong password, or a failed authentication code
        dest.unlink(missing_ok=True)
        raise WrongPassword("wrong_password") from exc
    return dest
