"""The ingest share: an NFS export that scanners and phones drop documents into.

Set on Settings → Ingest share, apart from the backup export (it may be the
same NAS). DMS connects itself (NFSv4.2 over TCP, nothing is mounted), and the
worker checks it every few minutes, as often as the admin chose:

- Every folder is searched, so the dated folders devices make are found.
  Names starting with a dot, temporary files (``.part``, ``.tmp``,
  ``.crdownload``, ``~``) and the ``failed/`` folder are left alone, and so
  are files of a type the upload page does not take (shown on Status).
- A file is taken only when its size and time are what they were at the
  previous check, so one still being written is left for the next.
- It goes through the same step as an upload (``ingest.ingest_file``), so
  duplicates, OCR and names are the same. It is deleted from the share only
  once DMS has stored it under /data; a duplicate of a document DMS already
  has is deleted too.
- A file that fails is left and tried again at the next check. After
  ``MAX_ATTEMPTS`` failures it is moved to ``failed/`` on the share, with a
  ``.error.txt`` beside it saying why, so it is not tried for ever and the
  person who scanned it can see it.
- A folder named ``local_only`` anywhere in the path keeps its documents away
  from Claude, as in the consume folder.

NFS has no password, so only the signed-in admin may change these settings.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from . import db, storage
from . import nfs_client as nfs
from .config import Settings, get_settings
from .ingest import LOCAL_ONLY, MEDIA_TYPES, ingest_file, safe_name

log = logging.getLogger("dms.share")

KV_KEY = "ingest_share"
LAST_KEY = "ingest_share_last"
CHECKED_KEY = "ingest_share_checked"
FAILED_DIR = "failed"
MAX_ATTEMPTS = 3
MAX_DEPTH = 8
TEMP_SUFFIXES = (".part", ".tmp", ".crdownload", "~")
DEFAULTS = {"enabled": False, "server": "", "export": "", "directory": "", "uid": 990, "gid": 990, "interval": 1}


class ShareError(Exception):
    """A problem with the share as a whole; the message is for a person."""


def load(conn: sqlite3.Connection) -> dict:
    try:
        saved = json.loads(db.kv_get(conn, KV_KEY, "") or "{}")
    except ValueError:
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def _number(value: object) -> object:
    text = str(value).strip()
    return int(text) if text.isdigit() else text


def from_form(enabled: object = "", server: str = "", export: str = "", directory: str = "",
              uid: object = 990, gid: object = 990, interval: object = 1) -> tuple[dict, dict[str, str]]:
    """Tidies and checks the Settings form. Returns (settings, {field: problem}).

    The fields are checked when the share is on; switched off, what was typed is kept as it is."""
    on = str(enabled).lower() in ("on", "1", "true", "yes")
    target, errors = nfs.check_target(server, export, directory, _number(uid), _number(gid))
    minutes = _number(interval)
    if not isinstance(minutes, int) or not 1 <= minutes <= 60:
        errors["interval"] = "must be a whole number of minutes from 1 to 60"
    cfg = {"enabled": on, "server": target.server, "export": target.export, "directory": target.directory,
           "uid": target.uid, "gid": target.gid, "interval": minutes if "interval" not in errors else 1}
    if errors:
        cfg.update({k: str(v) for k, v in (("server", server), ("export", export), ("directory", directory),
                                           ("uid", uid), ("gid", gid), ("interval", interval)) if k in errors})
    if not on:
        return cfg, {}
    return cfg, errors


def save(conn: sqlite3.Connection, cfg: dict) -> None:
    db.kv_set(conn, KV_KEY, json.dumps({k: cfg[k] for k in DEFAULTS}))
    conn.commit()


def target(cfg: dict) -> nfs.Target:
    t, errors = nfs.check_target(cfg["server"], cfg["export"], cfg["directory"], cfg["uid"], cfg["gid"])
    if errors:
        raise ShareError("The ingest share on Settings is incomplete: "
                         + "; ".join(f"{k} {v}" for k, v in errors.items()))
    return t


def label(cfg: dict) -> str:
    try:
        return nfs.label(target(cfg))
    except ShareError:
        return "not set up"


def last(conn: sqlite3.Connection) -> dict | None:
    """The last check: {"at", "ok", "message", "taken", "waiting", "failed"}, or None before the first."""
    try:
        return json.loads(db.kv_get(conn, LAST_KEY, "") or "null")
    except ValueError:
        return None


def seen(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM share_seen ORDER BY path LIMIT ?", (limit,)).fetchall()


# --- finding files ---------------------------------------------------------------

def _skipped(name: str) -> bool:
    return name.startswith((".", "~$")) or name.endswith(TEMP_SUFFIXES)


def _files(c: nfs.NfsClient, fh: bytes, prefix: str = "", depth: int = 0):
    """(folder handle, relative path, Entry) for every file under fh, dated folders included."""
    for e in sorted(c.readdir(fh), key=lambda e: e.name):
        if _skipped(e.name) or e.name in (".", ".."):
            continue
        rel = f"{prefix}{e.name}"
        if e.is_dir:
            if depth == 0 and e.name == FAILED_DIR:
                continue
            if depth < MAX_DEPTH:
                yield from _files(c, e.fh, rel + "/", depth + 1)
        elif e.is_file:
            yield fh, rel, e


def _supported(name: str) -> bool:
    return Path(name).suffix.lower() in MEDIA_TYPES


def test(cfg: dict) -> tuple[bool, str]:
    """Settings' "Test": counts the files waiting and checks DMS may write and delete there."""
    try:
        t = target(cfg)
        with nfs.connect(t.server, t.export, t.uid, t.gid) as c:
            fh = c.walk(t.directory)
            if fh is None:
                return False, f"{nfs.label(t)} has no folder {t.directory!r}: create it on the NAS, or correct the folder."
            waiting = sum(1 for _, rel, _ in _files(c, fh) if _supported(rel))
            with tempfile.NamedTemporaryFile("wb", delete=False) as f:
                f.write(b"ok")
                probe = f.name
            try:
                c.upload(fh, ".dms-ingest-test", probe)
                c.remove(fh, ".dms-ingest-test")
            finally:
                os.unlink(probe)
    except (nfs.NfsError, ShareError) as exc:
        return False, f"Can't use {label(cfg)}: {exc}"
    files = "1 document is" if waiting == 1 else f"{waiting} documents are"
    port = ""
    if nfs.used_reserved_port() is False:
        port = (" DMS connected from an ordinary port (its service lacks CAP_NET_BIND_SERVICE), "
                "so the NAS has to allow non-root mounts.")
    return True, f"{files} waiting on {nfs.label(t)}, and DMS can write and delete there.{port}"


test.__test__ = False  # not a pytest test


# --- the check the worker makes --------------------------------------------------

def due(conn: sqlite3.Connection, cfg: dict, now: float) -> bool:
    if not cfg["enabled"]:
        return False
    checked = float(db.kv_get(conn, CHECKED_KEY, "0") or 0)
    return now - checked >= int(cfg["interval"]) * 60


def poll(conn: sqlite3.Connection, settings: Settings | None = None, now: float | None = None,
         force: bool = False) -> dict | None:
    """One check of the share, when it is on and due. Returns what happened, or None when not run.

    Raises storage.StorageUnavailable when /data is away (nothing is taken then)."""
    settings = settings or get_settings()
    now = time.time() if now is None else now
    cfg = load(conn)
    if not cfg["enabled"] or not (force or due(conn, cfg, now)):
        return None
    db.kv_set(conn, CHECKED_KEY, str(now))
    report = {"at": now, "ok": True, "message": "", "taken": 0, "waiting": 0, "failed": 0}
    try:
        storage.require_data(settings)
        t = target(cfg)
        with nfs.connect(t.server, t.export, t.uid, t.gid) as c:
            fh = c.walk(t.directory)
            if fh is None:
                raise ShareError(f"{nfs.label(t)} has no folder {t.directory!r}")
            _check(conn, c, fh, report, settings)
    except storage.StorageUnavailable as exc:
        report.update(ok=False, message=f"NAS unavailable ({exc}): nothing was taken from the share")
    except (nfs.NfsError, ShareError) as exc:
        report.update(ok=False, message=f"Can't reach the ingest share {label(cfg)}: {exc}")
    if report["ok"]:
        parts = [f"{report['taken']} taken"]
        if report["waiting"]:
            parts.append(f"{report['waiting']} waiting until they stop changing")
        if report["failed"]:
            parts.append(f"{report['failed']} failed (see below)")
        report["message"] = ", ".join(parts) + "."
    else:
        log.warning("%s", report["message"])
    db.kv_set(conn, LAST_KEY, json.dumps(report))
    return report


def _check(conn: sqlite3.Connection, c: nfs.NfsClient, root: bytes, report: dict, settings: Settings) -> None:
    present: set[str] = set()
    for dir_fh, rel, e in list(_files(c, root)):
        present.add(rel)
        row = conn.execute("SELECT * FROM share_seen WHERE path = ?", (rel,)).fetchone()
        if not _supported(rel):
            _remember(conn, rel, e, "ignored", "not a type DMS takes (PDF, JPEG, PNG, TIFF, HEIC)")
            continue
        unchanged = row is not None and row["size_bytes"] == e.size and row["mtime"] == e.mtime
        if not unchanged or e.size == 0:
            if not unchanged:
                _remember(conn, rel, e, "waiting", None, attempts=row["attempts"] if row else 0)
            report["waiting"] += 1
            continue
        try:
            _take(conn, c, dir_fh, rel, e, settings)
        except storage.StorageUnavailable:
            raise
        except Exception as exc:  # one bad file must not stop the check
            log.warning("could not take %s from the ingest share: %s", rel, exc)
            attempts = (row["attempts"] or 0) + 1
            report["failed"] += 1
            if attempts >= MAX_ATTEMPTS:
                _move_to_failed(c, root, dir_fh, rel, e, f"{exc}")
                conn.execute("DELETE FROM share_seen WHERE path = ?", (rel,))
                _remember(conn, f"{FAILED_DIR}/{rel}", e, "failed",
                          f"moved to {FAILED_DIR}/ after {attempts} tries: {exc}", attempts=attempts)
                present.add(f"{FAILED_DIR}/{rel}")
            else:
                _remember(conn, rel, e, "error", f"try {attempts} of {MAX_ATTEMPTS}: {exc}", attempts=attempts)
            continue
        conn.execute("DELETE FROM share_seen WHERE path = ?", (rel,))
        report["taken"] += 1
    # Forget files that are gone, except the note of one moved to failed/ (kept a day).
    for row in conn.execute("SELECT path, state, seen_at FROM share_seen").fetchall():
        old_failure = row["state"] == "failed" and time.time() - row["seen_at"] > 86400
        if row["path"] not in present and (row["state"] != "failed" or old_failure):
            conn.execute("DELETE FROM share_seen WHERE path = ?", (row["path"],))


def _take(conn: sqlite3.Connection, c: nfs.NfsClient, dir_fh: bytes, rel: str, e: nfs.Entry,
          settings: Settings) -> None:
    """Copies one file in, stores it as an upload would, then deletes it from the share."""
    settings.work_dir.mkdir(parents=True, exist_ok=True)
    fd, local = tempfile.mkstemp(dir=settings.work_dir, prefix="share-", suffix=Path(rel).suffix.lower())
    os.close(fd)
    try:
        c.download(e.fh, local, e.name)
        parts = rel.split("/")
        result = ingest_file(conn, Path(local), source="share", original_name=safe_name(e.name),
                             local_only=any(p.lower() == LOCAL_ONLY for p in parts[:-1]), settings=settings)
        # ingest_file moved the copy under /data (or it was a duplicate): only now is the share's copy deleted.
        c.remove(dir_fh, e.name)
        if result.is_duplicate:
            log.info("%s on the ingest share is a duplicate of document %s; deleted from the share",
                     rel, result.duplicate_of)
        else:
            log.info("took %s from the ingest share as document %s", rel, result.document_id)
    finally:
        Path(local).unlink(missing_ok=True)


def _move_to_failed(c: nfs.NfsClient, root: bytes, dir_fh: bytes, rel: str, e: nfs.Entry, why: str) -> None:
    """Moves a file that keeps failing to failed/ on the share, with a note beside it."""
    try:
        failed = _mkdir_in(c, root, FAILED_DIR)
        name = e.name
        if c.lookup(failed, name) is not None:
            stem, suffix = os.path.splitext(name)
            name = f"{stem}-{int(time.time())}{suffix}"
        c.rename(dir_fh, e.name, failed, name)
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".txt") as f:
            f.write(f"DMS could not take {rel}: {why}\n"
                    f"Fix the file and put it back in the share, or delete it. ({time.strftime('%Y-%m-%d %H:%M')})\n")
            note = f.name
        try:
            c.upload(failed, name + ".error.txt", note)
        finally:
            os.unlink(note)
    except nfs.NfsError as exc:
        log.warning("could not move %s to %s/: %s", rel, FAILED_DIR, exc)


def _mkdir_in(c: nfs.NfsClient, parent: bytes, name: str) -> bytes:
    found = c.lookup(parent, name)
    if found is not None:
        return found.fh
    return c.mkdir(parent, name)


def _remember(conn: sqlite3.Connection, path: str, e: nfs.Entry, state: str, note: str | None,
              attempts: int = 0) -> None:
    conn.execute(
        "INSERT INTO share_seen(path, size_bytes, mtime, seen_at, state, note, attempts) VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(path) DO UPDATE SET size_bytes = excluded.size_bytes, mtime = excluded.mtime,"
        " seen_at = excluded.seen_at, state = excluded.state, note = excluded.note, attempts = excluded.attempts",
        (path, e.size, e.mtime, time.time(), state, note, attempts),
    )
