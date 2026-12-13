"""Settings → Ingest share: documents taken in from an NFS export (against tests/fake_nfs.py)."""

from __future__ import annotations

import os

import pytest

from dms import share, worker

FORM = {"enabled": "on", "server": "127.0.0.1", "export": "/mnt/tank/scans", "directory": "",
        "uid": str(os.getuid()), "gid": str(os.getgid()), "interval": "1"}
T0 = 1_000_000.0


@pytest.fixture
def scans(nfs_root, conn):
    export = nfs_root / "mnt" / "tank" / "scans"
    export.mkdir(parents=True)
    share.save(conn, share.from_form(**FORM)[0])
    return export


def check(conn, env, at):
    return share.poll(conn, env, now=at)


def documents(conn):
    return conn.execute("SELECT original_name, source, local_only FROM documents ORDER BY id").fetchall()


def test_a_new_file_is_taken_once_it_stops_changing_and_deleted(env, conn, scans):
    (scans / "invoice.pdf").write_bytes(b"%PDF-1.4 one")
    first = check(conn, env, T0)
    assert first["taken"] == 0 and first["waiting"] == 1, "seen once: not taken yet"
    assert (scans / "invoice.pdf").exists()
    second = check(conn, env, T0 + 60)
    assert second["taken"] == 1 and second["ok"]
    assert not (scans / "invoice.pdf").exists(), "deleted from the share once stored"
    (row,) = documents(conn)
    assert row["original_name"] == "invoice.pdf" and row["source"] == "share"
    stored = list(env.originals_dir.rglob("invoice*.pdf"))
    assert len(stored) == 1 and stored[0].read_bytes() == b"%PDF-1.4 one"
    assert not list(env.work_dir.glob("share-*")), "no copy left on the container's disk"
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'process'").fetchone()[0] == 1


def test_a_growing_file_waits(env, conn, scans):
    path = scans / "scan.pdf"
    path.write_bytes(b"%PDF-1.4 part")
    check(conn, env, T0)
    path.write_bytes(b"%PDF-1.4 part and more")
    report = check(conn, env, T0 + 60)
    assert report["taken"] == 0 and report["waiting"] == 1 and path.exists()
    assert check(conn, env, T0 + 120)["taken"] == 1


def test_other_types_hidden_and_temporary_files_are_left_alone(env, conn, scans):
    for name in ("notes.txt", ".hidden.pdf", "scan.pdf.part", "upload.tmp", "draft.pdf~"):
        (scans / name).write_bytes(b"x")
    check(conn, env, T0)
    report = check(conn, env, T0 + 60)
    assert report["taken"] == 0
    for name in ("notes.txt", ".hidden.pdf", "scan.pdf.part", "upload.tmp", "draft.pdf~"):
        assert (scans / name).exists()
    states = {r["path"]: r["state"] for r in share.seen(conn)}
    assert states == {"notes.txt": "ignored"}, "only the wrong type is listed on Status"


def test_dated_folders_are_searched_and_local_only_is_kept(env, conn, scans):
    (scans / "2026" / "12-13").mkdir(parents=True)
    (scans / "2026" / "12-13" / "a.jpg").write_bytes(b"\xff\xd8 jpeg a")
    (scans / "local_only").mkdir()
    (scans / "local_only" / "b.png").write_bytes(b"\x89PNG b")
    check(conn, env, T0)
    assert check(conn, env, T0 + 60)["taken"] == 2
    rows = {r["original_name"]: r["local_only"] for r in documents(conn)}
    assert rows == {"a.jpg": 0, "b.png": 1}
    assert (scans / "2026" / "12-13").is_dir(), "the devices' folders are left in place"


def test_a_duplicate_is_deleted_from_the_share(env, conn, scans):
    (scans / "one.pdf").write_bytes(b"%PDF same")
    check(conn, env, T0)
    check(conn, env, T0 + 60)
    (scans / "again.pdf").write_bytes(b"%PDF same")
    check(conn, env, T0 + 120)
    assert check(conn, env, T0 + 180)["taken"] == 1
    assert not (scans / "again.pdf").exists()
    assert len(documents(conn)) == 1


def test_a_failing_file_is_kept_reported_and_then_moved_to_failed(env, conn, scans, client, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk trouble")

    monkeypatch.setattr(share, "ingest_file", broken)
    (scans / "bad.pdf").write_bytes(b"%PDF bad")
    check(conn, env, T0)
    report = check(conn, env, T0 + 60)
    assert report["failed"] == 1 and (scans / "bad.pdf").exists(), "kept on the share after a failure"
    (row,) = share.seen(conn)
    assert row["state"] == "error" and "disk trouble" in row["note"] and row["attempts"] == 1
    status = client.get("/status").text
    assert "bad.pdf" in status and "disk trouble" in status
    check(conn, env, T0 + 120)
    check(conn, env, T0 + 180)
    assert not (scans / "bad.pdf").exists()
    assert (scans / "failed" / "bad.pdf").read_bytes() == b"%PDF bad"
    assert "disk trouble" in (scans / "failed" / "bad.pdf.error.txt").read_text()
    # failed/ itself is never taken from.
    monkeypatch.undo()
    check(conn, env, T0 + 240)
    assert check(conn, env, T0 + 300)["taken"] == 0 and not documents(conn)


def test_the_interval_is_respected(env, conn, scans):
    share.save(conn, share.from_form(**{**FORM, "interval": "5"})[0])
    assert check(conn, env, T0) is not None
    assert check(conn, env, T0 + 60) is None, "not again within five minutes"
    assert check(conn, env, T0 + 299) is None
    assert check(conn, env, T0 + 300) is not None


def test_switched_off_it_is_not_looked_at(env, conn, scans):
    share.save(conn, share.from_form(**{**FORM, "enabled": ""})[0])
    (scans / "a.pdf").write_bytes(b"%PDF a")
    assert check(conn, env, T0) is None and check(conn, env, T0 + 600) is None


def test_an_unreachable_share_is_reported(env, conn, scans, monkeypatch):
    monkeypatch.setenv("NFS_CLIENT_PORT", "9")
    report = check(conn, env, T0)
    assert report["ok"] is False and "Can't reach the ingest share" in report["message"]
    assert share.last(conn)["ok"] is False


def test_the_worker_checks_the_share(env, conn, scans, consume):
    (scans / "w.pdf").write_bytes(b"%PDF w")
    worker.run_once(conn, env)
    conn.execute("UPDATE kv SET value = '0' WHERE key = ?", (share.CHECKED_KEY,))
    summary = worker.run_once(conn, env)
    assert summary["share"]["taken"] == 1


def test_the_settings_form(env, client, conn, scans):
    page = client.get("/settings").text
    assert "Ingest share" in page and 'name="interval"' in page
    bad = client.post("/settings/share", data={**FORM, "interval": "0", "export": "scans"})
    assert bad.status_code == 400 and "Nothing was saved" in bad.text
    off = client.post("/settings/share", data={**FORM, "enabled": "", "interval": "7"}, follow_redirects=False)
    assert off.status_code == 303 and share.load(conn)["enabled"] is False and share.load(conn)["interval"] == 7
    on = client.post("/settings/share", data=FORM, follow_redirects=False)
    assert on.status_code == 303 and share.load(conn)["enabled"] is True
    (scans / "waiting.pdf").write_bytes(b"%PDF w")
    test = client.post("/settings/share/test", data=FORM)
    assert "1 document is waiting" in test.text and "can write and delete" in test.text
    assert not (scans / ".dms-ingest-test").exists()
    missing = client.post("/settings/share/test", data={**FORM, "directory": "nope"})
    assert "has no folder" in missing.text
