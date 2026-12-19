"""Where the database backup goes: the backup folder, or else the NFS export.

The backup folder is a folder on the NAS that the Proxmox host mounts and
passes into the container at /backup (``sh pve-template.sh backup <ctid>
<folder>``; docs/backup-folder.md). While it is mounted it is where backups
go, and the NFS export below is not used. Otherwise DMS writes to the NFS
export chosen on Settings → Backups itself (NFSv4.2 over TCP, nothing is
mounted): the older way, kept until every server has moved.

Either way: one folder per backup, ``dms-YYYY-MM-DD_HH-MM-SS+ZZZZ/dms.db``,
removed after ``keep_days``. It is the only place a backup goes: until an export is set,
``run`` refuses, and so does the updater (it installs nothing without a backup).

What is backed up is the database alone: the originals and their sidecar
files already live on the NAS under /data. The choice is kept in the database
(``kv``), so it is made on the web page, never in the env file. NFS has no
password, so only the signed-in admin may change it (DMS has one login, and
API tokens cannot reach Settings).

Before 0.9 a backup could also go to /data/backups. An install that used
that is "not set up" here until an export is saved.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from . import backup_folder as bf
from . import db
from . import nfs_client as nfs
from .config import Settings

KV_KEY = "backup_target"
PREFIX = "dms"
FILE_IN_FOLDER = "dms.db"
LAST_KEY = "backup_last"
DEFAULTS = {"server": "", "export": "", "directory": "dms", "uid": 990, "gid": 990, "keep_days": 30}
NOT_SET = ("no backup place is set: pass a backup folder on the NAS in from the Proxmox host "
           "(sh pve-template.sh backup <ctid> <folder>), or set up an NFS export under Settings → Backups")


class BackupError(Exception):
    """A backup that did not happen; the message is for a person."""


def load(conn: sqlite3.Connection) -> dict:
    """The saved export, with defaults for anything missing (an empty server: not set up)."""
    try:
        saved = json.loads(db.kv_get(conn, KV_KEY, "") or "{}")
    except ValueError:
        saved = {}
    if saved.get("mode", "nfs") != "nfs":
        cfg = dict(DEFAULTS)  # the /data/backups folder of 0.8 and earlier: no longer a choice
    else:
        cfg = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}
    root = bf.mounted()
    if root is not None:
        cfg["folder"] = str(root)  # found, never saved
    return cfg


def configured(cfg: dict) -> bool:
    return bool(cfg.get("folder") or (cfg.get("server") and cfg.get("export")))


def _folder(cfg: dict) -> Path | None:
    return Path(cfg["folder"]) if cfg.get("folder") else None


def _keep_days(cfg: dict) -> int:
    k = cfg.get("keep_days")
    return k if isinstance(k, int) and 1 <= k <= 3650 else DEFAULTS["keep_days"]


def _number(value: object) -> object:
    """A form field as an int when it is one; anything else is passed on for check_target to refuse."""
    text = str(value).strip()
    return int(text) if text.isdigit() else text


def from_form(server: str = "", export: str = "", directory: str = "", uid: object = 990,
              gid: object = 990, keep_days: object = 30) -> tuple[dict, dict[str, str]]:
    """Tidies and checks the Settings form. Returns (choice, {field: problem})."""
    target, errors = nfs.check_target(server, export, directory, _number(uid), _number(gid), _number(keep_days))
    cfg = {"server": target.server, "export": target.export, "directory": target.directory,
           "uid": target.uid, "gid": target.gid, "keep_days": target.keep_days}
    if errors:
        # Show what was typed, not the defaults check_target fell back to.
        cfg.update({k: str(v) for k, v in (("server", server), ("export", export), ("uid", uid), ("gid", gid),
                                           ("keep_days", keep_days)) if k in errors})
    return cfg, errors


def from_folder_form(cur: dict, directory: str = "", keep_days: object = 30) -> tuple[dict, dict[str, str]]:
    """The Settings form while the backup folder is mounted: only the folder inside it and the days kept.

    The saved NFS export is kept as it is, for when the backup folder goes away.
    """
    _, errors = nfs.check_target("nas", "/export", directory, 990, 990, _number(keep_days))
    errors = {k: v for k, v in errors.items() if k in ("directory", "keep_days")}
    t, _ = nfs.check_target("nas", "/export", directory, 990, 990, _number(keep_days))
    cfg = {**cur, "directory": t.directory, "keep_days": t.keep_days}
    if errors:
        cfg.update({k: str(v) for k, v in (("directory", directory), ("keep_days", keep_days)) if k in errors})
    return cfg, errors


def save(conn: sqlite3.Connection, cfg: dict) -> None:
    db.kv_set(conn, KV_KEY, json.dumps({k: cfg[k] for k in DEFAULTS}))
    conn.commit()


def target(cfg: dict) -> nfs.Target:
    if not configured(cfg):
        raise BackupError(NOT_SET)
    t, errors = nfs.check_target(cfg["server"], cfg["export"], cfg["directory"], cfg["uid"], cfg["gid"],
                                 cfg["keep_days"])
    if errors:
        raise BackupError("The NFS export on Settings → Backups is incomplete: "
                          + "; ".join(f"{k} {v}" for k, v in errors.items()))
    return t


def where(cfg: dict) -> str:
    """The destination, for messages and the page."""
    root = _folder(cfg)
    if root is not None:
        return str(root / cfg["directory"]) if cfg.get("directory") else str(root)
    return nfs.label(target(cfg)) if configured(cfg) else "nowhere yet"


def test_folder(cfg: dict) -> tuple[bool, str]:
    """Checks the backup folder can be written (Settings → Backups → Test)."""
    ok, message, _ = bf.test(_folder(cfg), cfg.get("directory", ""), uid=os.getuid(), app="DMS")
    return ok, message


def last(conn: sqlite3.Connection) -> dict | None:
    """The last backup's outcome: {"at", "ok", "message"}, or None before the first."""
    try:
        return json.loads(db.kv_get(conn, LAST_KEY, "") or "null")
    except ValueError:
        return None


def _record(settings: Settings, ok: bool, message: str) -> None:
    conn = db.connect(settings.db_path)
    try:
        db.kv_set(conn, LAST_KEY, json.dumps({"at": time.time(), "ok": ok, "message": message}))
        conn.commit()
    finally:
        conn.close()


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


def run(settings: Settings) -> str:
    """Backs the database up to the NFS export. Returns a sentence; raises BackupError."""
    conn = db.connect(settings.db_path)
    try:
        cfg = load(conn)
    finally:
        conn.close()
    try:
        message = _run(settings, cfg)
    except BackupError as exc:
        _record(settings, False, str(exc))
        raise
    _record(settings, True, message)
    return message


def _run(settings: Settings, cfg: dict) -> str:
    root = _folder(cfg)
    if root is not None:
        local = _snapshot(settings, f"{PREFIX}-folder-copy.db")
        try:
            return bf.save_backup(root, cfg.get("directory", ""), nfs.backup_folder_name(PREFIX), [(str(local), FILE_IN_FOLDER)],
                                  _keep_days(cfg), prefixes=[PREFIX], uid=os.getuid(), app="DMS")
        except bf.FolderError as exc:
            raise BackupError(f"the backup to the backup folder failed: {exc}") from exc
        finally:
            local.unlink(missing_ok=True)
    t = target(cfg)
    local = _snapshot(settings, f"{PREFIX}-nfs-upload.db")
    try:
        return nfs.save_backup(t, nfs.backup_folder_name(PREFIX), [(str(local), FILE_IN_FOLDER)], prefixes=[PREFIX], app="DMS")
    except nfs.NfsError as exc:
        raise BackupError(f"the backup to {nfs.label(t)} failed: {exc}") from exc
    finally:
        local.unlink(missing_ok=True)


def list_nfs(cfg: dict) -> list[dict]:
    """The newest backups in the backup folder or on the export. Raises BackupError when it can't be reached."""
    root = _folder(cfg)
    if root is not None:
        try:
            return bf.list_backups(root, cfg.get("directory", ""), prefixes=[PREFIX], limit=20)
        except (OSError, bf.FolderError) as exc:
            raise BackupError(f"Can't list {where(cfg)}: {exc}") from exc
    t = target(cfg)
    try:
        return nfs.list_backups(t, prefixes=[PREFIX], limit=20)
    except nfs.NfsError as exc:
        raise BackupError(f"Can't list {nfs.label(t)}: {exc}") from exc


def fetch_nfs(cfg: dict, name: str, settings: Settings) -> Path:
    """Copies one backup from the backup folder or the export to the container's disk; returns its database file."""
    if nfs.folder_time(name, [PREFIX]) is None:
        raise BackupError(f"{name} is not one of DMS's backups")
    dest = settings.work_dir / "restore" / name
    root = _folder(cfg)
    if root is not None:
        try:
            bf.fetch_backup(root, cfg.get("directory", ""), name, str(dest), prefixes=[PREFIX])
        except (OSError, bf.FolderError) as exc:
            raise BackupError(f"Can't fetch {name} from {where(cfg)}: {exc}") from exc
        found = dest / FILE_IN_FOLDER
        if not found.is_file():
            raise BackupError(f"{name} in {where(cfg)} has no {FILE_IN_FOLDER}")
        return found
    t = target(cfg)
    try:
        nfs.fetch_backup(t, name, str(dest), prefixes=[PREFIX])
    except nfs.NfsError as exc:
        raise BackupError(f"Can't fetch {name} from {nfs.label(t)}: {exc}") from exc
    found = dest / FILE_IN_FOLDER
    if not found.is_file():
        raise BackupError(f"{name} on {nfs.label(t)} has no {FILE_IN_FOLDER}")
    return found
