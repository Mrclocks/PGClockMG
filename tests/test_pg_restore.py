"""Unit tests for smart PasarGuard restore helpers (all DB families)."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.pg_restore import (
    soft_db_family,
    filter_timescaledb_extension_sql,
    filter_timescaledb_extension_sql_file,
    logs_indicate_timescaledb_catalog_seed_conflict,
    TIMESCALEDB_CATALOG_SEED_CLEAR_SQL,
    filter_globals_sql,
    parse_timescale_wanted,
    detect_ts_mismatch_from_text,
    is_auth_failure_text,
    is_ts_catalog_mismatch_error,
    detect_dump_chunk_catalog_era,
    detect_dump_ts_catalog_floor,
    detect_backup_ts_catalog_floor,
    ts_floor_from_error_text,
    ts_pin_for_floor,
    resolve_wanted_ts_for_live,
    wanted_ts_for_restore_retry,
    collect_backup_ts_versions,
    TS_LAST_SCHEMA_NAME_CHUNK,
    TS_FIRST_RELID_CHUNK,
    _sql_literal,
    _set_env_var,
    _parse_manifest_ts_versions,
    analyze_pasarguard_backup,
    explain_restore_error,
    discover_backup_artifacts,
    build_mysql_restore_auth_attempts,
    mysql_same_engine_panel_password,
)


def test_soft_db_family_matrix():
    assert soft_db_family("mysql", "mariadb")
    assert soft_db_family("mariadb", "mysql")
    # PG ↔ Timescale soft (TS→PG strips extension DDL during native restore)
    assert soft_db_family("postgresql", "timescaledb")
    assert soft_db_family("timescaledb", "postgresql")
    assert soft_db_family("sqlite", "sqlite")
    assert soft_db_family("timescaledb", "timescaledb")
    assert soft_db_family("postgresql", "postgresql")
    assert not soft_db_family("sqlite", "mysql")
    assert not soft_db_family("mysql", "timescaledb")
    assert not soft_db_family("postgresql", "mysql")
    assert not soft_db_family(None, "mysql")
    print("OK: soft_db_family matrix")


def test_assert_convert_prerequisites_sqlite_needs_install_secret():
    from app.services.pg_restore import assert_convert_prerequisites

    try:
        assert_convert_prerequisites(
            backup_db="sqlite", target_db="timescaledb", install_pwd="",
        )
        raised = False
    except RuntimeError as e:
        raised = True
        assert "password" in str(e).lower() or "POSTGRES" in str(e)
        assert "sqlite" in str(e).lower()
    assert raised
    assert_convert_prerequisites(
        backup_db="sqlite", target_db="timescaledb", install_pwd="secret",
    )
    print("OK: convert prerequisites require install secret for sqlite→server")


def test_iter_filtered_timescaledb_strips_extension_lines():
    import tempfile
    from app.services.pg_restore import iter_filtered_timescaledb_sql_lines

    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "d.sql"
        src.write_text(
            "CREATE EXTENSION timescaledb;\n"
            "CREATE TABLE users (id int);\n"
            "SELECT timescaledb_pre_restore();\n",
            encoding="utf-8",
        )
        body = "".join(iter_filtered_timescaledb_sql_lines(src, strip_all=True))
        assert "CREATE TABLE users" in body
        assert "CREATE EXTENSION timescaledb" not in body
    print("OK: iter_filtered_timescaledb_sql_lines")


def test_ts_to_ts_syncs_alembic_before_panel():
    from app.services.pg_restore import should_sync_alembic_before_panel_boot

    # timescaledb → timescaledb (same engine): needs_convert is False
    backup_db, final_db = "timescaledb", "timescaledb"
    needs_convert = bool(
        backup_db and final_db and backup_db != final_db and not soft_db_family(backup_db, final_db)
    )
    assert needs_convert is False
    assert should_sync_alembic_before_panel_boot(needs_convert) is True

    # convert path skips pre-panel sync
    assert should_sync_alembic_before_panel_boot(True) is False
    print("OK: ts→ts syncs alembic before panel boot")


def test_ensure_timescaledb_forces_post_restore_when_on():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    calls: list[str] = []
    state = {"phase": "check"}

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        calls.append(joined)
        if "printenv" in joined:
            return False, ""
        if "current_setting" in joined:
            if state["phase"] == "check":
                return True, "on\n"
            return True, "off\n"
        if "timescaledb_post_restore" in joined:
            state["phase"] = "after"
            return True, "t\n"
        if "datname" in joined:
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\nPOSTGRES_USER=pasarguard\n"),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    asyncio.run(_go())
    assert any("timescaledb_post_restore" in c for c in calls)
    log_text = " ".join(str(c.args[0]) for c in job.log.call_args_list if c.args)
    assert "restore mode" in log_text.lower()
    print("OK: ensure post_restore when restoring=on")


def test_ensure_timescaledb_hard_fails_when_still_on():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "printenv" in joined:
            return False, ""
        if "current_setting" in joined:
            return True, "on\n"
        if "timescaledb_post_restore" in joined:
            return True, "t\n"
        if "ALTER DATABASE" in joined or "timescaledb.restoring TO off" in joined:
            return False, "ERROR: cannot clear\n"
        if "datname" in joined:
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    try:
        asyncio.run(_go())
        raise AssertionError("expected RuntimeError when restoring stays on")
    except RuntimeError as e:
        assert "restoring" in str(e).lower()
    print("OK: hard-fail when timescaledb.restoring stays on")


def test_ensure_timescaledb_forces_post_restore_when_check_fails():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    posts = {"n": 0}

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "printenv" in joined:
            return False, ""
        if "current_setting" in joined:
            return False, "Timeout"
        if "timescaledb_post_restore" in joined:
            posts["n"] += 1
            return True, "t\n"
        if "datname" in joined:
            return False, "Timeout"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    asyncio.run(_go())
    assert posts["n"] >= 1, "must force post_restore when GUC check fails"
    log_text = " ".join(str(c.args[0]) for c in job.log.call_args_list if c.args)
    assert "inconclusive" in log_text.lower()
    print("OK: ensure post_restore when check inconclusive")


def test_ensure_timescaledb_uses_container_user_when_postgres_missing():
    """Root regression: role postgres does not exist must not block post_restore."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    state = {"phase": "check"}
    used_users: list[str] = []

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        # Capture -U value
        if "psql" in joined:
            try:
                u_idx = cmd.index("-U")
                used_users.append(str(cmd[u_idx + 1]))
            except (ValueError, IndexError):
                pass
        if "current_setting" in joined:
            # Only pasarguard works; postgres role missing
            if "-U" in cmd and cmd[cmd.index("-U") + 1] == "postgres":
                return False, 'FATAL:  role "postgres" does not exist\n'
            if state["phase"] == "check":
                return True, "on\n"
            return True, "off\n"
        if "timescaledb_post_restore" in joined:
            if "-U" in cmd and cmd[cmd.index("-U") + 1] == "postgres":
                return False, 'FATAL:  role "postgres" does not exist\n'
            state["phase"] = "after"
            return True, "t\n"
        if "datname" in joined:
            if "-U" in cmd and cmd[cmd.index("-U") + 1] == "postgres":
                return False, 'FATAL:  role "postgres" does not exist\n'
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(
                mod,
                "_read_pg_container_init_env",
                AsyncMock(return_value={"POSTGRES_USER": "pasarguard", "POSTGRES_PASSWORD": "secret"}),
            ),
            patch.object(
                mod,
                "_read_current_env",
                return_value="DB_USER=pasarguard\nPOSTGRES_USER=pasarguard\nDB_PASSWORD=secret\n",
            ),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    asyncio.run(_go())
    assert "pasarguard" in used_users
    assert any("cleared successfully" in str(c.args[0]).lower() for c in job.log.call_args_list if c.args)
    print("OK: post_restore works without role postgres")


def test_ensure_timescaledb_error_prefers_real_auth_failure():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "current_setting" in joined:
            if "-U" in cmd and cmd[cmd.index("-U") + 1] == "pasarguard":
                return True, "on\n"
            return False, 'FATAL:  role "postgres" does not exist\n'
        if "timescaledb_post_restore" in joined:
            if "-U" in cmd and cmd[cmd.index("-U") + 1] == "pasarguard":
                return False, "ERROR:  permission denied for function timescaledb_post_restore\n"
            return False, 'FATAL:  role "postgres" does not exist\n'
        if "ALTER DATABASE" in joined or "timescaledb.restoring TO off" in joined:
            return False, "ERROR: permission denied\n"
        if "datname" in joined:
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    try:
        asyncio.run(_go())
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        msg = str(e).lower()
        assert "permission denied" in msg
        # Missing optional postgres role must not be the only/leading clue
        assert "tried roles" in msg
    print("OK: error summary prefers real failure over missing postgres role")


def test_ensure_timescaledb_emergency_clear_when_post_restore_fails():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    state = {"phase": "check"}
    align_calls = {"n": 0}

    async def fake_align(*_a, **_k):
        align_calls["n"] += 1
        raise RuntimeError("pull failed")  # best-effort: must not abort the restore

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "current_setting" in joined:
            if state["phase"] == "check":
                return True, "on\n"
            return True, "off\n"
        if "timescaledb_post_restore" in joined:
            return False, (
                'ERROR:  catalog version mismatch, expected "2.28.0" seen "2.27.0"\n'
            )
        if "ALTER DATABASE" in joined or "timescaledb.restoring TO off" in joined:
            state["phase"] = "after"
            return True, "SET\n"
        if "datname" in joined:
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "_align_timescaledb_image", side_effect=fake_align),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    asyncio.run(_go())
    assert align_calls["n"] == 1, "must still auto-align the image to the dump version"
    log_text = " ".join(str(c.args[0]) for c in job.log.call_args_list if c.args).lower()
    assert "emergency" in log_text
    print("OK: emergency clear after catalog mismatch post_restore failure")


def test_ensure_timescaledb_convert_skips_post_restore_when_check_fails():
    """mysql→timescaledb: restoring was never on; inconclusive probe must not fail."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    posts = {"n": 0}

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "current_setting" in joined:
            return False, 'FATAL:  password authentication failed for user "pasarguard"\n'
        if "timescaledb_post_restore" in joined:
            posts["n"] += 1
            return False, 'ERROR:  catalog version mismatch, expected "2.28.0" seen "2.27.0"\n'
        return False, "Timeout"

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard", from_convert=True,
            )

    asyncio.run(_go())  # must not raise
    assert posts["n"] == 0
    print("OK: convert path skips post_restore when restoring is not on")


def test_ensure_timescaledb_catalog_mismatch_heals_extension_before_emergency():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    state = {"updated": False, "phase": "check"}
    calls: list[str] = []

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        calls.append(joined)
        if "pg_available_extensions" in joined:
            return True, "2.27.0|2.28.0\n"
        if "ALTER EXTENSION timescaledb UPDATE" in joined:
            state["updated"] = True
            return True, "ALTER EXTENSION\n"
        if "current_setting" in joined:
            return True, ("off\n" if state["phase"] == "after" else "on\n")
        if "timescaledb_post_restore" in joined:
            if state["updated"]:
                state["phase"] = "after"
                return True, "t\n"
            return False, 'ERROR:  catalog version mismatch, expected "2.28.0" seen "2.27.0"\n'
        if "datname" in joined:
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    asyncio.run(_go())
    assert state["updated"]
    assert not any("ALTER DATABASE" in c for c in calls), "no emergency clear needed"
    assert not any(" restart " in c for c in calls)
    print("OK: catalog mismatch healed via ALTER EXTENSION UPDATE")


def test_catalog_mismatch_signal_needs_real_error_line():
    from app.services.pg_restore import _scan_restore_error_signals

    real = _scan_restore_error_signals('ERROR: catalog version mismatch, expected "2.28.0" seen "2.27.0"')
    assert real.ts_catalog_mismatch
    assert not _scan_restore_error_signals("note: catalog version mismatch").ts_catalog_mismatch
    print("OK: catalog mismatch signal requires the real error")


def test_atomic_write_text_and_compose_guard():
    import tempfile
    import shutil
    from app.services.pg_restore import atomic_write_text, _compose_looks_usable

    td = Path(tempfile.mkdtemp(prefix="pg-atomic-"))
    try:
        p = td / "docker-compose.yml"
        atomic_write_text(p, "services:\n  timescaledb:\n    image: x\n")
        assert _compose_looks_usable(p.read_text(encoding="utf-8"))
        assert not _compose_looks_usable("")
        assert not _compose_looks_usable("   \n")
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: atomic write + compose usability guard")


def test_align_image_enospc_reverts_compose():
    """wipe_data=False + pull ENOSPC: soft-skip (do not abort restore), revert tag."""
    import asyncio
    import tempfile
    import shutil
    from unittest.mock import MagicMock, patch
    from app.services import pg_restore as mod

    td = Path(tempfile.mkdtemp(prefix="pg-align-enospc-"))
    compose = td / "docker-compose.yml"
    original = "services:\n  timescaledb:\n    image: timescale/timescaledb:2.28.0-pg17\n"
    compose.write_text(original, encoding="utf-8")

    async def fake_compose(_job, *args, **_kwargs):
        if args and args[0] == "pull":
            return False, "write ...: no space left on device"
        return True, ""

    job = MagicMock()
    job.log = MagicMock()

    async def _go():
        with (
            patch.object(mod, "PASARGUARD_DIR", td),
            patch.object(mod, "_compose", side_effect=fake_compose),
            patch.object(mod, "disk_free_bytes", return_value=50 * 1024 * 1024 * 1024),
        ):
            await mod._align_timescaledb_image(job, "2.27.0", wipe_data=False)

    try:
        asyncio.run(_go())  # must not raise
        assert compose.read_text(encoding="utf-8") == original
        logged = " ".join(str(c) for c in job.log.call_args_list)
        assert "without image align" in logged.lower() or "reverted" in logged.lower()
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: ENOSPC pull soft-skips when wipe_data=False and reverts compose")


def test_align_image_low_disk_soft_skips_without_wipe():
    """Low free disk + wipe_data=False must not raise (optional retag)."""
    import asyncio
    import tempfile
    import shutil
    from unittest.mock import MagicMock, AsyncMock, patch
    from app.services import pg_restore as mod

    td = Path(tempfile.mkdtemp(prefix="pg-align-lowdisk-"))
    compose = td / "docker-compose.yml"
    original = "services:\n  timescaledb:\n    image: timescale/timescaledb:2.28.0-pg17\n"
    compose.write_text(original, encoding="utf-8")
    job = MagicMock()
    job.log = MagicMock()
    pull = AsyncMock(return_value=(True, ""))

    async def _go():
        with (
            patch.object(mod, "PASARGUARD_DIR", td),
            patch.object(mod, "_compose", pull),
            patch.object(mod, "disk_free_bytes", return_value=100 * 1024 * 1024),
        ):
            await mod._align_timescaledb_image(job, "2.27.0", wipe_data=False)

    try:
        asyncio.run(_go())
        assert compose.read_text(encoding="utf-8") == original
        assert pull.await_count == 0  # never attempted pull
        logged = " ".join(str(c) for c in job.log.call_args_list).lower()
        assert "skipping" in logged
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: low disk soft-skips Timescale align when wipe_data=False")


def test_align_image_low_disk_still_hard_fails_with_wipe():
    import asyncio
    import tempfile
    import shutil
    from unittest.mock import MagicMock, patch
    from app.services import pg_restore as mod

    td = Path(tempfile.mkdtemp(prefix="pg-align-wipe-disk-"))
    compose = td / "docker-compose.yml"
    compose.write_text(
        "services:\n  timescaledb:\n    image: timescale/timescaledb:2.28.0-pg17\n",
        encoding="utf-8",
    )
    job = MagicMock()
    job.log = MagicMock()

    async def _go():
        with (
            patch.object(mod, "PASARGUARD_DIR", td),
            patch.object(mod, "disk_free_bytes", return_value=100 * 1024 * 1024),
        ):
            await mod._align_timescaledb_image(job, "2.27.0", wipe_data=True)

    try:
        raised = False
        try:
            asyncio.run(_go())
        except RuntimeError as e:
            raised = "not enough free disk" in str(e).lower()
        assert raised
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: low disk still hard-fails when wipe_data=True")


def test_parse_ts_post_restore_catalog_mismatch():
    from app.services.pg_restore import parse_ts_post_restore_catalog_mismatch

    got = parse_ts_post_restore_catalog_mismatch(
        'ERROR:  catalog version mismatch, expected "2.28.0" seen "2.27.0"'
    )
    assert got == ("2.28.0", "2.27.0")
    assert parse_ts_post_restore_catalog_mismatch("other") is None
    print("OK: parse post_restore catalog mismatch")


def test_filter_timescaledb_extension_sql():
    sql = "\n".join([
        "CREATE TABLE t(id int);",
        "CREATE EXTENSION timescaledb CASCADE;",
        "CREATE EXTENSION IF NOT EXISTS timescaledb;",
        "DROP EXTENSION IF EXISTS timescaledb;",
        "COPY metadata (key, value, include_in_telemetry) FROM stdin;",
        "install_timestamp\t2026-06-13 14:38:48.338307+00\tt",
        "\\.",
        "INSERT INTO t VALUES (1);",
    ])
    out = filter_timescaledb_extension_sql(sql)
    assert "CREATE TABLE" in out
    assert "INSERT INTO" in out
    assert "COPY metadata" in out
    assert "install_timestamp" in out
    assert "CREATE EXTENSION" not in out
    assert "DROP EXTENSION" not in out
    # Timescale→Timescale keeps dump rows but clears extension seeds first.
    assert "pgclockmg_ts_catalog" in out
    assert out.index("pgclockmg_ts_catalog") < out.index("COPY metadata")
    print("OK: filter timescaledb extension sql")


def test_filter_timescaledb_strip_all_for_plain_pg():
    sql = "\n".join([
        "CREATE TABLE users (id int);",
        "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;",
        "SELECT create_hypertable('metrics', 'time');",
        "SELECT timescaledb_pre_restore();",
        "COMMENT ON EXTENSION timescaledb IS 'x';",
        "INSERT INTO users VALUES (1);",
    ])
    out = filter_timescaledb_extension_sql(sql, strip_all=True)
    assert "CREATE TABLE users" in out
    assert "INSERT INTO users" in out
    assert "timescaledb" not in out.lower()
    assert "create_hypertable" not in out.lower()
    assert "pgclockmg_ts_catalog" not in out
    print("OK: strip_all timescaledb for plain PostgreSQL")


def test_timescaledb_catalog_seed_conflict_detection_and_file_filter():
    import tempfile
    import shutil

    err = (
        'Failed restoring pasarguard: ERROR:  duplicate key value violates '
        'unique constraint "metadata_pkey"\n'
        "DETAIL:  Key (key)=(install_timestamp) already exists.\n"
        'CONTEXT:  COPY metadata, line 1: "install_timestamp\t2026-06-13..."'
    )
    assert logs_indicate_timescaledb_catalog_seed_conflict(err)
    assert logs_indicate_timescaledb_catalog_seed_conflict(
        'ERROR: duplicate key value violates unique constraint "bgw_job_pkey"'
    )
    assert not logs_indicate_timescaledb_catalog_seed_conflict(
        "ERROR: relation users does not exist"
    )
    assert "DELETE FROM" in TIMESCALEDB_CATALOG_SEED_CLEAR_SQL
    assert "metadata" in TIMESCALEDB_CATALOG_SEED_CLEAR_SQL

    td = Path(tempfile.mkdtemp(prefix="pg-ts-meta-"))
    try:
        src = td / "in.sql"
        dest = td / "out.sql"
        src.write_text(
            "CREATE EXTENSION IF NOT EXISTS timescaledb;\n"
            "COPY metadata (key) FROM stdin;\n"
            "install_timestamp\n"
            "\\.\n",
            encoding="utf-8",
        )
        filter_timescaledb_extension_sql_file(src, dest)
        body = dest.read_text(encoding="utf-8")
        assert "pgclockmg_ts_catalog" in body
        assert "CREATE EXTENSION" not in body
        assert "COPY metadata" in body
        assert body.index("pgclockmg_ts_catalog") < body.index("COPY metadata")
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: timescale catalog seed conflict detection + file filter")


def test_parse_timescale_wanted():
    assert parse_timescale_wanted(["2.28.1", "2.28.1"]) == "2.28.1"
    assert parse_timescale_wanted(["latest", "2.17.2"]) == "2.17.2"
    assert parse_timescale_wanted([]) is None
    print("OK: parse_timescale_wanted")


def test_detect_ts_mismatch_from_official_error():
    text = """
ERROR: TimescaleDB version mismatch for database "pasarguard"
  Backup version: 2.28.1
  Target server version: 2.28.2
The restore was stopped BEFORE changing anything
"""
    pair = detect_ts_mismatch_from_text(text)
    assert pair == ("2.28.1", "2.28.2")
    print("OK: detect timescale mismatch text")


def test_is_ts_catalog_mismatch_error_schema_name():
    err = 'ERROR:  column "schema_name" of relation "chunk" does not exist'
    assert is_ts_catalog_mismatch_error(err)
    assert is_ts_catalog_mismatch_error(
        'ERROR: column "relid" of relation "chunk" does not exist'
    )
    assert not is_ts_catalog_mismatch_error('ERROR: relation "users" does not exist')
    print("OK: catalog mismatch detection")


def test_detect_dump_chunk_catalog_era():
    old = (
        "COPY _timescaledb_catalog.chunk (id, hypertable_id, schema_name, "
        "table_name, compressed_chunk_id, status) FROM stdin;\n"
    )
    new = (
        "COPY _timescaledb_catalog.chunk (id, hypertable_id, relid, status) "
        "FROM stdin;\n"
    )
    assert detect_dump_chunk_catalog_era(old) == "schema_name"
    assert detect_dump_chunk_catalog_era(new) == "relid"
    assert detect_dump_chunk_catalog_era("COPY public.users (id) FROM stdin;") is None
    print("OK: dump chunk catalog era")


def test_resolve_wanted_ts_for_live_pins_pre_229():
    # Live latest (2.29+) + old dump fingerprint → pin 2.28.3
    assert (
        resolve_wanted_ts_for_live(None, live_ver="2.29.1", catalog_era="schema_name")
        == TS_LAST_SCHEMA_NAME_CHUNK
    )
    # Live already 2.28.x + old dump → no realign
    assert (
        resolve_wanted_ts_for_live(None, live_ver="2.28.1", catalog_era="schema_name")
        is None
    )
    # Explicit older version still preferred when live is 2.29+
    assert (
        resolve_wanted_ts_for_live("2.17.2", live_ver="2.29.0", catalog_era="schema_name")
        == "2.17.2"
    )
    # New dump on old live → pin 2.29.0
    assert (
        resolve_wanted_ts_for_live(None, live_ver="2.28.3", catalog_era="relid")
        == TS_FIRST_RELID_CHUNK
    )
    print("OK: resolve wanted ts for live")


def test_wanted_ts_for_restore_retry_from_catalog_error():
    err = 'ERROR:  column "schema_name" of relation "chunk" does not exist'
    assert (
        wanted_ts_for_restore_retry(err, {"timescaledb_versions": [], "timescaledb_chunk_catalog": "schema_name"})
        == TS_LAST_SCHEMA_NAME_CHUNK
    )
    assert (
        wanted_ts_for_restore_retry(err, {})
        == TS_LAST_SCHEMA_NAME_CHUNK
    )
    print("OK: wanted ts for restore retry")


CONTINUOUS_AGG_228_COPY = (
    "COPY _timescaledb_catalog.continuous_agg (mat_hypertable_id, raw_hypertable_id, "
    "parent_mat_hypertable_id, user_view_schema, user_view_name, partial_view_schema, "
    "partial_view_name, direct_view_schema, direct_view_name, materialized_only, "
    "schema_change_timestamp) FROM stdin;\n"
)
CONTINUOUS_AGG_227_COPY = (
    "COPY _timescaledb_catalog.continuous_agg (mat_hypertable_id, raw_hypertable_id, "
    "parent_mat_hypertable_id, user_view_schema, user_view_name, partial_view_schema, "
    "partial_view_name, direct_view_schema, direct_view_name, materialized_only) "
    "FROM stdin;\n"
)
CONTINUOUS_AGG_228_ERROR = (
    'ERROR:  column "schema_change_timestamp" of relation "continuous_agg" does not exist'
)


def test_detect_dump_ts_catalog_floor():
    # continuous_agg.schema_change_timestamp arrived in TimescaleDB 2.28.0
    assert detect_dump_ts_catalog_floor(CONTINUOUS_AGG_228_COPY) == "2.28.0"
    assert detect_dump_ts_catalog_floor(CONTINUOUS_AGG_227_COPY) is None
    assert (
        detect_dump_ts_catalog_floor(
            "COPY _timescaledb_catalog.chunk (id, hypertable_id, relid) FROM stdin;\n"
        )
        == TS_FIRST_RELID_CHUNK
    )
    # Highest floor wins when a dump carries several markers
    assert (
        detect_dump_ts_catalog_floor(
            CONTINUOUS_AGG_228_COPY
            + "COPY _timescaledb_catalog.chunk (id, hypertable_id, relid) FROM stdin;\n"
        )
        == TS_FIRST_RELID_CHUNK
    )
    # Application tables never imply a Timescale floor
    assert detect_dump_ts_catalog_floor("COPY public.users (id, relid) FROM stdin;") is None
    assert detect_dump_ts_catalog_floor("") is None
    print("OK: dump timescale catalog floor")


def test_detect_backup_ts_catalog_floor_multi_layout():
    import tempfile
    import shutil

    td = Path(tempfile.mkdtemp(prefix="pg-ts-floor-"))
    try:
        pg = td / "pg_dump"
        pg.mkdir()
        (pg / "manifest.tsv").write_text("pasarguard\tpasarguard\t1\tpasarguard.sql\t\n", encoding="utf-8")
        (pg / "globals.sql").write_text("CREATE ROLE pasarguard;\n", encoding="utf-8")
        (pg / "pasarguard.sql").write_text(
            "--\n-- PostgreSQL database dump\n--\n"
            "COPY public.users (id, username) FROM stdin;\n1\tbob\n\\.\n"
            + CONTINUOUS_AGG_228_COPY
            + "1\t2\t\\N\tpublic\tv\t_timescaledb_internal\tp\t_timescaledb_internal\td\tt\t\\N\n\\.\n",
            encoding="utf-8",
        )
        assert detect_backup_ts_catalog_floor(td) == "2.28.0"

        (pg / "pasarguard.sql").write_text(CONTINUOUS_AGG_227_COPY, encoding="utf-8")
        assert detect_backup_ts_catalog_floor(td) is None
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: backup timescale catalog floor (pg_dump layout)")


def test_detect_dump_ts_catalog_floor_new_tables():
    # A catalog table the older extension does not have at all
    assert (
        detect_dump_ts_catalog_floor(
            "COPY _timescaledb_catalog.chunk_column_stats (id, hypertable_id) FROM stdin;\n"
        )
        == "2.16.0"
    )
    # Generic names must never be read off an application table
    assert detect_dump_ts_catalog_floor("COPY public.bgw_job (id, name) FROM stdin;") is None
    assert (
        detect_dump_ts_catalog_floor("COPY _timescaledb_catalog.bgw_job (id) FROM stdin;")
        == "2.25.0"
    )
    print("OK: dump floor from catalog tables")


def test_ts_floor_from_error_text():
    assert ts_floor_from_error_text(CONTINUOUS_AGG_228_ERROR) == "2.28.0"
    assert (
        ts_floor_from_error_text(
            'ERROR:  relation "_timescaledb_catalog.chunk_column_stats" does not exist'
        )
        == "2.16.0"
    )
    assert (
        ts_floor_from_error_text('ERROR: column "relid" of relation "chunk" does not exist')
        == TS_FIRST_RELID_CHUNK
    )
    # Old dump on a new server is a ceiling, not a floor — no pin implied here
    assert ts_floor_from_error_text(
        'ERROR: column "schema_name" of relation "chunk" does not exist'
    ) is None
    assert ts_floor_from_error_text('ERROR: column "note" of relation "users" does not exist') is None
    print("OK: timescale floor from psql error text")


def test_is_ts_catalog_mismatch_error_continuous_agg():
    assert is_ts_catalog_mismatch_error(CONTINUOUS_AGG_228_ERROR)
    assert is_ts_catalog_mismatch_error(
        'ERROR: relation "_timescaledb_catalog.hypertable_cagg_settings" does not exist'
    )
    # Application-schema errors must stay out of the Timescale realign path
    assert not is_ts_catalog_mismatch_error(
        'ERROR: column "note" of relation "users" does not exist'
    )
    assert not is_ts_catalog_mismatch_error('ERROR: relation "hosts" does not exist')
    print("OK: catalog mismatch detection for continuous_agg")


def test_resolve_wanted_ts_for_live_honours_dump_floor():
    # The reported failure: 2.28.x backup, live 2.26.4, no explicit version in the archive
    assert (
        resolve_wanted_ts_for_live(
            None, live_ver="2.26.4", catalog_era="schema_name", min_ver="2.28.0"
        )
        == TS_LAST_SCHEMA_NAME_CHUNK
    )
    # Server already new enough → no realign, exactly as before the floor existed
    assert (
        resolve_wanted_ts_for_live(
            None, live_ver="2.28.1", catalog_era="schema_name", min_ver="2.28.0"
        )
        is None
    )
    # A stale/bogus explicit pin below the floor must not win
    assert (
        resolve_wanted_ts_for_live(
            "2.17.2", live_ver="2.26.4", catalog_era="schema_name", min_ver="2.28.0"
        )
        == TS_LAST_SCHEMA_NAME_CHUNK
    )
    # Explicit pin that satisfies the floor is still preferred
    assert (
        resolve_wanted_ts_for_live(
            "2.28.1", live_ver="2.26.4", catalog_era="schema_name", min_ver="2.28.0"
        )
        == "2.28.1"
    )
    # 2.29+ dumps keep landing on 2.29.0
    assert (
        resolve_wanted_ts_for_live(
            None, live_ver="2.26.4", catalog_era="relid", min_ver=TS_FIRST_RELID_CHUNK
        )
        == TS_FIRST_RELID_CHUNK
    )
    # Floor-free calls behave exactly like before
    assert (
        resolve_wanted_ts_for_live(None, live_ver="2.26.4", catalog_era="schema_name")
        is None
    )
    print("OK: resolve wanted ts honours dump floor")


def test_ts_pin_for_floor():
    assert ts_pin_for_floor("2.28.0") == TS_LAST_SCHEMA_NAME_CHUNK
    assert ts_pin_for_floor("2.28.0", "relid") == "2.28.0"
    assert ts_pin_for_floor(TS_FIRST_RELID_CHUNK) == TS_FIRST_RELID_CHUNK
    print("OK: ts pin for floor")


def test_wanted_ts_for_restore_retry_newer_backup():
    assert (
        wanted_ts_for_restore_retry(
            CONTINUOUS_AGG_228_ERROR,
            {"timescaledb_versions": [], "timescaledb_chunk_catalog": "schema_name"},
        )
        == TS_LAST_SCHEMA_NAME_CHUNK
    )
    assert wanted_ts_for_restore_retry(CONTINUOUS_AGG_228_ERROR, {}) == TS_LAST_SCHEMA_NAME_CHUNK
    # Floor from the analysis is enough when the error text is vaguer
    assert (
        wanted_ts_for_restore_retry(
            'ERROR: column "x" of relation "continuous_agg" does not exist',
            {"timescaledb_min_version": "2.28.0"},
        )
        == TS_LAST_SCHEMA_NAME_CHUNK
    )
    # Unrelated failures still trigger no image realign
    assert wanted_ts_for_restore_retry("ERROR: permission denied for schema public", {}) is None
    print("OK: wanted ts for restore retry (newer backup)")


def test_align_image_failed_pull_keeps_data_and_tag():
    """A tag that cannot be pulled must not stop containers or wipe the volume."""
    import asyncio
    import tempfile
    import shutil
    from unittest.mock import MagicMock, patch
    from app.services import pg_restore as mod

    td = Path(tempfile.mkdtemp(prefix="pg-align-pull-"))
    compose = td / "docker-compose.yml"
    original = "services:\n  timescaledb:\n    image: timescale/timescaledb:2.26.4-pg17\n"
    compose.write_text(original, encoding="utf-8")
    calls: list[tuple] = []

    async def fake_compose(_job, *args, **_kwargs):
        calls.append(args)
        return (False, "manifest unknown") if args[0] == "pull" else (True, "")

    job = MagicMock()
    job.log = MagicMock()

    async def _go():
        with (
            patch.object(mod, "PASARGUARD_DIR", td),
            patch.object(mod, "_compose", side_effect=fake_compose),
        ):
            await mod._align_timescaledb_image(job, TS_LAST_SCHEMA_NAME_CHUNK, wipe_data=True)

    try:
        raised = False
        try:
            asyncio.run(_go())
        except RuntimeError as e:
            raised = "could not be pulled" in str(e)
        assert raised, "failed pull must abort the restore"
        assert compose.read_text(encoding="utf-8") == original
        assert [c for c in calls if c[0] == "stop"] == []
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: failed image pull keeps data and compose tag")


def test_explain_panel_not_ready_causes_prioritized_no_obsolete_update():
    """Generic panel-not-ready: most-likely first, no update-to-old-version tips."""
    from app.services.pg_restore import _app_version_before

    exc = RuntimeError(
        "PasarGuard did not reach ready state "
        "(no 'Application startup complete' in logs)."
    )
    info = explain_restore_error(exc, "sqlite", "timescaledb")
    causes = info.get("causes_fa") or []
    assert causes, "expected diagnostic causes"
    # First cause = most likely diagnosis (DB URL/password), not an update tip.
    assert "SQLALCHEMY" in causes[0] or "رمز" in causes[0] or "پسورد" in causes[0]
    blob = "\n".join(causes)
    assert "docker compose" in blob
    if not _app_version_before("4.6.28"):
        assert "4.6.28" not in blob
        assert "4.6.27" not in blob
        assert "آپدیت" not in blob
    print("OK: panel-not-ready causes prioritized, no obsolete update tips")


def test_panel_boot_failure_causes_auth_signal_first():
    from app.services.pg_restore import _panel_boot_failure_causes

    raw = (
        "PasarGuard did not reach ready state.\n"
        "asyncpg.exceptions.InvalidPasswordError: password authentication failed "
        "for user \"pasarguard\""
    )
    fa, en = _panel_boot_failure_causes(raw, raw.lower())
    assert fa and en
    top = fa[0] + " " + en[0]
    assert (
        "پسورد" in fa[0]
        or "رمز" in fa[0]
        or "password" in top.lower()
        or "authentication" in top.lower()
    )
    # Auth signal ranks above generic NATS tip / raw traceback noise.
    assert not fa[0].startswith("اگر UVICORN")
    assert not fa[0].startswith("نشانهٔ لاگ")
    assert "4.6.28" not in "\n".join(fa)
    print("OK: auth signal ranks first in panel-boot causes")


def test_explain_alembic_phase2_no_obsolete_update_on_current():
    from app.services.pg_restore import _app_version_before

    exc = RuntimeError(
        "Failed alembic upgrade head on target database:\n"
        "CREATE INDEX timed out"
    )
    info = explain_restore_error(exc, "sqlite", "timescaledb")
    blob = "\n".join(info.get("causes_fa") or [])
    assert blob
    if not _app_version_before("4.6.26"):
        assert "4.6.26" not in blob
        assert "آپدیت" not in blob
        assert "skip-at-head" in blob or "timeout" in blob.lower() or "اسکیما" in blob
    print("OK: alembic phase2 causes omit obsolete update tip")


def test_explain_causes_cite_log_facts_for_diverse_errors():
    """Causes must quote concrete log facts (user/path/url/constraint), ranked first."""
    cases = [
        (
            "ERROR 1045 (28000): Access denied for user 'root'@'localhost'",
            "mysql",
            ("root", "Access denied", "MYSQL_ROOT"),
        ),
        (
            'password authentication failed for user "pasarguard"',
            "timescaledb",
            ("pasarguard", "POSTGRES_PASSWORD"),
        ),
        (
            'violates foreign key constraint "fk_hosts_user_id_users"\n'
            'DETAIL: Key (user_id)=(9) is not present in table "users".\n'
            'insert or update on table "hosts"',
            "timescaledb",
            ("hosts", "users", "user_id=9", "fk_hosts"),
        ),
        (
            "ssl certificate file /var/lib/pasarguard/certs/key.pem does not exist",
            "timescaledb",
            ("key.pem", "certs"),
        ),
        (
            "NATS is required; connection refused nats://localhost:4222",
            "timescaledb",
            ("localhost:4222", "nats://nats:4222"),
        ),
        (
            "FileNotFoundError: No such file or directory: '/work/db_backup.sql'",
            "timescaledb",
            ("db_backup.sql",),
        ),
    ]
    for msg, tgt, needles in cases:
        info = explain_restore_error(RuntimeError(msg), "sqlite", tgt)
        blob = "\n".join(info.get("causes_fa") or [])
        assert blob, msg
        for needle in needles:
            assert needle in blob, f"missing {needle!r} in causes for {msg!r}: {blob}"
        assert "4.6.28" not in blob
    print("OK: diverse errors cite concrete log facts in prioritized causes")


def test_explain_newer_ts_backup_error():
    exc = RuntimeError(f"Failed restoring pasarguard:\n{CONTINUOUS_AGG_228_ERROR}")
    info = explain_restore_error(exc, "timescaledb", "timescaledb")
    assert "2.28.0" in (info.get("en") or "")
    assert "2.28.0" in (info.get("fa") or "")
    assert any(TS_LAST_SCHEMA_NAME_CHUNK in c for c in info.get("causes_fa") or [])
    print("OK: explain newer timescale backup error")


def test_explain_schema_name_chunk_error():
    exc = RuntimeError(
        'PostgreSQL dump restore failed:\nERROR:  column "schema_name" of relation "chunk" does not exist'
    )
    info = explain_restore_error(exc, "timescaledb", "timescaledb")
    assert "schema_name" in (info.get("en") or "").lower() or "catalog" in (info.get("en") or "").lower()
    assert info.get("causes_fa")
    print("OK: explain schema_name chunk error")


def test_explain_orphan_fk_notification_reminders():
    exc = RuntimeError(
        'PostgreSQL dump restore failed: ERROR: insert or update on table '
        '"notification_reminders" violates foreign key constraint '
        '"fk_notification_reminders_user_id_users"\n'
        "DETAIL: Key (user_id)=(26) is not present in table \"users\"."
    )
    info = explain_restore_error(exc, "postgresql", "timescaledb")
    blob = (info.get("en") or "") + (info.get("fa") or "")
    assert "orphan" in blob.lower() or "یتیم" in blob
    assert info.get("causes_fa")
    print("OK: explain orphan FK notification_reminders")


def test_collect_backup_ts_from_compose_and_catalog():
    import tempfile
    import shutil

    td = Path(tempfile.mkdtemp(prefix="pg-ts-collect-"))
    try:
        (td / "db_backup.sql").write_text(
            "COPY _timescaledb_catalog.chunk (id, hypertable_id, schema_name, table_name) FROM stdin;\n1\t1\t_timescaledb_internal\t_hyper_1_1_chunk\n\\.\n",
            encoding="utf-8",
        )
        (td / "docker-compose.yml").write_text(
            "services:\n  timescaledb:\n    image: timescale/timescaledb:2.17.2-pg17\n",
            encoding="utf-8",
        )
        versions = collect_backup_ts_versions(td)
        assert "2.17.2" in versions
        from app.services.pg_restore import detect_backup_chunk_catalog_era
        assert detect_backup_chunk_catalog_era(td) == "schema_name"
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("OK: collect backup ts from compose + catalog")


def test_is_auth_failure_text():
    assert is_auth_failure_text("asyncpg.exceptions.ProtocolViolationError: SASL authentication failed")
    assert is_auth_failure_text("password authentication failed for user pasarguard")
    assert is_auth_failure_text("Access denied for user 'root'@'%'")
    assert not is_auth_failure_text("Application startup complete")
    print("OK: auth failure detection")


def test_explain_mysql_to_mysql_access_denied_no_sasl_or_timescale():
    """Regression: MySQL→MySQL 1045 must not surface SASL/Timescale tips."""
    exc = RuntimeError(
        "MySQL restore failed after password attempts:\n"
        "ERROR 1045 (28000): Access denied for user 'root'@'localhost' (using password: YES)"
    )
    info = explain_restore_error(exc, "mysql", "mysql")
    en = info.get("en") or ""
    fa = info.get("fa") or ""
    blob = "\n".join(info.get("causes_fa") or [])
    blob_en = "\n".join(info.get("causes_en") or [])
    assert "SASL" not in en and "SASL" not in fa
    assert "Access denied" in en or "MySQL" in en
    assert "Timescale" not in blob and "Postgres" not in blob and "POSTGRES" not in blob
    assert "MYSQL_ROOT_PASSWORD" in blob or "رمز نصب" in blob
    assert "heal" in blob.lower() or "خودکار" in blob or "skip-grant" in blob.lower()
    assert info.get("causes_en")
    assert "SASL" not in blob_en and "Timescale" not in blob_en
    assert "MySQL" in blob_en or "install" in blob_en.lower() or "heal" in blob_en.lower()
    print("OK: mysql→mysql auth explain has no SASL/Timescale")


def test_explain_hosts_ensure_failed_surfaces_insert_cause():
    exc = RuntimeError(
        "Hosts ensure failed — still 0 rows after reload from db-001.sql "
        "(dump had 12, expected ≥12). Users/inbounds alone are not a successful restore.\n"
        "Last INSERT error:\n"
        'ERROR:  insert or update on table "hosts" violates foreign key constraint\n'
        'DETAIL:  Key (inbound_tag)=(old-tag) is not present in table "inbounds".'
    )
    info = explain_restore_error(exc, "timescaledb", "timescaledb")
    en = (info.get("en") or "").lower()
    fa = info.get("fa") or ""
    blob = "\n".join(info.get("causes_fa") or [])
    assert "host" in en
    assert "هاست" in fa or "host" in fa.lower()
    assert "12" in blob
    assert "inbound_tag" in blob or "ERROR" in blob or "INSERT" in blob
    # Must not fall through to generic orphan-FK tip as the only cause.
    assert "Hosts ensure" in blob or "hosts" in blob.lower() or "دامپ" in blob
    print("OK: explain hosts ensure failed")


def test_build_transfer_summary_orders_known_tables():
    from app.services.pg_restore import build_transfer_summary

    summary = build_transfer_summary(
        {
            "hosts": 3,
            "users": 10,
            "admins": 2,
            "inbounds": 0,
            "nodes": 0,
            "_meta": 1,
            "custom": 5,
            "exclude_inbounds_association": 74,
            "inbounds_groups_association": 20,
        }
    )
    tables = [x["table"] for x in summary]
    assert tables == ["users", "admins", "hosts"]
    assert all(item["count"] > 0 for item in summary)
    # Association junk and zero primary tables must not appear
    assert "custom" not in tables
    assert "_meta" not in tables
    assert "inbounds" not in tables
    assert "exclude_inbounds_association" not in tables
    print("OK: build_transfer_summary order")


def test_build_mysql_restore_auth_attempts_prefers_install_password():
    """Live container auth must try install MYSQL_ROOT_PASSWORD before backup secrets."""
    install = (
        'MYSQL_ROOT_PASSWORD="install-root"\n'
        'DB_PASSWORD="install-app"\n'
        'DB_USER="pasarguard"\n'
        'DB_NAME="pasarguard"\n'
    )
    backup = (
        'MYSQL_ROOT_PASSWORD="backup-root"\n'
        'DB_PASSWORD="backup-app"\n'
        'DB_USER="pasarguard"\n'
        'DB_NAME="pasarguard"\n'
    )
    attempts, db_name, heal = build_mysql_restore_auth_attempts(install, backup)
    assert db_name == "pasarguard"
    assert heal == "install-root"
    assert attempts, "expected non-empty auth matrix"
    # First root attempt must use install secret (live container).
    first_root = next(a for a in attempts if a[0] == "root")
    assert first_root[1] == "install-root"
    pwds_in_order = []
    for user, pwd, _db in attempts:
        if user == "root" and pwd not in pwds_in_order:
            pwds_in_order.append(pwd)
    assert pwds_in_order[0] == "install-root"
    assert "backup-root" in pwds_in_order
    assert pwds_in_order.index("install-root") < pwds_in_order.index("backup-root")

    # Container init secret is preferred after install, before backup.
    attempts2, _n2, heal2 = build_mysql_restore_auth_attempts(
        install,
        backup,
        container_env={"MYSQL_ROOT_PASSWORD": "container-root"},
    )
    assert heal2 == "install-root"
    root_pwds = []
    for user, pwd, _db in attempts2:
        if user == "root" and pwd not in root_pwds:
            root_pwds.append(pwd)
    assert root_pwds[0] == "install-root"
    assert "container-root" in root_pwds
    assert root_pwds.index("container-root") < root_pwds.index("backup-root")
    print("OK: mysql restore auth prefers install password")


def test_mysql_same_engine_panel_password_install_first():
    """Regression: MySQL→MySQL must not flip .env to backup secret when install has one.

    Writing backup MYSQL_ROOT_PASSWORD into .env after pre-heal caused
    Access denied for user 'pasarguard'@'127.0.0.1' on panel boot.
    """
    assert (
        mysql_same_engine_panel_password(
            install_root="install-root",
            install_app="install-app",
            install_url="install-url",
            backup_root="backup-root",
            backup_app="backup-app",
        )
        == "install-root"
    )
    assert (
        mysql_same_engine_panel_password(
            install_root=None,
            install_app="install-app",
            install_url="install-url",
            backup_root="backup-root",
            backup_app="backup-app",
        )
        == "install-app"
    )
    assert (
        mysql_same_engine_panel_password(
            install_root="",
            install_app="",
            install_url="from-url",
            backup_root="backup-root",
            backup_app="backup-app",
        )
        == "from-url"
    )
    # Backup only as last resort when install has nothing.
    assert (
        mysql_same_engine_panel_password(
            install_root=None,
            install_app=None,
            install_url=None,
            backup_root="backup-root",
            backup_app="backup-app",
        )
        == "backup-root"
    )
    assert (
        mysql_same_engine_panel_password(
            install_root=None,
            install_app=None,
            install_url=None,
            backup_root=None,
            backup_app="backup-app",
        )
        == "backup-app"
    )
    assert mysql_same_engine_panel_password() == ""
    print("OK: mysql same-engine panel password is install-first")


def test_ensure_mysql_panel_login_requires_tcp_probe():
    """Sync alone is not enough — must prove user@127.0.0.1 TCP like SQLAlchemy."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()

    async def _run():
        with patch.object(
            mod, "_sync_mysql_passwords", new_callable=AsyncMock, return_value=True,
        ) as sync, patch.object(
            mod, "_probe_mysql_tcp_login", new_callable=AsyncMock, return_value=False,
        ) as probe:
            ok = await mod._ensure_mysql_panel_login(
                job, "mysql", "install-secret",
                app_user="pasarguard",
                db_type="mysql",
                db_name="pasarguard",
            )
            assert ok is False
            assert sync.await_count == 2
            assert probe.await_count == 2
            # Probe must target the panel app user, not only root.
            assert probe.await_args_list[0].kwargs["user"] == "pasarguard"
            assert probe.await_args_list[0].kwargs["password"] == "install-secret"

        with patch.object(
            mod, "_sync_mysql_passwords", new_callable=AsyncMock, return_value=True,
        ), patch.object(
            mod, "_probe_mysql_tcp_login", new_callable=AsyncMock, return_value=True,
        ):
            ok2 = await mod._ensure_mysql_panel_login(
                job, "mysql", "install-secret",
                app_user="pasarguard",
            )
            assert ok2 is True

    asyncio.run(_run())
    print("OK: ensure mysql panel login requires TCP prove")


def test_probe_mysql_tcp_login_uses_host_127():
    """Panel SQLAlchemy uses TCP to 127.0.0.1 — socket @localhost must not count."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services import pg_restore as mod

    job = MagicMock()
    calls: list[list[str]] = []

    async def fake_run(_job, cmd, **_kwargs):
        calls.append(list(cmd))
        return True, "1"

    async def _run():
        with patch.object(mod, "_mysql_client_bins", return_value=["mysql"]), \
             patch.object(mod, "_run", new=fake_run), \
             patch.object(mod, "PASARGUARD_DIR", "/tmp"):
            ok = await mod._probe_mysql_tcp_login(
                job, "mysql",
                user="pasarguard",
                password="secret",
                db_name="pasarguard",
                db_type="mysql",
            )
            assert ok is True
        assert calls, "expected docker compose exec"
        flat = " ".join(calls[0])
        assert "-h" in calls[0]
        assert "127.0.0.1" in calls[0]
        assert "pasarguard" in flat
        assert "localhost" not in flat or "127.0.0.1" in flat

    asyncio.run(_run())
    print("OK: mysql TCP probe uses 127.0.0.1")


def test_sql_literal_escapes_quotes():
    assert _sql_literal("a'b") == "'a''b'"
    print("OK: sql literal")


def test_merge_env_preserves_password():
    backup = 'DB_PASSWORD="old"\nSQLALCHEMY_DATABASE_URL="x"\n'
    text = backup
    text = _set_env_var(text, "DB_PASSWORD", "live-secret")
    text = _set_env_var(text, "POSTGRES_PASSWORD", "live-secret")
    assert 'DB_PASSWORD="live-secret"' in text
    assert 'POSTGRES_PASSWORD="live-secret"' in text
    print("OK: env password preserve")


def test_parse_manifest_ts_versions():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        pg = root / "pg_dump"
        pg.mkdir()
        (pg / "manifest.tsv").write_text(
            "pasarguard\tpasarguard\t1\tpasarguard.sql\t2.28.1\n",
            encoding="utf-8",
        )
        assert _parse_manifest_ts_versions(root) == ["2.28.1"]
    print("OK: manifest timescale versions")


def _make_backup_zip(dest: Path, db_url: str, layout: str = "single") -> Path:
    work = dest / "content"
    work.mkdir(parents=True, exist_ok=True)
    (work / ".env").write_text(f'SQLALCHEMY_DATABASE_URL="{db_url}"\nDB_PASSWORD="x"\n', encoding="utf-8")
    if layout == "sqlite":
        (work / "db.sqlite3").write_bytes(b"SQLite format 3\x00")
    elif layout == "multi":
        pg = work / "pg_dump"
        pg.mkdir()
        (pg / "manifest.tsv").write_text(
            "pasarguard\tpasarguard\t1\tdump.sql\t2.28.1\n", encoding="utf-8"
        )
        (pg / "dump.sql").write_text("-- dump\n", encoding="utf-8")
    else:
        (work / "db_backup.sql").write_text("-- dump\n", encoding="utf-8")
    zpath = dest / "backup.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        for p in work.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(work).as_posix())
    return zpath


def test_analyze_newer_timescale_backup_reports_floor():
    """Reproduce the reported archive: 2.28.x dump, no version metadata anywhere.

    The wizard used to see only the chunk catalog era (schema_name, i.e. "pre-2.29")
    and conclude a 2.26.4 server was compatible, then fail inside psql.
    """
    import tempfile
    import shutil
    import app.services.pg_restore as mod

    base = Path(tempfile.mkdtemp(prefix="pg-restore-ts-floor-"))
    work = base / "content"
    (work / "pg_dump").mkdir(parents=True)
    (work / ".env").write_text(
        'SQLALCHEMY_DATABASE_URL="postgresql+asyncpg://u:p@timescaledb:5432/pasarguard"\n'
        'DB_PASSWORD="x"\n',
        encoding="utf-8",
    )
    # Empty version column, exactly like the archive that failed
    (work / "pg_dump" / "manifest.tsv").write_text(
        "pasarguard\tpasarguard\t1\tpasarguard.sql\t\n", encoding="utf-8"
    )
    (work / "pg_dump" / "pasarguard.sql").write_text(
        "COPY _timescaledb_catalog.chunk (id, hypertable_id, schema_name, table_name) "
        "FROM stdin;\n1\t1\t_timescaledb_internal\t_hyper_1_1_chunk\n\\.\n"
        + CONTINUOUS_AGG_228_COPY
        + "\\.\n",
        encoding="utf-8",
    )
    z = base / "backup.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for p in work.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(work).as_posix())

    orig_installed = mod.is_pasarguard_installed
    orig_db = mod.get_pasarguard_db_type
    mod.is_pasarguard_installed = lambda: True  # type: ignore
    mod.get_pasarguard_db_type = lambda: "timescaledb"  # type: ignore
    try:
        a = analyze_pasarguard_backup(path=z)
        assert a["backup_db"] == "timescaledb"
        assert a["layout"] == "multi"
        assert a["ok"] is True
        assert a["timescaledb_versions"] == []
        assert a["timescaledb_chunk_catalog"] == "schema_name"
        assert a["timescaledb_min_version"] == "2.28.0"
        # End to end: a 2.26.4 server now gets pinned instead of failing mid-restore
        assert (
            resolve_wanted_ts_for_live(
                parse_timescale_wanted(a["timescaledb_versions"]),
                live_ver="2.26.4",
                catalog_era=a["timescaledb_chunk_catalog"],
                min_ver=a["timescaledb_min_version"],
            )
            == TS_LAST_SCHEMA_NAME_CHUNK
        )
    finally:
        mod.is_pasarguard_installed = orig_installed  # type: ignore
        mod.get_pasarguard_db_type = orig_db  # type: ignore
        shutil.rmtree(base, ignore_errors=True)
    print("OK: analyze reports timescale floor for newer backup")


def test_analyze_all_db_types():
    """Analyze each DB family zip without requiring PasarGuard installed."""
    import tempfile
    import shutil
    import app.services.pg_restore as mod

    base = Path(tempfile.mkdtemp(prefix="pg-restore-zips-"))
    cases = [
        ("sqlite", "sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3", "sqlite"),
        ("mysql", "mysql+asyncmy://u:p@127.0.0.1/pasarguard", "single"),
        ("mariadb", "mariadb+asyncmy://u:p@127.0.0.1/pasarguard", "single"),
        ("postgresql", "postgresql+asyncpg://u:p@127.0.0.1/pasarguard", "single"),
        ("timescaledb", "postgresql+asyncpg://u:p@timescaledb:5432/pasarguard", "multi"),
    ]

    orig_installed = mod.is_pasarguard_installed
    orig_db = mod.get_pasarguard_db_type
    mod.is_pasarguard_installed = lambda: True  # type: ignore
    try:
        for name, url, layout in cases:
            mod.get_pasarguard_db_type = lambda n=name: n  # type: ignore
            z = _make_backup_zip(base / name, url, layout=layout)
            a = analyze_pasarguard_backup(path=z)
            assert a["backup_db"]
            assert a["layout"] in ("sqlite_file", "single", "multi")
            assert a["ok"] is True
            print(f"OK: analyze {name} layout={a['layout']} backup_db={a['backup_db']}")
    finally:
        mod.is_pasarguard_installed = orig_installed  # type: ignore
        mod.get_pasarguard_db_type = orig_db  # type: ignore
        shutil.rmtree(base, ignore_errors=True)


def test_analyze_reads_pgclockmg_manifest():
    """Manifest db_type + counts should win when URL looks like plain postgres."""
    import json
    import tempfile
    import shutil
    import zipfile
    import app.services.pg_restore as mod

    base = Path(tempfile.mkdtemp(prefix="pg-manifest-"))
    try:
        zpath = base / "bak.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr(
                ".env",
                'SQLALCHEMY_DATABASE_URL="postgresql+asyncpg://u:p@127.0.0.1/pasarguard"\n',
            )
            zf.writestr(
                "db_backup.sql",
                "--\n-- PostgreSQL database dump\n--\nCREATE TABLE users(id int);\nINSERT INTO users VALUES (1);\n" * 3
                + "--\n-- PostgreSQL database dump complete\n--\n",
            )
            zf.writestr(
                "pgclockmg-manifest.json",
                json.dumps({
                    "format": "pgclockmg-full-bundle",
                    "db_type": "timescaledb",
                    "counts": {"users": 42, "nodes": 3, "admins": 1, "inbounds": 2},
                }),
            )
        orig_installed = mod.is_pasarguard_installed
        orig_db = mod.get_pasarguard_db_type
        mod.is_pasarguard_installed = lambda: True  # type: ignore
        mod.get_pasarguard_db_type = lambda: "timescaledb"  # type: ignore
        try:
            a = analyze_pasarguard_backup(path=zpath)
            assert a["backup_db"] == "timescaledb"
            assert a["table_counts"].get("users") == 42
            assert a["ok"] is True
        finally:
            mod.is_pasarguard_installed = orig_installed  # type: ignore
            mod.get_pasarguard_db_type = orig_db  # type: ignore
        print("OK: analyze prefers pgclockmg-manifest.json")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_analyze_experimental_hard_mismatch():
    import tempfile
    import shutil
    import app.services.pg_restore as mod

    base = Path(tempfile.mkdtemp(prefix="pg-restore-mismatch-"))
    z = _make_backup_zip(base, "mysql+asyncmy://u:p@127.0.0.1/pasarguard", layout="single")
    orig_installed = mod.is_pasarguard_installed
    orig_db = mod.get_pasarguard_db_type
    mod.is_pasarguard_installed = lambda: True  # type: ignore
    mod.get_pasarguard_db_type = lambda: "timescaledb"  # type: ignore
    try:
        a = analyze_pasarguard_backup(path=z)
        assert a["ok"] is True
        assert a["experimental_db_change"] is True
        assert a["soft_match"] is False
        print("OK: experimental hard mismatch flagged")
    finally:
        mod.is_pasarguard_installed = orig_installed  # type: ignore
        mod.get_pasarguard_db_type = orig_db  # type: ignore
        shutil.rmtree(base, ignore_errors=True)

def test_filter_globals_sql_makes_create_role_idempotent():
    """filter_globals_sql must wrap CREATE ROLE in a DO-block so duplicate roles are tolerated."""
    sample = (
        "-- pg_dumpall globals\n"
        "CREATE ROLE pasarguard;\n"
        "ALTER ROLE pasarguard WITH NOSUPERUSER NOCREATEDB LOGIN;\n"
        "CREATE ROLE postgres SUPERUSER;\n"
    )
    result = filter_globals_sql(sample)
    # CREATE ROLE must be wrapped inside DO-blocks, not as bare top-level statements
    assert "DO $pg_restore_idempotent$" in result
    assert "duplicate_object" in result
    # The DO-block delimiter must appear at least as many times as there are CREATE ROLE stmts
    assert result.count("$pg_restore_idempotent$") >= 4  # 2 roles × open+close
    # No line starting with CREATE ROLE at column 0 (bare, outside a DO block)
    for line in result.splitlines():
        assert not line.startswith("CREATE ROLE"), (
            f"Bare CREATE ROLE found at column 0: {line!r}"
        )
    # Non-role lines must be preserved
    assert "-- pg_dumpall globals" in result
    assert "ALTER ROLE pasarguard WITH NOSUPERUSER NOCREATEDB LOGIN;" in result


def test_verify_settings_soft_when_critical_ok():
    """settings 1/16 must not fail restore when users/hosts/… match (dump estimator noise)."""
    import asyncio
    from unittest.mock import patch

    from app.services.migrators.base import MigrationJob
    from app.services import pg_restore

    counts = {
        "users": "69",
        "hosts": "15",
        "groups": "2",
        "nodes": "2",
        "inbounds": "3",
        "admins": "2",
        "settings": "1",
        "users_groups_association": "70",
        "inbounds_groups_association": "3",
        "core_configs": "2",
    }
    expected = {k: int(v) if k != "settings" else 16 for k, v in counts.items()}
    # expected settings=16, actual=1 via counts

    async def fake_run(job, cmd, cwd=None, timeout=600):
        text = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        for table, n in counts.items():
            if f"FROM `{table}`" in text or f'FROM "{table}"' in text:
                return True, f"{n}\n"
        return False, "no"

    async def _run():
        job = MigrationJob(job_id="verify1")
        with patch.object(pg_restore, "_run", fake_run), \
             patch.object(pg_restore, "_detect_db_container", return_value="mysql"), \
             patch.object(pg_restore, "PASARGUARD_DIR", Path("/opt/pasarguard")):
            actual = await pg_restore._verify_restored_data(
                job,
                "mysql",
                "secret",
                "pasarguard",
                "pasarguard",
                expected,
                require_any_data=True,
            )
        assert actual["users"] == 69
        assert actual["settings"] == 1
        assert any("soft" in (ln or "").lower() or "settings" in (ln or "").lower()
                   for ln in job.logs)

    asyncio.run(_run())
    print("OK: settings soft verify when critical tables match")


def test_verify_users_gap_still_hard_fails():
    import asyncio
    from unittest.mock import patch

    from app.services.migrators.base import MigrationJob
    from app.services import pg_restore

    async def fake_run(job, cmd, cwd=None, timeout=600):
        text = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "FROM `users`" in text:
            return True, "10\n"
        if "FROM `hosts`" in text:
            return True, "15\n"
        return True, "0\n"

    async def _run():
        job = MigrationJob(job_id="verify2")
        with patch.object(pg_restore, "_run", fake_run), \
             patch.object(pg_restore, "_detect_db_container", return_value="mysql"), \
             patch.object(pg_restore, "PASARGUARD_DIR", Path("/opt/pasarguard")):
            try:
                await pg_restore._verify_restored_data(
                    job,
                    "mysql",
                    "secret",
                    "pasarguard",
                    "pasarguard",
                    {"users": 69, "hosts": 15},
                    require_any_data=True,
                )
                raise AssertionError("expected RuntimeError for users gap")
            except RuntimeError as e:
                assert "users: 10/69" in str(e)

    asyncio.run(_run())
    print("OK: users gap still hard-fails")


MYSQL_PANEL_DUMP = (
    "-- MySQL dump 10.13\n"
    "CREATE TABLE `users` (\n"
    "  `id` int NOT NULL,\n"
    "  `username` varchar(64)\n"
    ") ENGINE=InnoDB;\n"
    "INSERT INTO `users` VALUES (1,'alice');\n"
    "CREATE TABLE `hosts` (`id` int) ENGINE=InnoDB;\n"
    "-- Dump completed on 2026-01-01  0:00:00\n"
)


def _zip_tree(base: Path, mapping: dict[str, bytes | str]) -> Path:
    zpath = base / "backup.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        for name, content in mapping.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, data)
    return zpath


def _analyze_zip(z: Path, installed_db: str = "mysql"):
    import app.services.pg_restore as mod

    orig_installed = mod.is_pasarguard_installed
    orig_db = mod.get_pasarguard_db_type
    mod.is_pasarguard_installed = lambda: True  # type: ignore
    mod.get_pasarguard_db_type = lambda: installed_db  # type: ignore
    try:
        return analyze_pasarguard_backup(path=z)
    finally:
        mod.is_pasarguard_installed = orig_installed  # type: ignore
        mod.get_pasarguard_db_type = orig_db  # type: ignore


def test_discover_third_party_mysql_named_dump():
    import tempfile
    import shutil

    td = Path(tempfile.mkdtemp(prefix="pg-discover-mysql-"))
    try:
        (td / "opt" / "pasarguard").mkdir(parents=True)
        (td / "opt" / "pasarguard" / ".env").write_text(
            'SQLALCHEMY_DATABASE_URL="mysql+asyncmy://u:p@127.0.0.1/pasarguard"\n'
            'DB_PASSWORD="x"\n',
            encoding="utf-8",
        )
        (td / "pasarguard.sql").write_text(MYSQL_PANEL_DUMP, encoding="utf-8")
        art = discover_backup_artifacts(td, env_db="mysql")
        assert art["layout"] == "single"
        assert Path(art["dump_path"]).name == "pasarguard.sql"
        assert art["dump_engine"] in ("mysql", "mariadb")
        print("OK: discover third-party mysql dump by content")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_analyze_third_party_nested_opt_zip():
    """Third-party zip: .env under opt/pasarguard, dump not named db_backup.sql."""
    import tempfile
    import shutil

    td = Path(tempfile.mkdtemp(prefix="pg-thirdparty-"))
    try:
        z = _zip_tree(td, {
            "opt/pasarguard/.env": (
                'SQLALCHEMY_DATABASE_URL="mysql+asyncmy://u:p@127.0.0.1/pasarguard"\n'
                'MYSQL_ROOT_PASSWORD="x"\n'
                'DB_PASSWORD="x"\n'
            ),
            "panel.sql": MYSQL_PANEL_DUMP,
            "var/lib/pasarguard/xray_config.json": "{}",
        })
        a = _analyze_zip(z, "mysql")
        assert a["ok"] is True, a.get("warnings")
        assert a["layout"] == "single"
        assert a["backup_db"] == "mysql"
        assert a["dump_name"] == "panel.sql"
        print("OK: analyze nested opt/ third-party zip")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_analyze_nested_sqlite_var_lib():
    import tempfile
    import shutil
    import sqlite3

    td = Path(tempfile.mkdtemp(prefix="pg-sqlite-nested-"))
    try:
        db_bytes_path = td / "tmp.db"
        conn = sqlite3.connect(str(db_bytes_path))
        conn.execute("CREATE TABLE users (id INTEGER)")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        conn.commit()
        conn.close()
        z = _zip_tree(td, {
            "opt/pasarguard/.env": (
                'SQLALCHEMY_DATABASE_URL="sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3"\n'
            ),
            "var/lib/pasarguard/db.sqlite3": db_bytes_path.read_bytes(),
        })
        a = _analyze_zip(z, "sqlite")
        assert a["ok"] is True, a.get("warnings")
        assert a["layout"] == "sqlite_file"
        assert a["backup_db"] == "sqlite"
        print("OK: analyze nested sqlite var/lib zip")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_analyze_mysql_env_without_sql_dump_fails():
    """Folder-only bot backup of a MySQL panel must still fail (no mysqldump)."""
    import tempfile
    import shutil

    td = Path(tempfile.mkdtemp(prefix="pg-mysql-nodump-"))
    try:
        z = _zip_tree(td, {
            "opt/pasarguard/.env": (
                'SQLALCHEMY_DATABASE_URL="mysql+asyncmy://u:p@127.0.0.1/pasarguard"\n'
                'DB_PASSWORD="x"\n'
            ),
            "var/lib/pasarguard/db.sqlite3": b"SQLite format 3\x00leftover",
            "opt/pasarguard/docker-compose.yml": "services: {}\n",
        })
        a = _analyze_zip(z, "mysql")
        assert a["ok"] is False
        assert a["layout"] == "none"
        msgs = " ".join(w.get("fa") or w.get("en") or "" for w in a.get("warnings") or [])
        assert "دامپ" in msgs or "dump" in msgs.lower()
        print("OK: mysql env without sql dump still fails")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_analyze_sql_gz_dump():
    import gzip
    import tempfile
    import shutil

    td = Path(tempfile.mkdtemp(prefix="pg-sqlgz-"))
    try:
        gz = gzip.compress(MYSQL_PANEL_DUMP.encode("utf-8"))
        z = _zip_tree(td, {
            ".env": (
                'SQLALCHEMY_DATABASE_URL="mysql+asyncmy://u:p@127.0.0.1/pasarguard"\n'
                'DB_PASSWORD="x"\n'
            ),
            "backup.sql.gz": gz,
        })
        a = _analyze_zip(z, "mysql")
        assert a["ok"] is True, a.get("warnings")
        assert a["layout"] == "single"
        assert a["dump_name"] == "backup.sql.gz"
        print("OK: analyze .sql.gz dump")
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_discover_ignores_xui_sqlite():
    import tempfile
    import shutil
    import sqlite3

    td = Path(tempfile.mkdtemp(prefix="pg-xui-"))
    try:
        db = td / "x-ui.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE inbounds (id INTEGER)")
        conn.execute("CREATE TABLE client_traffics (id INTEGER)")
        conn.commit()
        conn.close()
        art = discover_backup_artifacts(td, env_db="mysql")
        assert art["layout"] == "none"
        print("OK: 3x-ui sqlite is not treated as PasarGuard dump")
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    test_soft_db_family_matrix()
    test_assert_convert_prerequisites_sqlite_needs_install_secret()
    test_iter_filtered_timescaledb_strips_extension_lines()
    test_ts_to_ts_syncs_alembic_before_panel()
    test_ensure_timescaledb_forces_post_restore_when_on()
    test_ensure_timescaledb_hard_fails_when_still_on()
    test_ensure_timescaledb_forces_post_restore_when_check_fails()
    test_ensure_timescaledb_uses_container_user_when_postgres_missing()
    test_ensure_timescaledb_error_prefers_real_auth_failure()
    test_ensure_timescaledb_emergency_clear_when_post_restore_fails()
    test_atomic_write_text_and_compose_guard()
    test_align_image_enospc_reverts_compose()
    test_align_image_low_disk_soft_skips_without_wipe()
    test_align_image_low_disk_still_hard_fails_with_wipe()
    test_parse_ts_post_restore_catalog_mismatch()
    test_filter_timescaledb_extension_sql()
    test_filter_timescaledb_strip_all_for_plain_pg()
    test_timescaledb_catalog_seed_conflict_detection_and_file_filter()
    test_parse_timescale_wanted()
    test_detect_ts_mismatch_from_official_error()
    test_is_ts_catalog_mismatch_error_schema_name()
    test_detect_dump_chunk_catalog_era()
    test_detect_dump_ts_catalog_floor()
    test_detect_dump_ts_catalog_floor_new_tables()
    test_detect_backup_ts_catalog_floor_multi_layout()
    test_ts_floor_from_error_text()
    test_is_ts_catalog_mismatch_error_continuous_agg()
    test_resolve_wanted_ts_for_live_pins_pre_229()
    test_resolve_wanted_ts_for_live_honours_dump_floor()
    test_ts_pin_for_floor()
    test_wanted_ts_for_restore_retry_from_catalog_error()
    test_wanted_ts_for_restore_retry_newer_backup()
    test_align_image_failed_pull_keeps_data_and_tag()
    test_explain_newer_ts_backup_error()
    test_explain_schema_name_chunk_error()
    test_explain_orphan_fk_notification_reminders()
    test_collect_backup_ts_from_compose_and_catalog()
    test_is_auth_failure_text()
    test_explain_mysql_to_mysql_access_denied_no_sasl_or_timescale()
    test_build_transfer_summary_orders_known_tables()
    test_build_mysql_restore_auth_attempts_prefers_install_password()
    test_mysql_same_engine_panel_password_install_first()
    test_ensure_mysql_panel_login_requires_tcp_probe()
    test_probe_mysql_tcp_login_uses_host_127()
    test_sql_literal_escapes_quotes()
    test_merge_env_preserves_password()
    test_parse_manifest_ts_versions()
    test_analyze_newer_timescale_backup_reports_floor()
    test_analyze_all_db_types()
    test_analyze_reads_pgclockmg_manifest()
    test_analyze_experimental_hard_mismatch()
    test_filter_globals_sql_makes_create_role_idempotent()
    test_verify_settings_soft_when_critical_ok()
    test_verify_users_gap_still_hard_fails()
    test_discover_third_party_mysql_named_dump()
    test_analyze_third_party_nested_opt_zip()
    test_analyze_nested_sqlite_var_lib()
    test_analyze_mysql_env_without_sql_dump_fails()
    test_analyze_sql_gz_dump()
    test_discover_ignores_xui_sqlite()
    print("\nAll pg_restore tests passed")


def test_explain_alembic_staging_failure_not_labelled_catalog_mismatch():
    """A tolerated staging catalog mismatch in the logs must not mask the alembic failure."""
    from app.services.pg_restore import explain_restore_error

    msg = (
        "Failed alembic upgrade head:\n"
        "asyncpg.exceptions.ConnectionDoesNotExistError: connection was closed in the middle of operation\n"
        "--- staging container pgmig-eph logs ---\n"
        'ERROR:  catalog version mismatch, expected "2.30.2" seen "2.29.2"\n'
        "STATEMENT:  SELECT timescaledb_post_restore();\n"
    )
    info = explain_restore_error(RuntimeError(msg), "timescaledb", "mysql")
    assert "catalog" not in info["en"].lower()
    assert "staging" in info["en"].lower()
    assert "alembic" in info["en"].lower()
    print("OK: alembic staging failure is not labelled as catalog mismatch")


def test_ensure_timescaledb_auto_aligns_image_when_error_has_no_version():
    """Generic post_restore failure + failed emergency clear: still pin image to the dump's version."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    state = {"aligned": False}
    aligned_to: list[str] = []

    async def fake_align(_job, wanted, **_k):
        aligned_to.append(wanted)
        state["aligned"] = True

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "pg_available_extensions" in joined:
            return True, "2.27.0|2.28.0\n"
        if "ALTER EXTENSION" in joined:
            return False, "ERROR: cannot update\n"
        if "current_setting" in joined:
            return True, ("off\n" if state["aligned"] else "on\n")
        if "timescaledb_post_restore" in joined:
            if state["aligned"]:
                return True, "t\n"
            return False, "ERROR:  something unparsable\n"
        if "ALTER DATABASE" in joined or "timescaledb.restoring TO off" in joined:
            return False, "ERROR: permission denied\n"
        if "datname" in joined:
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "_align_timescaledb_image", side_effect=fake_align),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    asyncio.run(_go())  # must not raise
    assert aligned_to and aligned_to[0] == "2.27.0"
    print("OK: image auto-aligned to dump extversion without parsable error text")


def test_ensure_timescaledb_low_disk_error_is_visible():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.services import pg_restore as mod

    job = MagicMock()
    job.log = MagicMock()
    posts = {"n": 0}

    async def fake_run(_job, cmd, **_kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "pg_available_extensions" in joined:
            return True, "2.27.0|2.28.0\n"
        if "ALTER EXTENSION" in joined:
            return False, "ERROR: cannot update\n"
        if "current_setting" in joined:
            return True, "on\n"
        if "timescaledb_post_restore" in joined:
            posts["n"] += 1
            return False, 'ERROR:  catalog version mismatch, expected "2.28.0" seen "2.27.0"\n'
        if "ALTER DATABASE" in joined or "timescaledb.restoring TO off" in joined:
            return False, "ERROR: permission denied\n"
        if "datname" in joined:
            return True, "pasarguard\n"
        return True, ""

    async def _go():
        with (
            patch.object(mod, "_detect_db_container", AsyncMock(return_value="timescaledb")),
            patch.object(mod, "_read_pg_container_init_env", AsyncMock(return_value={})),
            patch.object(mod, "_read_current_env", return_value="DB_USER=pasarguard\n"),
            patch.object(mod, "disk_free_bytes", return_value=200 * 1024 * 1024),
            patch.object(mod, "_run", side_effect=fake_run),
        ):
            await mod._ensure_timescaledb_not_in_restore_mode(
                job, "secret", "pasarguard", "pasarguard",
            )

    try:
        asyncio.run(_go())
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "not enough disk" in str(e).lower()
        assert "200 MiB" in str(e)
    print("OK: low disk is reported in the final error")
