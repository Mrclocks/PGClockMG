"""pg-redirect is included in backups and reinstalled automatically on restore."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import app.services.redirect_ops as ro

_REAL_PORT_BUSY = ro._port_busy_local  # before the autouse fake patches it


class _Job:
    def __init__(self):
        self.lines: list[str] = []

    def log(self, msg: str) -> None:
        self.lines.append(str(msg))

    def set_progress(self, *_a, **_k) -> None:
        pass


class _Mig:
    """Fake migrator: records shell commands, answers is-active / ss probes."""

    def __init__(self, *, active: bool = False, busy: dict[int, str] | None = None):
        self.job = _Job()
        self.cmds: list[str] = []
        self.active = active
        self.busy = busy or {}

    async def _run_cmd(self, cmd, cwd=None, timeout=600, **_k):
        text = " ".join(map(str, cmd))
        self.cmds.append(text)
        if "systemctl is-active" in text:
            return True, "active" if self.active else "inactive"
        if "ss -lntp" in text:
            for port, line in self.busy.items():
                if f":{port}\\b" in text:
                    return True, line
            return True, ""
        return True, ""


import pytest


@pytest.fixture(autouse=True)
def _bind_follows_fake(monkeypatch):
    """Route the real bind test through the fake migrator's busy map."""
    state = {"busy": set()}
    orig_init = _Mig.__init__

    def init(self, *a, **k):
        orig_init(self, *a, **k)
        state["busy"] = set(self.busy)

    monkeypatch.setattr(_Mig, "__init__", init)
    monkeypatch.setattr(ro, "_port_busy_local", lambda p: p in state["busy"])
    yield


def _cfg(port=2096, extra=None, ssl=False) -> dict:
    return {
        "host": "0.0.0.0", "port": port, "extra_ports": extra or [],
        "redirect_base": "https://old.example:8000", "panel": "x-ui",
        "pasarguard_env": "/opt/pasarguard/.env",
        "ssl": {"enabled": ssl, "cert": "", "key": ""},
    }


def _backup_root(tmp: Path, cfg: dict | None = None, nested: bool = False) -> Path:
    root = tmp / "bk"
    d = (root / "x" / "y" / "pg-redirect") if nested else (root / "pg-redirect")
    d.mkdir(parents=True)
    (d / "config.json").write_text(json.dumps(cfg or _cfg()), encoding="utf-8")
    (d / "mapping.json").write_text(json.dumps({"mappings": {
        "a": {"old_subscription_url": "/sub/a1", "new_subscription_url": "/sub/T"},
    }}), encoding="utf-8")
    return root


def test_collect_for_backup(tmp_path):
    live = tmp_path / "etc"
    live.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    assert ro.collect_pg_redirect_for_backup(staging, config_dir=live) == []
    (live / "config.json").write_text("{}", encoding="utf-8")
    assert ro.collect_pg_redirect_for_backup(staging, config_dir=live) == []  # mapping missing
    (live / "mapping.json").write_text("{}", encoding="utf-8")
    assert ro.collect_pg_redirect_for_backup(staging, config_dir=live) == ["config.json", "mapping.json"]
    assert (staging / "pg-redirect" / "mapping.json").is_file()


def test_find_in_backup(tmp_path):
    assert ro.find_pg_redirect_in_backup(tmp_path) is None
    root = _backup_root(tmp_path, nested=True)
    found = ro.find_pg_redirect_in_backup(root)
    assert found is not None and found.name == "pg-redirect"


def test_restore_absent_is_noop(tmp_path):
    mig = _Mig()
    out = asyncio.run(ro.restore_pg_redirect_from_backup(mig, tmp_path, tmp_path))
    assert out == {"present": False, "installed": False, "messages": []}
    assert mig.cmds == []


def test_restore_installs_without_stopping_other_services(tmp_path, monkeypatch):
    root = _backup_root(tmp_path, _cfg(port=2096, extra=[2097]))
    calls = {}

    async def fake_install(migrator, mapping, **kw):
        calls.update(kw, mapping=Path(mapping))
        return True, ""

    monkeypatch.setattr(ro, "install_pg_redirect", fake_install)
    mig = _Mig()
    out = asyncio.run(ro.restore_pg_redirect_from_backup(mig, root, tmp_path, run_selftest=False))
    assert out["present"] and out["installed"]
    assert calls["stop_competing"] is False
    assert calls["listen_port"] == 2096 and calls["extra_ports"] == [2097]
    assert calls["config_override"]["port"] == 2096
    assert calls["mapping"].is_file()
    assert out["messages"][0]["level"] == "ok"
    assert any("restored" in ln for ln in mig.job.lines)


def test_restore_skips_when_port_held_by_other_program(tmp_path, monkeypatch):
    root = _backup_root(tmp_path, _cfg(port=443))

    async def boom(*_a, **_k):
        raise AssertionError("must not install on a busy port")

    monkeypatch.setattr(ro, "install_pg_redirect", boom)
    mig = _Mig(busy={443: 'LISTEN 0 4096 *:443 users:(("nginx",pid=1))'})
    out = asyncio.run(ro.restore_pg_redirect_from_backup(mig, root, tmp_path))
    assert out["present"] and not out["installed"]
    assert "port busy" in out["error"]
    assert out["messages"][0]["level"] == "warn"
    assert "nginx" in out["messages"][0]["fa"]


def test_restore_reinstalls_when_port_is_ours(tmp_path, monkeypatch):
    root = _backup_root(tmp_path)

    async def fake_install(*_a, **_k):
        return True, ""

    monkeypatch.setattr(ro, "install_pg_redirect", fake_install)
    monkeypatch.setattr(ro, "_live_pg_redirect_ports", lambda *_a: [2096])
    mig = _Mig(active=True, busy={2096: "LISTEN python3"})
    out = asyncio.run(ro.restore_pg_redirect_from_backup(mig, root, tmp_path, run_selftest=False))
    assert out["installed"]


def test_restore_active_service_on_other_port_does_not_hide_busy_port(tmp_path, monkeypatch):
    root = _backup_root(tmp_path, _cfg(port=443))

    async def boom(*_a, **_k):
        raise AssertionError("must not install on a busy port")

    monkeypatch.setattr(ro, "install_pg_redirect", boom)
    monkeypatch.setattr(ro, "_live_pg_redirect_ports", lambda *_a: [2096])
    mig = _Mig(active=True, busy={443: "LISTEN nginx"})
    out = asyncio.run(ro.restore_pg_redirect_from_backup(mig, root, tmp_path))
    assert not out["installed"] and "port busy" in out["error"]


def test_restore_install_failure_is_soft(tmp_path, monkeypatch):
    root = _backup_root(tmp_path)

    async def fail(*_a, **_k):
        return False, "python3 missing"

    monkeypatch.setattr(ro, "install_pg_redirect", fail)
    out = asyncio.run(ro.restore_pg_redirect_from_backup(_Mig(), root, tmp_path))
    assert out["present"] and not out["installed"]
    assert "python3 missing" in out["messages"][0]["en"]


def test_restore_corrupt_config_is_soft(tmp_path):
    root = _backup_root(tmp_path)
    (root / "pg-redirect" / "config.json").write_text("{bad", encoding="utf-8")
    out = asyncio.run(ro.restore_pg_redirect_from_backup(_Mig(), root, tmp_path))
    assert out["present"] and not out["installed"] and out["messages"]


def test_install_no_stop_competing_never_touches_other_services(tmp_path):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"mappings": {}}), encoding="utf-8")
    mig = _Mig()
    ok, _ = asyncio.run(ro.install_pg_redirect(
        mig, mapping, listen_port=443, redirect_base="", panel="hiddify",
        config_override=_cfg(port=443), stop_competing=False,
    ))
    assert ok
    joined = "\n".join(mig.cmds)
    assert "systemctl stop x-ui" not in joined
    assert "hiddify-nginx" not in joined
    assert "docker stop" not in joined
    cfg = json.loads((tmp_path / "pg-redirect-config.json").read_text(encoding="utf-8"))
    assert cfg["port"] == 443 and cfg["pasarguard_env"]


def test_unit_restarts_always():
    assert "Restart=always" in ro._systemd_unit()


def test_port_busy_local_real_socket():
    import socket

    _port_busy_local = _REAL_PORT_BUSY

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert _port_busy_local(port) is True
    finally:
        srv.close()
    assert _port_busy_local(port) is False
