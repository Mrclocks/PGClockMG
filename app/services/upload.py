"""File upload handler."""

import os
import shutil
import tempfile
import uuid
from pathlib import Path

from app.config import UPLOAD_DIR
from app.services.archive_guard import (
    is_tar_or_zip,
    preferred_temp_dir,
    resolve_allow_large_for_zip,
    safe_extract_archive,
    safe_upload_name,
)
from app.services.backup_crypt import decrypt, is_encrypted
from app.services.backup_analyzer import analyze_upload_directory, get_upload_dir as _dir_for_id


def save_upload(
    src_path: str | Path,
    filename: str,
    *,
    allow_large: bool = False,
) -> dict:
    cleanup_tmp = False
    cleanup_path: Path | None = None
    if isinstance(src_path, (bytes, bytearray)):
        tmp_dir = Path(tempfile.mkdtemp(prefix="pg-upload-save-", dir=preferred_temp_dir()))
        src_tmp = tmp_dir / safe_upload_name(filename)
        src_tmp.write_bytes(bytes(src_path))
        src_path = src_tmp
        cleanup_tmp = True
        cleanup_path = src_tmp
    try:
        src_path = Path(src_path)
        upload_id = str(uuid.uuid4())[:12]
        dest_dir = UPLOAD_DIR / upload_id
        dest_dir.mkdir(parents=True, exist_ok=True)

        filename = safe_upload_name(filename)
        dest_file = dest_dir / filename
        shutil.copy2(src_path, dest_file)

        if is_encrypted(dest_file):
            return {"upload_id": upload_id, "filename": filename, "needs_password": True}

        zip_error = None
        zip_meta = None
        effective_large = bool(allow_large)

        if is_tar_or_zip(dest_file):  # by content: marzban.sh backups are tar.gz, often renamed
            effective_large = resolve_allow_large_for_zip(dest_file, allow_large)
            try:
                zip_meta = safe_extract_archive(
                    dest_file, dest_dir / "extracted", allow_large=effective_large,
                )
            except ValueError as e:
                zip_error = str(e)

        if zip_error:
            try:
                shutil.rmtree(dest_dir, ignore_errors=True)
            except Exception:
                pass
            return {
                "upload_id": upload_id,
                "filename": filename,
                "path": str(dest_file),
                "size": 0,
                "detected": {},
                "analysis": None,
                "allow_large_upload": bool(effective_large),
                "error": zip_error,
            }

        from app.services.secret_vault import upload_scope
        analysis = analyze_upload_directory(dest_dir, vault_scope=upload_scope(upload_id))
        detected = _legacy_detected(analysis)

        result = {
            "upload_id": upload_id,
            "filename": filename,
            "path": str(dest_file),
            "size": dest_file.stat().st_size,
            "detected": detected,
            "analysis": analysis,
            "allow_large_upload": bool(effective_large),
        }
        if zip_meta:
            result["zip_preflight"] = {
                "files": zip_meta.files,
                "total_uncompressed": zip_meta.total_uncompressed,
                "largest_entry": zip_meta.largest_entry,
                "compression_ratio": zip_meta.compression_ratio,
            }
        return result
    finally:
        if cleanup_tmp and cleanup_path is not None:
            try:
                cleanup_path.unlink(missing_ok=True)
            except Exception:
                pass
            try:
                cleanup_path.parent.rmdir()
            except Exception:
                pass


def get_upload_dir(upload_id: str) -> Path | None:
    return _dir_for_id(upload_id, UPLOAD_DIR)


def get_upload_path(upload_id: str) -> str | None:
    upload_dir = get_upload_dir(upload_id)
    if not upload_dir:
        return None
    zips = sorted(p for p in upload_dir.iterdir() if p.is_file() and p.suffix.lower() == ".zip")
    if zips:
        return str(zips[0])
    for f in sorted(upload_dir.iterdir()):
        if f.is_file() and f.name != "stream_meta.json":
            return str(f)
    return str(upload_dir)


def get_upload_analysis(upload_id: str) -> dict | None:
    upload_dir = get_upload_dir(upload_id)
    if not upload_dir:
        return None
    from app.services.secret_vault import upload_scope
    return analyze_upload_directory(upload_dir, vault_scope=upload_scope(upload_id))


def _legacy_detected(analysis: dict) -> dict:
    return {
        "has_sqlite": analysis["categories"].get("database_sqlite", 0) > 0,
        "has_sql": analysis["categories"].get("database_sql", 0) > 0,
        "has_env": analysis["categories"].get("config_env", 0) > 0,
        "panel_hint": analysis.get("panel_hint"),
        "source_db": analysis.get("detected_source_db"),
        "backup_ok": analysis.get("backup_ok"),
    }


def unlock_upload(upload_id: str, password: str) -> dict:
    """Open a password-protected upload and go on with what is inside."""
    folder = _dir_for_id(upload_id, UPLOAD_DIR)
    locked = next((f for f in sorted(folder.iterdir()) if f.is_file() and is_encrypted(f)), None) if folder else None
    if not locked:
        raise FileNotFoundError("Upload not found")
    work = Path(tempfile.mkdtemp(prefix="pg-unlock-", dir=preferred_temp_dir()))
    try:
        result = save_upload(decrypt(locked, password, work / locked.name), locked.name, allow_large=True)
        shutil.rmtree(folder, ignore_errors=True)
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)


def use_local_backup(path: Path) -> dict:
    """Offer a backup made on this server to the restore, without an upload."""
    upload_id = str(uuid.uuid4())[:12]
    dest = UPLOAD_DIR / upload_id / "backup.zip"
    dest.parent.mkdir(parents=True)
    try:
        os.link(path, dest)
    except OSError:
        shutil.copy2(path, dest)
    return {"upload_id": upload_id, "filename": path.name}
