"""Background jobs kept in a SQLite table and run by the worker service."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from .db import now


def _later(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def enqueue(conn: sqlite3.Connection, kind: str, payload: dict, max_attempts: int = 3) -> int:
    cur = conn.execute(
        "INSERT INTO jobs(kind, payload, run_after, created_at, max_attempts) VALUES (?, ?, ?, ?, ?)",
        (kind, json.dumps(payload), now(), now(), max_attempts),
    )
    return cur.lastrowid


def claim(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """Take the oldest job that is due, marking it running."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM jobs WHERE status = 'queued' AND run_after <= ? ORDER BY id LIMIT 1", (now(),)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE jobs SET status = 'running', started_at = ?, attempts = attempts + 1 WHERE id = ?",
                (now(), row["id"]),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
        conn.execute("COMMIT")
        return row
    except Exception:
        conn.execute("ROLLBACK")
        raise


def finish(conn: sqlite3.Connection, job_id: int) -> None:
    conn.execute("UPDATE jobs SET status = 'done', finished_at = ?, error = NULL WHERE id = ?", (now(), job_id))


def fail(conn: sqlite3.Connection, job: sqlite3.Row, error: str, final: bool = False) -> bool:
    """Record a failure. Returns True when the job will be tried again
    (never, with final=True: trying again cannot help)."""
    if not final and job["attempts"] < job["max_attempts"]:
        conn.execute(
            "UPDATE jobs SET status = 'queued', run_after = ?, error = ? WHERE id = ?",
            (_later(60 * job["attempts"]), error, job["id"]),
        )
        return True
    conn.execute(
        "UPDATE jobs SET status = 'failed', finished_at = ?, error = ? WHERE id = ?", (now(), error, job["id"])
    )
    return False


def postpone(conn: sqlite3.Connection, job: sqlite3.Row, seconds: int, reason: str) -> None:
    """Put a job back without counting the attempt (the NAS was away)."""
    conn.execute(
        "UPDATE jobs SET status = 'queued', run_after = ?, error = ?, attempts = MAX(attempts - 1, 0) WHERE id = ?",
        (_later(seconds), reason, job["id"]),
    )


def recover(conn: sqlite3.Connection) -> int:
    """At worker start: jobs left 'running' by a worker that died are queued again."""
    cur = conn.execute(
        "UPDATE jobs SET status = 'queued', attempts = MAX(attempts - 1, 0) WHERE status = 'running'"
    )
    conn.execute("UPDATE documents SET status = 'pending' WHERE status = 'processing'")
    return cur.rowcount


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    result = {"queued": 0, "running": 0, "done": 0, "failed": 0}
    for row in conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status"):
        result[row[0]] = row[1]
    return result
