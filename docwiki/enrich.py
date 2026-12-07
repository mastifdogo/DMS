"""Step 4 of the pipeline: one Claude call per document that returns its
catalogue entry as JSON, validated with Pydantic."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from typing import Literal

import anthropic
from pydantic import BaseModel, ValidationError, field_validator

from . import claude, index, ingest, prompts
from .config import Settings, get_settings
from .db import now

MAX_TOKENS = 16000


class Entity(BaseModel):
    type: Literal["person", "organization", "place", "amount", "reference_number"]
    value: str


class Enrichment(BaseModel):
    title: str
    summary: str
    document_date: str | None
    correspondent: str | None
    doc_type: str
    tags: list[str]
    entities: list[Entity]
    suggested_wiki_links: list[str]

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("title is empty")
        return value[:200]

    @field_validator("document_date")
    @classmethod
    def _date(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        parsed = date.fromisoformat(value.strip())  # ValueError if not YYYY-MM-DD
        if parsed.year < 1800 or parsed > date.today() + timedelta(days=366):
            raise ValueError(f"document_date {value} is not plausible")
        return parsed.isoformat()

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        # Claude never decides what is local_only: that tag is the owner's.
        cleaned = [" ".join(tag.lower().split()) for tag in value]
        return [tag for tag in dict.fromkeys(cleaned) if tag and tag != ingest.LOCAL_ONLY][:10]


def schema() -> dict:
    return anthropic.transform_schema(Enrichment)


def document_text(conn: sqlite3.Connection, document_id: int, max_chars: int) -> tuple[str, str | None]:
    """The best text for each page (corrected if there is one). A very long
    document is cut at a page boundary, and the note says so."""
    pages = conn.execute(
        "SELECT page_no, raw_text, corrected_text FROM pages WHERE document_id = ? ORDER BY page_no", (document_id,)
    ).fetchall()
    parts, used, note = [], 0, None
    for page in pages:
        text = (page["corrected_text"] or page["raw_text"] or "").strip()
        block = f"[page {page['page_no']}]\n{text}"
        if parts and used + len(block) > max_chars:
            note = (f"The summary and details were drawn from pages 1-{page['page_no'] - 1} of {len(pages)}: "
                    "the document is too long to send whole.")
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts), note


def _vocabulary(conn: sqlite3.Connection) -> str:
    def values(sql: str) -> str:
        return ", ".join(row[0] for row in conn.execute(sql)) or "(none yet)"

    return (
        "Existing tags: " + values(f"SELECT name FROM tags WHERE name != '{ingest.LOCAL_ONLY}' ORDER BY name LIMIT 200")
        + "\nExisting document types: "
        + values("SELECT DISTINCT doc_type FROM documents WHERE doc_type != '' ORDER BY 1 LIMIT 100")
        + "\nExisting correspondents: "
        + values("SELECT DISTINCT correspondent FROM documents WHERE correspondent != '' ORDER BY 1 LIMIT 300")
    )


def build(conn: sqlite3.Connection, doc: sqlite3.Row, settings: Settings) -> tuple[dict, prompts.Prompt, str | None]:
    """The request for one document: parameters, prompt used, and a note if the text was cut."""
    prompt = prompts.load("enrich")
    text, note = document_text(conn, doc["id"], settings.enrich_max_chars)
    content = (
        f"{_vocabulary(conn)}\n\nFile name: {doc['original_name']}\n\n<document>\n{text}\n</document>"
    )
    params = claude.request_params(model=settings.model_fast, system=prompt.text, content=content,
                                   max_tokens=MAX_TOKENS, effort=settings.effort_fast, schema=schema())
    return params, prompt, note


def parse(text: str) -> Enrichment:
    """Validate the model's JSON. Raises pydantic.ValidationError."""
    return Enrichment.model_validate_json(text)


def apply(conn: sqlite3.Connection, document_id: int, result: Enrichment, note: str | None) -> None:
    """Store an enrichment. What the owner has typed in themselves is kept:
    after a manual edit, only fields still empty are filled in."""
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    edited = bool(doc["meta_edited"])

    def pick(current, new):
        return (current or new or "") if edited else (new or "")

    tags = list(dict.fromkeys(ingest.get_tags(conn, document_id) + result.tags))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE documents SET title = ?, summary = ?, document_date = ?, correspondent = ?, doc_type = ?,"
            " entities = ?, suggested_links = ?, enrich_status = 'done', enrich_note = ?, enriched_at = ?,"
            " updated_at = ? WHERE id = ?",
            (doc["title"] if edited else result.title, pick(doc["summary"], result.summary),
             (doc["document_date"] or result.document_date) if edited else result.document_date,
             pick(doc["correspondent"], result.correspondent), pick(doc["doc_type"], result.doc_type.lower().strip()),
             json.dumps([entity.model_dump() for entity in result.entities], ensure_ascii=False),
             json.dumps(result.suggested_wiki_links, ensure_ascii=False), note, now(), now(), document_id),
        )
        ingest.set_tags(conn, document_id, tags)
        index.reindex(conn, document_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def enrich_document(conn: sqlite3.Connection, document_id: int, settings: Settings | None = None) -> bool:
    """Enrich one document now. An answer that does not validate is asked for
    once more; after that the caller sends the document to the review queue.
    Returns True when an enrichment was stored."""
    settings = settings or get_settings()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    params, prompt, note = build(conn, doc, settings)
    for attempt in (1, 2):
        try:
            text = claude.complete(conn, purpose="enrich", prompt=prompt, params=params, document_id=document_id,
                                   settings=settings)
            result = parse(text)
        except (ValidationError, claude.ClaudeTruncated) as exc:
            if isinstance(exc, ValidationError):
                conn.execute(
                    "UPDATE api_calls SET status = 'invalid', error = ? WHERE id ="
                    " (SELECT MAX(id) FROM api_calls WHERE document_id = ? AND purpose = 'enrich')",
                    (str(exc)[:1000], document_id),
                )
            if attempt == 2:
                return False
            continue
        apply(conn, document_id, result, note)
        return True
    return False
