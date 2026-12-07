"""What happens to a document after extraction: escalate hard pages, enrich,
and decide whether a person should look at it. Nothing tagged local_only is
ever sent to the API from here or anywhere else."""

from __future__ import annotations

import logging
import sqlite3

from . import claude, enrich, escalate, index, jobs, review, spend
from .config import Settings, get_settings
from .db import now

log = logging.getLogger("docwiki.claude")

PLURAL = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"  # noqa: E731


def set_status(conn: sqlite3.Connection, document_id: int, status: str | None) -> None:
    conn.execute("UPDATE documents SET enrich_status = ?, updated_at = ? WHERE id = ?", (status, now(), document_id))


def gate(conn: sqlite3.Connection, doc: sqlite3.Row, settings: Settings) -> bool:
    """Decide whether this document may be sent to Claude at all, recording why
    not. Returns True when it may."""
    hard_pages = escalate.pages_needing_escalation(conn, doc["id"], settings)
    hard = f"{PLURAL(len(hard_pages), 'page')} with low OCR confidence"
    if doc["local_only"]:
        set_status(conn, doc["id"], "local_only")
        if hard_pages:
            review.add(conn, doc["id"], f"{hard}; tagged local_only, so not sent to Claude.")
        return False
    state = spend.state(conn, settings)
    if state.code == "no_key":
        set_status(conn, doc["id"], "waiting_key")
        if hard_pages:
            review.add(conn, doc["id"], f"{hard}; no API key is set, so Claude has not read them.")
        return False
    if state.code == "cap":
        set_status(conn, doc["id"], "paused_cap")
        return False
    return True


def note_uncertain(conn: sqlite3.Connection, document_id: int) -> None:
    rows = conn.execute("SELECT corrected_text FROM pages WHERE document_id = ? AND corrected_text IS NOT NULL",
                        (document_id,)).fetchall()
    marks = sum(row[0].count("[?]") for row in rows)
    if marks:
        review.add(conn, document_id, f"Claude marked {PLURAL(marks, 'place')} it could not read with [?].")


def run_document(conn: sqlite3.Connection, document_id: int, settings: Settings | None = None) -> str:
    """Escalate and enrich one document now. Returns its enrich_status.
    Raises ClaudeError(retry=True) for failures worth trying again."""
    settings = settings or get_settings()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if doc is None or doc["status"] != "done":
        return "skipped"
    review.clear(conn, document_id)
    if not gate(conn, doc, settings):
        return conn.execute("SELECT enrich_status FROM documents WHERE id = ?", (document_id,)).fetchone()[0]

    try:
        pages = escalate.pages_needing_escalation(conn, document_id, settings)
        for page in pages[: settings.escalate_max_pages]:
            try:
                escalate.transcribe_page(conn, doc, page, settings)
            except (claude.ClaudeRefused, claude.ClaudeTruncated):
                pass  # reported below, on this run and on later ones
        for row in conn.execute("SELECT page_no FROM pages WHERE document_id = ? AND escalated = 1"
                                " AND corrected_text IS NULL ORDER BY page_no", (document_id,)).fetchall():
            review.add(conn, document_id, f"Claude could not transcribe page {row['page_no']} (it declined, or the "
                                          "answer was cut off); only the OCR text is there.")
        if len(pages) > settings.escalate_max_pages:
            review.add(conn, document_id, f"Only the first {settings.escalate_max_pages} low-confidence pages were "
                                          f"sent to Claude ({len(pages)} needed it).")
        index.reindex(conn, document_id)
        try:
            enriched = enrich.enrich_document(conn, document_id, settings)
        except claude.ClaudeRefused:
            enriched = False
            review.add(conn, document_id, "Claude declined to summarise this document.")
        else:
            if not enriched:
                review.add(conn, document_id, "Claude's summary did not pass validation twice; fill in the details by hand.")
    except claude.SpendCapReached:
        set_status(conn, document_id, "paused_cap")
        return "paused_cap"
    except claude.ClaudeUnavailable:
        set_status(conn, document_id, "waiting_key")
        return "waiting_key"

    note_uncertain(conn, document_id)
    status = "done" if enriched else "review"
    set_status(conn, document_id, status)
    return status


def give_up(conn: sqlite3.Connection, document_id: int, message: str) -> None:
    set_status(conn, document_id, "error")
    review.add(conn, document_id, f"Claude could not be reached for this document: {message}")


def enqueue(conn: sqlite3.Connection, document_id: int) -> None:
    set_status(conn, document_id, "queued")
    jobs.enqueue(conn, "claude", {"document_id": document_id})


def resume_waiting(conn: sqlite3.Connection, settings: Settings | None = None, limit: int = 200) -> int:
    """Documents that waited for an API key or for the spend cap are queued
    again once Claude can be used."""
    settings = settings or get_settings()
    if not spend.state(conn, settings).usable:
        return 0
    rows = conn.execute(
        "SELECT id FROM documents WHERE status = 'done' AND local_only = 0"
        " AND enrich_status IN ('waiting_key', 'paused_cap') ORDER BY id LIMIT ?", (limit,)).fetchall()
    for row in rows:
        enqueue(conn, row["id"])
    if rows:
        log.info("queued %s document(s) that were waiting for Claude", len(rows))
    return len(rows)
