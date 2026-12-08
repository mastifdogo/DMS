"""The Ask page: find the documents that bear on a question (FTS5), then have
Claude answer from those documents only, with citations. When they do not
hold the answer, the answer is "not found", never a guess."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field

import anthropic
from pydantic import BaseModel, ValidationError

from . import claude, prompts, wiki
from .config import Settings, get_settings
from .db import now

MAX_DOCUMENTS = 8
CHARS_PER_DOCUMENT = 12000
MAX_TOKENS = 16000
MAX_QUESTION = 1000

# Words that say nothing about which document is meant (English and French).
STOPWORDS = frozenset("""
a about after all also am an and any are as at be been before but by can could did do does for from had has have how i
if in into is it its me my no not of on or our out so than that the their them then there these they this to up us was
we were what when where which who whom whose why will with would you your much many last first next
au aux avec ce ces cette dans de des du elle en est et il ils je la le les leur lui ma mais mes moi mon ne nos notre
nous on ou où par pas pour qu que quel quelle quelles quels qui sa se ses son sur ta te tes toi ton tu un une vos votre
vous y été être ai as avons avez ont suis es sommes êtes sont combien quand comment pourquoi quoi
""".split())


class Answer(BaseModel):
    found: bool
    answer: str


def schema() -> dict:
    return anthropic.transform_schema(Answer)


@dataclass
class Result:
    status: str                       # answered | not_found | no_match | documents_only | refused | error
    answer: str = ""
    retrieved: list[int] = field(default_factory=list)
    cited: list[int] = field(default_factory=list)
    withheld: int = 0
    note: str = ""
    question_id: int | None = None


def terms(question: str) -> list[str]:
    words = [word.lower() for word in re.findall(r"\w+", question, flags=re.UNICODE)]
    kept = [word for word in words if word not in STOPWORDS and (len(word) > 2 or word.isdigit())]
    return list(dict.fromkeys(kept or [word for word in words if len(word) > 1]))


def build_match(question: str) -> str | None:
    """Any of the question's words may match. A plural is searched by its stem
    as a prefix, so "invoices" also finds "invoice"."""
    parts = []
    for word in terms(question)[:24]:
        stem = word[:-1] if len(word) > 4 and word.endswith("s") and not word.isdigit() else word
        parts.append(f'"{stem}"*' if len(stem) > 3 and not stem.isdigit() else f'"{stem}"')
    return " OR ".join(parts) or None


def retrieve(conn: sqlite3.Connection, question: str, limit: int = MAX_DOCUMENTS) -> tuple[list[sqlite3.Row], int]:
    """The best-matching processed documents that may be sent to Claude, and
    how many matching documents were held back because they are local_only."""
    match = build_match(question)
    if not match:
        return [], 0
    try:
        rows = conn.execute(
            "SELECT d.*, snippet(documents_fts, -1, char(2), char(3), '…', 24) AS snippet"
            " FROM documents_fts JOIN documents d ON d.id = documents_fts.rowid"
            " WHERE documents_fts MATCH ? AND d.status = 'done'"
            " ORDER BY bm25(documents_fts, 10.0, 5.0, 1.0, 1.0, 5.0) LIMIT ?", (match, limit * 4)).fetchall()
    except sqlite3.OperationalError:
        return [], 0
    allowed = [row for row in rows if not row["local_only"]][:limit]
    return allowed, sum(1 for row in rows if row["local_only"])


def _document_block(conn: sqlite3.Connection, doc: sqlite3.Row, words: list[str]) -> str:
    """A document for the prompt. A long one is cut to the pages that mention
    the question's words most, kept in page order."""
    pages = conn.execute(
        "SELECT page_no, raw_text, corrected_text FROM pages WHERE document_id = ? ORDER BY page_no",
        (doc["id"],)).fetchall()
    texts = [(page["page_no"], (page["corrected_text"] or page["raw_text"] or "").strip()) for page in pages]
    if sum(len(text) for _, text in texts) > CHARS_PER_DOCUMENT:
        def hits(text: str) -> int:
            lowered = text.lower()
            return sum(lowered.count(word) for word in words)
        chosen, used = set(), 0
        for page_no, text in sorted(texts, key=lambda item: -hits(item[1])):
            if chosen and used + len(text) > CHARS_PER_DOCUMENT:
                continue
            chosen.add(page_no)
            used += len(text)
        texts = [(n, text[:CHARS_PER_DOCUMENT]) for n, text in texts if n in chosen]
        cut = f"\n[only pages {', '.join(str(n) for n, _ in texts)} of {len(pages)} are included]"
    else:
        cut = ""
    head = [f'<document id="{doc["id"]}">', f"Title: {doc['title']}", f"Date: {doc['document_date'] or 'unknown'}"]
    if doc["correspondent"]:
        head.append(f"Correspondent: {doc['correspondent']}")
    if doc["doc_type"]:
        head.append(f"Type: {doc['doc_type']}")
    body = "\n\n".join(f"[page {n}]\n{text}" for n, text in texts)
    return "\n".join(head) + f"\nText:\n{body}{cut}\n</document>"


def build(conn: sqlite3.Connection, question: str, docs: list[sqlite3.Row], settings: Settings):
    prompt = prompts.load("ask")
    words = terms(question)
    blocks = "\n\n".join(_document_block(conn, doc, words) for doc in docs)
    content = f"<documents>\n{blocks}\n</documents>\n\nQuestion: {question}"
    params = claude.request_params(model=settings.model_strong, system=prompt.text, content=content,
                                   max_tokens=MAX_TOKENS, effort=settings.effort_strong, schema=schema())
    return params, prompt


def _store(conn: sqlite3.Connection, question: str, result: Result, model: str | None) -> Result:
    result.question_id = conn.execute(
        "INSERT INTO questions(created_at, question, status, answer, retrieved, cited, withheld, model, note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now(), question, result.status, result.answer, json.dumps(result.retrieved), json.dumps(result.cited),
         result.withheld, model, result.note or None)).lastrowid
    return result


def ask(conn: sqlite3.Connection, question: str, settings: Settings | None = None) -> Result:
    """Answer one question and keep it in the history. Never raises for an
    API problem: the result says what happened."""
    settings = settings or get_settings()
    question = " ".join(question.split())[:MAX_QUESTION]
    docs, withheld = retrieve(conn, question)
    ids = [doc["id"] for doc in docs]
    if not docs:
        # Nothing to answer from, so nothing is sent and nothing is guessed.
        return _store(conn, question, Result(status="no_match", withheld=withheld), None)

    try:
        claude.ensure_usable(conn, settings)
    except claude.ClaudeError as exc:
        return _store(conn, question, Result(status="documents_only", retrieved=ids, withheld=withheld,
                                             note=str(exc)), None)

    params, prompt = build(conn, question, docs, settings)
    parsed, problem = None, ""
    for _attempt in (1, 2):   # an answer that is not valid JSON is asked for once more
        try:
            text = claude.complete(conn, purpose="ask", prompt=prompt, params=params, settings=settings)
            parsed = Answer.model_validate_json(text)
            break
        except ValidationError:
            problem = "Claude's answer could not be read. Try asking again."
        except claude.ClaudeRefused as exc:
            return _store(conn, question, Result(status="refused", retrieved=ids, withheld=withheld, note=str(exc)),
                          settings.model_strong)
        except claude.ClaudeTruncated:
            problem = "The answer was cut off before it was finished. Try a narrower question."
        except claude.ClaudeError as exc:
            problem = f"Claude could not be asked: {exc}."
            break
    if parsed is None:
        return _store(conn, question, Result(status="error", retrieved=ids, withheld=withheld, note=problem),
                      settings.model_strong)

    if not parsed.found or not parsed.answer.strip():
        return _store(conn, question, Result(status="not_found", answer=parsed.answer.strip(), retrieved=ids,
                                             withheld=withheld), settings.model_strong)
    answer, removed = wiki.strip_unknown_citations(parsed.answer.strip(), set(ids))
    cited = [link.document_id for link in wiki.links_in(answer) if link.document_id in ids]
    notes = []
    if removed:
        notes.append("Claude cited documents it was not given; those citations were removed.")
    if not cited:
        notes.append("This answer names no source document, so it cannot be checked. Treat it as unverified.")
    if "[?]" in answer:
        notes.append("[?] marks text that could not be read in the scan.")
    return _store(conn, question, Result(status="answered", answer=answer, retrieved=ids, cited=cited,
                                         withheld=withheld, note=" ".join(notes)), settings.model_strong)
