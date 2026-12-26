from app.services.pg_restore import explain_restore_error
from app.services.safe_run import SafetyBackupMissing


def test_low_disk_is_said_plainly():
    exc = SafetyBackupMissing(
        "Nothing was changed: a rollback point could not be created, so a failure could not be undone. "
        "Not enough disk for a rollback point: need 900 MB, free 100 MB"
    )
    out = explain_restore_error(exc)
    for lang in ("fa", "en", "ru"):
        assert "900" in out[lang] and "100" in out[lang]
