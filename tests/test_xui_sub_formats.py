"""3x-ui JSON / Clash subscription links → PasarGuard client-type redirects."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from app.services.migrators.xui import (  # noqa: E402
    add_format_subscription_mappings,
    normalize_subscription_mapping,
    read_xui_extra_subscription_paths,
)
from pg_redirect.mapping import load_path_index  # noqa: E402


def _xui_db(path: Path, settings: dict[str, str]) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT)")
    for k, v in settings.items():
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()
    return path


def _mapping(path: Path, rows: dict) -> Path:
    path.write_text(json.dumps({"mappings": rows}), encoding="utf-8")
    return path


def test_extra_paths_json_enabled_default_path(tmp_path):
    db = _xui_db(tmp_path / "x.db", {"subJsonEnable": "true"})
    out = read_xui_extra_subscription_paths(db, "sub")
    assert out == {"json": {"path": "json", "client_type": "xray"}}


def test_extra_paths_custom_paths_and_clash(tmp_path):
    db = _xui_db(tmp_path / "x.db", {
        "subJsonPath": "/myjson/",
        "subClashEnable": "true",
        "subClashPath": "/cl/",
    })
    out = read_xui_extra_subscription_paths(db, "sub")
    assert out["json"] == {"path": "myjson", "client_type": "xray"}
    assert out["clash"] == {"path": "cl", "client_type": "clash_meta"}


def test_extra_paths_none_when_disabled_and_unset(tmp_path):
    db = _xui_db(tmp_path / "x.db", {"subJsonEnable": "false", "subPath": "/sub/"})
    assert read_xui_extra_subscription_paths(db, "sub") == {}


def test_extra_paths_skip_collision_with_main_path(tmp_path):
    db = _xui_db(tmp_path / "x.db", {"subJsonPath": "/sub/"})
    assert read_xui_extra_subscription_paths(db, "sub") == {}


def test_extra_paths_missing_settings_table(tmp_path):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    assert read_xui_extra_subscription_paths(db, "sub") == {}


def test_format_rows_added_and_resolvable(tmp_path):
    mp = _mapping(tmp_path / "m.json", {
        "alice": {
            "user_id": 1,
            "old_subscription_url": "/sub/aaa111?name=aaa111",
            "new_subscription_url": "/sub/TOKENA",
        },
        "bob": {
            "old_subscription_url": "/sub/bbb222",
            "new_subscription_url": "https://old.example:8000/sub/TOKENB",
        },
    })
    normalize_subscription_mapping(mp)
    extra = {
        "json": {"path": "json", "client_type": "xray"},
        "clash": {"path": "clash", "client_type": "clash_meta"},
    }
    info = add_format_subscription_mappings(mp, main_path="sub", extra_paths=extra)
    assert info["added"] == 4

    index = load_path_index(mp)
    # Original rows untouched
    assert index["/sub/aaa111"] == "/sub/TOKENA"
    assert index["/sub/bbb222"] == "/sub/TOKENB"
    # New format rows
    assert index["/json/aaa111"] == "/sub/TOKENA/xray"
    assert index["/clash/aaa111"] == "/sub/TOKENA/clash_meta"
    assert index["/json/bbb222"] == "/sub/TOKENB/xray"
    assert index["/json/bbb222/"] == "/sub/TOKENB/xray"

    data = json.loads(mp.read_text(encoding="utf-8"))
    assert data["mappings"]["alice#fmt:json"]["user_id"] == 1

    # Idempotent
    again = add_format_subscription_mappings(mp, main_path="sub", extra_paths=extra)
    assert again["added"] == 0


def test_format_rows_ignore_rows_outside_main_path(tmp_path):
    mp = _mapping(tmp_path / "m.json", {
        "x": {"old_subscription_url": "/other/zzz", "new_subscription_url": "/sub/T"},
        "y": {"old_subscription_url": "/sub/", "new_subscription_url": "/sub/T"},
    })
    info = add_format_subscription_mappings(
        mp, main_path="sub", extra_paths={"json": {"path": "json", "client_type": "xray"}},
    )
    assert info["added"] == 0


def test_format_rows_noop_without_extra_paths(tmp_path):
    mp = _mapping(tmp_path / "m.json", {
        "a": {"old_subscription_url": "/sub/a", "new_subscription_url": "/sub/T"},
    })
    before = mp.read_text(encoding="utf-8")
    assert add_format_subscription_mappings(mp, main_path="sub", extra_paths={})["added"] == 0
    assert mp.read_text(encoding="utf-8") == before
