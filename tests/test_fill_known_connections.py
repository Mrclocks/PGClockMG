"""The wizard must not ask for a login the server already has in the panel's .env."""
import pytest

from app.services import db_credentials as dc
from app.services import env_migration

ENV = (
    "SQLALCHEMY_DATABASE_URL = \"postgresql+asyncpg://pg:s3cret@127.0.0.1:6432/panel\"\n"
    "DB_USER=pg\nDB_PASSWORD=s3cret\nDB_NAME=panel\n"
)


@pytest.fixture
def panel_env(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text(ENV)
    monkeypatch.setattr(dc, "PASARGUARD_ENV", path)
    monkeypatch.setattr(env_migration, "PASARGUARD_ENV", path)


def test_target_login_comes_from_the_installed_panel(panel_env):
    out = dc.fill_known_connections({"source_panel": "3x-ui", "source_db": "sqlite", "target_db": "postgresql"})
    assert out["target_db_password"] == "s3cret"
    assert out["target_db_name"] == "panel"
    assert out["target_db_user"]
    assert dc.validate_db_credentials(out, "target") == []


def test_typed_password_wins(panel_env):
    out = dc.fill_known_connections({"target_db": "postgresql", "target_db_password": "typed"})
    assert out["target_db_password"] == "typed"


def test_sqlite_needs_nothing(panel_env):
    assert dc.fill_known_connections({"target_db": "sqlite"}) == {"target_db": "sqlite"}


def test_uploaded_source_gets_no_live_login(panel_env, tmp_path, monkeypatch):
    (tmp_path / "mz").mkdir()
    (tmp_path / "mz" / ".env").write_text(ENV)
    monkeypatch.setattr("app.config.MARZBAN_DIR", tmp_path / "mz")
    base = {"source_panel": "marzban", "source_db": "postgresql", "target_db": "sqlite"}
    assert "source_db_password" not in dc.fill_known_connections({**base, "upload_path": "/x"})
    assert dc.fill_known_connections(base)["source_db_password"] == "s3cret"
