"""Same-server engine change: compose rewrite and the refusals that protect a custom install."""

import itertools

import pytest
import yaml

from app.services import compose_stack, db_switch


@pytest.mark.parametrize("src,dst", [
    p for p in itertools.product(compose_stack.ENGINES, repeat=2) if p[0] != p[1]
])
def test_rewrite_gives_the_official_services(src, dst):
    out = compose_stack.rewrite(compose_stack.template(src), dst)
    want = compose_stack.template(dst)
    names = set(want["services"])
    if src == "sqlite":
        names -= {"pgadmin", "phpmyadmin"}
    assert set(out["services"]) == names
    assert out["services"]["pasarguard"].get("depends_on") == want["services"]["pasarguard"].get("depends_on")
    if dst != "sqlite":
        assert out["services"][dst] == want["services"][dst]
    assert yaml.safe_load(compose_stack.dump(out)) == out


def test_rewrite_keeps_operator_changes():
    doc = compose_stack.template("mysql")
    doc["services"]["pasarguard"]["image"] = "pasarguard/panel:v5.6.0"
    doc["services"]["pasarguard"]["volumes"].append("/etc/letsencrypt:/etc/letsencrypt:ro")
    doc["services"]["bot"] = {
        "image": "me/bot", "depends_on": ["mysql", "pasarguard"],
        "volumes": ["botdata:/data"], "networks": ["side"],
    }
    doc["volumes"] = {"botdata": None}
    doc["networks"] = {"side": {"driver": "bridge"}}
    out = compose_stack.rewrite(doc, "timescaledb")
    panel = out["services"]["pasarguard"]
    assert panel["image"] == "pasarguard/panel:v5.6.0"
    assert "/etc/letsencrypt:/etc/letsencrypt:ro" in panel["volumes"]
    assert set(out["services"]["bot"]["depends_on"]) == {"pasarguard", "timescaledb"}
    assert "botdata" in out["volumes"] and "side" in out["networks"]
    assert "mysql" not in out["services"]


def test_missing_env_only_adds_what_is_needed():
    have = {"DB_NAME": "x", "DB_USER": "y", "DB_PASSWORD": "z"}
    assert compose_stack.missing_env("sqlite", have.get) == {}
    assert set(compose_stack.missing_env("mysql", have.get)) == {"MYSQL_ROOT_PASSWORD"}


@pytest.fixture
def install(tmp_path, monkeypatch):
    monkeypatch.setattr(db_switch, "PASARGUARD_DIR", tmp_path)
    monkeypatch.setattr(db_switch, "PASARGUARD_ENV", tmp_path / ".env")

    def make(engine, url):
        (tmp_path / "docker-compose.yml").write_text(compose_stack.dump(compose_stack.template(engine)))
        (tmp_path / ".env").write_text(f'SQLALCHEMY_DATABASE_URL="{url}"\n')
        return db_switch.switch_status()

    return make


@pytest.mark.parametrize("engine,url", [
    ("sqlite", "sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3"),
    ("mysql", "mysql+asyncmy://u:p@127.0.0.1:3306/d"),
    ("mariadb", "mysql+asyncmy://u:p@127.0.0.1:3306/d"),
    ("postgresql", "postgresql+asyncpg://u:p@127.0.0.1:6432/d"),
    ("timescaledb", "postgresql+asyncpg://u:p@127.0.0.1:6432/d"),
])
def test_status_offers_the_other_four(install, engine, url):
    status = install(engine, url)
    assert status["available"] and status["current"] == engine
    assert sorted([*status["targets"], engine]) == sorted(compose_stack.ENGINES)


def test_external_database_is_refused(install):
    status = install("sqlite", "mysql+asyncmy://u:p@db.example.com:3306/d")
    assert not status["available"] and status["reason"] == "external_database"


def test_multi_worker_is_refused(install, tmp_path):
    (tmp_path / "docker-compose.multi.yml").write_text("services: {}")
    assert install("mysql", "mysql+asyncmy://u:p@127.0.0.1/d")["reason"] == "multi_worker"


def test_rows_the_target_refused_are_shown():
    from app.services.native_migration.model_copy import report_for_ui

    out = report_for_ui({
        "stats": {"users": 9}, "source_counts": {"users": 10}, "repairs": [
            {"table": "users", "fix": "row rejected by the target database: too long", "rows": 1, "samples": ["7"]},
            {"table": "users", "fix": "duplicate username renamed", "rows": 1, "samples": ["a → a_2"]},
        ],
    })
    assert out["row_skips"] == {"users": {"skipped": 1, "samples": [
        {"id": "7", "error": "row rejected by the target database: too long"}]}}
