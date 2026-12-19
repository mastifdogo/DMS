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
    with pytest.raises(backup.BackupError, match="pass a backup folder on the NAS in from the Proxmox host"):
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


# --- The backup folder the Proxmox host passes in (/backup) -------------------------------------


@pytest.fixture
def folder(tmp_path, monkeypatch):
    d = tmp_path / "backup"
    d.mkdir()
    monkeypatch.setenv("BACKUP_DIR", str(d))
    monkeypatch.setenv("BACKUP_DIR_MOUNT_CHECK", "0")
    return d


def test_a_backup_folder_that_is_not_a_mount_is_never_used(env, conn, tmp_path, monkeypatch):
    d = tmp_path / "backup"
    d.mkdir()
    monkeypatch.setenv("BACKUP_DIR", str(d))
    assert "folder" not in backup.load(conn)
    assert not backup.configured(backup.load(conn))


def test_backups_go_to_the_backup_folder_with_nothing_set(env, client, conn, folder):
    cfg = backup.load(conn)
    assert backup.configured(cfg) and cfg["folder"] == str(folder)
    page = client.get("/settings/backups").text
    assert "Not set up." not in page and "Folder inside it" in page and "Export path" not in page
    message = backup.run(env)
    made = [p for p in (folder / "dms").iterdir()]
    assert len(made) == 1 and made[0].name.startswith("dms-") and (made[0] / "dms.db").is_file()
    assert str(folder / "dms") in message
    copy = sqlite3.connect(made[0] / "dms.db")
    assert copy.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    copy.close()
    assert not any(p.name.endswith(".tmp") for p in (folder / "dms").iterdir())
    assert cli.main(["backup"]) == 0


def test_the_folder_form_keeps_the_saved_export(env, client, conn, folder):
    db.kv_set(conn, backup.KV_KEY, json.dumps({"server": "nas", "export": "/mnt/x", "directory": "dms",
                                                "uid": 990, "gid": 990, "keep_days": 7}))
    conn.commit()
    assert client.post("/settings/backups", data={"directory": "dms/nightly", "keep_days": "3"}).status_code in (200, 303)
    saved = json.loads(db.kv_get(conn, backup.KV_KEY, ""))
    assert saved == {"server": "nas", "export": "/mnt/x", "directory": "dms/nightly", "uid": 990, "gid": 990, "keep_days": 3}
    assert "folder" not in saved
    answer = client.post("/settings/backups", data={"directory": "../out", "keep_days": "3"})
    assert answer.status_code == 400
    test = client.post("/settings/backups/test", data={"directory": "dms", "keep_days": "3"})
    assert "is writable" in test.text


def test_old_backups_go_and_one_can_be_fetched_back(env, client, conn, folder):
    old = folder / "dms" / "dms-2020-01-01_00-00-00+0000"
    old.mkdir(parents=True)
    (old / "dms.db").write_text("old")
    backup.run(env)
    names = [p.name for p in (folder / "dms").iterdir()]
    assert old.name not in names and len(names) == 1
    listed = backup.list_nfs(backup.load(conn))
    assert [b["name"] for b in listed] == names
    # A link planted in the backup is not followed.
    (folder / "dms" / names[0] / "passwd").symlink_to("/etc/passwd")
    got = backup.fetch_nfs(backup.load(conn), names[0], env)
    assert got.name == "dms.db" and sorted(p.name for p in got.parent.iterdir()) == ["dms.db"]
    assert client.get(f"/settings/backups/fetch/{names[0]}").status_code == 200
    assert "in the backup folder" in client.get("/settings/backups/list").text
