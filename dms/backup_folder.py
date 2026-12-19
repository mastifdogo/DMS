"""Backups to the backup folder: a folder on the NAS that the Proxmox host
mounts and passes into the container at /backup (BACKUP_DIR).

The same backups as nfs_client.save_backup and friends make on an NFS export
(one folder per backup, named with its date and time, written to
.<folder>.tmp and renamed when complete, older ones removed after keep_days),
but as ordinary files: the container needs no NFS of its own and no special
rights. Standard library only.

/backup must be a mount point: an empty /backup on the container's own disk
would be lost with the container, so it is never used
(BACKUP_DIR_MOUNT_CHECK=0 skips that check, for tests).
"""

from __future__ import annotations

import errno
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterable

from .nfs_client import SAFE_NAME, _FOLDER_NAME, folder_time

DEFAULT_DIR = "/backup"


class FolderError(Exception):
    """A backup to the folder that did not happen; the message is for a person."""


def mounted(env: os._Environ | dict | None = None) -> Path | None:
    """The backup folder, or None when there is none (missing, or not a mount point)."""
    env = os.environ if env is None else env
    p = Path(env.get("BACKUP_DIR") or DEFAULT_DIR).resolve()
    if not p.is_dir():
        return None
    if env.get("BACKUP_DIR_MOUNT_CHECK") == "0" or os.path.ismount(p):
        return p
    return None


def place(root: Path, directory: str) -> Path:
    """<root>/<directory>, checked to stay inside the backup folder."""
    d = (root / directory).resolve() if directory else root
    if d != root and root not in d.parents:
        raise FolderError(f"{directory} is outside the backup folder")
    return d


def _hint(exc: OSError, uid: int, app: str) -> str:
    host = uid + 100000
    if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return (f" On the Proxmox host, make the folder writable by {app}'s user (uid {uid} in the container, "
                f"{host} on the host): chown -R {host}:{host} <the folder>, or map all users to it on the NAS; "
                "and check the mount point isn't read-only (pct config <ctid>).")
    if exc.errno == errno.ENOSPC:
        return " The NAS is full."
    if exc.errno in (errno.EIO, errno.ESTALE, errno.ETIMEDOUT):
        return " The NAS may be off or unreachable from the Proxmox host."
    return ""


def _fail(exc: OSError, what: str, uid: int, app: str) -> FolderError:
    return FolderError(f"{what}: {exc.strerror or exc}{_hint(exc, uid, app)}")


def test(root: Path, directory: str, uid: int = os.getuid(), app: str = "The app") -> tuple[bool, str, int | None]:
    """Checks the folder can be written; (ok, sentence, free bytes)."""
    try:
        d = place(root, directory)
        d.mkdir(parents=True, exist_ok=True, mode=0o750)
        probe = d / f".write-test-{os.getpid()}"
        probe.write_text("ok")
        probe.unlink()
        st = os.statvfs(d)
        free = st.f_bavail * st.f_frsize
        return True, f"{d} is writable; {free / 1024 ** 3:.1f} GiB free.", free
    except FolderError as exc:
        return False, str(exc), None
    except OSError as exc:
        return False, str(_fail(exc, f"Can't write to {root / directory}", uid, app)), None


def save_backup(root: Path, directory: str, folder: str, items: list[tuple[str, str]], keep_days: int,
                prefixes: Iterable[str] | None = None, now: float | None = None,
                uid: int = os.getuid(), app: str = "The app") -> str:
    """Puts a backup folder in <root>/<directory> and removes those older than keep_days."""
    if not _FOLDER_NAME.match(folder):
        raise FolderError(f"{folder} is not a usable folder name")
    for _, rel in items:
        if not rel or not all(SAFE_NAME.match(p) for p in rel.split("/")):
            raise FolderError(f"{rel} is not a usable file name")
    prefixes = list(prefixes) if prefixes is not None else None
    now = time.time() if now is None else now
    d = place(root, directory)
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o750)
        tmp = d / f".{folder}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(mode=0o750)
        for src, rel in items:
            target = tmp / rel
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
            shutil.copyfile(src, target)
            os.chmod(target, 0o640)
        # A backup started in the same second (by hand, twice) replaces the first.
        shutil.rmtree(d / folder, ignore_errors=True)
        os.rename(tmp, d / folder)
        removed = 0
        for e in os.scandir(d):
            if e.name == folder or not e.is_dir(follow_symlinks=False):
                continue
            at = folder_time(e.name, prefixes)
            if at is not None and now - at > keep_days * 86400:
                shutil.rmtree(e.path, ignore_errors=True)
                removed += 1
    except OSError as exc:
        raise _fail(exc, f"Can't write the backup to {d}", uid, app) from None
    gone = f"; removed {removed} older than {keep_days} days" if removed else ""
    return f"Saved {folder} to {d}{gone}."


def _tree_size(p: str, depth: int = 0) -> int:
    size = 0
    for e in os.scandir(p):
        if e.is_dir(follow_symlinks=False):
            size += _tree_size(e.path, depth + 1) if depth < 5 else 0
        elif e.is_file(follow_symlinks=False):
            size += e.stat(follow_symlinks=False).st_size
    return size


def list_backups(root: Path, directory: str, prefixes: Iterable[str] | None = None, limit: int = 10) -> list[dict]:
    """The newest backup folders: [{name, size_bytes, modified_at}], newest first."""
    prefixes = list(prefixes) if prefixes is not None else None
    d = place(root, directory)
    if not d.is_dir():
        return []
    found = []
    for e in os.scandir(d):
        if e.is_dir(follow_symlinks=False):
            at = folder_time(e.name, prefixes)
            if at is not None:
                found.append((at, e))
    found.sort(key=lambda x: x[0], reverse=True)
    return [{
        "name": e.name,
        "size_bytes": _tree_size(e.path),
        "modified_at": datetime.fromtimestamp(e.stat(follow_symlinks=False).st_mtime, UTC).isoformat().replace("+00:00", "Z"),
    } for _, e in found[:limit]]


def fetch_backup(root: Path, directory: str, name: str, dest: str, prefixes: Iterable[str] | None = None) -> None:
    """Copies a backup folder into dest (emptied first; regular files only, links skipped)."""
    if folder_time(name, prefixes) is None:
        raise FolderError(f"{name} is not a backup folder")
    top = place(root, directory) / name
    if top.is_symlink() or not top.is_dir():
        raise FolderError(f"{name} is no longer in {place(root, directory)}")
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, mode=0o700, exist_ok=True)

    def walk(src: str, local: str, depth: int) -> None:
        os.makedirs(local, mode=0o700, exist_ok=True)
        for e in os.scandir(src):
            if not SAFE_NAME.match(e.name):
                continue
            if e.is_dir(follow_symlinks=False):
                if depth < 10:
                    walk(e.path, os.path.join(local, e.name), depth + 1)
            elif e.is_file(follow_symlinks=False):
                shutil.copyfile(e.path, os.path.join(local, e.name))

    walk(str(top), dest, 0)
