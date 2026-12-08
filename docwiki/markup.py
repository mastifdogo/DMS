"""Markdown as Claude writes it in answers and summaries, where [[doc:123]]
cites a document. Rendering to HTML, and reading and checking the citations."""

from __future__ import annotations

import re
import sqlite3

from markdown_it import MarkdownIt
from markupsafe import Markup, escape

CITATION = re.compile(r"\[\[\s*doc:\s*(\d+)\s*(?:\|([^\[\]\n]*))?\]\]", re.IGNORECASE)


def _citation_rule(state, silent: bool) -> bool:
    if not state.src.startswith("[[", state.pos):
        return False
    match = CITATION.match(state.src, state.pos)
    if not match:
        return False
    if not silent:
        token = state.push("citation", "", 0)
        token.meta = {"id": int(match.group(1)), "label": " ".join((match.group(2) or "").split())}
    state.pos = match.end()
    return True


def _render_citation(self, tokens, idx, options, env) -> str:
    doc_id, label = tokens[idx].meta["id"], tokens[idx].meta["label"]
    conn: sqlite3.Connection | None = env.get("conn")
    row = conn.execute("SELECT title FROM documents WHERE id = ?", (doc_id,)).fetchone() if conn else None
    if row is None:
        return f'<span class="cite missing" title="No such document">{escape(label or f"document {doc_id}")}</span>'
    return (f'<a class="cite" href="/documents/{doc_id}" title="Document {doc_id}">'
            f'{escape(label or row["title"])}</a>')


def _markdown() -> MarkdownIt:
    # Raw HTML is shown as text, never passed through: the text comes from
    # Claude, which has read scanned documents.
    md = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable(["table", "strikethrough"])
    md.inline.ruler.before("link", "citation", _citation_rule)
    md.add_render_rule("citation", _render_citation)
    return md


_md = _markdown()


def render(conn: sqlite3.Connection, text: str) -> Markup:
    return Markup(_md.render(text or "", {"conn": conn}))


def cited(text: str) -> list[int]:
    """Ids of the documents a text cites, in order, as the renderer sees them (so not those in code)."""
    found: list[int] = []

    def walk(tokens) -> None:
        for token in tokens:
            if token.type == "citation":
                found.append(token.meta["id"])
            if token.children:
                walk(token.children)

    walk(_md.parse(text or "", {}))
    return list(dict.fromkeys(found))


def strip_unknown_citations(text: str, allowed: set[int]) -> tuple[str, list[int]]:
    """Remove citations of documents that were not given to the model."""
    removed: list[int] = []

    def replace(match: re.Match) -> str:
        if int(match.group(1)) in allowed:
            return match.group(0)
        removed.append(int(match.group(1)))
        return ""

    return CITATION.sub(replace, text), sorted(set(removed))
