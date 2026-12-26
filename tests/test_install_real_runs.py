"""Defects found by running every installer menu on a server with a real systemd."""

import os
import pty
import subprocess
import time

from tests.test_install_menu import INSTALL_SH, Sandbox, plain

UNIT = "wait_for_service pg-migrator 7051 {log} && echo RC=0 || echo RC=1"
STUBS = """
sleep() {{ :; }}
timeout() {{ shift; "$@"; }}
have_systemd() {{ return 0; }}
unit_active() {{ {active}; }}
systemctl() {{ case "$*" in *MainPID*) echo MainPID=42 ;; *NRestarts*) n=$(cat {count}); echo $((n + 1)) > {count}; echo NRestarts=$n ;; esac; }}
ss() {{ echo 'LISTEN 0 5 0.0.0.0:7051 0.0.0.0:* users:(("python3",pid={pid},fd=3))'; }}
"""


def _wait(tmp_path, active, pid):
    log, count = tmp_path / "service.log", tmp_path / "count"
    log.write_text("address already in use\n")
    count.write_text("7\n")  # restarts from before this install
    res = Sandbox(str(tmp_path)).run(STUBS.format(active=active, pid=pid, count=count) + UNIT.format(log=log))
    return plain(res.stdout + res.stderr)


def test_service_counts_as_started_only_when_it_listens_itself(tmp_path):
    out = _wait(tmp_path, "true", 42)
    assert "is running on port 7051" in out and "RC=0" in out, out


def test_crashing_service_is_reported_with_the_port_owner(tmp_path):
    out = _wait(tmp_path, "false", 99)
    assert "did not start on port 7051" in out and "RC=1" in out, out
    assert "held by 'python3'" in out and "address already in use" in out, out


def test_another_program_on_the_port_is_not_our_service(tmp_path):
    assert "RC=1" in _wait(tmp_path, "true", 99)


def test_backup_update_keeps_the_password_and_makes_no_setup_token(tmp_path):
    box = Sandbox(str(tmp_path))
    box.write_backup()
    (box.backup / "backup_panel" / ".password").write_text("hash\n")
    res = box.run("run_install_backup() { :; }\naction_install_backup", {"PG_BACKUP_PORT": "7001"})
    out = plain(res.stdout + res.stderr)
    assert res.returncode == 0 and "existing password" in out, out
    assert "etup token" not in out, out
    assert not (box.backup / "backup_panel" / ".setup_token").exists()


def test_empty_wizard_folders_are_not_legacy_backup_data(tmp_path):
    box = Sandbox(str(tmp_path))
    (box.install / "backup_panel").mkdir()
    (box.install / "backups").mkdir()
    assert "Migrated" not in box.run("migrate_legacy_backup_data").stdout
    (box.install / "backups" / "a.zip").write_text("x")
    assert "Migrated" in box.run("migrate_legacy_backup_data").stdout
    assert (box.backup / "backups" / "a.zip").is_file()


def test_unusable_python_environment_is_rebuilt(tmp_path):
    box = Sandbox(str(tmp_path))
    (box.install / "venv" / "bin").mkdir(parents=True)
    pip = box.install / "venv" / "bin" / "pip"
    pip.write_text("#!/nonexistent/python3\n")
    pip.chmod(0o755)
    (box.install / "venv" / "leftover").write_text("")
    fake = (
        "python3() { mkdir -p venv/bin; printf '#!/bin/sh\\nexit 0\\n' > venv/bin/python; chmod +x venv/bin/python; }\n"
    )
    res = box.run(fake + "setup_python_env")
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (box.install / "venv" / "leftover").exists()


def test_question_is_visible_when_the_script_comes_through_a_pipe(tmp_path):
    """curl | bash: stdin is the pipe, so the question has to reach the terminal another way."""
    pid, master = pty.fork()
    if pid == 0:
        code = f'source "{INSTALL_SH}"; ask_tty "Which port? " answer; echo "GOT=$answer"'
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        os.execvpe("bash", ["bash", "-c", code], Sandbox(str(tmp_path)).env)
    seen, answered, end = "", False, time.time() + 20
    while time.time() < end:
        try:
            chunk = os.read(master, 4096).decode()
        except OSError:
            break
        if not chunk:
            break
        seen += chunk
        if not answered and "Which port?" in seen:
            os.write(master, b"7100\n")
            answered = True
    os.waitpid(pid, 0)
    os.close(master)
    assert "Which port?" in seen and "GOT=7100" in seen, seen


def test_installer_parses():
    assert subprocess.run(["bash", "-n", str(INSTALL_SH)]).returncode == 0
