"""Settings → Backups: the NFS export, the only place a backup goes (against tests/fake_nfs.py)."""

from __future__ import annotations

import json
import sqlite3

import pytest

from dms import backup, cli, db

FORM = {"server": "127.0.0.1", "export": "/mnt/tank/backups", "directory": "dms/nightly",
        "uid": "3000", "gid": "3001", "keep_days": "30"}


@pytest.fixture
def nas(nfs_root):
    export = nfs_root / "mnt" / "tank" / "backups"
    export.mkdir(parents=True)
    return export


def test_nothing_is_set_at_first_and_the_page_says_so(env, client, conn):
    assert not backup.configured(backup.load(conn))
    page = client.get("/settings/backups").text
    assert "Not set up." in page and "NAS folder at /data" not in page
    assert "not set up" in client.get("/status").text
    with pytest.raises(backup.BackupError, match="set up an NFS export under Settings"):
        backup.run(env)
    assert backup.last(conn)["ok"] is False


def test_the_folder_choice_of_earlier_releases_becomes_not_set_up(env, client, conn):
    # 0.8 kept {"mode": "folder", ...}; that place is gone.
    db.kv_set(conn, backup.KV_KEY, json.dumps({"mode": "folder", "server": "", "export": "", "directory": "dms",
                                                "uid": 990, "gid": 990, "keep_days": 30}))
    conn.commit()
    assert not backup.configured(backup.load(conn))
    assert client.get("/settings/backups").status_code == 200
    assert client.get("/status").status_code == 200
    assert cli.main(["backup"]) == 3


def test_an_nfs_choice_of_earlier_releases_is_kept(env, conn):
    db.kv_set(conn, backup.KV_KEY, json.dumps({"mode": "nfs", "server": "nas", "export": "/mnt/x", "directory": "dms",
                                                "uid": 990, "gid": 990, "keep_days": 7}))
    conn.commit()
    cfg = backup.load(conn)
    assert backup.configured(cfg) and cfg["keep_days"] == 7


def test_the_form_is_checked_and_nothing_bad_is_saved(env, client, conn):
    answer = client.post("/settings/backups", data={**FORM, "export": "tank", "uid": "-4"})
    assert answer.status_code == 400
    assert "Nothing was saved" in answer.text and 'value="-4"' in answer.text
    assert not backup.configured(backup.load(conn))
    assert client.post("/settings/backups", data={**FORM, "server": ""}).status_code == 400


def test_nightly_backup_goes_to_the_nfs_export(env, client, conn, nas):
    answer = client.post("/settings/backups", data=FORM, follow_redirects=False)
    assert answer.status_code == 303
    saved = backup.load(conn)
    assert saved["uid"] == 3000 and saved["keep_days"] == 30
    assert "127.0.0.1:/mnt/tank/backups/dms/nightly" in client.get("/settings/backups").text

    test = client.post("/settings/backups/test", data=FORM)
    assert "is writable" in test.text

    conn.execute("INSERT INTO kv(key, value, updated_at) VALUES ('probe', 'kept', 'now')")
    conn.commit()
    assert cli.main(["backup"]) == 0
    (folder,) = (nas / "dms" / "nightly").iterdir()
    assert backup.nfs.folder_time(folder.name, ["dms"]) is not None
    copy = sqlite3.connect(folder / "dms.db")
    assert copy.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert copy.execute("SELECT value FROM kv WHERE key = 'probe'").fetchone()[0] == "kept"
    copy.close()
    assert not (env.data_dir / "backups").exists(), "nothing written to the NAS folder"
    assert not list(env.work_dir.glob("*.db")), "no copy left on the container's disk"
    assert backup.last(conn)["ok"] is True
    assert "badge ok" in client.get("/status").text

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


def test_an_unreachable_export_fails_the_backup(env, client, conn, monkeypatch):
    backup.save(conn, backup.from_form(**FORM)[0])
    monkeypatch.setenv("NFS_CLIENT_PORT", "9")          # nothing listens there
    monkeypatch.setenv("NFS_CLIENT_RESERVED_PORT", "0")
    assert cli.main(["backup"]) == 1                    # so the updater installs nothing
    assert "The last backup failed" in client.get("/settings/backups").text


def test_list_and_fetch_from_the_console(env, conn, nas, capsys):
    backup.save(conn, backup.from_form(**FORM)[0])
    assert cli.main(["backup"]) == 0
    capsys.readouterr()
    assert cli.main(["backup", "--list"]) == 0
    name = capsys.readouterr().out.split()[0]
    assert cli.main(["backup", "--fetch", name]) == 0
    assert capsys.readouterr().out.strip().endswith("dms.db")
