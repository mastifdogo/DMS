"""Runs one document through extract, store and index."""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from . import extract as extract_mod
from . import index, storage
from .config import Settings, get_settings
from .db import now

log = logging.getLogger("docwiki.pipeline")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "document"


def process_document(
    conn: sqlite3.Connection, document_id: int, *, force_ocr: bool = False, settings: Settings | None = None
) -> None:
    """Extract a document's text and archive copy. Raises StorageUnavailable
    (retry later) or ExtractError (a real failure)."""
    settings = settings or get_settings()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if doc is None:
        log.warning("document %s no longer exists", document_id)
        return
    storage.require_data(settings)
    original = storage.resolve(doc["original_path"], settings)
    if not original.is_file():
        raise extract_mod.ExtractError(f"the original is missing from the NAS: {doc['original_path']}")

    conn.execute("UPDATE documents SET status = 'processing', error = NULL, updated_at = ? WHERE id = ?",
                 (now(), document_id))
    settings.work_dir.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix=f"doc{document_id}-", dir=settings.work_dir))
    try:
        local = workdir / ("original" + original.suffix.lower())
        shutil.copyfile(original, local)
        result = extract_mod.extract(local, workdir, force_ocr=force_ocr, settings=settings)

        archive_rel = doc["archive_path"]
        if result.archive is not None:
            if not archive_rel:
                year, month = doc["created_at"][:4], doc["created_at"][5:7]
                archive_rel = f"archive/{year}/{month}/{document_id:06d}-{_slug(Path(doc['original_name']).stem)}.pdf"
            storage.require_data(settings)
            storage.copy_into_data(result.archive, storage.resolve(archive_rel, settings))

        conn.execute("BEGIN IMMEDIATE")
        try:
            # An explicit (re)process is the one thing that replaces raw text.
            conn.execute("DELETE FROM pages WHERE document_id = ?", (document_id,))
            for page in result.pages:
                conn.execute(
                    "INSERT INTO pages(document_id, page_no, raw_text, confidence, source, word_count, handwritten)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (document_id, page.page_no, page.text, page.confidence, page.source, page.word_count,
                     1 if page.handwritten else 0),
                )
            conn.execute(
                "UPDATE documents SET status = 'done', error = ?, archive_path = ?, page_count = ?, text_source = ?,"
                " mean_confidence = ?, processed_at = ?, updated_at = ? WHERE id = ?",
                (" ".join(result.notes) or None, archive_rel, len(result.pages), result.text_source,
                 result.mean_confidence, now(), now(), document_id),
            )
            index.reindex(conn, document_id)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        log.info("document %s: %s page(s), %s, confidence %s", document_id, len(result.pages),
                 result.text_source, result.mean_confidence)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def mark_error(conn: sqlite3.Connection, document_id: int, message: str) -> None:
    conn.execute("UPDATE documents SET status = 'error', error = ?, updated_at = ? WHERE id = ?",
                 (message[:2000], now(), document_id))


def mark_pending(conn: sqlite3.Connection, document_id: int) -> None:
    conn.execute("UPDATE documents SET status = 'pending', updated_at = ? WHERE id = ?", (now(), document_id))
