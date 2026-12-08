"""The Ask page: find the pages that bear on a question (FTS5), then have
Claude answer from those alone, with citations. When they do not hold the
answer, the answer is "not found", never a guess.

Finding the pages takes three steps, because the index matches exact words:
the fast model first suggests other words the answer's document might use
(only the question is sent for that); documents and single pages are then
searched; and if Claude finds no answer in a first, narrow selection, it is
asked once more with a wider one."""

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

MAX_TOKENS = 16000
MAX_QUESTION = 1000
MAX_TERMS = 40
PAGE_HITS = 80
DEEP_EXTRA_DOCUMENTS = 4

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


class Terms(BaseModel):
    terms: list[str]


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


@dataclass
class Found:
    docs: list[sqlite3.Row]                 # best first; may be sent to Claude
    page_hits: dict[int, list[int]]         # document id -> matching page numbers, best first
    withheld: int                           # matching local_only documents, never sent


def terms(question: str) -> list[str]:
    words = [word.lower() for word in re.findall(r"\w+", question, flags=re.UNICODE)]
    kept = [word for word in words if word not in STOPWORDS and (len(word) > 2 or word.isdigit())]
    return list(dict.fromkeys(kept or [word for word in words if len(word) > 1]))


def _word(word: str) -> str:
    """A plural is searched by its stem as a prefix, so "invoices" also finds "invoice"."""
    stem = word[:-1] if len(word) > 4 and word.endswith("s") and not word.isdigit() else word
    return f'"{stem}"*' if len(stem) > 3 and not stem.isdigit() else f'"{stem}"'


def build_match(question: str, extra: list[str] | None = None) -> str | None:
    """An FTS5 query in which any of the question's words, or of the extra
    terms, may match. An extra term of several words must match as a phrase."""
    words = terms(question)
    parts = [_word(word) for word in words]
    seen = set(words)
    for term in extra or []:
        term_words = [word.lower() for word in re.findall(r"\w+", term, flags=re.UNICODE)][:4]
        if not term_words or " ".join(term_words) in seen or all(word in seen for word in term_words):
            continue
        seen.add(" ".join(term_words))
        parts.append(_word(term_words[0]) if len(term_words) == 1 else '"' + " ".join(term_words) + '"')
    return " OR ".join(parts[:MAX_TERMS]) or None


def expand(conn: sqlite3.Connection, question: str, settings: Settings) -> list[str]:
    """Other words the answer's document may use, suggested by the fast model.
    Only the question is sent. Any failure just means searching without them."""
    if not settings.ask_expand:
        return []
    try:
        claude.ensure_usable(conn, settings)
        prompt = prompts.load("ask_terms")
        params = claude.request_params(
            model=settings.model_fast, system=prompt.text, content=f"Question: {question}", max_tokens=4000,
            effort=settings.effort_fast, schema=anthropic.transform_schema(Terms))
        text = claude.complete(conn, purpose="ask_terms", prompt=prompt, params=params, settings=settings)
        return [" ".join(term.split())[:60] for term in Terms.model_validate_json(text).terms if term.strip()][:20]
    except (claude.ClaudeError, ValidationError):
        return []


def retrieve(conn: sqlite3.Connection, question: str, extra: list[str] | None = None, limit: int = 8) -> Found:
    """The documents most likely to hold the answer. Two searches are merged:
    whole documents (which also matches titles, summaries and tags) and single
    pages (which finds the one relevant page of a long document)."""
    match = build_match(question, extra)
    if not match:
        return Found([], {}, 0)
    try:
        doc_rows = conn.execute(
            "SELECT d.* FROM documents_fts JOIN documents d ON d.id = documents_fts.rowid"
            " WHERE documents_fts MATCH ? AND d.status = 'done'"
            " ORDER BY bm25(documents_fts, 10.0, 5.0, 1.0, 1.0, 5.0) LIMIT ?", (match, limit * 4)).fetchall()
        page_rows = conn.execute(
            "SELECT pages_fts.document_id, pages_fts.page_no, d.local_only FROM pages_fts"
            " JOIN documents d ON d.id = pages_fts.document_id"
            " WHERE pages_fts MATCH ? AND d.status = 'done' ORDER BY bm25(pages_fts) LIMIT ?",
            (match, PAGE_HITS)).fetchall()
    except sqlite3.OperationalError:
        return Found([], {}, 0)

    page_hits: dict[int, list[int]] = {}
    for row in page_rows:
        page_hits.setdefault(row["document_id"], []).append(row["page_no"])
    local_only = {row["id"] for row in doc_rows if row["local_only"]}
    local_only |= {row["document_id"] for row in page_rows if row["local_only"]}

    # Take turns between the two rankings, so neither crowds the other out.
    by_document = [row["id"] for row in doc_rows]
    by_page = list(page_hits)
    order: list[int] = []
    for i in range(max(len(by_document), len(by_page))):
        for ranking in (by_document, by_page):
            if i < len(ranking) and ranking[i] not in order and ranking[i] not in local_only:
                order.append(ranking[i])
    order = order[:limit]
    rows = {row["id"]: row for row in doc_rows}
    missing = [doc_id for doc_id in order if doc_id not in rows]
    if missing:
        rows.update({row["id"]: row for row in conn.execute(
            f"SELECT * FROM documents WHERE id IN ({','.join('?' * len(missing))})", missing)})
    return Found([rows[doc_id] for doc_id in order], {d: page_hits.get(d, []) for d in order}, len(local_only))


def _document_block(conn: sqlite3.Connection, doc: sqlite3.Row, hits: list[int], budget: int) -> tuple[str, bool]:
    """A document for the prompt, and whether any of it was left out. A long
    one is cut to its matching pages, each with the page before and after it."""
    pages = conn.execute(
        "SELECT page_no, raw_text, corrected_text FROM pages WHERE document_id = ? ORDER BY page_no",
        (doc["id"],)).fetchall()
    texts = {page["page_no"]: (page["corrected_text"] or page["raw_text"] or "").strip() for page in pages}
    cut = ""
    if sum(len(text) for text in texts.values()) > budget:
        wanted: list[int] = []
        for page_no in hits or sorted(texts):
            for near in (page_no, page_no - 1, page_no + 1) if hits else (page_no,):
                if near in texts and near not in wanted:
                    wanted.append(near)
        chosen, used = [], 0
        for page_no in wanted:
            if chosen and used + len(texts[page_no]) > budget:
                continue
            chosen.append(page_no)
            used += len(texts[page_no])
        texts = {page_no: texts[page_no][:budget] for page_no in sorted(chosen)}
        cut = f"\n[only pages {', '.join(str(n) for n in texts)} of {len(pages)} are included]"
    head = [f'<document id="{doc["id"]}">', f"Title: {doc['title']}", f"Date: {doc['document_date'] or 'unknown'}"]
    if doc["correspondent"]:
        head.append(f"Correspondent: {doc['correspondent']}")
    if doc["doc_type"]:
        head.append(f"Type: {doc['doc_type']}")
    body = "\n\n".join(f"[page {n}]\n{text}" for n, text in texts.items())
    return "\n".join(head) + f"\nText:\n{body}{cut}\n</document>", bool(cut)


def build(conn: sqlite3.Connection, question: str, found: Found, docs: list[sqlite3.Row], budget: int,
          settings: Settings):
    """The request, the prompt used, and whether any document was cut."""
    prompt = prompts.load("ask")
    blocks = [_document_block(conn, doc, found.page_hits.get(doc["id"], []), budget) for doc in docs]
    content = "<documents>\n" + "\n\n".join(block for block, _ in blocks) + f"\n</documents>\n\nQuestion: {question}"
    params = claude.request_params(model=settings.model_strong, system=prompt.text, content=content,
                                   max_tokens=MAX_TOKENS, effort=settings.effort_strong, schema=schema())
    return params, prompt, any(was_cut for _, was_cut in blocks)


def _store(conn: sqlite3.Connection, question: str, result: Result, model: str | None) -> Result:
    result.question_id = conn.execute(
        "INSERT INTO questions(created_at, question, status, answer, retrieved, cited, withheld, model, note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now(), question, result.status, result.answer, json.dumps(result.retrieved), json.dumps(result.cited),
         result.withheld, model, result.note or None)).lastrowid
    return result


def _call(conn: sqlite3.Connection, params: dict, prompt, settings: Settings) -> tuple[str, object]:
    """One question to Claude: ("ok", Answer), ("refused", why) or ("error", why)."""
    problem = ""
    for _attempt in (1, 2):   # an answer that is not valid JSON is asked for once more
        try:
            text = claude.complete(conn, purpose="ask", prompt=prompt, params=params, settings=settings)
            return "ok", Answer.model_validate_json(text)
        except ValidationError:
            problem = "Claude's answer could not be read. Try asking again."
        except claude.ClaudeRefused as exc:
            return "refused", str(exc)
        except claude.ClaudeTruncated:
            problem = "The answer was cut off before it was finished. Try a narrower question."
        except claude.ClaudeError as exc:
            return "error", f"Claude could not be asked: {exc}."
    return "error", problem


def ask(conn: sqlite3.Connection, question: str, settings: Settings | None = None) -> Result:
    """Answer one question and keep it in the history. Never raises for an
    API problem: the result says what happened."""
    settings = settings or get_settings()
    question = " ".join(question.split())[:MAX_QUESTION]
    limit = settings.ask_max_documents
    found = retrieve(conn, question, expand(conn, question, settings), limit + DEEP_EXTRA_DOCUMENTS)
    docs = found.docs[:limit]
    ids = [doc["id"] for doc in docs]
    if not docs:
        # Nothing to answer from, so nothing is sent and nothing is guessed.
        return _store(conn, question, Result(status="no_match", withheld=found.withheld), None)
    try:
        claude.ensure_usable(conn, settings)
    except claude.ClaudeError as exc:
        return _store(conn, question, Result(status="documents_only", retrieved=ids, withheld=found.withheld,
                                             note=str(exc)), None)

    params, prompt, was_cut = build(conn, question, found, docs, settings.ask_chars_per_document, settings)
    kind, value = _call(conn, params, prompt, settings)
    notes = []
    deeper = settings.ask_deep_chars_per_document > settings.ask_chars_per_document
    if kind == "ok" and not value.found and deeper and (was_cut or len(found.docs) > limit):
        # Not in the first selection, and there was more to read: look once more, wider.
        wide_params, _, _ = build(conn, question, found, found.docs, settings.ask_deep_chars_per_document, settings)
        wide_kind, wide_value = _call(conn, wide_params, prompt, settings)
        if wide_kind == "ok":
            value, docs, ids = wide_value, found.docs, [doc["id"] for doc in found.docs]
            if value.found:
                notes.append("Found on a second, wider reading of the matching documents.")

    common = dict(retrieved=ids, withheld=found.withheld)
    if kind == "refused":
        return _store(conn, question, Result(status="refused", note=value, **common), settings.model_strong)
    if kind == "error":
        return _store(conn, question, Result(status="error", note=value, **common), settings.model_strong)
    if not value.found or not value.answer.strip():
        return _store(conn, question, Result(status="not_found", answer=value.answer.strip(), **common),
                      settings.model_strong)

    answer, removed = wiki.strip_unknown_citations(value.answer.strip(), set(ids))
    cited = list(dict.fromkeys(link.document_id for link in wiki.links_in(answer) if link.document_id in ids))
    if removed:
        notes.append("Claude cited documents it was not given; those citations were removed.")
    if not cited:
        notes.append("This answer names no source document, so it cannot be checked. Treat it as unverified.")
    if "[?]" in answer:
        notes.append("[?] marks text that could not be read in the scan.")
    return _store(conn, question, Result(status="answered", answer=answer, cited=cited, note=" ".join(notes),
                                         **common), settings.model_strong)
