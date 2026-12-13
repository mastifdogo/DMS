"""The JSON API, for other programs on the owner's network (the wiki runs in a
container of its own and reads DMS through this). Mounted at /api/v1.
Every request needs `Authorization: Bearer <token>`; the check is in the main
app's guard, which also refuses changes made with a read-only token."""

from __future__ import annotations

import json
import sqlite3
from typing import Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from markupsafe import escape
from pydantic import BaseModel, Field

from .. import __version__, ask as ask_module, claude, db, index, ingest, review, spend, storage, summary, tls
from ..config import get_settings
from . import files, uploads

PREFIX = "/api/v1"
# The API's own version, apart from the app's. 1.1: HTTPS only (the paths,
# bodies and tokens of 1.0 are unchanged), and `tls` in /status.
API_VERSION = "1.1.0"


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


class DocumentPatch(BaseModel):
    """Only the fields present are changed."""
    title: str | None = Field(None, min_length=1, max_length=300)
    summary: str | None = Field(None, max_length=20000)
    document_date: str | None = Field(None, description="YYYY-MM-DD, or null or empty to clear it")
    correspondent: str | None = Field(None, max_length=300)
    doc_type: str | None = Field(None, max_length=100)
    tags: list[str] | None = Field(None, description="Replaces all tags. A subtag is written as a path, "
                                                     "'finance/taxes'. The tag local_only keeps the document "
                                                     "away from the Claude API.")


class NasStatus(BaseModel):
    ok: bool
    reason: str


class ClaudeStatus(BaseModel):
    state: Literal["ok", "no_key", "cap"]
    spent_usd: float
    cap_usd: float


class TlsStatus(BaseModel):
    root_sha256: str | None = Field(description="SHA-256 fingerprint of the root certificate served at /ca.crt, "
                                                "colon-separated hex as `openssl x509 -fingerprint -sha256` prints it")
    names: list[str] = Field(description="Hostnames and addresses the certificate covers")
    leaf_expires: str | None = Field(description="When the certificate in use ends (UTC, ISO 8601); it is renewed "
                                                 "long before. null: DMS could not see its own certificate")


class Status(BaseModel):
    version: str
    api_version: str
    nas: NasStatus
    claude: ClaudeStatus
    documents: dict[str, int] = Field(description="Number of documents by status")
    needs_review: int
    tls: TlsStatus


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=ask_module.MAX_QUESTION)


class SummaryRequest(BaseModel):
    kind: Literal["tag", "correspondent"]
    value: str = Field(min_length=1, max_length=300)


def _document(conn: sqlite3.Connection, document_id: int) -> sqlite3.Row:
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if doc is None:
        raise HTTPException(404, "No such document")
    return doc


def brief(conn: sqlite3.Connection, doc: sqlite3.Row) -> dict:
    base = f"{PREFIX}/documents/{doc['id']}"
    return {
        "id": doc["id"], "title": doc["title"], "summary": doc["summary"], "document_date": doc["document_date"],
        "correspondent": doc["correspondent"], "doc_type": doc["doc_type"], "tags": ingest.get_tags(conn, doc["id"]),
        # True: never sent to the Claude API. A program that passes text on to an AI service should honour it too.
        "local_only": bool(doc["local_only"]),
        "status": doc["status"], "needs_review": bool(doc["needs_review"]), "page_count": doc["page_count"],
        "created_at": doc["created_at"], "updated_at": doc["updated_at"],
        "links": {"self": base, "original": f"{base}/original",
                  "archive": f"{base}/archive" if doc["archive_path"] else None,
                  "web": f"/documents/{doc['id']}"},
    }


def full(conn: sqlite3.Connection, doc: sqlite3.Row) -> dict:
    pages = conn.execute("SELECT * FROM pages WHERE document_id = ? ORDER BY page_no", (doc["id"],)).fetchall()
    out = brief(conn, doc)
    out.update({
        "original_name": doc["original_name"], "media_type": doc["media_type"], "size_bytes": doc["size_bytes"],
        "sha256": doc["sha256"], "source": doc["source"], "error": doc["error"], "processed_at": doc["processed_at"],
        "text_source": doc["text_source"], "mean_confidence": doc["mean_confidence"],
        "claude_status": doc["enrich_status"], "summarised_at": doc["enriched_at"],
        "edited_by_hand": bool(doc["meta_edited"]),
        "entities": json.loads(doc["entities"] or "[]"),
        "suggested_wiki_links": json.loads(doc["suggested_links"] or "[]"),
        "review_reasons": [reason for reason in (doc["review_reason"] or "").split("\n") if reason],
        "pages": [{
            "page_no": page["page_no"],
            # The best text there is: Claude's reading of the scan if it made one, otherwise the OCR.
            "text": page["corrected_text"] or page["raw_text"],
            "raw_text": page["raw_text"], "corrected": page["corrected_text"] is not None,
            "confidence": page["confidence"], "source": page["source"], "handwritten": bool(page["handwritten"]),
            "image": f"{PREFIX}/documents/{doc['id']}/pages/{page['page_no']}/image" if doc["archive_path"] else None,
        } for page in pages],
    })
    return out


def create_api() -> FastAPI:
    api = FastAPI(title="DMS API", version=API_VERSION, docs_url=None, redoc_url=None,
                  # Mounted under PREFIX; the address is spelled out here instead.
                  root_path_in_servers=False,
                  servers=[{"url": "https://{host}" + PREFIX,
                            "description": "HTTPS only, with a certificate from DMS's own certificate "
                                           "authority: trust the root from http://{host}/ca.crt first",
                            "variables": {"host": {"default": "dms.lan",
                                                   "description": "A name in tls.names of GET /status"}}}],
                  description="Read, search, change and question the document archive. "
                              "Send `Authorization: Bearer <token>` with every request.")

    @api.get("/status", summary="Whether the archive is usable right now", response_model=Status)
    def status(conn=Depends(get_conn)):
        settings = get_settings()
        nas = storage.check_data(settings, timeout=3)
        state = spend.state(conn, settings)
        return {
            "version": __version__,
            "api_version": API_VERSION,
            "tls": tls.info(settings),
            "nas": {"ok": nas.ok, "reason": nas.reason},
            "claude": {"state": state.code, "spent_usd": round(state.spent, 4), "cap_usd": state.cap},
            "documents": {row[0]: row[1] for row in conn.execute("SELECT status, COUNT(*) FROM documents GROUP BY 1")},
            "needs_review": review.count(conn),
        }

    @api.get("/documents", summary="Search or list documents")
    def documents(q: str = "", tag: str = Query("", description="a tag; also finds its subtags' documents"), doc_type: str = "", correspondent: str = "", date_from: str = "",
                  date_to: str = "", updated_since: str = Query("", description="ISO time; for keeping a copy in step"),
                  limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), conn=Depends(get_conn)):
        filters = index.Filters(tag=tag, doc_type=doc_type, correspondent=correspondent, date_from=date_from,
                                date_to=date_to, updated_since=updated_since)
        try:
            rows = index.search(conn, q, filters, limit=limit + 1, offset=offset)
        except sqlite3.OperationalError:
            rows = []
        items = []
        for row in rows[:limit]:
            item = brief(conn, row)
            if row["snippet"]:
                text = " ".join(row["snippet"].split())
                item["snippet"] = text.replace(index.MARK_OPEN, "").replace(index.MARK_CLOSE, "")
                item["snippet_html"] = str(index.highlight(row["snippet"]))
            items.append(item)
        return {"documents": items, "limit": limit, "offset": offset, "has_more": len(rows) > limit}

    @api.post("/documents", summary="Upload a document", status_code=201)
    async def upload(file: UploadFile = File(...), local_only: bool = Form(False)):
        settings = get_settings()
        nas = await run_in_threadpool(storage.check_data, settings)
        if not nas.ok:
            raise HTTPException(503, f"NAS unavailable, nothing was saved: {nas.reason}")
        await run_in_threadpool(storage.ensure_dirs, settings)
        outcome = await uploads.receive(file, local_only)
        if outcome.status == "error":
            raise HTTPException(outcome.http_status, outcome.message)
        conn = db.connect()
        try:
            body = {"duplicate": outcome.status == "duplicate", "document": brief(conn, _document(conn, outcome.document_id))}
        finally:
            conn.close()
        return JSONResponse(body, status_code=outcome.http_status)

    @api.get("/documents/{document_id}", summary="One document with its text, page by page")
    def document(document_id: int, conn=Depends(get_conn)):
        return full(conn, _document(conn, document_id))

    @api.patch("/documents/{document_id}", summary="Change a document's details")
    def patch(document_id: int, changes: DocumentPatch, conn=Depends(get_conn)):
        _document(conn, document_id)
        fields = changes.model_dump(exclude_unset=True)
        if fields.get("title") is None and "title" in fields:
            raise HTTPException(422, "title cannot be null")
        try:
            ingest.update_meta(conn, document_id, fields)
        except ValueError:
            raise HTTPException(422, "document_date must be YYYY-MM-DD")
        return full(conn, _document(conn, document_id))

    @api.get("/documents/{document_id}/original", summary="The file as it arrived")
    def original(document_id: int, conn=Depends(get_conn)):
        doc = _document(conn, document_id)
        return files.serve(doc["original_path"], doc["media_type"], doc["original_name"])

    @api.get("/documents/{document_id}/archive", summary="The searchable PDF")
    def archive(document_id: int, conn=Depends(get_conn)):
        doc = _document(conn, document_id)
        return files.serve(doc["archive_path"], "application/pdf", doc["original_name"].rsplit(".", 1)[0] + ".pdf")

    @api.get("/documents/{document_id}/pages/{page_no}/image", summary="One page of the scan as a JPEG")
    def page_image(document_id: int, page_no: int, conn=Depends(get_conn)):
        return files.page_image(_document(conn, document_id), page_no)

    @api.get("/tags", summary="Every tag, with how many documents carry it")
    def tags(conn=Depends(get_conn)):
        return {"tags": [{"name": row[0], "documents": row[1]} for row in conn.execute(
            "SELECT t.name, COUNT(*) FROM tags t JOIN document_tags dt ON dt.tag_id = t.id GROUP BY t.id ORDER BY t.name")]}

    @api.get("/correspondents", summary="Every correspondent, with how many documents")
    def correspondents(conn=Depends(get_conn)):
        return {"correspondents": [{"name": row[0], "documents": row[1]} for row in conn.execute(
            "SELECT correspondent, COUNT(*) FROM documents WHERE correspondent != '' GROUP BY 1 ORDER BY 1")]}

    def _briefs(conn: sqlite3.Connection, ids: list[int]) -> list[dict]:
        rows = {row["id"]: row for row in conn.execute(
            f"SELECT * FROM documents WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
        return [brief(conn, rows[i]) for i in ids if i in rows]

    @api.post("/ask", summary="Ask a question; Claude answers from the documents only")
    def ask(body: Question, conn=Depends(get_conn)):
        """`status` is `answered`, `not_found` (the documents read do not hold
        the answer), `no_match` (no document matched, nothing was sent),
        `documents_only` (Claude unavailable: no key or spend cap), `refused`
        or `error`. In `answer` (Markdown), `[[doc:12]]` cites document 12."""
        result = ask_module.ask(conn, body.question)
        return {
            "id": result.question_id, "question": " ".join(body.question.split()), "status": result.status,
            "answer": result.answer, "note": result.note, "cited": _briefs(conn, result.cited),
            "retrieved": _briefs(conn, result.retrieved), "withheld_local_only": result.withheld,
        }

    @api.post("/summaries", summary="Have Claude write a summary page for a tag or correspondent")
    def summaries(body: SummaryRequest, conn=Depends(get_conn)):
        """Returns Markdown in which `[[doc:12]]` cites document 12. Nothing is
        stored here: save it in the wiki, as a draft for a person to check.
        Each call costs API money."""
        try:
            result = summary.summarise(conn, body.kind, body.value)
        except summary.SummaryError as exc:
            raise HTTPException(404, str(exc))
        except claude.ClaudeRefused as exc:
            raise HTTPException(422, f"No summary was written: {exc}.")
        except claude.ClaudeError as exc:   # no key, spend cap, or the API could not be reached
            raise HTTPException(503, f"No summary was written: {exc}.")
        return {
            "kind": result.kind, "value": result.value, "markdown": result.markdown, "note": result.note,
            "documents": _briefs(conn, result.document_ids), "withheld_local_only": result.withheld,
            "model": result.model, "prompt": result.prompt,
        }

    return api
