"""Sidecar files: everything DMS knows about a document, kept next to its
original on the NAS.

The database lives on the container's disk and is backed up to the NAS once a
night. A sidecar closes the gap in between: `<original>.dms.json` holds the
document's details, tags and the text of every page, and is rewritten by the
worker within seconds of any change. If the container is lost, restore the
newest database backup and run `docwiki sidecars restore`: documents added
since the backup come back, and details edited since are brought up to date,
with no OCR and no Claude calls.

A sidecar is written to the NAS only, as a .part file renamed into place. It
holds no logins, tokens or keys."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import index, storage
from .config import Settings, get_settings

log = logging.getLogger("docwiki.sidecar")

SUFFIX = ".dms.json"
FORMAT = 1
DOC_FIELDS = (
    "sha256", "original_name", "original_path", "archive_path", "media_type", "size_bytes", "source", "status",
    "error", "title", "summary", "document_date", "correspondent", "doc_type", "local_only", "page_count",
    "text_source", "mean_confidence", "created_at", "updated_at", "processed_at", "enrich_status", "enriched_at",
    "enrich_note", "needs_review", "review_reason", "meta_edited",
)
PAGE_FIELDS = ("page_no", "raw_text", "corrected_text", "confidence", "source", "word_count", "handwritten",
               "escalated", "corrected_model", "corrected_prompt")
# A document caught mid-flight is restored as "waiting": the worker queues it for Claude again.
UNFINISHED = ("queued", "batch_wait", "batch_transcribe", "batch_enrich")


def path_for(doc: sqlite3.Row | dict, settings: Settings) -> Path:
    return storage.resolve(doc["original_path"] + SUFFIX, settings)


def build(conn: sqlite3.Connection, doc: sqlite3.Row) -> dict:
    pages = conn.execute(
        f"SELECT {', '.join(PAGE_FIELDS)} FROM pages WHERE document_id = ? ORDER BY page_no", (doc["id"],)).fetchall()
    tags = conn.execute(
        "SELECT t.name FROM tags t JOIN document_tags dt ON dt.tag_id = t.id WHERE dt.document_id = ? ORDER BY t.name",
        (doc["id"],)).fetchall()
    data = {"dms_sidecar": FORMAT, "id": doc["id"]}
    data.update({key: doc[key] for key in DOC_FIELDS})
    data["entities"] = json.loads(doc["entities"] or "[]")
    data["suggested_links"] = json.loads(doc["suggested_links"] or "[]")
    data["tags"] = [row[0] for row in tags]
    data["pages"] = [{key: page[key] for key in PAGE_FIELDS} for page in pages]
    return data


def write_one(conn: sqlite3.Connection, doc: sqlite3.Row, settings: Settings) -> Path:
    """Write one document's sidecar and note which revision it holds."""
    target = path_for(doc, settings)
    text = json.dumps(build(conn, doc), ensure_ascii=False, indent=1) + "\n"
    partial = target.with_name(target.name + ".part")
    with open(partial, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(partial, target)
    # Only if nothing changed meanwhile: otherwise it stays due and is written again.
    conn.execute("UPDATE documents SET sidecar_written = ? WHERE id = ? AND sidecar_rev = ?",
                 (doc["sidecar_rev"], doc["id"], doc["sidecar_rev"]))
    return target


def due(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM documents WHERE sidecar_written != sidecar_rev AND status IN ('done', 'error')"
    ).fetchone()[0]


def write_due(conn: sqlite3.Connection, settings: Settings | None = None, limit: int = 200,
              everything: bool = False) -> int:
    """Write the sidecars that are out of date (all of them with `everything`).
    Documents still being processed wait until they are done. Raises
    StorageUnavailable when the NAS is away; nothing is written elsewhere."""
    settings = settings or get_settings()
    where = "status IN ('done', 'error')" + ("" if everything else " AND sidecar_written != sidecar_rev")
    rows = conn.execute(f"SELECT * FROM documents WHERE {where} ORDER BY id LIMIT ?", (limit,)).fetchall()
    if not rows:
        return 0
    storage.require_data(settings)
    written = 0
    for doc in rows:
        try:
            write_one(conn, doc, settings)
            written += 1
        except OSError as exc:
            log.warning("sidecar of document %s not written: %s", doc["id"], exc)
    return written


@dataclass
class RestoreReport:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: int = 0
    skipped: list[str] = field(default_factory=list)       # sidecars that could not be used, with the reason
    no_sidecar: list[str] = field(default_factory=list)    # originals DMS knows nothing about


def _valid(data: object) -> str | None:
    if not isinstance(data, dict) or data.get("dms_sidecar") != FORMAT:
        return "not a DMS sidecar of a version this release reads"
    for key in ("sha256", "original_name", "original_path", "media_type", "title", "created_at", "updated_at"):
        if not isinstance(data.get(key), str) or not data[key]:
            return f"'{key}' is missing"
    if not isinstance(data.get("pages"), list) or not isinstance(data.get("tags"), list):
        return "'pages' or 'tags' is missing"
    return None


def _apply(conn: sqlite3.Connection, data: dict, existing: sqlite3.Row | None) -> None:
    """Put one sidecar into the database, as a new document or over an older one."""
    from . import ingest

    values = {key: data.get(key) for key in DOC_FIELDS}
    for key, default in (("summary", ""), ("correspondent", ""), ("doc_type", ""), ("source", "consume"),
                         ("status", "done"), ("size_bytes", 0), ("page_count", len(data["pages"]))):
        if values[key] is None:
            values[key] = default
    for key in ("local_only", "needs_review", "meta_edited"):
        values[key] = 1 if values[key] else 0
    if values["status"] not in ("done", "error"):
        values["status"] = "done" if data["pages"] else "error"
    if values["enrich_status"] in UNFINISHED:
        values["enrich_status"] = "waiting_key"
    values["entities"] = json.dumps(data.get("entities") or [], ensure_ascii=False)
    values["suggested_links"] = json.dumps(data.get("suggested_links") or [], ensure_ascii=False)
    columns = list(values)
    if existing is None:
        # Keep its number if it is free: [[doc:123]] citations and the wiki's links use it.
        wanted = data.get("id") if isinstance(data.get("id"), int) and data["id"] > 0 else None
        if wanted and conn.execute("SELECT 1 FROM documents WHERE id = ?", (wanted,)).fetchone():
            wanted = None
        names = (["id"] if wanted else []) + columns
        conn.execute(f"INSERT INTO documents({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                     ([wanted] if wanted else []) + [values[key] for key in columns])
        document_id = conn.execute("SELECT id FROM documents WHERE sha256 = ?", (values["sha256"],)).fetchone()[0]
    else:
        document_id = existing["id"]
        conn.execute(f"UPDATE documents SET {', '.join(key + ' = ?' for key in columns)} WHERE id = ?",
                     [values[key] for key in columns] + [document_id])
        conn.execute("DELETE FROM pages WHERE document_id = ?", (document_id,))
    for page in data["pages"]:
        row = {key: page.get(key) for key in PAGE_FIELDS}
        conn.execute(
            f"INSERT INTO pages(document_id, {', '.join(PAGE_FIELDS)}) VALUES (?, {', '.join('?' * len(PAGE_FIELDS))})",
            [document_id, int(row["page_no"]), row["raw_text"] or "", row["corrected_text"], row["confidence"],
             row["source"] or "tesseract", int(row["word_count"] or 0), 1 if row["handwritten"] else 0,
             1 if row["escalated"] else 0, row["corrected_model"], row["corrected_prompt"]])
    updated_at = values["updated_at"]
    ingest.set_tags(conn, document_id, [str(tag) for tag in data["tags"]])   # also sets local_only from the tag
    conn.execute("UPDATE documents SET updated_at = ? WHERE id = ?", (updated_at, document_id))
    index.reindex(conn, document_id)
    # The file on the NAS already says exactly this.
    conn.execute("UPDATE documents SET sidecar_written = sidecar_rev WHERE id = ?", (document_id,))


def restore(conn: sqlite3.Connection, settings: Settings | None = None, dry_run: bool = False) -> RestoreReport:
    """Read every sidecar on the NAS. A document the database does not have is
    added; one the database has in an older state is brought up to date; one
    that is the same or newer in the database is left alone. Nothing is OCRed
    and nothing is sent to Claude."""
    settings = settings or get_settings()
    storage.require_data(settings)
    report = RestoreReport()
    originals = settings.originals_dir
    seen_originals: set[str] = set()
    for file in sorted(originals.rglob("*" + SUFFIX)):
        relative = file.relative_to(settings.data_dir).as_posix()
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            report.skipped.append(f"{relative}: cannot be read ({exc})")
            continue
        problem = _valid(data)
        if problem:
            report.skipped.append(f"{relative}: {problem}")
            continue
        # The sidecar describes the file it sits next to, wherever the folder was moved.
        data["original_path"] = relative[: -len(SUFFIX)]
        seen_originals.add(data["original_path"])
        if not file.with_name(file.name[: -len(SUFFIX)]).is_file():
            report.skipped.append(f"{relative}: its original is missing")
            continue
        if data.get("archive_path"):
            try:
                if not storage.resolve(data["archive_path"], settings).is_file():
                    data["archive_path"] = None
            except ValueError:
                data["archive_path"] = None
        existing = conn.execute("SELECT * FROM documents WHERE sha256 = ?", (data["sha256"],)).fetchone()
        if existing is not None and existing["updated_at"] >= data["updated_at"]:
            report.unchanged += 1
            continue
        label = f"{data['title']} ({data['original_path']})"
        (report.added if existing is None else report.updated).append(label)
        if dry_run:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            _apply(conn, data, existing)
            conn.execute("COMMIT")
        except Exception as exc:
            conn.execute("ROLLBACK")
            (report.added if existing is None else report.updated).pop()
            report.skipped.append(f"{relative}: {exc}")
    known = {row[0] for row in conn.execute("SELECT original_path FROM documents")}
    for file in sorted(originals.rglob("*")):
        if not file.is_file() or file.name.endswith((SUFFIX, ".part")):
            continue
        relative = file.relative_to(settings.data_dir).as_posix()
        if relative not in known and relative not in seen_originals:
            report.no_sidecar.append(relative)
    return report
