"""Step 6 of the pipeline: the FTS5 index, and searching it."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from markupsafe import Markup, escape

MARK_OPEN, MARK_CLOSE = "\x02", "\x03"


def reindex(conn: sqlite3.Connection, document_id: int) -> None:
    doc = conn.execute("SELECT title, summary FROM documents WHERE id = ?", (document_id,)).fetchone()
    conn.execute("DELETE FROM documents_fts WHERE rowid = ?", (document_id,))
    conn.execute("DELETE FROM pages_fts WHERE document_id = ?", (document_id,))
    if not doc:
        return
    pages = conn.execute(
        "SELECT page_no, raw_text, corrected_text FROM pages WHERE document_id = ? ORDER BY page_no", (document_id,)
    ).fetchall()
    # One row per page as well, for the Ask page: it looks for the pages that bear on a question.
    conn.executemany(
        "INSERT INTO pages_fts(text, document_id, page_no) VALUES (?, ?, ?)",
        [("\n".join(text for text in (p["corrected_text"], p["raw_text"]) if text), document_id, p["page_no"])
         for p in pages],
    )
    tags = conn.execute(
        "SELECT t.name FROM tags t JOIN document_tags dt ON dt.tag_id = t.id WHERE dt.document_id = ?",
        (document_id,),
    ).fetchall()
    conn.execute(
        "INSERT INTO documents_fts(rowid, title, summary, corrected_text, raw_text, tags) VALUES (?, ?, ?, ?, ?, ?)",
        (
            document_id,
            doc["title"],
            doc["summary"],
            "\n\n".join(p["corrected_text"] for p in pages if p["corrected_text"]),
            "\n\n".join(p["raw_text"] for p in pages),
            " ".join(t[0] for t in tags),
        ),
    )


def build_match(query: str) -> str | None:
    """Turn what a person typed into an FTS5 query: every word must match, and
    the last one matches as a prefix (search as you type)."""
    words = re.findall(r"\w+", query, flags=re.UNICODE)
    if not words:
        return None
    parts = [f'"{word}"' for word in words]
    parts[-1] += "*"
    return " ".join(parts)


@dataclass
class Filters:
    tag: str = ""
    doc_type: str = ""
    correspondent: str = ""
    date_from: str = ""
    date_to: str = ""
    updated_since: str = ""

    def sql(self) -> tuple[str, list]:
        clauses, params = [], []
        if self.tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM document_tags dt JOIN tags t ON t.id = dt.tag_id"
                " WHERE dt.document_id = d.id AND (t.name = ? OR substr(t.name, 1, ?) = ?))"
            )
            # A tag finds its subtags' documents too: "finance" finds "finance/taxes".
            tag = self.tag.strip().lower().rstrip("/")
            params.extend([tag, len(tag) + 1, tag + "/"])
        if self.doc_type:
            clauses.append("d.doc_type = ?")
            params.append(self.doc_type)
        if self.correspondent:
            clauses.append("d.correspondent = ?")
            params.append(self.correspondent)
        # A document with no date of its own is filtered by the day it arrived.
        if self.date_from:
            clauses.append("COALESCE(d.document_date, substr(d.created_at, 1, 10)) >= ?")
            params.append(self.date_from)
        if self.date_to:
            clauses.append("COALESCE(d.document_date, substr(d.created_at, 1, 10)) <= ?")
            params.append(self.date_to)
        if self.updated_since:
            clauses.append("d.updated_at >= ?")
            params.append(self.updated_since)
        return ("".join(f" AND {clause}" for clause in clauses), params)


def search(
    conn: sqlite3.Connection, query: str, filters: Filters | None = None, limit: int = 50, offset: int = 0
) -> list[sqlite3.Row]:
    filters = filters or Filters()
    where, params = filters.sql()
    match = build_match(query)
    if match:
        sql = (
            "SELECT d.*, snippet(documents_fts, -1, char(2), char(3), '…', 32) AS snippet"
            " FROM documents_fts JOIN documents d ON d.id = documents_fts.rowid"
            " WHERE documents_fts MATCH ?" + where +
            " ORDER BY bm25(documents_fts, 10.0, 5.0, 1.0, 1.0, 5.0) LIMIT ? OFFSET ?"
        )
        return conn.execute(sql, [match, *params, limit, offset]).fetchall()
    sql = (
        "SELECT d.*, NULL AS snippet FROM documents d WHERE 1 = 1" + where +
        " ORDER BY d.created_at DESC, d.id DESC LIMIT ? OFFSET ?"
    )
    return conn.execute(sql, [*params, limit, offset]).fetchall()


def highlight(snippet: str | None) -> Markup:
    """Escape a snippet and turn FTS5's match markers into <mark>."""
    if not snippet:
        return Markup("")
    text = str(escape(" ".join(snippet.split())))
    return Markup(text.replace(MARK_OPEN, "<mark>").replace(MARK_CLOSE, "</mark>"))
