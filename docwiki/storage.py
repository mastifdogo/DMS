"""The NAS-backed data directory.

/data is a bind mount of an NFS export mounted on the Proxmox host. It can be
missing (bind mount not configured), not writable (ownership), or hang (NAS
down on a hard mount). Everything that touches it goes through here, and
nothing is ever written to the container's disk in its place."""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings, get_settings

SUBDIRS = ("consume", "originals", "archive", "backups")


class StorageUnavailable(Exception):
    """The data directory cannot be used right now. Callers retry later."""


@dataclass
class DataStatus:
    path: str
    exists: bool = False
    mounted: bool = False
    writable: bool = False
    require_mount: bool = False
    free_bytes: int | None = None
    total_bytes: int | None = None
    error: str = ""
    checked_at: float = field(default_factory=time.time)

    @property
    def ok(self) -> bool:
        return self.exists and self.writable and (self.mounted or not self.require_mount)

    @property
    def reason(self) -> str:
        if self.ok:
            return ""
        if self.error:
            return self.error
        if not self.exists:
            return f"{self.path} does not exist"
        if self.require_mount and not self.mounted:
            return f"{self.path} is not a mount (the NAS folder is not bind-mounted into the container)"
        if not self.writable:
            return f"{self.path} is not writable by this user"
        return "unavailable"


def _probe(settings: Settings) -> DataStatus:
    path = settings.data_dir
    status = DataStatus(path=str(path), require_mount=settings.require_mount)
    try:
        status.exists = path.is_dir()
        if not status.exists:
            return status
        status.mounted = is_mount(path)
        if settings.require_mount and not status.mounted:
            # Never test-write to what would be the container's own disk.
            return status
        usage = shutil.disk_usage(path)
        status.free_bytes, status.total_bytes = usage.free, usage.total
        probe = path / f".docwiki-write-test-{os.getpid()}-{threading.get_ident()}"
        try:
            with open(probe, "w") as handle:
                handle.write("ok")
            probe.unlink()
            status.writable = True
        except OSError as exc:
            status.error = f"{path} is not writable by uid {os.getuid()}: {exc.strerror}"
    except OSError as exc:
        status.error = f"{path}: {exc.strerror or exc}"
    return status


_lock = threading.Lock()
_inflight: threading.Thread | None = None
_cache: tuple[float, DataStatus] | None = None



def is_mount(path: Path) -> bool:
    """Whether `path` is a mount point. The kernel's mount table is asked
    first: os.path.ismount() compares device numbers, so it misses a bind
    mount of a folder on the same disk (a local directory given to the
    container with `pct set -mp0`), and the table never waits for a NAS."""
    target = os.path.abspath(path)
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                fields = line.split(" ")
                if len(fields) > 4:
                    point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
                    if point == target:
                        return True
    except OSError:
        pass
    return os.path.ismount(path)


def check_data(settings: Settings | None = None, timeout: float = 5.0, max_age: float = 0.0) -> DataStatus:
    """Look at the data directory without ever blocking for long.

    A hard NFS mount blocks forever while the NAS is away, so the probe runs
    in a thread. While one probe is stuck, no further probes are started."""
    global _inflight, _cache
    settings = settings or get_settings()
    with _lock:
        if _cache and max_age and time.time() - _cache[0] < max_age and _cache[1].path == str(settings.data_dir):
            return _cache[1]
        if _inflight is not None and _inflight.is_alive():
            return DataStatus(
                path=str(settings.data_dir),
                require_mount=settings.require_mount,
                error=f"{settings.data_dir} is not responding (NAS down or unreachable?)",
            )
        result: list[DataStatus] = []
        thread = threading.Thread(target=lambda: result.append(_probe(settings)), daemon=True)
        _inflight = thread
        thread.start()
    thread.join(timeout)
    if not result:
        status = DataStatus(
            path=str(settings.data_dir),
            require_mount=settings.require_mount,
            error=f"{settings.data_dir} did not respond within {timeout:.0f}s (NAS down or unreachable?)",
        )
    else:
        status = result[0]
    with _lock:
        _cache = (time.time(), status)
    return status


def require_data(settings: Settings | None = None) -> DataStatus:
    status = check_data(settings)
    if not status.ok:
        raise StorageUnavailable(status.reason)
    return status


def ensure_dirs(settings: Settings | None = None) -> None:
    """Create the data subfolders. Only called once the directory checked out."""
    settings = settings or get_settings()
    require_data(settings)
    for name in SUBDIRS:
        (settings.data_dir / name).mkdir(exist_ok=True)


def resolve(relative: str, settings: Settings | None = None) -> Path:
    """Turn a path stored in the database into a real one, inside the data dir."""
    settings = settings or get_settings()
    base = settings.data_dir.resolve()
    path = (base / relative).resolve()
    if base != path and base not in path.parents:
        raise ValueError(f"path escapes the data directory: {relative}")
    return path


def copy_into_data(source: Path, destination: Path) -> None:
    """Copy a finished file onto the NAS: write a .part file, then rename, so a
    reader never sees half a file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    with open(source, "rb") as src, open(partial, "wb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(partial, destination)


def move_into_data(source: Path, destination: Path) -> None:
    """Move a file to its place on the NAS. Rename when possible (same export),
    otherwise copy, check the size, then remove the source."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(source, destination)
        return
    except OSError:
        pass
    size = source.stat().st_size
    copy_into_data(source, destination)
    if destination.stat().st_size != size:
        destination.unlink(missing_ok=True)
        raise OSError(f"copy of {source} to {destination} is incomplete")
    source.unlink()


def human_bytes(count: int | None) -> str:
    if count is None:
        return "unknown"
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"
