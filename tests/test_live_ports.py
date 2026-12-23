"""Old links keep their port; that must not depend on `ss` being installed."""
import socket

from app.services.panel_import import live


def test_free_and_taken_ports_are_told_apart(monkeypatch):
    monkeypatch.setattr(live, "_sh", lambda *a, **k: (False, "No such file or directory: 'ss'"))
    monkeypatch.setattr(live.time, "sleep", lambda _s: None)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert live.free_port(port) is False
    assert live.free_port(port) is True
