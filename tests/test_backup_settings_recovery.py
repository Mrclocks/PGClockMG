"""A damaged settings file must not cost the bot token and the schedule."""

import json

import pytest

from app.services import backup_settings as bs
from app.services.backup_scheduler import should_send_scheduled_telegram


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(bs, "BACKUP_SETTINGS_FILE", path)
    return path


@pytest.mark.parametrize("damage", ["", "{\"telegram\": {\"bot", "[]"])
def test_previous_copy_returns(store, damage):
    bs.update_settings({"telegram": {"bot_token": "1:a"}, "schedule": {"enabled": True}})
    bs.update_settings({"last_error": None, "retention_count": 7})
    store.write_text(damage, encoding="utf-8")
    cfg = bs.load_settings()
    assert cfg["telegram"]["bot_token"] == "1:a" and cfg["schedule"]["enabled"] is True
    assert json.loads(store.read_text(encoding="utf-8"))["telegram"]["bot_token"] == "1:a"
    assert store.with_suffix(".damaged").exists()


def test_damage_without_a_copy_gives_defaults(store):
    store.write_text("x", encoding="utf-8")
    assert bs.load_settings()["retention_count"] == 10


@pytest.mark.parametrize("switch", [True, False])
def test_schedule_switch_decides_about_telegram(store, switch):
    cfg = bs.update_settings({
        "telegram": {"enabled": True, "bot_token": "1:a", "chat_id": "5"}, "schedule": {"send_telegram": switch},
    })
    assert should_send_scheduled_telegram(cfg) is switch
