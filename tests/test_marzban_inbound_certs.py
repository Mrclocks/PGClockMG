"""Tests for optional Marzban inbound TLS cert relocation."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_strip_json_comments_and_load():
    from app.services.marzban_core_sync import load_xray_config

    text = """
    {
      // comment
      "inbounds": [ /* x */ ]
    }
    """
    data = load_xray_config(text)
    assert data["inbounds"] == []
    print("OK: comment strip")
