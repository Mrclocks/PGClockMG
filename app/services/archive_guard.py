"""Zip / tar upload safety guards shared by upload, restore, and cleanup flows."""

from __future__ import annotations

import gzip
import os
import re
import shutil
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path


DEFAULT_MAX_UPLOAD_BYTES = 500 * 1024 * 1024
DEFAULT_MAX_OVERRIDE_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_MAX_ZIP_FILES = 20_000
# Panel sqlite dumps of several GB are legitimate; zip-bomb still constrained by
# compression ratio + total uncompressed caps.
DEFAULT_MAX_ZIP_ENTRY_BYTES = 8 * 1024 * 1024 * 1024
DEFAULT_MAX_ZIP_TOTAL_BYTES = 16 * 1024 * 1024 * 1024
DEFAULT_MAX_ZIP_RATIO = 200
# Legitimate panel dumps (text SQL / sparse sqlite) often exceed the bomb ratio.
DEFAULT_MAX_PANEL_ZIP_RATIO = 1000
# When the UI "large upload" override is on, raise entry/total further.
DEFAULT_MAX_OVERRIDE_ZIP_ENTRY_BYTES = 32 * 1024 * 1024 * 1024
DEFAULT_MAX_OVERRIDE_ZIP_TOTAL_BYTES = 64 * 1024 * 1024 * 1024


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


MAX_UPLOAD_BYTES = _env_int("PG_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES)
MAX_OVERRIDE_UPLOAD_BYTES = _env_int("PG_MAX_OVERRIDE_UPLOAD_BYTES", DEFAULT_MAX_OVERRIDE_UPLOAD_BYTES)
MAX_ZIP_FILES = _env_int("PG_MAX_ZIP_FILES", DEFAULT_MAX_ZIP_FILES)
MAX_ZIP_ENTRY_BYTES = _env_int("PG_MAX_ZIP_ENTRY_BYTES", DEFAULT_MAX_ZIP_ENTRY_BYTES)
MAX_ZIP_TOTAL_BYTES = _env_int("PG_MAX_ZIP_TOTAL_BYTES", DEFAULT_MAX_ZIP_TOTAL_BYTES)
MAX_ZIP_RATIO = _env_int("PG_MAX_ZIP_RATIO", DEFAULT_MAX_ZIP_RATIO)
MAX_PANEL_ZIP_RATIO = _env_int("PG_MAX_PANEL_ZIP_RATIO", DEFAULT_MAX_PANEL_ZIP_RATIO)
MAX_OVERRIDE_ZIP_ENTRY_BYTES = _env_int(
    "PG_MAX_OVERRIDE_ZIP_ENTRY_BYTES", DEFAULT_MAX_OVERRIDE_ZIP_ENTRY_BYTES,
)
MAX_OVERRIDE_ZIP_TOTAL_BYTES = _env_int(
    "PG_MAX_OVERRIDE_ZIP_TOTAL_BYTES", DEFAULT_MAX_OVERRIDE_ZIP_TOTAL_BYTES,
)


def preferred_temp_dir() -> str:
    """Prefer UPLOAD_DIR / WORK_DIR (more free space) over system /tmp."""
    from app.config import UPLOAD_DIR, WORK_DIR

    candidates: list[tuple[int, str]] = []
    for d in (UPLOAD_DIR, WORK_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(str(d)).free
            candidates.append((free, str(d)))
        except OSError:
            continue
    if not candidates:
        import tempfile

        return tempfile.gettempdir()
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def zip_ratio_limit(*, panel_backup: bool = False) -> int:
    if panel_backup:
        return max(MAX_ZIP_RATIO, MAX_PANEL_ZIP_RATIO)
    return MAX_ZIP_RATIO


def _ratio_too_high_message(ratio: int, limit: int, *, panel_backup: bool) -> str:
    if panel_backup:
        return (
            f"Zip compression ratio is too high ({ratio}× > {limit}×). "
            "This usually means a damaged download. Re-download the backup, "
            "or raise PG_MAX_PANEL_ZIP_RATIO / PG_MAX_ZIP_RATIO on the server."
        )
    return (
        f"Zip compression ratio is too high ({ratio}× > {limit}×) — possible zip bomb. "
        "If this is a real panel backup (large text dump / sparse sqlite), enable "
        "«large upload» or raise PG_MAX_ZIP_RATIO / PG_MAX_PANEL_ZIP_RATIO on the server."
    )


@dataclass(frozen=True)
class ZipPreflight:
    files: int
    total_uncompressed: int
    total_compressed: int
    largest_entry: int
    compression_ratio: int


_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_safe_id(value: str | None) -> bool:
    """True for ids we generate (uuid slices) — never a path fragment."""
    return bool(value and _SAFE_ID_RE.match(value))


def resolve_within(base: Path, name: str | None) -> Path | None:
    """base/name, but only when `name` is a safe id that stays inside `base`."""
    if not is_safe_id(name):
        return None
    target = base / str(name)
    try:
        target.resolve().relative_to(base.resolve())
    except (ValueError, OSError):
        return None
    return target


def safe_upload_name(filename: str | None) -> str:
    name = Path(filename or "upload.bin").name.strip()
    if not name or name in (".", ".."):
        return "upload.bin"
    return name.replace("\x00", "_")


def allowed_upload_bytes(allow_override: bool = False) -> int:
    if allow_override and MAX_OVERRIDE_UPLOAD_BYTES > MAX_UPLOAD_BYTES:
        return MAX_OVERRIDE_UPLOAD_BYTES
    return MAX_UPLOAD_BYTES


def zip_entry_limit_bytes(allow_large: bool = False) -> int:
    """Per-member uncompressed limit; large-upload override raises the ceiling."""
    if allow_large:
        return max(MAX_ZIP_ENTRY_BYTES, MAX_OVERRIDE_ZIP_ENTRY_BYTES)
    return MAX_ZIP_ENTRY_BYTES


def zip_total_limit_bytes(allow_large: bool = False) -> int:
    if allow_large:
        return max(MAX_ZIP_TOTAL_BYTES, MAX_OVERRIDE_ZIP_TOTAL_BYTES)
    return MAX_ZIP_TOTAL_BYTES


def looks_like_panel_backup_zip(path: str | Path | zipfile.ZipFile) -> bool:
    """True when zip namelist looks like a PasarGuard/PGClock panel backup.

    Used to auto-raise large-upload ceilings for legitimate panel dumps without
    weakening ratio / path-traversal bomb guards.
    """
    try:
        if isinstance(path, zipfile.ZipFile):
            names = [n.replace("\\", "/").lstrip("./") for n in path.namelist()]
        else:
            with zipfile.ZipFile(path, "r") as zf:
                names = [n.replace("\\", "/").lstrip("./") for n in zf.namelist()]
    except (OSError, zipfile.BadZipFile):
        return False

    lower = [n.lower() for n in names]
    has_db = False
    for n in lower:
        base = n.rsplit("/", 1)[-1]
        if base in ("db.sqlite3", "db_backup.sql") or n.endswith("/db.sqlite3"):
            has_db = True
            break
        if n == "pg_dump/manifest.tsv" or n.startswith("pg_dump/"):
            has_db = True
            break
        if base.endswith(".sql") and "dump" in base:
            has_db = True
            break
    if not has_db:
        # Any root-level .sql / .sqlite3 alongside .env is enough.
        has_env = any(n == ".env" or n.endswith("/.env") for n in lower)
        has_sqlish = any(
            n.rsplit("/", 1)[-1].endswith((".sql", ".sqlite3", ".db"))
            for n in lower
            if not n.endswith("/")
        )
        return has_env and has_sqlish
    return True


def resolve_allow_large_for_zip(path: str | Path, requested: bool = False) -> bool:
    """Honor explicit override, else auto-large for recognized panel backup zips."""
    if requested:
        return True
    return looks_like_panel_backup_zip(path)


def _entry_too_large_message(filename: str, size: int, limit: int, *, allow_large: bool) -> str:
    size_mb = max(1, size // (1024 * 1024))
    limit_mb = max(1, limit // (1024 * 1024))
    if allow_large:
        return (
            f"Zip entry too large: {filename} ({size_mb} MB > {limit_mb} MB). "
            f"Raise PG_MAX_OVERRIDE_ZIP_ENTRY_BYTES (or PG_MAX_ZIP_ENTRY_BYTES) on the server."
        )
    return (
        f"Zip entry too large: {filename} ({size_mb} MB > {limit_mb} MB). "
        f"Enable «large upload» override in the wizard, or raise PG_MAX_ZIP_ENTRY_BYTES."
    )


def preflight_zip(zf: zipfile.ZipFile, *, allow_large: bool = False) -> ZipPreflight:
    infos = zf.infolist()
    total_uncompressed = 0
    total_compressed = 0
    files = 0
    largest_entry = 0
    entry_limit = zip_entry_limit_bytes(allow_large)
    total_limit = zip_total_limit_bytes(allow_large)
    panel_backup = looks_like_panel_backup_zip(zf)

    for info in infos:
        name = info.filename.replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError(f"Unsafe zip entry: {info.filename}")
        if info.is_dir():
            continue
        files += 1
        if files > MAX_ZIP_FILES:
            raise ValueError("Zip contains too many files")
        if info.file_size > entry_limit:
            raise ValueError(
                _entry_too_large_message(
                    info.filename, info.file_size, entry_limit, allow_large=allow_large,
                )
            )
        total_uncompressed += info.file_size
        total_compressed += max(info.compress_size, 0)
        largest_entry = max(largest_entry, info.file_size)
        if total_uncompressed > total_limit:
            raise ValueError("Zip expands beyond the safe extraction limit")

    ratio_base = max(total_compressed, 1)
    compression_ratio = total_uncompressed // ratio_base if total_uncompressed else 0
    ratio_limit = zip_ratio_limit(panel_backup=panel_backup)
    if total_uncompressed and compression_ratio > ratio_limit:
        raise ValueError(
            _ratio_too_high_message(compression_ratio, ratio_limit, panel_backup=panel_backup)
        )

    return ZipPreflight(
        files=files,
        total_uncompressed=total_uncompressed,
        total_compressed=total_compressed,
        largest_entry=largest_entry,
        compression_ratio=compression_ratio,
    )


def safe_extract_zip_file(
    path: str | Path,
    dest: Path,
    *,
    allow_large: bool = False,
) -> ZipPreflight:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            return safe_extract(zf, dest, allow_large=allow_large)
    except zipfile.BadZipFile as e:
        raise ValueError("Bad zip file") from e


def safe_extract(
    zf: zipfile.ZipFile,
    dest: Path,
    *,
    allow_large: bool = False,
) -> ZipPreflight:
    report = preflight_zip(zf, allow_large=allow_large)
    entry_limit = zip_entry_limit_bytes(allow_large)
    total_limit = zip_total_limit_bytes(allow_large)
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    extracted_total = 0
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if not name or name.startswith("/") or ".." in name.split("/"):
            raise ValueError(f"Unsafe zip entry: {info.filename}")
        target = dest / name
        try:
            resolved = target.resolve()
            resolved.relative_to(dest_resolved)
        except (ValueError, OSError) as exc:
            raise ValueError(f"Unsafe zip entry: {info.filename}") from exc
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with zf.open(info) as src, open(target, "wb") as out:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
                if written > entry_limit:
                    raise ValueError(
                        _entry_too_large_message(
                            info.filename, written, entry_limit, allow_large=allow_large,
                        )
                    )
                if extracted_total + written > total_limit:
                    raise ValueError("Zip expands beyond the safe extraction limit")
        extracted_total += written
        if extracted_total > total_limit:
            raise ValueError("Zip expands beyond the safe extraction limit")
    return report


# ---------------------------------------------------------------------------
# Generic backup archives: zip, tar, tar.gz/tgz (marzban.sh `backup` format),
# including a zip that merely wraps one inner archive. Detection is by content,
# so a tar.gz renamed to ``.zip`` (Telegram ``backup_part_aa``) still opens.
# ---------------------------------------------------------------------------

ARCHIVE_SUFFIXES = (".zip", ".tar.gz", ".tgz", ".tar", ".gz")


def sniff_archive_kind(path: str | Path) -> str | None:
    """Return ``zip`` / ``tar`` / ``gzip`` from file magic, else None."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return None
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    return None


def is_tar_or_zip(path: str | Path) -> bool:
    """An archive with files inside; a single gzipped dump is not one."""
    kind = sniff_archive_kind(path)
    if kind != "gzip":
        return kind is not None
    try:
        with gzip.open(path, "rb") as fh:
            return fh.read(512)[257:262] == b"ustar"
    except (OSError, EOFError):
        return False


def is_archive_filename(name: str) -> bool:
    return str(name or "").lower().endswith(ARCHIVE_SUFFIXES)


def safe_extract_tar_file(
    path: str | Path,
    dest: Path,
    *,
    allow_large: bool = False,
) -> ZipPreflight:
    """Extract regular files/dirs from a (gzip) tar with the zip-equivalent guards.

    Links, devices and FIFOs are skipped; absolute / ``..`` member paths are refused.
    """
    import tarfile

    entry_limit = zip_entry_limit_bytes(allow_large)
    total_limit = zip_total_limit_bytes(allow_large)
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    files = 0
    total = 0
    largest = 0
    try:
        tf = tarfile.open(path, "r:*")
    except (tarfile.TarError, OSError, EOFError) as e:
        raise ValueError(f"Bad tar archive: {e}") from e
    with tf:
        try:
            for member in tf:
                name = member.name.replace("\\", "/")
                while name.startswith("./"):
                    name = name[2:]
                if not name or name == ".":
                    continue
                if name.startswith("/") or ".." in name.split("/"):
                    raise ValueError(f"Unsafe tar entry: {member.name}")
                target = dest / name
                try:
                    target.resolve().relative_to(dest_resolved)
                except (ValueError, OSError) as exc:
                    raise ValueError(f"Unsafe tar entry: {member.name}") from exc
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    continue  # symlink / hardlink / device: never materialize
                files += 1
                if files > MAX_ZIP_FILES:
                    raise ValueError("Archive contains too many files")
                if member.size > entry_limit:
                    raise ValueError(
                        _entry_too_large_message(
                            member.name, member.size, entry_limit, allow_large=allow_large,
                        )
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                written = 0
                with src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > entry_limit:
                            raise ValueError(
                                _entry_too_large_message(
                                    member.name, written, entry_limit, allow_large=allow_large,
                                )
                            )
                        if total + written > total_limit:
                            raise ValueError("Archive expands beyond the safe extraction limit")
                        out.write(chunk)
                total += written
                largest = max(largest, written)
        except (tarfile.TarError, EOFError, zlib.error) as e:
            raise ValueError(f"Bad tar archive: {e}") from e
    try:
        packed = max(Path(path).stat().st_size, 1)
    except OSError:
        packed = 1
    return ZipPreflight(
        files=files,
        total_uncompressed=total,
        total_compressed=packed,
        largest_entry=largest,
        compression_ratio=total // packed if total else 0,
    )


def _extract_one(path: Path, dest: Path, *, allow_large: bool) -> ZipPreflight:
    kind = sniff_archive_kind(path)
    if kind == "zip":
        return safe_extract_zip_file(path, dest, allow_large=allow_large)
    if kind in ("gzip", "tar"):
        return safe_extract_tar_file(path, dest, allow_large=allow_large)
    raise ValueError("Not a zip or tar.gz archive")


def safe_extract_archive(
    path: str | Path,
    dest: Path,
    *,
    allow_large: bool = False,
    max_depth: int = 2,
) -> ZipPreflight:
    """Extract zip / tar / tar.gz by content; unwrap a lone inner archive.

    marzban.sh Telegram backups are ``backup_part_aa.tar.gz`` (often re-zipped or
    renamed ``.zip`` by users). When the archive holds exactly one file and that
    file is itself an archive, it is extracted in place (up to ``max_depth``).
    """
    path = Path(path)
    report = _extract_one(path, dest, allow_large=allow_large)
    depth = 1
    while depth < max_depth:
        files = [p for p in dest.rglob("*") if p.is_file()]
        if len(files) != 1:
            break
        inner = files[0]
        if sniff_archive_kind(inner) is None:
            break
        box = dest / "_inner"
        if box.exists():
            break
        report = _extract_one(inner, box, allow_large=allow_large)
        try:
            inner.unlink()
        except OSError:
            pass
        depth += 1
    return report
