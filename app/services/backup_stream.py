"""Server-to-server backup streaming (source push → destination wizard receive)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import UPLOAD_DIR
from app.services.backup_net import UnsafeDestinationError, normalize_stream_dest_url

_LOCK = threading.RLock()
_LISTENERS: dict[str, dict[str, Any]] = {}

LISTENER_TTL_SEC = 30 * 60
LISTENER_READY_TTL_SEC = 6 * 60 * 60  # keep ready listeners long enough for the UI
STREAM_CHUNK = 1024 * 1024
WRITE_BATCH = 4 * 1024 * 1024  # receiver: written and hashed in one thread call
STALE_WRITER_SEC = 10  # a receiver without data for this long may be taken over
PROGRESS_EVERY = 1 * 1024 * 1024
MAX_STREAM_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB hard cap even without expected_size
PUSH_JOB_TTL_SEC = 60 * 60
PUSH_JOB_MAX_FINISHED = 50
PUSH_RETRY_BACKOFF_SEC = (2, 4, 8)
# Once data has flowed the receiver exists: wait out a longer outage, then go on.
PUSH_RESUME_BACKOFF_SEC = (2, 4, 8, 15, 30, 60, 120)

_PUSH_JOBS: dict[str, dict[str, Any]] = {}
_PUSH_LOCK = threading.RLock()


def _prune_push_jobs() -> None:
    """Drop old finished push jobs (age > 1h or more than 50 finished)."""
    now = time.time()
    finished = [
        (k, v) for k, v in list(_PUSH_JOBS.items())
        if v.get("status") in ("success", "error")
    ]
    for key, job in finished:
        started = float(job.get("started_at") or 0)
        if started and (now - started) > PUSH_JOB_TTL_SEC:
            _PUSH_JOBS.pop(key, None)
    finished = sorted(
        (
            (k, v) for k, v in _PUSH_JOBS.items()
            if v.get("status") in ("success", "error")
        ),
        key=lambda kv: float(kv[1].get("started_at") or 0),
    )
    while len(finished) > PUSH_JOB_MAX_FINISHED:
        key, _ = finished.pop(0)
        _PUSH_JOBS.pop(key, None)


def get_push_job(job_id: str) -> dict | None:
    with _PUSH_LOCK:
        _prune_push_jobs()
        job = _PUSH_JOBS.get(job_id)
        return dict(job) if job else None


def _start_job(name: str, first: dict, work: Any) -> dict:
    """Run ``work(update)`` in a thread; ``update(**fields)`` is what the UI polls."""
    job_id = secrets.token_hex(6)
    job = {
        "job_id": job_id, "status": "queued", "phase": "queued", "bytes_sent": 0, "bytes_total": 0,
        "resumed": 0, "error": None, "result": None, "started_at": time.time(), **first,
    }
    with _PUSH_LOCK:
        _prune_push_jobs()
        _PUSH_JOBS[job_id] = job

    def update(**fields: Any) -> None:
        with _PUSH_LOCK:
            job.update(fields)
            _PUSH_JOBS[job_id] = job

    def _run() -> None:
        try:
            work(update)
        except Exception as exc:
            update(status="error", error=str(exc))

    threading.Thread(target=_run, daemon=True, name=f"{name}-{job_id}").start()
    return {k: job[k] for k in ("job_id", "bytes_total", "phase")} | {"status": "queued"}


def _push_and_report(update: Any, path: Path, *, extra: dict | None = None, **target: Any) -> None:
    def on_progress(sent: int, total: int, *, phase: str = "sending") -> None:
        update(status=phase, phase=phase, bytes_sent=int(sent), bytes_total=int(total))

    update(status="connecting", phase="connecting")
    result = push_backup_file(path, progress_cb=on_progress, **target)
    shown = {**extra, "stream": result} if extra is not None else result
    if result.get("ok"):
        update(status="success", phase="success", bytes_sent=int(result.get("size_bytes") or 0),
               result=shown, error=None)
    else:
        update(status="error", phase="sending", error=result.get("error") or "stream_failed", result=shown)


def start_push_async(path: Path, *, dest_base_url: str, token: str, sha256: str | None = None) -> dict:
    """Background push so the backup UI can poll progress."""
    size = path.stat().st_size if path.is_file() else 0
    return _start_job(
        "stream-push", {"bytes_total": size},
        lambda update: _push_and_report(update, path, dest_base_url=dest_base_url, token=token, sha256=sha256),
    )


def _purge_expired() -> None:
    now = time.time()
    dead = [k for k, v in _LISTENERS.items() if float(v.get("expires_at") or 0) < now]
    for k in dead:
        part = (_LISTENERS.pop(k, None) or {}).get("_partial")
        if part:
            part.discard()


def create_listener(*, label: str | None = None) -> dict:
    """Destination side: create a one-time receive token."""
    with _LOCK:
        _purge_expired()
        token = secrets.token_urlsafe(24)
        info = {
            "token": token,
            "label": label or "",
            "created_at": time.time(),
            "expires_at": time.time() + LISTENER_TTL_SEC,
            "status": "listening",  # listening | receiving | interrupted | ready | error | consumed
            "bytes_received": 0,
            "expected_size": None,
            "expected_sha256": None,
            "filename": None,
            "upload_id": None,
            "error": None,
            "_partial": None,
        }
        _LISTENERS[token] = info
        return dict(info)


def get_listener(token: str) -> dict | None:
    with _LOCK:
        _purge_expired()
        info = _LISTENERS.get(token)
        if not info:
            return None
        # Keep listening tokens alive while the UI polls (large transfers need headroom).
        if info.get("status") == "listening":
            info["expires_at"] = time.time() + LISTENER_TTL_SEC
        return dict(info)


def mark_listener_consumed(token: str) -> None:
    with _LOCK:
        info = _LISTENERS.get(token)
        if info:
            info["status"] = "consumed"


def _normalize_dest_url(dest_base_url: str) -> str:
    return normalize_stream_dest_url(dest_base_url)


class ListenerBusyError(RuntimeError):
    """Raised when a second writer tries to use a receiving listener."""

    def __init__(self):
        super().__init__("listener_busy")


class _Partial:
    """What has arrived so far. It outlives a cut connection, so sending can go on."""

    def __init__(self, sha256: str | None, size: int | None):
        self.sha256, self.size = (sha256 or "").lower(), size
        self.upload_id = secrets.token_hex(8)
        self.dir = UPLOAD_DIR / self.upload_id
        self.path = self.dir / "backup.partial"
        self.hasher = hashlib.sha256()
        self.received = 0
        self.writer = object()  # the request that may write now
        self.touched = time.time()

    def open(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.dir).free
        if self.size and free < (self.size - self.received) + 64 * 1024 * 1024:
            raise RuntimeError(f"not_enough_disk:{free}")
        self.path.touch()

    def append(self, chunks: list[bytes]) -> None:
        with self.path.open("ab") as fh:
            for chunk in chunks:
                fh.write(chunk)
                self.hasher.update(chunk)
                self.received += len(chunk)

    def same_file(self, sha256: str | None, size: int | None) -> bool:
        return bool(self.sha256) and self.sha256 == (sha256 or "").lower() and self.size == size

    def discard(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def resume_offset(token: str) -> dict:
    """How much of which file the receiver already holds."""
    with _LOCK:
        _purge_expired()
        info = _LISTENERS.get(token)
        if not info:
            raise FileNotFoundError("listener_not_found")
        part = info.get("_partial")
        return {"received": part.received if part else 0, "sha256": part.sha256 if part else ""}


def _claim_partial(token: str, *, filename, sha256, size, offset: int) -> _Partial:
    """Make this request the only writer of the listener."""
    with _LOCK:
        _purge_expired()
        info = _LISTENERS.get(token)
        if not info:
            raise FileNotFoundError("listener_not_found")
        part: _Partial | None = info.get("_partial")
        if info.get("status") == "receiving":
            # A cut line can leave the old request waiting; the same file may take over.
            idle = part and time.time() - part.touched > STALE_WRITER_SEC
            if not (idle and part.same_file(sha256, size)):
                raise ListenerBusyError()
        elif info.get("status") not in ("listening", "interrupted", "error"):
            raise RuntimeError(f"listener_status_{info.get('status')}")
        if offset:
            if not part or not part.same_file(sha256, size) or part.received != offset:
                raise ListenerBusyError()  # the source asks again where to go on
            part.writer, part.touched = object(), time.time()
        else:
            if part:
                part.writer = None  # a request that still hangs on it has no say any more
                part.discard()
            part = info["_partial"] = _Partial(sha256, size)
        info.update({
            "status": "receiving", "error": None, "expected_sha256": sha256, "expected_size": size,
            "filename": filename or "streamed-backup.zip", "upload_id": part.upload_id,
            "bytes_received": part.received,
        })
        return part


def _progress(token: str, part: _Partial) -> None:
    part.touched = time.time()
    with _LOCK:
        info = _LISTENERS.get(token)
        if info:
            info["bytes_received"] = part.received
            info["expires_at"] = time.time() + LISTENER_TTL_SEC


def _finish(part: _Partial, filename: str) -> dict:
    """Check the whole file and publish it as an upload. Blocking."""
    from app.services.backup_engine import verify_backup_archive

    digest = part.hasher.hexdigest()
    if part.sha256 and digest != part.sha256:
        raise RuntimeError("checksum_mismatch")
    if part.size is not None and part.received != part.size:
        raise RuntimeError(f"size_mismatch:{part.received}:{part.size}")
    if part.received < 64:
        raise RuntimeError("empty_stream")
    dest = part.dir / "backup.zip"
    os.replace(part.path, dest)
    # A damaged archive must fail now, not when it is restored.
    verified = verify_backup_archive(dest, expected_sha256=digest)
    if not verified.get("ok"):
        raise RuntimeError(f"stream_zip_invalid:{verified.get('error') or 'verify_failed'}")
    meta = {
        "upload_id": part.upload_id, "filename": filename, "size_bytes": part.received, "sha256": digest,
        "source": "stream", "received_at": time.time(),
        "integrity": {"ok": True, "crc_ok": bool(verified.get("crc_ok")), "members": verified.get("members")},
    }
    (part.dir / "stream_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {"ok": True, "upload_id": part.upload_id, "size_bytes": part.received, "sha256": digest}


async def receive_stream(
    token: str,
    request_stream,
    *,
    filename: str | None = None,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    offset: int = 0,
) -> dict:
    """Write a request body into an upload. Disk, hash and check run outside the event loop."""
    part = _claim_partial(token, filename=filename, sha256=expected_sha256, size=expected_size, offset=offset)
    me = part.writer
    complete = False
    try:
        await asyncio.to_thread(part.open)
        waiting: list[bytes] = []
        held = 0

        async def flush() -> None:
            nonlocal waiting, held
            if part.writer is not me:
                raise ListenerBusyError()
            chunks, waiting, held = waiting, [], 0
            await asyncio.shield(asyncio.to_thread(part.append, chunks))
            if part.received > min(MAX_STREAM_BYTES, expected_size or MAX_STREAM_BYTES):
                raise RuntimeError("stream_too_large")
            _progress(token, part)

        try:
            async for chunk in request_stream:
                waiting.append(chunk)
                held += len(chunk)
                if held >= WRITE_BATCH:
                    await flush()
        finally:
            if waiting and part.writer is me:
                await flush()
        complete = True
        result = await asyncio.to_thread(_finish, part, filename or "backup.zip")
        with _LOCK:
            if token in _LISTENERS:
                _LISTENERS[token].update({
                    "status": "ready", "bytes_received": part.received, "upload_id": part.upload_id,
                    "error": None, "sha256": result["sha256"], "_partial": None,
                    # Ready stays discoverable longer so the UI does not show "not found".
                    "expires_at": time.time() + LISTENER_READY_TTL_SEC,
                })
        return result
    except BaseException as exc:
        if part.writer is not me:
            raise  # another request goes on with this file
        # A cut line keeps what arrived; anything else starts clean.
        keep = not complete and not isinstance(exc, RuntimeError) and bool(part.sha256) and part.received > 0
        if not keep:
            part.discard()
        # The source connects again by itself after a cut line, from zero if need be.
        broken = isinstance(exc, OSError) and not isinstance(exc, ConnectionError)
        lost = not complete and not broken and not isinstance(exc, RuntimeError)
        with _LOCK:
            info = _LISTENERS.get(token)
            if info:
                info.update({
                    "status": "interrupted" if lost else "error", "error": "connection_lost" if lost else str(exc),
                    "upload_id": None, "_partial": part if keep else None,
                })
        raise


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(STREAM_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _http_error_payload(resp: httpx.Response) -> dict:
    text = (resp.text or "")[:400]
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = str(body.get("detail") or body.get("error") or "")[:200]
    except Exception:
        detail = ""
    if not detail:
        detail = text.strip().replace("\n", " ")[:200] or "http_error"
    code = f"http_{resp.status_code}:{detail}"
    return {
        "ok": False,
        "error": code,
        "status_code": resp.status_code,
        "response_text": text,
    }


def _is_retryable_network_error(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.RemoteProtocolError,
            httpx.ReadError,
            httpx.WriteError,
        ),
    )


def _is_retryable_http_status(status_code: int) -> bool:
    """409 = destination still briefly ``receiving`` after a dropped connection."""
    return int(status_code) == 409


def push_backup_file(
    path: Path,
    *,
    dest_base_url: str,
    token: str,
    sha256: str | None = None,
    timeout: float = 3600.0,
    progress_cb: Any | None = None,
) -> dict:
    """Source side: stream a local zip to destination /api/stream/receive/{token}."""
    if not path.is_file():
        return {"ok": False, "error": "file_missing"}
    try:
        base = _normalize_dest_url(dest_base_url)
    except UnsafeDestinationError:
        raise
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not token or not str(token).strip():
        return {"ok": False, "error": "token_missing"}
    tok = token.strip()
    url = f"{base}/api/stream/receive/{tok}"
    size = path.stat().st_size
    if size < 64:
        return {"ok": False, "error": "file_too_small"}
    if not sha256:
        sha256 = _file_sha256(path)

    def report(sent: int, phase: str) -> None:
        if progress_cb:
            progress_cb(sent, size, phase=phase)

    def body(start: int):
        sent = reported = start
        with path.open("rb") as fh:
            fh.seek(start)
            while chunk := fh.read(STREAM_CHUNK):
                yield chunk
                sent += len(chunk)
                if sent - reported >= PROGRESS_EVERY or sent >= size:
                    reported = sent
                    report(sent, "sending")

    timeout_cfg = httpx.Timeout(timeout, connect=30.0)
    best = 0  # most the receiver was ever known to hold
    failures = 0
    resumed = 0
    while True:
        report(best, "connecting")
        try:
            with httpx.Client(timeout=timeout_cfg, follow_redirects=False) as client:
                start = _receiver_offset(client, url, sha256, size) if failures else 0
                if start > best:
                    best, failures = start, 0
                headers = {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size - start),
                    "X-Backup-Filename": path.name,
                    "X-Backup-Sha256": sha256,
                    "X-Backup-Size": str(size),
                    "Connection": "close",
                }
                if start:
                    headers["X-Backup-Offset"] = str(start)
                    resumed += 1
                resp = client.put(url, content=body(start), headers=headers)
            if resp.status_code < 400:
                try:
                    answer = resp.json()
                except ValueError:
                    answer = {"raw": (resp.text or "")[:400]}
                return {"ok": True, "response": answer, "sha256": sha256, "size_bytes": size,
                        "dest": url, "resumed": resumed}
            failed = _http_error_payload(resp)
            again = _is_retryable_http_status(resp.status_code)
        except Exception as exc:
            failed = {"ok": False, "error": str(exc) or type(exc).__name__}
            again = _is_retryable_network_error(exc)
        waits = PUSH_RESUME_BACKOFF_SEC if best else PUSH_RETRY_BACKOFF_SEC
        if not again or failures >= len(waits):
            return failed
        time.sleep(waits[failures])
        failures += 1


def _receiver_offset(client: httpx.Client, url: str, sha256: str, size: int) -> int:
    """Bytes the receiver kept from the last try; 0 for one that cannot resume."""
    try:
        resp = client.get(url)
        held = resp.json() if resp.status_code == 200 else {}
        start = int(held.get("received") or 0)
        return start if held.get("sha256") == sha256.lower() and 0 < start < size else 0
    except Exception:
        return 0


def start_create_and_stream_async(
    *,
    dest_base_url: str,
    token: str,
) -> dict:
    """Create a fresh backup then push it — one job the UI can poll end-to-end.

    Existing create / stream-send endpoints remain unchanged; this only adds a
    combined path. Failures during create never delete older backups.
    """
    # Validate destination before starting create (fail fast, no orphan work).
    try:
        dest = normalize_stream_dest_url(dest_base_url)
    except UnsafeDestinationError:
        raise
    except ValueError as exc:
        raise UnsafeDestinationError(str(exc)) from exc
    tok = (token or "").strip()
    if not tok:
        raise ValueError("token_missing")

    def work(update: Any) -> None:
        from app.services.backup_engine import create_backup_bundle, resolve_backup_path

        update(status="creating", phase="creating")
        created = create_backup_bundle(trigger="manual+stream") or {}
        if created.get("status") != "success":
            update(status="error", error=created.get("error") or "backup_create_failed", result={"create": created})
            return
        backup_id = str(created.get("backup_id") or "")
        path = resolve_backup_path(backup_id)
        if not path:
            update(status="error", error="backup_file_missing_after_create", result={"create": created})
            return
        sha = None
        with contextlib.suppress(OSError, ValueError, AttributeError):
            sha = json.loads(path.with_suffix(path.suffix + ".json").read_text(encoding="utf-8")).get("sha256")
        made = {"backup_id": backup_id, "filename": path.name, "size_bytes": created.get("size_bytes")}
        update(backup_id=backup_id, filename=path.name, bytes_total=path.stat().st_size, result={"create": made})
        _push_and_report(update, path, extra={"create": made}, dest_base_url=dest, token=tok, sha256=sha)

    return _start_job("create-stream", {"backup_id": None, "filename": None}, work)
