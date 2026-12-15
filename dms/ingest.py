"""Step 1 of the pipeline: get files into /data/originals and into the queue."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, date
from pathlib import Path

from . import immich, jobs, storage
from .config import Settings, get_settings
from .db import now

log = logging.getLogger("dms.ingest")

MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".heic": "image/heic",
    ".heif": "image/heif",
}
LOCAL_ONLY = "local_only"
# Folders inside consume/ that the poller leaves alone: duplicates are parked
# in the first, and the second is for `dms import --batch`.
SKIPPED_DIRS = {".duplicates", "backlog"}


@dataclass
class IngestResult:
    document_id: int | None
    duplicate_of: int | None = None

    @property
    def is_duplicate(self) -> bool:
        return self.duplicate_of is not None


@dataclass
class ScanReport:
    ingested: list[int] = field(default_factory=list)
    duplicates: int = 0
    waiting: int = 0
    ignored: int = 0
    errors: int = 0


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_name(name: str) -> str:
    name = Path(name).name
    name = re.sub(r"[^\w.\- ()\[\]]+", "_", name, flags=re.UNICODE).strip(" .")
    return name or "document"


def _free_destination(directory: Path, name: str, sha: str) -> Path:
    destination = directory / name
    if destination.exists():
        stem, suffix = Path(name).stem, Path(name).suffix
        destination = directory / f"{stem}-{sha[:8]}{suffix}"
    return destination


TAG_SEPARATOR = "/"
MAX_TAG_DEPTH = 5


def normalise_tag(name: str) -> str:
    """A tag as it is stored: lowercase, single spaces. A subtag is written as
    a path from the general to the specific, "finance/taxes/2025": the parts
    are tidied one by one and empty ones dropped, so " Finance / Taxes/ " is
    "finance/taxes". The Samba share files documents in these folders."""
    parts = [re.sub(r"\s+", " ", part).strip().lower() for part in str(name).split(TAG_SEPARATOR)]
    return TAG_SEPARATOR.join(part for part in parts if part)[:200].strip(TAG_SEPARATOR)


def tag_parents(name: str) -> list[str]:
    """"a/b/c" -> ["a", "a/b"]."""
    parts = name.split(TAG_SEPARATOR)
    return [TAG_SEPARATOR.join(parts[:i]) for i in range(1, len(parts))]


def tag_tree(names: list[str]) -> list[tuple[str, int, str]]:
    """Every tag with the parents its subtags imply, in tree order, as
    (tag, depth, last part): "finance/taxes" alone gives finance and taxes under it."""
    every = set(names)
    for name in names:
        every.update(tag_parents(name))
    ordered = sorted(every, key=lambda name: name.split(TAG_SEPARATOR))
    return [(name, name.count(TAG_SEPARATOR), name.rsplit(TAG_SEPARATOR, 1)[-1]) for name in ordered]


def set_tags(conn: sqlite3.Connection, document_id: int, names: list[str]) -> None:
    """Replace a document's tags. The `local_only` tag is what keeps a document
    away from the Claude API, so the flag on the document follows it."""
    cleaned: list[str] = []
    for name in names:
        name = normalise_tag(name)
        if TAG_SEPARATOR in name and len(name.split(TAG_SEPARATOR)) > MAX_TAG_DEPTH:
            name = TAG_SEPARATOR.join(name.split(TAG_SEPARATOR)[:MAX_TAG_DEPTH])
        if name and name not in cleaned:
            cleaned.append(name)
    conn.execute("DELETE FROM document_tags WHERE document_id = ?", (document_id,))
    for name in cleaned:
        conn.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (name,))
        tag_id = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()[0]
        conn.execute("INSERT OR IGNORE INTO document_tags(document_id, tag_id) VALUES (?, ?)", (document_id, tag_id))
    conn.execute(
        "UPDATE documents SET local_only = ?, updated_at = ? WHERE id = ?",
        (1 if LOCAL_ONLY in cleaned else 0, now(), document_id),
    )
    conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT tag_id FROM document_tags)")


def update_meta(conn: sqlite3.Connection, document_id: int, changes: dict) -> None:
    """Change the details a person may edit (title, summary, document_date,
    correspondent, doc_type, tags). Only the keys present are changed. The
    document is marked as hand-edited, so Claude does not overwrite it later."""
    from . import index

    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    values = {key: doc[key] for key in ("title", "summary", "document_date", "correspondent", "doc_type")}
    for key in values:
        if key in changes:
            value = changes[key]
            values[key] = value.strip() if isinstance(value, str) else value
    values["title"] = values["title"] or doc["title"]
    values["document_date"] = values["document_date"] or None
    for key in ("summary", "correspondent", "doc_type"):
        values[key] = values[key] or ""
    if values["document_date"]:
        values["document_date"] = date.fromisoformat(values["document_date"]).isoformat()   # ValueError if not a date
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE documents SET title = ?, summary = ?, document_date = ?, correspondent = ?, doc_type = ?,"
            " meta_edited = 1, updated_at = ? WHERE id = ?",
            (values["title"], values["summary"], values["document_date"], values["correspondent"],
             values["doc_type"], now(), document_id))
        if "tags" in changes:
            set_tags(conn, document_id, list(changes["tags"]))
        index.reindex(conn, document_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_tags(conn: sqlite3.Connection, document_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT t.name FROM tags t JOIN document_tags dt ON dt.tag_id = t.id"
        " WHERE dt.document_id = ? ORDER BY t.name",
        (document_id,),
    )
    return [row[0] for row in rows]


def ingest_file(
    conn: sqlite3.Connection,
    path: Path,
    *,
    source: str,
    original_name: str | None = None,
    local_only: bool = False,
    settings: Settings | None = None,
    job_payload: dict | None = None,
) -> IngestResult:
    """Hash a file, skip it if already known, otherwise move it to
    originals/YYYY/MM and queue it for extraction."""
    settings = settings or get_settings()
    name = safe_name(original_name or path.name)
    suffix = Path(name).suffix.lower()
    if suffix not in MEDIA_TYPES:
        raise ValueError(f"unsupported file type: {suffix or 'none'}")
    storage.require_data(settings)

    sha = sha256_file(path)
    existing = conn.execute("SELECT id FROM documents WHERE sha256 = ?", (sha,)).fetchone()
    if existing:
        return IngestResult(document_id=None, duplicate_of=existing["id"])

    size = path.stat().st_size
    today = datetime.now()
    directory = settings.originals_dir / f"{today:%Y}" / f"{today:%m}"
    directory.mkdir(parents=True, exist_ok=True)
    destination = _free_destination(directory, name, sha)
    storage.move_into_data(path, destination)
    relative = destination.relative_to(settings.data_dir).as_posix()

    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO documents(sha256, original_name, original_path, media_type, size_bytes, source,"
            " title, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sha, name, relative, MEDIA_TYPES[suffix], size, source, Path(name).stem, now(), now()),
        )
        document_id = cur.lastrowid
        if local_only:
            set_tags(conn, document_id, [LOCAL_ONLY])
        jobs.enqueue(conn, "process", {"document_id": document_id, **(job_payload or {})})
        # A photo also goes to Immich when that is switched on (Settings → Immich).
        immich.queue_new(conn, document_id, MEDIA_TYPES[suffix], settings)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    log.info("ingested %s as document %s", name, document_id)
    return IngestResult(document_id=document_id)


def _is_local_only(relative: Path) -> bool:
    return any(part.lower() == LOCAL_ONLY for part in relative.parts[:-1])


def _walk(consume: Path):
    for path in sorted(consume.rglob("*")):
        relative = path.relative_to(consume)
        if any(part in SKIPPED_DIRS or part.startswith(".") for part in relative.parts):
            continue
        if path.name.endswith((".part", ".tmp", ".crdownload")):
            continue
        if path.is_file():
            yield path, relative


def scan_consume(conn: sqlite3.Connection, settings: Settings | None = None) -> ScanReport:
    """One poll of the consume folder (polling, because inotify sees nothing
    of what other machines write over NFS).

    A file is taken only when its size and mtime are what they were at the
    previous poll, so a file still being copied is left alone."""
    settings = settings or get_settings()
    storage.require_data(settings)
    consume = settings.consume_dir
    report = ScanReport()
    if not consume.is_dir():
        return report

    seen_now: set[str] = set()
    for path, relative in _walk(consume):
        key = relative.as_posix()
        seen_now.add(key)
        try:
            stat = path.stat()
        except OSError:
            continue
        row = conn.execute("SELECT * FROM consume_seen WHERE path = ?", (key,)).fetchone()
        unchanged = bool(row) and row["size_bytes"] == stat.st_size and row["mtime_ns"] == stat.st_mtime_ns

        if path.suffix.lower() not in MEDIA_TYPES:
            _remember(conn, key, stat, "ignored", "unsupported file type")
            report.ignored += 1
            continue
        if unchanged and row["state"] == "error":
            report.errors += 1  # same broken file as before: don't retry until it changes
            continue
        settled = unchanged and stat.st_size > 0 and time.time() - row["seen_at"] >= settings.stable_seconds
        if not settled:
            if not unchanged:
                _remember(conn, key, stat, "waiting", None)
            report.waiting += 1
            continue

        try:
            result = ingest_file(
                conn, path, source="consume", local_only=_is_local_only(relative), settings=settings
            )
        except storage.StorageUnavailable:
            raise
        except Exception as exc:  # one bad file must not stop the poll
            log.exception("could not ingest %s", key)
            _remember(conn, key, stat, "error", str(exc))
            report.errors += 1
            continue
        conn.execute("DELETE FROM consume_seen WHERE path = ?", (key,))
        if result.is_duplicate:
            _park_duplicate(path, consume, result.duplicate_of)
            report.duplicates += 1
        else:
            report.ingested.append(result.document_id)

    for row in conn.execute("SELECT path FROM consume_seen").fetchall():
        if row["path"] not in seen_now:
            conn.execute("DELETE FROM consume_seen WHERE path = ?", (row["path"],))
    return report


def _remember(conn: sqlite3.Connection, key: str, stat, state: str, note: str | None) -> None:
    conn.execute(
        "INSERT INTO consume_seen(path, size_bytes, mtime_ns, seen_at, state, note) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(path) DO UPDATE SET size_bytes = excluded.size_bytes, mtime_ns = excluded.mtime_ns,"
        " seen_at = excluded.seen_at, state = excluded.state, note = excluded.note",
        (key, stat.st_size, stat.st_mtime_ns, time.time(), state, note),
    )


def _park_duplicate(path: Path, consume: Path, duplicate_of: int) -> None:
    """A duplicate is not deleted: it is moved to consume/.duplicates, out of
    the poller's way, for the owner to remove."""
    parked = consume / ".duplicates"
    parked.mkdir(exist_ok=True)
    destination = parked / path.name
    if destination.exists():
        destination = parked / f"{path.stem}-{int(time.time())}{path.suffix}"
    path.rename(destination)
    log.info("%s is a duplicate of document %s; moved to %s", path.name, duplicate_of, destination)
