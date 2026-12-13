"""Settings → Backups: the NAS folder at /data, or an NFS export (against tests/fake_nfs.py)."""

from __future__ import annotations

import sqlite3

import pytest

from dms import backup, cli, db
from tests.fake_nfs import start_fake_nfs

FORM = {"mode": "nfs", "server": "127.0.0.1", "export": "/mnt/tank/backups", "directory": "dms/nightly",
        "uid": "3000", "gid": "3001", "keep_days": "30"}


@pytest.fixture
def nas(tmp_path, monkeypatch):
    root = tmp_path / "server"
    export = root / "mnt" / "tank" / "backups"
    export.mkdir(parents=True)
    server = start_fake_nfs(str(root))
    monkeypatch.setenv("NFS_CLIENT_PORT", str(server.port))
    monkeypatch.setenv("NFS_CLIENT_RESERVED_PORT", "0")
    yield export
    server.close()


def test_the_folder_on_the_nas_is_the_default(env, conn):
    assert backup.load(conn)["mode"] == "folder"
    assert cli.main(["backup"]) == 0
    assert len(list(env.backups_dir.glob("dms-*.db"))) == 1


def test_the_form_is_checked_and_nothing_bad_is_saved(env, client, conn):
    answer = client.post("/settings/backups", data={**FORM, "export": "tank", "uid": "-4"})
    assert answer.status_code == 400
    assert "Nothing was saved" in answer.text and 'value="-4"' in answer.text
    assert backup.load(conn)["mode"] == "folder"


def test_nightly_backup_goes_to_the_nfs_export(env, client, conn, nas):
    answer = client.post("/settings/backups", data=FORM, follow_redirects=False)
    assert answer.status_code == 303
    saved = backup.load(conn)
    assert saved["mode"] == "nfs" and saved["uid"] == 3000 and saved["keep_days"] == 30
    assert "127.0.0.1:/mnt/tank/backups/dms/nightly" in client.get("/settings").text

    test = client.post("/settings/backups/test", data=FORM)
    assert "is writable" in test.text

    assert cli.main(["backup"]) == 0
    (folder,) = (nas / "dms" / "nightly").iterdir()
    assert backup.nfs.folder_time(folder.name, ["dms"]) is not None
    copy = sqlite3.connect(folder / "dms.db")
    assert copy.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert copy.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] > 0
    copy.close()
    assert not list(env.backups_dir.glob("dms-*.db")), "nothing written to /data/backups"
    assert not list(env.work_dir.glob("*.db")), "no copy left on the container's disk"

    listing = client.get("/settings/backups/list")
    assert folder.name in listing.text
    download = client.get(f"/settings/backups/fetch/{folder.name}")
    assert download.status_code == 200 and download.content.startswith(b"SQLite format 3")
    assert client.get("/settings/backups/fetch/..%2Fetc").status_code == 404


def test_backup_now_from_the_page(env, client, conn, nas):
    backup.save(conn, backup.from_form(**FORM)[0])
    answer = client.post("/settings/backups/now", follow_redirects=False)
    assert answer.status_code == 303
    assert len(list((nas / "dms" / "nightly").iterdir())) == 1


def test_an_unreachable_export_fails_the_backup(env, conn, monkeypatch):
    backup.save(conn, backup.from_form(**FORM)[0])
    monkeypatch.setenv("NFS_CLIENT_PORT", "9")          # nothing listens there
    monkeypatch.setenv("NFS_CLIENT_RESERVED_PORT", "0")
    assert cli.main(["backup"]) == 1                    # so the updater installs nothing


def test_switching_back_to_the_folder(env, client, conn):
    backup.save(conn, backup.from_form(**FORM)[0])
    client.post("/settings/backups", data={"mode": "folder"})
    assert backup.load(conn)["mode"] == "folder"
    assert db.kv_get(conn, backup.KV_KEY)
