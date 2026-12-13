"""A summary page for a tag or a correspondent, written by Claude in Markdown
from the documents that carry it. DMS does not keep the page: it is
returned to whoever asked (the wiki, through the API) to check and save."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from . import claude, markup, prompts
from .config import Settings, get_settings

MAX_TOKENS = 16000
KINDS = ("tag", "correspondent")


class SummaryError(Exception):
    """Something the caller can fix: shown to them as is."""


@dataclass
class Summary:
    kind: str
    value: str
    markdown: str
    document_ids: list[int]     # documents Claude was given
    withheld: int               # local_only documents, never sent
    note: str
    model: str
    prompt: str


def documents_for(conn: sqlite3.Connection, kind: str, value: str) -> tuple[list[sqlite3.Row], int]:
    """The documents a summary may be written from, oldest first, and how many
    were held back because they are local_only."""
    if kind == "tag":
        where = ("EXISTS (SELECT 1 FROM document_tags dt JOIN tags t ON t.id = dt.tag_id"
                 " WHERE dt.document_id = d.id AND (t.name = ? OR substr(t.name, 1, ?) = ?))")
        # A tag's subtags belong to it: "finance" covers "finance/taxes".
        tag = value.strip().lower().rstrip("/")
        params: tuple = (tag, len(tag) + 1, tag + "/")
    elif kind == "correspondent":
        where = "d.correspondent = ? COLLATE NOCASE"
        params = (value,)
    else:
        raise SummaryError("A summary can be written for a tag or for a correspondent.")
    rows = conn.execute(
        f"SELECT d.* FROM documents d WHERE d.status = 'done' AND {where}"
        " ORDER BY COALESCE(d.document_date, substr(d.created_at, 1, 10)), d.id", params).fetchall()
    return [row for row in rows if not row["local_only"]], sum(1 for row in rows if row["local_only"])


def _head(doc: sqlite3.Row) -> str:
    """What is already known about a document: short, so every document fits."""
    head = [f"Title: {doc['title']}", f"Date: {doc['document_date'] or 'unknown'}"]
    if doc["correspondent"]:
        head.append(f"Correspondent: {doc['correspondent']}")
    if doc["doc_type"]:
        head.append(f"Type: {doc['doc_type']}")
    if doc["summary"]:
        head.append(f"Summary: {doc['summary']}")
    try:
        entities = json.loads(doc["entities"] or "[]")
    except ValueError:
        entities = []
    if entities:
        head.append("Details found: " + "; ".join(f"{e.get('type')}: {e.get('value')}" for e in entities[:40]))
    return "\n".join(head)


def _text(conn: sqlite3.Connection, document_id: int, budget: int) -> str:
    pages = conn.execute(
        "SELECT raw_text, corrected_text FROM pages WHERE document_id = ? ORDER BY page_no", (document_id,)).fetchall()
    text = "\n\n".join((page["corrected_text"] or page["raw_text"] or "").strip() for page in pages).strip()
    if len(text) > budget:
        text = text[:budget].rsplit(None, 1)[0] + "\n[text cut here]"
    return text


def summarise(conn: sqlite3.Connection, kind: str, value: str, settings: Settings | None = None) -> Summary:
    """Have Claude write the summary. local_only documents are never part of
    it. Raises SummaryError or claude.ClaudeError."""
    settings = settings or get_settings()
    value = " ".join(value.split())
    if kind not in KINDS:
        raise SummaryError("A summary can be written for a tag or for a correspondent.")
    if not value:
        raise SummaryError("Name the tag or the correspondent.")
    docs, withheld = documents_for(conn, kind, value)
    if not docs:
        if withheld:
            raise SummaryError(f"All {withheld} matching document{'s are' if withheld != 1 else ' is'} local_only, "
                               "so nothing was sent to Claude.")
        raise SummaryError(f"No processed documents have the {kind} “{value}”.")

    # Every document goes in with what is already known about it (summary,
    # details). Its text is added as far as the request has room, shared evenly.
    heads, used, left_out = [], 0, 0
    for doc in docs:
        head = _head(doc)
        if heads and used + len(head) > settings.enrich_max_chars:
            left_out += 1
            continue
        heads.append((doc, head))
        used += len(head)
    room = max(0, settings.enrich_max_chars - used) // len(heads)
    per_document = min(settings.summary_chars_per_document, room)
    blocks, summary_only = [], 0
    for doc, head in heads:
        text = _text(conn, doc["id"], per_document) if per_document >= 300 or not doc["summary"] else ""
        if not text:
            summary_only += 1
        blocks.append((doc["id"], f'<document id="{doc["id"]}">\n{head}\n'
                       + (f"Text:\n{text}\n" if text else "Text: (not included; use the summary and details)\n")
                       + "</document>"))
    sent = [doc_id for doc_id, _ in blocks]

    prompt = prompts.load("summary")
    content = (f"Write the wiki page for the {kind} “{value}”.\n\n<documents>\n"
               + "\n\n".join(block for _, block in blocks) + "\n</documents>")
    params = claude.request_params(model=settings.model_strong, system=prompt.text, content=content,
                                   max_tokens=MAX_TOKENS, effort=settings.effort_strong)
    body = claude.complete(conn, purpose="summary", prompt=prompt, params=params, settings=settings)
    if not body.strip():
        raise claude.ClaudeError("Claude returned an empty page.")
    body, removed = markup.strip_unknown_citations(body, set(sent))

    notes = [f"Written from {len(sent)} document{'s' if len(sent) != 1 else ''}."]
    if withheld:
        notes.append(f"{withheld} local_only document{'s were' if withheld != 1 else ' was'} not sent to Claude "
                     f"and {'are' if withheld != 1 else 'is'} not covered.")
    if summary_only:
        notes.append(f"{summary_only} {'were' if summary_only != 1 else 'was'} read from the summary only: "
                     "there were too many to send in full.")
    if left_out:
        notes.append(f"{left_out} more did not fit in one request and {'are' if left_out != 1 else 'is'} not covered.")
    if removed:
        notes.append("Citations of documents Claude was not given were removed: "
                     + ", ".join(str(n) for n in removed) + ".")
    if "[?]" in body:
        notes.append("[?] marks text that could not be read in the scan.")
    return Summary(kind=kind, value=value, markdown=body.strip() + "\n", document_ids=sent, withheld=withheld,
                   note=" ".join(notes), model=settings.model_strong, prompt=prompt.label)
