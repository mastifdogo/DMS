"""Connected servers: other programs with an API token (the wiki, Ledger, …)
publish a manifest saying what they do, which documents they want and which
details they need from each. DMS then:

- suggests sending a document to a server when the document matches what the
  server says it accepts (by type, tag, correspondent or keyword; no API call,
  so suggestions cost nothing), and
- when a person sends a document, pulls the declared details out of it and
  queues the document with those details for the server to collect.

Details that are already in the catalogue (title, date, correspondent, …) are
copied. The others are read by Claude in one call per delivery, never for a
local_only document."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date
from typing import Any, Literal, Optional

import anthropic
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model, field_validator, model_validator

from . import claude, enrich, ingest, jobs, prompts
from .config import Settings, get_settings
from .db import now

MAX_TOKENS = 8000

FieldType = Literal["string", "text", "number", "integer", "boolean", "date", "amount", "list"]

# Details copied from the catalogue as they are. Anything else is read by Claude.
CATALOGUE_SOURCES = ("title", "summary", "document_date", "correspondent", "doc_type", "tags", "original_name",
                     "page_count", "created_at")
ENTITY_TYPES = ("person", "organization", "place", "amount", "reference_number")
STATUSES = ("preparing", "ready", "collected", "failed")

_Short = Field(max_length=100)


class FieldSpec(BaseModel):
    """One detail the server wants with each document."""
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", description="The key it has in `data`")
    type: FieldType = Field("string", description="string, text (longer), number, integer, boolean, date "
                                                  "(YYYY-MM-DD), amount ({value, currency}) or list (of strings)")
    description: str = Field("", max_length=500, description="What it is, as you would explain it to a person. "
                                                             "Claude reads this when it fills the field in.")
    source: Optional[str] = Field(None, description="Copy it from the catalogue instead of having Claude read it: "
                                                    + ", ".join(CATALOGUE_SOURCES)
                                                    + ", or entities:<type> (" + ", ".join(ENTITY_TYPES) + ")")
    choices: Optional[list[str]] = Field(None, max_length=50, description="The only values allowed (string fields)")

    @field_validator("source")
    @classmethod
    def _source(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value in CATALOGUE_SOURCES:
            return value
        kind, _, entity = value.partition(":")
        if kind == "entities" and entity in ENTITY_TYPES:
            return value
        raise ValueError(f"unknown source {value!r}: use one of {', '.join(CATALOGUE_SOURCES)} "
                         f"or entities:<{'|'.join(ENTITY_TYPES)}>")

    @model_validator(mode="after")
    def _choices(self) -> "FieldSpec":
        if self.choices is not None and self.type != "string":
            raise ValueError(f"field {self.name}: choices are for string fields only")
        if self.source is None and not self.description.strip():
            raise ValueError(f"field {self.name}: give a description, so Claude knows what to look for")
        return self


class Accepts(BaseModel):
    """Which documents the server is interested in. A document that matches
    any of these is suggested; the more it matches, the higher it ranks."""
    model_config = ConfigDict(extra="forbid")

    doc_types: list[str] = Field(default_factory=list, max_length=50, description="such as invoice, receipt")
    tags: list[str] = Field(default_factory=list, max_length=50)
    correspondents: list[str] = Field(default_factory=list, max_length=100)
    keywords: list[str] = Field(default_factory=list, max_length=100,
                                description="Words or phrases looked for in the document's text")

    @field_validator("doc_types", "tags", "correspondents", "keywords")
    @classmethod
    def _clean(cls, values: list[str]) -> list[str]:
        cleaned = [" ".join(value.split())[:100] for value in values]
        return list(dict.fromkeys(value for value in cleaned if value))


class Manifest(BaseModel):
    """What a connected server does and what it wants with a document."""
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100, description="Shown to people, such as Ledger")
    description: str = Field("", max_length=2000, description="What the server does with the documents it gets")
    accepts: Accepts = Field(default_factory=Accepts)
    fields: list[FieldSpec] = Field(default_factory=list, max_length=50)
    include_text: bool = Field(True, description="Send each page's text with the document; false sends only its "
                                                 "catalogue entry and links")

    @field_validator("fields")
    @classmethod
    def _unique(cls, fields: list[FieldSpec]) -> list[FieldSpec]:
        names = [spec.name for spec in fields]
        if len(names) != len(set(names)):
            raise ValueError("field names must be unique")
        return fields


# ---- manifests --------------------------------------------------------------------

def publish(conn: sqlite3.Connection, token_id: int, manifest: Manifest) -> None:
    conn.execute(
        "INSERT INTO server_capabilities(token_id, manifest, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT(token_id) DO UPDATE SET manifest = excluded.manifest, updated_at = excluded.updated_at",
        (token_id, manifest.model_dump_json(), now()))


def withdraw(conn: sqlite3.Connection, token_id: int) -> bool:
    return conn.execute("DELETE FROM server_capabilities WHERE token_id = ?", (token_id,)).rowcount > 0


def servers(conn: sqlite3.Connection) -> list[dict]:
    """Every server that has published a manifest, by token name."""
    rows = conn.execute(
        "SELECT t.id, t.name, c.manifest, c.updated_at FROM server_capabilities c"
        " JOIN api_tokens t ON t.id = c.token_id ORDER BY t.name").fetchall()
    return [{"token_id": row["id"], "server": row["name"], "updated_at": row["updated_at"],
             "manifest": Manifest.model_validate_json(row["manifest"])} for row in rows]


def server(conn: sqlite3.Connection, name: str) -> dict | None:
    return next((entry for entry in servers(conn) if entry["server"] == name), None)


def manifest_of(conn: sqlite3.Connection, token_id: int) -> tuple[Manifest, str] | None:
    row = conn.execute("SELECT manifest, updated_at FROM server_capabilities WHERE token_id = ?",
                       (token_id,)).fetchone()
    return (Manifest.model_validate_json(row["manifest"]), row["updated_at"]) if row else None


# ---- suggestions ------------------------------------------------------------------

def _text(conn: sqlite3.Connection, doc: sqlite3.Row) -> str:
    pages = conn.execute("SELECT COALESCE(corrected_text, raw_text) FROM pages WHERE document_id = ?",
                         (doc["id"],)).fetchall()
    return "\n".join([doc["title"] or "", doc["summary"] or ""] + [page[0] or "" for page in pages])


def match(manifest: Manifest, doc: sqlite3.Row, tags: list[str], text: str) -> tuple[int, list[str]]:
    """How well a document fits what a server accepts: a score (0: not at all)
    and the reasons, in words a person can check."""
    accepts, score, reasons = manifest.accepts, 0, []
    doc_type = (doc["doc_type"] or "").casefold()
    if doc_type and doc_type in {value.casefold() for value in accepts.doc_types}:
        score += 3
        reasons.append(f"its type is {doc['doc_type']}")
    correspondent = (doc["correspondent"] or "").casefold()
    if correspondent and correspondent in {value.casefold() for value in accepts.correspondents}:
        score += 3
        reasons.append(f"it is from {doc['correspondent']}")
    wanted_tags = {value.casefold() for value in accepts.tags}
    for tag in tags:
        if tag.casefold() in wanted_tags:
            score += 2
            reasons.append(f"it is tagged {tag}")
    folded = text.casefold()
    found = [word for word in accepts.keywords
             if re.search(r"(?<!\w)" + re.escape(word.casefold()) + r"(?!\w)", folded)]
    if found:
        score += min(len(found), 3)
        reasons.append("it mentions " + ", ".join(f"“{word}”" for word in found[:5]))
    return score, reasons


def suggestions(conn: sqlite3.Connection, doc: sqlite3.Row) -> list[dict]:
    """Servers this document seems to be for, best first. A server the
    document was already sent to is left out."""
    if doc["status"] != "done":
        return []
    sent = {row[0] for row in conn.execute(
        "SELECT token_id FROM deliveries WHERE document_id = ? AND status != 'failed'", (doc["id"],))}
    tags, text, found = ingest.get_tags(conn, doc["id"]), _text(conn, doc), []
    for entry in servers(conn):
        if entry["token_id"] in sent:
            continue
        score, reasons = match(entry["manifest"], doc, tags, text)
        if score:
            found.append({"server": entry["server"], "name": entry["manifest"].name,
                          "description": entry["manifest"].description, "score": score, "reasons": reasons})
    return sorted(found, key=lambda item: (-item["score"], item["server"]))


# ---- sending ----------------------------------------------------------------------

class SendError(Exception):
    """`status` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def send(conn: sqlite3.Connection, document_id: int, server_name: str, requested_by: str) -> int:
    """Queue a document for a server; the worker fills in its details. Returns
    the delivery's id. A delivery still being prepared is not made twice."""
    entry = server(conn, server_name)
    if entry is None:
        raise SendError(f"no connected server named {server_name!r} has published what it accepts", 404)
    doc = conn.execute("SELECT status FROM documents WHERE id = ?", (document_id,)).fetchone()
    if doc is None:
        raise SendError("No such document", 404)
    if doc["status"] != "done":
        raise SendError("the document has not been processed yet", 409)
    waiting = conn.execute("SELECT id FROM deliveries WHERE token_id = ? AND document_id = ? AND status = 'preparing'",
                           (entry["token_id"], document_id)).fetchone()
    if waiting:
        return waiting["id"]
    delivery_id = conn.execute(
        "INSERT INTO deliveries(token_id, document_id, manifest, requested_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (entry["token_id"], document_id, entry["manifest"].model_dump_json(), requested_by, now())).lastrowid
    jobs.enqueue(conn, "deliver", {"delivery_id": delivery_id})
    return delivery_id


def _catalogue_value(conn: sqlite3.Connection, doc: sqlite3.Row, spec: FieldSpec) -> Any:
    if spec.source == "tags":
        value: Any = ingest.get_tags(conn, doc["id"])
    elif spec.source.startswith("entities:"):
        kind = spec.source.split(":", 1)[1]
        value = [entity["value"] for entity in json.loads(doc["entities"] or "[]") if entity.get("type") == kind]
    else:
        value = doc[spec.source]
    if isinstance(value, list) and spec.type != "list":
        value = value[0] if value else None
    if value == "":
        value = None
    return value


_AMOUNT = create_model("Amount", value=(float, ...), currency=(Optional[str], None))


def _python_type(spec: FieldSpec):
    if spec.choices:
        return Literal[tuple(spec.choices)]
    return {"string": str, "text": str, "number": float, "integer": int, "boolean": bool, "date": str,
            "amount": _AMOUNT, "list": list[str]}[spec.type]


def _schema(specs: list[FieldSpec]) -> tuple[type[BaseModel], dict]:
    model = create_model("Fields", **{spec.name: (Optional[_python_type(spec)], ...) for spec in specs})
    return model, anthropic.transform_schema(model)


def _describe(specs: list[FieldSpec]) -> str:
    lines = []
    for spec in specs:
        kind = {"date": "date as YYYY-MM-DD", "amount": "amount: value as a number, currency as an ISO code",
                "list": "list of strings"}.get(spec.type, spec.type)
        extra = f" One of: {', '.join(spec.choices)}." if spec.choices else ""
        lines.append(f"- `{spec.name}` ({kind}): {spec.description.strip()}{extra}")
    return "\n".join(lines)


def _clean(spec: FieldSpec, value: Any) -> tuple[Any, str | None]:
    """A value as the server will get it, or None and the reason."""
    if value is None:
        return None, None
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if spec.type == "date":
        try:
            return date.fromisoformat(str(value).strip()).isoformat(), None
        except ValueError:
            return None, f"{spec.name}: {value!r} is not a date"
    if isinstance(value, str) and "[?]" in value and spec.type in ("number", "integer", "date", "amount"):
        return None, f"{spec.name}: not readable in the scan"
    return value, None


def extract(conn: sqlite3.Connection, doc: sqlite3.Row, manifest: Manifest,
            settings: Settings | None = None) -> tuple[dict, list[str]]:
    """The details a server asked for, and notes on what could not be filled in.
    Raises claude.ClaudeError for a failure worth trying again later."""
    settings = settings or get_settings()
    data: dict[str, Any] = {}
    notes: list[str] = []
    to_read = []
    for spec in manifest.fields:
        if spec.source:
            data[spec.name], note = _clean(spec, _catalogue_value(conn, doc, spec))
            notes += [note] if note else []
        else:
            data[spec.name] = None
            to_read.append(spec)
    if not to_read:
        return data, notes
    names = ", ".join(spec.name for spec in to_read)
    if doc["local_only"]:
        return data, notes + [f"Not filled in: {names}. The document is local_only, so it was not sent to Claude."]

    prompt = prompts.load("fields")
    model, schema = _schema(to_read)
    text, cut = enrich.document_text(conn, doc["id"], settings.enrich_max_chars)
    content = (f"The program that will receive this document: {manifest.name}. {manifest.description}\n\n"
               f"Fields to fill in:\n{_describe(to_read)}\n\n"
               f"Document: {doc['title']} ({doc['doc_type'] or 'type unknown'}"
               f"{', from ' + doc['correspondent'] if doc['correspondent'] else ''})\n\n"
               f"<document>\n{text}\n</document>")
    params = claude.request_params(model=settings.model_fast, system=prompt.text, content=content,
                                   max_tokens=MAX_TOKENS, effort=settings.effort_fast, schema=schema)
    try:
        answer = model.model_validate_json(claude.complete(conn, purpose="fields", prompt=prompt, params=params,
                                                           document_id=doc["id"], settings=settings))
    except (claude.ClaudeUnavailable, claude.SpendCapReached, claude.ClaudeRefused, claude.ClaudeTruncated) as exc:
        return data, notes + [f"Not filled in: {names}. Claude could not read them: {exc}."]
    except ValidationError:
        return data, notes + [f"Not filled in: {names}. Claude's answer was not in the expected form."]
    for spec in to_read:
        data[spec.name], note = _clean(spec, getattr(answer, spec.name))
        notes += [note] if note else []
    if cut:
        notes.append(cut)
    return data, notes


def prepare(conn: sqlite3.Connection, delivery_id: int, settings: Settings | None = None) -> None:
    """The worker's step: fill in a delivery's details and make it ready."""
    row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    if row is None or row["status"] != "preparing":
        return
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (row["document_id"],)).fetchone()
    data, notes = extract(conn, doc, Manifest.model_validate_json(row["manifest"]), settings)
    conn.execute("UPDATE deliveries SET status = 'ready', data = ?, notes = ?, ready_at = ? WHERE id = ?",
                 (json.dumps(data, ensure_ascii=False), json.dumps(notes, ensure_ascii=False), now(), delivery_id))


def give_up(conn: sqlite3.Connection, delivery_id: int, error: str) -> None:
    """After the last attempt: the document still goes, without the details Claude would have read."""
    row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    if row is None or row["status"] != "preparing":
        return
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (row["document_id"],)).fetchone()
    manifest = Manifest.model_validate_json(row["manifest"])
    try:
        data = {spec.name: _clean(spec, _catalogue_value(conn, doc, spec))[0] if spec.source else None
                for spec in manifest.fields}
    except Exception:
        conn.execute("UPDATE deliveries SET status = 'failed', error = ? WHERE id = ?", (error, delivery_id))
        return
    missing = ", ".join(spec.name for spec in manifest.fields if not spec.source)
    conn.execute("UPDATE deliveries SET status = 'ready', data = ?, notes = ?, error = ?, ready_at = ? WHERE id = ?",
                 (json.dumps(data, ensure_ascii=False),
                  json.dumps([f"Not filled in: {missing}. Reading them failed: {error}."], ensure_ascii=False),
                  error, now(), delivery_id))


def collected(conn: sqlite3.Connection, delivery_id: int, token_id: int, reply: str) -> bool:
    row = conn.execute("SELECT status FROM deliveries WHERE id = ? AND token_id = ?",
                       (delivery_id, token_id)).fetchone()
    if row is None:
        return False
    if row["status"] == "ready":
        conn.execute("UPDATE deliveries SET status = 'collected', collected_at = ?, reply = ? WHERE id = ?",
                     (now(), reply, delivery_id))
    return True


def for_document(conn: sqlite3.Connection, document_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT d.*, t.name AS server FROM deliveries d JOIN api_tokens t ON t.id = d.token_id"
        " WHERE d.document_id = ? ORDER BY d.id DESC", (document_id,)).fetchall()
