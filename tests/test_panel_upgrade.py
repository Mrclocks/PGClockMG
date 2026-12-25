"""Settings PasarGuard 6 dropped are carried over, and nothing changes for a 5.6 panel."""

import json
import re
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import pasarguard_ops as ops
from app.services.migrators import marzban
from app.services.migrators.base import MigrationJob
from app.services.native_migration import legacy_settings as legacy
from app.services.native_migration import schema_upgrade
from app.services.panel_import.landing import Landing
from tests.test_panel_import import SCHEMA

FRAGMENT = {"xray": {"packets": "tlshello", "length": "100-200", "interval": "10-20"}}
NOISE = {"xray": [{"type": "rand", "packet": "10-20", "delay": "10-16"}, {"type": "hex", "packet": "abcd", "delay": "5"}]}
FRAGMENT_LAYER = {"type": "fragment", "settings": {"packets": "tlshello", "length": "100-200", "delay": "10-20"}}
NOISE_LAYER = {"type": "noise", "settings": {"noise": [
    {"rand": "10-20", "delay": "10-16"}, {"type": "hex", "packet": "abcd", "delay": "5"}]}}
V6 = {"ss_method_on_inbound": True, "mtproto": True, "external_links": True}
SCHEMA_V6 = SCHEMA.replace("noise_settings TEXT", "final_mask_settings TEXT")
AES, CHACHA = "aes-256-gcm", "chacha20-ietf-poly1305"


# ── noise and fragment ───────────────────────────────────────────────

def test_fragment_and_noise_become_layers():
    assert legacy.final_mask(FRAGMENT, NOISE) == ({"tcp": [FRAGMENT_LAYER], "udp": [NOISE_LAYER]}, False)
    assert legacy.final_mask({"sing_box": {"fragment": True}}, None) == (None, False)
    assert legacy.final_mask(None, {"xray": None}) == (None, False)


def test_mask_in_force_is_kept_and_what_is_there_wins():
    sudoku = {"type": "sudoku", "settings": {"password": "p"}}
    inbound = {"tcp": [sudoku], "udp": [{"type": "salamander"}, {"type": "udphop"}]}
    mask, _ = legacy.final_mask(FRAGMENT, NOISE, None, inbound)
    assert mask["tcp"] == [sudoku, FRAGMENT_LAYER]
    assert [x["type"] for x in mask["udp"]] == ["salamander", "noise", "udphop"]
    assert inbound["tcp"] == [sudoku]
    own = {"tcp": [{"type": "fragment", "settings": {"packets": "1-3"}}]}
    assert legacy.final_mask(FRAGMENT, None, own, inbound)[0] == own
    again = legacy.final_mask(FRAGMENT, NOISE, mask, inbound)[0]
    assert again == mask  # a second run changes nothing


@pytest.mark.parametrize("fragment", [
    {"packets": "tlshello", "length": "0-5", "interval": "1"}, {"packets": "0-1", "length": "5", "interval": "1"},
    {"packets": "tlshello", "length": "-", "interval": "1"}, {"packets": "", "length": "5", "interval": "1"}, "text",
])
def test_fragment_xray_would_refuse_is_reported(fragment):
    assert legacy.final_mask({"xray": fragment}, None) == (None, True)


def test_only_the_bad_noise_is_left_out():
    bad = [{"type": "hex", "packet": "xyz"}, {"type": "base64", "packet": "%"}, {"type": "rand", "packet": "a"}, "text"]
    mask, lost = legacy.final_mask(None, {"xray": [*bad, {"type": "str", "packet": "hi"}]})
    assert mask == {"udp": [{"type": "noise", "settings": {"noise": [{"type": "str", "packet": "hi", "delay": "0"}]}}]}
    assert lost


def test_server_side_of_an_inbound_mask_stays_on_the_server():
    mask = {"tcp": [{"type": "filter"}, {"type": "xmc", "settings": {"yggdrasil": {"api": "a", "password": "secret"}}}],
            "udp": [{"type": "filter"}]}
    config = {"inbounds": [{"tag": "a", "streamSettings": {"finalmask": mask}}, {"tag": "b"}]}
    assert legacy.inbound_masks([config, None]) == {
        "a": {"tcp": [{"type": "xmc", "settings": {"yggdrasil": {"api": "a"}}}]}}


# ── one Shadowsocks method per inbound ───────────────────────────────

def _inbound(tag, method=None, protocol="shadowsocks"):
    return {"tag": tag, "protocol": protocol, "settings": {"method": method} if method else {}}


def test_most_used_method_wins_even_over_the_one_written_there():
    # Up to 5.6 the method on the inbound had no effect.
    configs = {1: {"inbounds": [_inbound("a"), _inbound("b", "aes-128-gcm"), _inbound("v", protocol="vless")]},
               2: {"inbounds": [_inbound("c", "2022-blake3-aes-128-gcm"), _inbound("empty")]}}
    users = {1: ("u1", AES), 2: ("u2", AES), 3: ("u3", CHACHA), 4: ("u4", "none")}
    members = {"a": {1, 2, 3}, "b": {3, 4}, "c": {1, 3}, "v": {1, 3}}
    changed, others = legacy.one_method_per_inbound(configs, members, users)
    assert changed == {1} and others == ["u3", "u4"]
    assert [x["settings"].get("method") for c in configs.values() for x in c["inbounds"]] == [
        AES, CHACHA, None, "2022-blake3-aes-128-gcm", None]
    assert legacy.one_method_per_inbound(configs, members, users)[0] == set()


def test_a_tie_keeps_the_method_of_the_inbound():
    configs = {1: {"inbounds": [_inbound("a", AES)]}}
    assert legacy.one_method_per_inbound(configs, {"a": {1, 2}}, {1: ("x", CHACHA), 2: ("y", AES)}) == (set(), ["x"])


# ── importing another panel ──────────────────────────────────────────

def _landing(tmp_path, schema, features):
    with sqlite3.connect(tmp_path / "t.sqlite3") as db:
        db.executescript(schema)
    land = Landing(tmp_path / "t.sqlite3", server_ip="5.6.7.8", features=features)
    land.core("c", {"inbounds": [
        {**_inbound("ss"), "port": 1, "streamSettings": {"finalmask": {"tcp": [{"type": "sudoku"}]}}}]})
    group = land.group("g", ["ss"])
    for name, method in (("one", AES), ("two", AES), ("three", CHACHA)):
        land.user(name, [group], ss_method=method)
    land.host("ss", "h", "{SERVER_IP}", 1, fragment_settings=FRAGMENT, noise_settings=NOISE)
    land.host("ss", "bad", "", 1, fragment_settings={"xray": {"packets": "x"}})
    land.settle_ss_methods()
    return land


def _state(land):
    hosts = [dict(r) for r in land.db.execute("SELECT * FROM hosts ORDER BY id")]
    users = [json.loads(r[0]) for r in land.db.execute("SELECT proxy_settings FROM users ORDER BY id")]
    method = json.loads(land.db.execute("SELECT config FROM core_configs").fetchone()[0])["inbounds"][0]["settings"]
    return hosts, users, method.get("method")


def test_import_into_5_6_is_as_before(tmp_path):
    land = _landing(tmp_path, SCHEMA, {"ss_method_on_inbound": False, "mtproto": False})
    hosts, users, method = _state(land)
    assert json.loads(hosts[0]["noise_settings"]) == NOISE and json.loads(hosts[0]["fragment_settings"]) == FRAGMENT
    assert method is None and not land.notes
    assert all("mtproto" not in u for u in users) and [u["shadowsocks"]["method"] for u in users] == [AES, AES, CHACHA]
    assert {h["address"] for h in hosts} == {"5.6.7.8"}


def test_import_into_6_uses_the_new_places(tmp_path):
    land = _landing(tmp_path, SCHEMA_V6, V6)
    hosts, users, method = _state(land)
    assert json.loads(hosts[0]["final_mask_settings"]) == {
        "tcp": [{"type": "sudoku"}, FRAGMENT_LAYER], "udp": [NOISE_LAYER]}
    assert method == AES
    assert dict(land.notes) == {"host_mask_dropped": 1, "ss_method_changed": 1}
    assert land.samples == {"host_mask_dropped": ["bad"], "ss_method_changed": ["three"]}
    secrets = {u["mtproto"]["secret"] for u in users}
    assert len(secrets) == 3 and all(re.fullmatch("[0-9a-f]{32}", s) for s in secrets)


# ── Marzban ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("features, method, changed", [({}, None, None), (V6, AES, {"count": 1, "names": ["three"]})])
def test_marzban_core_gets_the_method_once_the_real_core_is_in(tmp_path, monkeypatch, features, method, changed):
    land = _landing(tmp_path, SCHEMA, {})
    land.db.execute("UPDATE hosts SET address='{SERVER_IP},example.com', is_disabled=NULL")
    land.close()
    monkeypatch.setattr(marzban, "PASARGUARD_DATA", tmp_path)
    monkeypatch.setattr(marzban, "detect_public_ip", lambda: "9.9.9.9")
    monkeypatch.setattr(marzban.certificates, "transfer", lambda *_a, **_k: {})
    mig = marzban.MarzbanMigrator(MigrationJob())
    mig.job.schema_report = {"features": features}
    mig._finish_core(tmp_path / "t.sqlite3", None)
    written = json.loads((tmp_path / "xray_config.json").read_text())["inbounds"][0]["settings"]
    assert written.get("method") == method
    assert mig.job.schema_report.get("ss_changed") == changed
    with sqlite3.connect(tmp_path / "t.sqlite3") as db:
        assert db.execute("SELECT DISTINCT address, is_disabled FROM hosts").fetchall() == [("9.9.9.9,example.com", 0)]


# ── the container call and its report ────────────────────────────────

def test_only_upgrades_go_through_the_script(monkeypatch):
    import asyncio

    calls = []

    async def run(cmd, timeout):
        calls.append(cmd)
        return True, 'x\nPGCLOCK-UPGRADE {"features": {"mtproto": true}, "mask_lost": ["h"]}\n'

    mig = SimpleNamespace(job=MigrationJob(), params={"target_db": "sqlite"}, _run_cmd=run)
    for args in (("show", "abc"), ("upgrade", "heads")):
        asyncio.run(ops._run_pasarguard_alembic_once(
            mig, *args, url="sqlite+aiosqlite:////x.db", net_args=[], label="t"))
        if args[0] == "show":
            assert calls[-1][-4:] == ["-m", "alembic", "show", "abc"] and not mig.job.schema_report
    assert calls[-1][-2:] == [schema_upgrade.SCRIPT, "heads"]
    assert mig.job.schema_report["mask_lost"] == ["h"]
    # The empty target of a conversion is upgraded last and has nothing to say about the hosts.
    schema_upgrade.keep_report(mig.job, 'PGCLOCK-UPGRADE {"features": {"mtproto": true}}')
    assert mig.job.schema_report["mask_lost"] == ["h"]


def test_mounted_files_exist():
    sources = [m.split(":")[0] for m in schema_upgrade.MOUNTS if m != "-v"]
    assert len(sources) == 2 and all(open(s).read() for s in sources)
    script = open(sources[0]).read()
    assert f'DROPS_NOISE = "{schema_upgrade.DROPS_NOISE}"' in script


def test_warnings_speak_only_when_there_is_something_to_say():
    job = MigrationJob()
    env = 'EXTERNAL_CONFIG = "vless://x"\n'
    assert schema_upgrade.warnings(job, env) == {}
    job.schema_report = {"features": {**V6, "external_links": False}}
    assert schema_upgrade.warnings(job, env) == {}
    job.schema_report = {"features": V6, "mask_lost": ["h1"], "ss_changed": {"count": 2, "names": ["a", "b"]}}
    told = schema_upgrade.warnings(job, env)
    assert [len(told[lang]) for lang in ("en", "fa", "ru")] == [3, 3, 3]
    assert "h1" in told["en"][0] and "a, b" in told["en"][1] and "EXTERNAL_CONFIG" in told["en"][2]
    assert len(schema_upgrade.warnings(job, "")["en"]) == 2
