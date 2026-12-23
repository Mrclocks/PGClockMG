"""A cut connection must not send a large backup from the start again."""
import os
import socket
import threading
import time
import zipfile

import pytest
import uvicorn

from app.services import backup_stream as stream


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    from app.main import app

    monkeypatch.setattr(stream, "UPLOAD_DIR", tmp_path / "uploads")
    stream._LISTENERS.clear()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield port
    server.should_exit = True
    thread.join(5)


class CuttingProxy:
    """Forwards to ``port``; the first connections are cut after ``limits`` bytes."""

    def __init__(self, port: int, limits: list[int]):
        self.port, self.limits, self.sent = port, list(limits), 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        up = socket.create_connection(("127.0.0.1", self.port))
        first = client.recv(65536)
        limit = None
        up.sendall(first)
        count = len(first)

        def back():
            try:
                while data := up.recv(65536):
                    client.sendall(data)
            except OSError:
                pass
            client.close()

        threading.Thread(target=back, daemon=True).start()
        try:
            while data := client.recv(65536):
                up.sendall(data)
                count += len(data)
                if limit is None and count > 1024 * 1024:  # a body, not a question
                    limit = self.limits.pop(0) if self.limits else 0
                if limit and count >= limit:
                    break
        except OSError:
            pass
        self.sent += count
        up.shutdown(socket.SHUT_RDWR)
        client.close()


@pytest.fixture
def backup(tmp_path):
    path = tmp_path / "pgclockmg-x.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(".env", 'SQLALCHEMY_DATABASE_URL="sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3"\n')
        zf.writestr("db.sqlite3", b"SQLite format 3\x00" + os.urandom(24 * 1024 * 1024))
    return path


def test_transfer_goes_on_after_two_cuts(wizard, backup, tmp_path, monkeypatch):
    monkeypatch.setattr(stream, "_normalize_dest_url", lambda u: u)
    monkeypatch.setattr(stream, "PUSH_RETRY_BACKOFF_SEC", (0.3, 0.3, 0.3))
    monkeypatch.setattr(stream, "PUSH_RESUME_BACKOFF_SEC", (0.3, 0.3, 0.3))
    proxy = CuttingProxy(wizard, [10 * 1024 * 1024, 6 * 1024 * 1024])
    token = stream.create_listener()["token"]
    result = stream.push_backup_file(backup, dest_base_url=proxy.url, token=token)
    proxy.sock.close()
    assert result["ok"], result
    assert not proxy.limits and result["resumed"] == 2
    assert proxy.sent < backup.stat().st_size * 1.3  # not sent three times over
    ready = stream.get_listener(token)
    assert ready["status"] == "ready"
    got = tmp_path / "uploads" / ready["upload_id"] / "backup.zip"
    assert got.read_bytes() == backup.read_bytes()


def test_another_file_never_continues_a_partial_one(wizard, backup, monkeypatch):
    monkeypatch.setattr(stream, "_normalize_dest_url", lambda u: u)
    monkeypatch.setattr(stream, "PUSH_RETRY_BACKOFF_SEC", ())
    monkeypatch.setattr(stream, "PUSH_RESUME_BACKOFF_SEC", ())
    proxy = CuttingProxy(wizard, [10 * 1024 * 1024])
    token = stream.create_listener()["token"]
    assert not stream.push_backup_file(backup, dest_base_url=proxy.url, token=token)["ok"]
    for _ in range(50):
        if stream.get_listener(token)["status"] == "interrupted":
            break
        time.sleep(0.1)
    assert stream.resume_offset(token)["received"] > 0
    other = backup.with_name("other.zip")
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr(".env", "SQLALCHEMY_DATABASE_URL=sqlite:////x\n")
        zf.writestr("db.sqlite3", b"SQLite format 3\x00" + b"\x01" * 5000)
    result = stream.push_backup_file(other, dest_base_url=proxy.url, token=token)
    proxy.sock.close()
    assert result["ok"] and result["resumed"] == 0
