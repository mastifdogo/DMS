"""The review queue: documents a person should look at, and why."""

from __future__ import annotations

import sqlite3

from .db import now


def add(conn: sqlite3.Connection, document_id: int, reason: str) -> None:
    row = conn.execute("SELECT review_reason FROM documents WHERE id = ?", (document_id,)).fetchone()
    if row is None:
        return
    reasons = [r for r in (row["review_reason"] or "").split("\n") if r]
    if reason not in reasons:
        reasons.append(reason)
    conn.execute("UPDATE documents SET needs_review = 1, review_reason = ?, updated_at = ? WHERE id = ?",
                 ("\n".join(reasons), now(), document_id))


def clear(conn: sqlite3.Connection, document_id: int) -> None:
    conn.execute("UPDATE documents SET needs_review = 0, review_reason = NULL, updated_at = ? WHERE id = ?",
                 (now(), document_id))


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM documents WHERE needs_review = 1").fetchone()[0]
