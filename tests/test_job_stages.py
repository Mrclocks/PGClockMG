"""Every message a job can show has words for it on the page, in each language."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAGES = re.findall(r"\['(\w+)', /(.+?)/i\]", (ROOT / "app/static/js/home.js").read_text(encoding="utf-8"))
JOB_FILES = [*(ROOT / "app/services/migrators").glob("*.py"), *(ROOT / "app/services/native_migration").glob("*.py"),
             *(ROOT / "app/services" / n for n in ("pg_restore.py", "safe_run.py", "db_switch.py", "pasarguard_ops.py"))]


def messages():
    for path in JOB_FILES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "set_progress"
                    and len(node.args) > 1 and isinstance(node.args[1], (ast.Constant, ast.JoinedStr))):
                parts = getattr(node.args[1], "values", [node.args[1]])
                yield "".join(str(p.value) for p in parts if isinstance(p, ast.Constant))


def test_every_running_message_has_a_stage():
    finished = re.compile(r"complete|changed|successfully", re.I)
    unknown = {m for m in messages() if re.search("[A-Za-z]{3}", m) and not finished.search(m)
               and not any(re.search(words, m, re.I) for _stage, words in STAGES)}
    assert STAGES and not unknown


def test_a_damaged_backup_is_called_damaged():
    from app.services.pg_restore import explain_restore_error

    told = explain_restore_error(RuntimeError(
        "MySQL restore failed after password attempts:\nERROR 1064 (42000) at line 566: You have an error in your SQL syntax"))
    assert "damaged" in told["en"] and "line 566" in told["causes_en"][0]
