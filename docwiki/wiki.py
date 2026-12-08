"""Wiki pages: Markdown with [[doc:123]] and [[Page title]] links, backlinks,
and summary pages drafted by Claude for a tag or a correspondent."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from urllib.parse import quote

from markdown_it import MarkdownIt
from markupsafe import Markup, escape

from . import claude, prompts
from .config import Settings, get_settings
from .db import now

MAX_TITLE = 120
DRAFT_MAX_TOKENS = 16000
DOC_LINK = re.compile(r"doc:\s*(\d+)", re.IGNORECASE)


class WikiError(Exception):
    """Something the person can fix: shown to them as is."""


@dataclass(frozen=True)
class Link:
    document_id: int | None      # [[doc:12]]
    title: str | None            # [[Some page]]
    label: str | None            # [[target|label]]


def parse_link(inner: str) -> Link | None:
    target, _, label = inner.partition("|")
    target, label = " ".join(target.split()), " ".join(label.split()) or None
    if not target:
        return None
    match = DOC_LINK.fullmatch(target)
    if match:
        return Link(document_id=int(match.group(1)), title=None, label=label)
    return Link(document_id=None, title=target[:MAX_TITLE], label=label)


def _wikilink_rule(state, silent: bool) -> bool:
    if not state.src.startswith("[[", state.pos):
        return False
    end = state.src.find("]]", state.pos + 2)
    if end < 0:
        return False
    inner = state.src[state.pos + 2:end]
    if "\n" in inner or "[" in inner or parse_link(inner) is None:
        return False
    if not silent:
        token = state.push("wikilink", "", 0)
        token.content = inner
    state.pos = end + 2
    return True


def _render_wikilink(self, tokens, idx, options, env) -> str:
    link = parse_link(tokens[idx].content)
    conn: sqlite3.Connection | None = env.get("conn")
    if link.document_id is not None:
        row = conn.execute("SELECT title FROM documents WHERE id = ?", (link.document_id,)).fetchone() if conn else None
        if row is None:
            return f'<span class="wl missing" title="No such document">{escape(link.label or f"document {link.document_id}")}</span>'
        return (f'<a class="wl doc-link" href="/documents/{link.document_id}" title="Document {link.document_id}">'
                f'{escape(link.label or row["title"])}</a>')
    row = conn.execute("SELECT id FROM wiki_pages WHERE title = ?", (link.title,)).fetchone() if conn else None
    text = escape(link.label or link.title)
    if row is None:
        return (f'<a class="wl new" href="/wiki/new?title={quote(link.title)}" '
                f'title="This page does not exist yet">{text}</a>')
    return f'<a class="wl" href="/wiki/{row["id"]}">{text}</a>'


def _markdown() -> MarkdownIt:
    # Raw HTML in a page is shown as text, never passed through: page bodies
    # can come from Claude, which has read scanned documents.
    md = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable(["table", "strikethrough"])
    md.inline.ruler.before("link", "wikilink", _wikilink_rule)
    md.add_render_rule("wikilink", _render_wikilink)
    return md


_md = _markdown()


def render(conn: sqlite3.Connection, body: str) -> Markup:
    return Markup(_md.render(body or "", {"conn": conn}))


def links_in(body: str) -> list[Link]:
    """Every wiki link in a body, as the renderer sees them (so not those in code)."""
    found: list[Link] = []

    def walk(tokens) -> None:
        for token in tokens:
            if token.type == "wikilink":
                found.append(parse_link(token.content))
            if token.children:
                walk(token.children)

    walk(_md.parse(body or "", {}))
    return list(dict.fromkeys(found))


def clean_title(title: str) -> str:
    title = " ".join(title.split())
    if not title:
        raise WikiError("Give the page a title.")
    if len(title) > MAX_TITLE:
        raise WikiError(f"The title is longer than {MAX_TITLE} characters.")
    if any(ch in title for ch in "[]|") or DOC_LINK.fullmatch(title):
        raise WikiError("A title cannot contain [, ] or |, or look like doc:123: it could not be linked to.")
    return title


def get(conn: sqlite3.Connection, page_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM wiki_pages WHERE id = ?", (page_id,)).fetchone()


def by_title(conn: sqlite3.Connection, title: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM wiki_pages WHERE title = ?", (" ".join(title.split()),)).fetchone()


def _index(conn: sqlite3.Connection, page_id: int, title: str, body: str) -> None:
    conn.execute("DELETE FROM wiki_links WHERE page_id = ?", (page_id,))
    conn.executemany("INSERT INTO wiki_links(page_id, document_id, target_title) VALUES (?, ?, ?)",
                     [(page_id, link.document_id, link.title) for link in links_in(body)])
    conn.execute("DELETE FROM wiki_fts WHERE rowid = ?", (page_id,))
    conn.execute("INSERT INTO wiki_fts(rowid, title, body) VALUES (?, ?, ?)", (page_id, title, body))


LINK_TEXT = re.compile(r"\[\[([^\[\]\n]+)\]\]")


def retarget(body: str, old_title: str, new_title: str) -> str:
    """Rewrite [[old title]] links as [[new title]], keeping any |label."""
    def replace(match: re.Match) -> str:
        link = parse_link(match.group(1))
        if link is None or link.title is None or link.title.lower() != old_title.lower():
            return match.group(0)
        return f"[[{new_title}|{link.label}]]" if link.label else f"[[{new_title}]]"

    return LINK_TEXT.sub(replace, body)


def _follow_rename(conn: sqlite3.Connection, page_id: int, old_title: str, new_title: str) -> None:
    """A renamed page keeps its incoming links: every page that links to the
    old title is rewritten to link to the new one."""
    rows = conn.execute(
        "SELECT id, title, body FROM wiki_pages WHERE id != ? AND id IN"
        " (SELECT page_id FROM wiki_links WHERE target_title = ?)", (page_id, old_title)).fetchall()
    for row in rows:
        body = retarget(row["body"], old_title, new_title)
        conn.execute("UPDATE wiki_pages SET body = ? WHERE id = ?", (body, row["id"]))
        _index(conn, row["id"], row["title"], body)


def save(conn: sqlite3.Connection, *, title: str, body: str, page_id: int | None = None, is_draft: bool | None = None,
         drafted_by: str | None = None, draft_source: str | None = None, draft_note: str | None = None) -> int:
    """Create a page, or update the one with `page_id`. Links and the search
    index follow in the same transaction."""
    title = clean_title(title)
    body = body.replace("\r\n", "\n").strip() + "\n"
    conn.execute("BEGIN IMMEDIATE")
    try:
        other = by_title(conn, title)
        if other is not None and other["id"] != page_id:
            raise WikiError(f"There is already a page called “{other['title']}”.")
        if page_id is None:
            page_id = conn.execute(
                "INSERT INTO wiki_pages(title, body, is_draft, drafted_by, draft_source, draft_note, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (title, body, 1 if is_draft else 0, drafted_by, draft_source, draft_note, now(), now())).lastrowid
        else:
            previous = get(conn, page_id)
            if previous is not None and previous["title"] != title:
                _follow_rename(conn, page_id, previous["title"], title)
                body = retarget(body, previous["title"], title)   # a page's links to itself
            conn.execute("UPDATE wiki_pages SET title = ?, body = ?, updated_at = ? WHERE id = ?",
                         (title, body, now(), page_id))
            if is_draft is not None:
                conn.execute("UPDATE wiki_pages SET is_draft = ? WHERE id = ?", (1 if is_draft else 0, page_id))
        _index(conn, page_id, title, body)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return page_id


def publish(conn: sqlite3.Connection, page_id: int) -> None:
    conn.execute("UPDATE wiki_pages SET is_draft = 0, updated_at = ? WHERE id = ?", (now(), page_id))


def delete(conn: sqlite3.Connection, page_id: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM wiki_fts WHERE rowid = ?", (page_id,))
        conn.execute("DELETE FROM wiki_pages WHERE id = ?", (page_id,))   # its links go with it
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def pages_linking_to_page(conn: sqlite3.Connection, title: str, exclude_id: int | None = None) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT DISTINCT p.id, p.title, p.is_draft FROM wiki_links l JOIN wiki_pages p ON p.id = l.page_id"
        " WHERE l.target_title = ? AND p.id IS NOT ? ORDER BY p.title", (title, exclude_id)).fetchall()


def pages_linking_to_document(conn: sqlite3.Connection, document_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT DISTINCT p.id, p.title, p.is_draft FROM wiki_links l JOIN wiki_pages p ON p.id = l.page_id"
        " WHERE l.document_id = ? ORDER BY p.title", (document_id,)).fetchall()


def documents_on_page(conn: sqlite3.Connection, page_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT DISTINCT d.id, d.title, d.document_date, d.created_at, d.correspondent, d.doc_type"
        " FROM wiki_links l JOIN documents d ON d.id = l.document_id WHERE l.page_id = ?"
        " ORDER BY COALESCE(d.document_date, d.created_at) DESC", (page_id,)).fetchall()


def wanted(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Titles that pages link to but that do not exist yet."""
    return conn.execute(
        "SELECT l.target_title AS title, COUNT(DISTINCT l.page_id) AS pages FROM wiki_links l"
        " WHERE l.target_title IS NOT NULL AND NOT EXISTS (SELECT 1 FROM wiki_pages p WHERE p.title = l.target_title)"
        " GROUP BY l.target_title ORDER BY pages DESC, title LIMIT 50").fetchall()


def search(conn: sqlite3.Connection, match: str | None, limit: int = 5) -> list[sqlite3.Row]:
    if not match:
        return []
    try:
        return conn.execute(
            "SELECT p.id, p.title, p.is_draft, snippet(wiki_fts, 1, char(2), char(3), '…', 24) AS snippet"
            " FROM wiki_fts JOIN wiki_pages p ON p.id = wiki_fts.rowid WHERE wiki_fts MATCH ?"
            " ORDER BY bm25(wiki_fts, 10.0, 1.0) LIMIT ?", (match, limit)).fetchall()
    except sqlite3.OperationalError:
        return []


# ---- drafts written by Claude -------------------------------------------------

KINDS = {"tag": "tag", "correspondent": "correspondent"}


def draft_documents(conn: sqlite3.Connection, kind: str, value: str) -> tuple[list[sqlite3.Row], int]:
    """The documents a draft may be written from, oldest first, and how many
    were held back because they are local_only."""
    if kind == "tag":
        where = ("EXISTS (SELECT 1 FROM document_tags dt JOIN tags t ON t.id = dt.tag_id"
                 " WHERE dt.document_id = d.id AND t.name = ?)")
    elif kind == "correspondent":
        where = "d.correspondent = ? COLLATE NOCASE"
    else:
        raise WikiError("A page can be drafted for a tag or for a correspondent.")
    rows = conn.execute(
        f"SELECT d.* FROM documents d WHERE d.status = 'done' AND {where}"
        " ORDER BY COALESCE(d.document_date, substr(d.created_at, 1, 10)), d.id", (value,)).fetchall()
    return [row for row in rows if not row["local_only"]], sum(1 for row in rows if row["local_only"])


def _document_head(doc: sqlite3.Row) -> str:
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


def _document_text(conn: sqlite3.Connection, document_id: int, budget: int) -> str:
    pages = conn.execute(
        "SELECT raw_text, corrected_text FROM pages WHERE document_id = ? ORDER BY page_no", (document_id,)).fetchall()
    text = "\n\n".join((page["corrected_text"] or page["raw_text"] or "").strip() for page in pages).strip()
    if len(text) > budget:
        text = text[:budget].rsplit(None, 1)[0] + "\n[text cut here]"
    return text


def free_title(conn: sqlite3.Connection, wanted_title: str) -> str:
    """A draft never takes over an existing page: it gets a title of its own."""
    title, n = wanted_title, 1
    while by_title(conn, title) is not None:
        n += 1
        title = f"{wanted_title[:MAX_TITLE - 12]} (draft {n})"
    return title


def strip_unknown_citations(body: str, allowed: set[int]) -> tuple[str, list[int]]:
    """Remove [[doc:N]] links to documents that were not given to the model."""
    removed: list[int] = []

    def replace(match: re.Match) -> str:
        link = parse_link(match.group(1))
        if link and link.document_id is not None and link.document_id not in allowed:
            removed.append(link.document_id)
            return ""
        return match.group(0)

    return LINK_TEXT.sub(replace, body), sorted(set(removed))


def draft(conn: sqlite3.Connection, kind: str, value: str, settings: Settings | None = None) -> int:
    """Have Claude write a summary page for a tag or a correspondent and save
    it as a draft. local_only documents are never part of it. Returns the page id."""
    settings = settings or get_settings()
    value = " ".join(value.split())
    if not value:
        raise WikiError("Choose a tag or a correspondent.")
    docs, withheld = draft_documents(conn, kind, value)
    if not docs:
        if withheld:
            raise WikiError(f"All {withheld} matching document{'s are' if withheld != 1 else ' is'} local_only, "
                            "so nothing was sent to Claude.")
        raise WikiError(f"No processed documents have the {kind} “{value}”.")

    # Every document goes in with what is already known about it (summary,
    # details). Its text is added as far as the request has room, shared evenly.
    heads, used, left_out = [], 0, 0
    for doc in docs:
        head = _document_head(doc)
        if heads and used + len(head) > settings.enrich_max_chars:
            left_out += 1
            continue
        heads.append((doc, head))
        used += len(head)
    room = max(0, settings.enrich_max_chars - used) // len(heads)
    per_document = min(settings.draft_chars_per_document, room)
    blocks, summary_only = [], 0
    for doc, head in heads:
        text = _document_text(conn, doc["id"], per_document) if per_document >= 300 or not doc["summary"] else ""
        if not text:
            summary_only += 1
        blocks.append((doc["id"], f'<document id="{doc["id"]}">\n{head}\n'
                       + (f"Text:\n{text}\n" if text else "Text: (not included; use the summary and details)\n")
                       + "</document>"))
    sent = {doc_id for doc_id, _ in blocks}

    prompt = prompts.load("wiki_draft")
    content = (f"Write the wiki page for the {kind} “{value}”.\n\n<documents>\n"
               + "\n\n".join(block for _, block in blocks) + "\n</documents>")
    params = claude.request_params(model=settings.model_strong, system=prompt.text, content=content,
                                   max_tokens=DRAFT_MAX_TOKENS, effort=settings.effort_strong)
    body = claude.complete(conn, purpose="wiki_draft", prompt=prompt, params=params, settings=settings)
    if not body.strip():
        raise claude.ClaudeError("Claude returned an empty page.")
    body, removed = strip_unknown_citations(body, sent)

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
        notes.append("Links to documents Claude was not given were removed: "
                     + ", ".join(str(n) for n in removed) + ".")
    if "[?]" in body:
        notes.append("[?] marks text that could not be read in the scan.")
    return save(conn, title=free_title(conn, value[:1].upper() + value[1:]), body=body, is_draft=True,
                drafted_by=f"{settings.model_strong}, prompt {prompt.label}", draft_source=f"{kind}: {value}",
                draft_note=" ".join(notes))
