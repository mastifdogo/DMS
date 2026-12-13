"""Where the database backup goes, chosen on Settings → Backups.

Two places, as Ledger offers them:

- ``folder``: the NAS folder the Proxmox host mounts at /data (the default,
  and the only choice before 0.8): ``/data/backups/dms-YYYYmmdd-HHMMSS.db``,
  the newest 14 kept.
- ``nfs``: an NFS export DMS writes to itself (NFSv4.2 over TCP, nothing is
  mounted), one folder per backup, ``dms-YYYY-MM-DD_HH-MM-SS+ZZZZ/dms.db``,
  removed after ``keep_days``.

What is backed up is the database alone, in both: the originals and their
sidecar files already live on the NAS under /data. The choice is kept in the
database (``kv``), so it is made on the web page, never in the env file.
NFS has no password, so only the signed-in admin may change it (DMS has one
login, and API tokens cannot reach Settings).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from . import db, storage
from . import nfs_client as nfs
from .config import Settings

KV_KEY = "backup_target"
PREFIX = "dms"
FILE_IN_FOLDER = "dms.db"
DEFAULTS = {"mode": "folder", "server": "", "export": "", "directory": "dms", "uid": 990, "gid": 990, "keep_days": 30}


class BackupError(Exception):
    """A backup that did not happen; the message is for a person."""


def load(conn: sqlite3.Connection) -> dict:
    """The saved choice, with defaults for anything missing."""
    try:
        saved = json.loads(db.kv_get(conn, KV_KEY, "") or "{}")
    except ValueError:
        saved = {}
    cfg = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}
    if cfg["mode"] not in ("folder", "nfs"):
        cfg["mode"] = "folder"
    return cfg


def _number(value: object) -> object:
    """A form field as an int when it is one; anything else is passed on for check_target to refuse."""
    text = str(value).strip()
    return int(text) if text.isdigit() else text


def from_form(mode: str, server: str = "", export: str = "", directory: str = "", uid: object = 990,
              gid: object = 990, keep_days: object = 30) -> tuple[dict, dict[str, str]]:
    """Tidies and checks the Settings form. Returns (choice, {field: problem})."""
    if mode != "nfs":
        return {**DEFAULTS, "mode": "folder"}, {}
    target, errors = nfs.check_target(server, export, directory, _number(uid), _number(gid), _number(keep_days))
    cfg = {"mode": "nfs", "server": target.server, "export": target.export, "directory": target.directory,
           "uid": target.uid, "gid": target.gid, "keep_days": target.keep_days}
    if errors:
        # Show what was typed, not the defaults check_target fell back to.
        cfg.update({k: str(v) for k, v in (("uid", uid), ("gid", gid), ("keep_days", keep_days)) if k in errors})
    return cfg, errors


def save(conn: sqlite3.Connection, cfg: dict) -> None:
    db.kv_set(conn, KV_KEY, json.dumps({k: cfg[k] for k in DEFAULTS}))
    conn.commit()


def target(cfg: dict) -> nfs.Target:
    t, errors = nfs.check_target(cfg["server"], cfg["export"], cfg["directory"], cfg["uid"], cfg["gid"],
                                 cfg["keep_days"])
    if errors:
        raise BackupError("The NFS export on Settings → Backups is incomplete: "
                          + "; ".join(f"{k} {v}" for k, v in errors.items()))
    return t


def where(cfg: dict, settings: Settings) -> str:
    """The destination, for messages and the page."""
    return nfs.label(target(cfg)) if cfg["mode"] == "nfs" else str(settings.backups_dir)


def _snapshot(settings: Settings, name: str) -> Path:
    """An online copy of the database on the container's disk, checked. Safe while the app runs."""
    settings.work_dir.mkdir(parents=True, exist_ok=True)
    local = settings.work_dir / name
    local.unlink(missing_ok=True)
    source = db.connect(settings.db_path)
    copy = sqlite3.connect(local)
    try:
        source.backup(copy)
        check = copy.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        copy.close()
        source.close()
    if check != "ok":
        local.unlink(missing_ok=True)
        raise BackupError(f"the copy of the database failed its integrity check: {check}")
    local.chmod(0o640)
    return local


def run(settings: Settings, keep: int = 14) -> str:
    """Backs the database up to the chosen place. Returns a sentence; raises BackupError."""
    conn = db.connect(settings.db_path)
    try:
        cfg = load(conn)
    finally:
        conn.close()
    if cfg["mode"] == "nfs":
        t = target(cfg)
        local = _snapshot(settings, f"{PREFIX}-nfs-upload.db")
        try:
            return nfs.save_backup(t, nfs.backup_folder_name(PREFIX), [(str(local), FILE_IN_FOLDER)], prefixes=[PREFIX])
        except nfs.NfsError as exc:
            raise BackupError(f"the backup to {nfs.label(t)} failed: {exc}") from exc
        finally:
            local.unlink(missing_ok=True)
    status = storage.check_data(settings)
    if not status.ok:
        raise BackupError(f"NAS unavailable: {status.reason}")
    settings.backups_dir.mkdir(exist_ok=True)
    name = f"{PREFIX}-{datetime.now():%Y%m%d-%H%M%S}.db"
    local = _snapshot(settings, name)
    try:
        storage.copy_into_data(local, settings.backups_dir / name)
    finally:
        local.unlink(missing_ok=True)
    for old in sorted(settings.backups_dir.glob(f"{PREFIX}-*.db"))[:-keep]:
        old.unlink()
    return f"Saved {settings.backups_dir / name} (keeping the newest {keep})."


def list_nfs(cfg: dict) -> list[dict]:
    """The newest backups on the export. Raises BackupError when it can't be reached."""
    t = target(cfg)
    try:
        return nfs.list_backups(t, prefixes=[PREFIX], limit=20)
    except nfs.NfsError as exc:
        raise BackupError(f"Can't list {nfs.label(t)}: {exc}") from exc


def fetch_nfs(cfg: dict, name: str, settings: Settings) -> Path:
    """Copies one backup from the export to the container's disk; returns its database file."""
    t = target(cfg)
    if nfs.folder_time(name, [PREFIX]) is None:
        raise BackupError(f"{name} is not one of DMS's backups")
    dest = settings.work_dir / "restore" / name
    try:
        nfs.fetch_backup(t, name, str(dest), prefixes=[PREFIX])
    except nfs.NfsError as exc:
        raise BackupError(f"Can't fetch {name} from {nfs.label(t)}: {exc}") from exc
    found = dest / FILE_IN_FOLDER
    if not found.is_file():
        raise BackupError(f"{name} on {nfs.label(t)} has no {FILE_IN_FOLDER}")
    return found
