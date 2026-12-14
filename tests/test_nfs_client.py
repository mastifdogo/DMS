"""Backups to an NFS export (NFSv4.2), against the fake server in fake_nfs.py. Ported from Ledger's nfs.test.ts."""

from __future__ import annotations

import os
import random
import re
import socket
from datetime import datetime, timedelta, timezone, UTC

import pytest

from dms import nfs_client as nfs
from tests.fake_nfs import start_fake_nfs


@pytest.fixture
def make(tmp_path, monkeypatch):
    servers = []

    def setup(minor: int = 2, secure: bool = False, sub: str = "a"):
        root = tmp_path / sub
        exp = root / "server" / "mnt" / "tank" / "backups"
        work = root / "work"
        exp.mkdir(parents=True)
        work.mkdir()
        srv = start_fake_nfs(str(root / "server"), minor, secure)
        servers.append(srv)
        monkeypatch.setenv("NFS_CLIENT_PORT", str(srv.port))
        t = nfs.Target("127.0.0.1", "/mnt/tank/backups", "dms/nightly", 3000, 3001, keep_days=30)
        return exp, work, srv, t

    yield setup
    for s in servers:
        s.close()


def test_settings_are_checked():
    good = dict(server="truenas.local", export="/mnt/tank/backups/", directory="dms", uid=1000, gid=1000, keep_days=7)
    t, errors = nfs.check_target(**good)
    assert errors == {}
    assert t.export == "/mnt/tank/backups"
    assert nfs.label(t) == "truenas.local:/mnt/tank/backups/dms"
    for bad in ({"export": "tank/backups"}, {"server": "bad host!"}, {"directory": "../up"}, {"uid": -1},
                {"gid": 1.5}, {"keep_days": 0}):
        _, errors = nfs.check_target(**{**good, **bad})
        assert errors, bad
    t, errors = nfs.check_target("nas", "/", "")
    assert errors == {} and nfs.label(t) == "nas:/"


def test_folder_names():
    at = datetime(2026, 11, 11, 20, 30, 0, tzinfo=timezone(timedelta(hours=-6)))
    name = nfs.backup_folder_name("dms", at)
    assert name == "dms-2026-11-11_20-30-00-0600"
    assert nfs.folder_time(name) == at.timestamp()
    assert nfs.folder_time(name, ["wiki"]) is None
    assert nfs.folder_time("dms-2026-13-40_00-00-00+0000") is None
    assert nfs.folder_time(".dms-2026-11-11_20-30-00-0600.tmp") is None


def test_write_list_fetch_and_remove(make):
    exp, work, srv, t = make()

    ok, message, free = nfs.test_target(t)
    assert ok, message
    assert re.search(r"127\.0\.0\.1:/mnt/tank/backups/dms/nightly is writable; [\d.]+ GiB free", message)
    assert os.listdir(exp / "dms" / "nightly") == []  # the probe is gone
    assert 3000 in srv.uids

    ok, message, _ = nfs.test_target(nfs.Target("127.0.0.1", "/mnt/nope", "x"))
    assert not ok
    assert "no export /mnt/nope on the server" in message

    # A file bigger than one WRITE (the fake allows about 4 KiB) and a folder tree, then read back.
    big = bytes((i * 7) % 251 for i in range(50_000))
    src = work / "big.bin"
    src.write_bytes(big)
    with nfs.connect("127.0.0.1", t.export, 1, 1) as c:
        d = c.mkdirp("dms/nightly")
        f = c.mkdir(d, "dms-2026-11-11_02-30-00+0000")
        c.upload(f, "dms.dump", str(src))
        sub = c.mkdir(f, "files")
        c.upload(sub, "a.pdf", str(src))
        c.upload(f, "dms.dump", str(src))  # uploading again replaces the file rather than growing it
        old = c.mkdir(d, "dms-2026-10-01_02-30-00+0000")
        c.upload(old, "dms.dump", str(src))
        for i in range(5):
            c.upload(d, f"note-{i}.txt", str(src))  # paging in READDIR
        assert len(c.readdir(d)) == 7
        c.remove_tree(d, "dms-2026-10-01_02-30-00+0000")
        c.remove_tree(d, "missing")  # nothing to do
        assert c.lookup(d, "missing") is None
        assert c.mkdir(d, "dms-2026-11-11_02-30-00+0000") == f  # an existing folder is found
        with pytest.raises(nfs.NfsError, match="exists and is not a folder"):
            c.mkdir(d, "note-0.txt")
    assert (exp / "dms/nightly/dms-2026-11-11_02-30-00+0000/dms.dump").read_bytes() == big

    lst = nfs.list_backups(t)
    assert [(b["name"], b["size_bytes"]) for b in lst] == [("dms-2026-11-11_02-30-00+0000", 2 * len(big))]
    assert lst[0]["modified_at"].endswith("Z")

    dest = work / "restore"
    nfs.fetch_backup(t, "dms-2026-11-11_02-30-00+0000", str(dest))
    assert (dest / "dms.dump").read_bytes() == big
    assert (dest / "files" / "a.pdf").read_bytes() == big
    with pytest.raises(nfs.NfsError, match="no longer on"):
        nfs.fetch_backup(t, "dms-2026-01-01_00-00-00+0000", str(dest))
    with pytest.raises(nfs.NfsError, match="not a backup folder"):
        nfs.fetch_backup(t, "../etc", str(dest))
    # Every session was ended.
    assert srv.sessions["created"] >= 5
    assert srv.sessions["destroyed"] == srv.sessions["created"]


def test_save_backup_renames_and_prunes(make):
    exp, work, srv, t = make()
    t.keep_days = 7
    big = os.urandom(20_000)
    (work / "dms.dump").write_bytes(big)
    (work / "doc.pdf").write_bytes(b"pdf")
    now = datetime(2026, 12, 13, 2, 30, tzinfo=UTC)
    nightly = exp / "dms" / "nightly"
    nightly.mkdir(parents=True)
    (nightly / "dms-2026-11-01_02-30-00+0000").mkdir()  # older than 7 days: removed
    (nightly / "dms-2026-12-10_02-30-00+0000").mkdir()  # kept
    (nightly / "wiki-2026-11-01_02-30-00+0000").mkdir()  # another app's: kept with prefixes
    (nightly / "keep-me").mkdir()  # not a backup: kept
    (nightly / ".dms-2026-12-13_02-30-00+0000.tmp").mkdir()  # a failed run's leftovers: replaced

    folder = nfs.backup_folder_name("dms", now)
    msg = nfs.save_backup(t, folder, [(str(work / "dms.dump"), "dms.dump"), (str(work / "doc.pdf"), "files/2026/doc.pdf")],
                          prefixes=["dms"], now=now.timestamp())
    assert msg == "Saved dms-2026-12-13_02-30-00+0000 to 127.0.0.1:/mnt/tank/backups/dms/nightly; removed 1 older than 7 days."
    assert sorted(os.listdir(nightly)) == ["dms-2026-12-10_02-30-00+0000", "dms-2026-12-13_02-30-00+0000",
                                           "keep-me", "wiki-2026-11-01_02-30-00+0000"]
    assert (nightly / folder / "dms.dump").read_bytes() == big
    assert (nightly / folder / "files/2026/doc.pdf").read_bytes() == b"pdf"
    # Again in the same second: replaces the first.
    nfs.save_backup(t, folder, [(str(work / "doc.pdf"), "doc.pdf")], prefixes=["dms"], now=now.timestamp())
    assert os.listdir(nightly / folder) == ["doc.pdf"]
    assert [b["name"] for b in nfs.list_backups(t, ["dms"])] == [folder, "dms-2026-12-10_02-30-00+0000"]
    with pytest.raises(nfs.NfsError, match="not a usable file name"):
        nfs.save_backup(t, folder, [(str(work / "doc.pdf"), "../x")])


def test_permission_denied_says_who_owns_the_folder(make, tmp_path):
    exp, work, srv, t = make()
    nightly = exp / "dms" / "nightly"
    nightly.mkdir(parents=True)
    os.chmod(nightly, 0o755)
    srv.read_only.add(str(nightly))
    if os.geteuid() == 0:
        os.chown(nightly, 1234, 1234)
    st = os.stat(nightly)
    ok, message, _ = nfs.test_target(t, app="DMS")
    assert not ok
    assert "permission denied" in message
    assert f"/mnt/tank/backups/dms/nightly belongs to {st.st_uid}:{st.st_gid} (mode 755)" in message
    assert "DMS writes as uid 3000, gid 3001" in message
    assert f"Mapall User and Mapall Group to {st.st_uid} and {st.st_gid}" in message
    (work / "a").write_bytes(b"a")
    with pytest.raises(nfs.NfsError, match=r"creating \.dms-.*permission denied.*Mapall"):
        nfs.save_backup(t, nfs.backup_folder_name("dms"), [(str(work / "a"), "a")], app="DMS")


def test_a_server_without_nfs_42(make):
    _, _, _, t = make(minor=1)
    ok, message, _ = nfs.test_target(t)
    assert not ok
    assert "doesn't offer NFS 4.2" in message


def test_a_server_that_isnt_there(make, monkeypatch):
    _, _, _, t = make()
    monkeypatch.setenv("NFS_CLIENT_PORT", "1")  # nothing listens on port 1
    ok, message, _ = nfs.test_target(t)
    assert not ok
    assert "refused the connection" in message
    with pytest.raises(nfs.NfsError):
        nfs.list_backups(t)


def _can_bind_reserved() -> bool:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    c = socket.socket()
    try:
        c.bind(("0.0.0.0", 1000 + random.randrange(23)))
        c.connect(srv.getsockname())
        return True
    except OSError as e:
        return e.errno == 98  # EADDRINUSE: allowed, just taken
    finally:
        c.close()
        srv.close()


def test_connects_from_a_reserved_port(make, monkeypatch):
    _, _, srv, t = make(secure=True)
    monkeypatch.setattr(nfs, "_reserved_ports", None)
    if not _can_bind_reserved():
        ok, message, _ = nfs.test_target(t)
        assert not ok
        assert re.search(r"not permitted.*CAP_NET_BIND_SERVICE", message)
        return
    ok, message, _ = nfs.test_target(t)
    assert ok, message
    assert "ordinary port" not in message
    assert srv.ports and all(665 <= p <= 1023 for p in srv.ports), srv.ports
    assert nfs.used_reserved_port() is True


def test_without_a_reserved_port(make, monkeypatch):
    _, _, srv, t = make(secure=True)
    monkeypatch.setenv("NFS_CLIENT_RESERVED_PORT", "0")
    ok, message, _ = nfs.test_target(t)
    assert not ok
    assert re.search(r"not permitted.*allow non-root mounts on the NAS", message)
    assert all(p >= 1024 for p in srv.ports)
    # A server that allows non-root mounts takes it, and the test says so.
    _, _, _, t2 = make(sub="b")
    monkeypatch.setenv("NFS_CLIENT_RESERVED_PORT", "0")
    ok, message, _ = nfs.test_target(t2, app="DMS")
    assert ok, message
    assert re.search(r"DMS connected from an ordinary port.*non-root mounts", message)
