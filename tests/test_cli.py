from __future__ import annotations

import sqlite3
import stat

from docwiki import auth, cli, db

from .conftest import HAVE_OCR


def test_create_admin_writes_a_private_password_file(env, tmp_path, capsys):
    target = tmp_path / "initial-password"
    assert cli.main(["create-admin", "--password-file", str(target)]) == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    password = target.read_text().split("password: ")[1].strip()
    assert password not in capsys.readouterr().out, "the password is not printed when written to a file"

    conn = db.connect(env.db_path)
    user = auth.check_login(conn, "admin", password)
    assert user is not None and user["must_change_password"] == 1

    # Safe to run twice (first boot may be retried): the login is left alone.
    assert cli.main(["create-admin", "--if-missing", "--password-file", str(target)]) == 0
    assert auth.check_login(conn, "admin", password) is not None


def test_backup_is_a_valid_database_on_the_nas(env, conn):
    conn.execute("INSERT INTO kv(key, value, updated_at) VALUES ('probe', 'kept', 'now')")
    assert cli.main(["backup", "--keep", "2"]) == 0
    (backup,) = env.backups_dir.glob("docwiki-*.db")
    copy = sqlite3.connect(backup)
    assert copy.execute("SELECT value FROM kv WHERE key = 'probe'").fetchone()[0] == "kept"
    assert not any(env.work_dir.glob("*.db"))


def test_backup_fails_cleanly_without_the_nas(env):
    env.data_dir.rmdir()
    assert cli.main(["backup"]) == 1


def test_doctor_reports_and_sets_exit_code(env, capsys):
    code = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "ANTHROPIC_API_KEY" in out and "not set" in out
    assert f"database {env.db_path}" in out and "writable" in out
    assert code == (0 if HAVE_OCR else 1)

    env.data_dir.rmdir()
    from docwiki import storage

    storage._cache = None
    assert cli.main(["doctor"]) == 1
    assert "[FAIL]" in capsys.readouterr().out


def test_migrate_is_idempotent(env, capsys):
    assert cli.main(["migrate"]) == 0
    assert "up to date" in capsys.readouterr().out
