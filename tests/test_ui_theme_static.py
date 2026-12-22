"""Static invariants for the iOS theme layer (ios-theme.css / ui-theme.js)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
CSS = re.sub(r"/\*.*?\*/", "", (STATIC / "css" / "ios-theme.css").read_text(encoding="utf-8"), flags=re.S)
UI_JS = (STATIC / "js" / "ui-theme.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("page", ["index.html", "backup.html"])
def test_saved_theme_is_applied_before_stylesheets(page):
    """Light-theme users must not see a dark flash while the page loads."""
    html = (STATIC / page).read_text(encoding="utf-8")
    assert 0 < html.index("pgclockmg-theme") < html.index('rel="stylesheet"')


def test_accordion_padding_reset_does_not_reach_stream_cards():
    """The stream panel reuses .backup-settings-card outside the accordion."""
    assert not re.search(r"(?:^|\})\s*\.backup-settings-card\s*\{", CSS)
    assert ".backup-settings-stack .backup-settings-card {" in CSS


def test_restore_mode_switch_leaves_hidden_class_to_wizard():
    """`.hidden` on the upload zone tracks upload state; tabs must not reset it."""
    body = UI_JS[UI_JS.index("function setMode(") : UI_JS.index("setMode('upload')")]
    assert "data-restore-mode" in body
    assert "'hidden'" not in body
    for selector in (
        '[data-restore-mode="stream"] #restoreUploadZone',
        '[data-restore-mode="upload"] #restoreStreamBox',
    ):
        assert selector in CSS


def test_anchored_scroll_clears_sticky_header():
    """Toasts and the update card are scrolled to; the sticky header must not cover them."""
    match = re.search(r"html\s*\{\s*scroll-padding-top:\s*(\d+)px", CSS)
    assert match and int(match.group(1)) >= 80


def test_spec_labels_override_hardcoded_white():
    """style.css sets white on `.specs-item .specs-label`; equal specificity is needed."""
    assert ".specs-item .specs-label" in CSS
