"""The web interface: FastAPI, Jinja2 templates and htmx. No JS build step."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.concurrency import run_in_threadpool
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import json

from .. import __version__, ask, auth, claude, claude_steps, db, index, ingest, jobs, review, spend, storage, wiki
from ..config import get_settings

HERE = Path(__file__).parent
PUBLIC_PATHS = ("/login", "/static/", "/healthz")
PAGE_SIZE = 50

templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["highlight"] = index.highlight
templates.env.filters["bytes"] = storage.human_bytes
templates.env.globals["version"] = __version__

_failed_logins: dict[str, list[float]] = {}


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


@lru_cache(maxsize=1)
def tesseract_languages() -> tuple[str, ...]:
    try:
        out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ()
    return tuple(line.strip() for line in (out.stdout + out.stderr).splitlines()[1:] if line.strip())


def render(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
    settings = get_settings()
    context.setdefault("nas", storage.check_data(settings, timeout=2, max_age=15))
    context.setdefault("user", getattr(request.state, "user", None))
    context.setdefault("auth_enabled", settings.auth_enabled)
    context.setdefault("flash", request.session.pop("flash", None))
    context.setdefault("threshold", settings.confidence_threshold)
    context.setdefault("env_file", settings.env_file)
    context.setdefault("model_strong", settings.model_strong)
    if "claude" not in context or "review_count" not in context:
        conn = db.connect()
        try:
            context.setdefault("claude", spend.state(conn, settings))
            context.setdefault("review_count", review.count(conn))
        finally:
            conn.close()
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def redirect(request: Request, url: str) -> Response:
    """Redirect that also works for a request made by htmx."""
    if request.headers.get("HX-Request"):
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def get_document(conn: sqlite3.Connection, document_id: int) -> sqlite3.Row:
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if doc is None:
        raise HTTPException(404, "No such document")
    return doc


def create_app() -> FastAPI:
    settings = get_settings()
    db.migrate(settings.db_path)
    app = FastAPI(title="DocWiki", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        # Changes only from our own pages: the session cookie is SameSite=Lax,
        # and a POST that names another origin is refused.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("Cross-site request refused", status_code=403)
        if not get_settings().auth_enabled:
            request.state.user = "local"
        elif not path.startswith(PUBLIC_PATHS):
            user = request.session.get("user")
            if not user:
                return redirect(request, "/login")
            request.state.user = user
            if request.session.get("must_change") and path not in ("/change-password", "/logout"):
                return redirect(request, "/change-password")
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="docwiki_session",
                       same_site="lax", max_age=30 * 24 * 3600)

    # ---- login -------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return PlainTextResponse("ok")

    @app.get("/login")
    def login_page(request: Request, conn=Depends(get_conn)):
        if not get_settings().auth_enabled or request.session.get("user"):
            return RedirectResponse("/", status_code=303)
        return render(request, "login.html", no_login=auth.user_count(conn) == 0, error=None)

    @app.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form(""), conn=Depends(get_conn)):
        client = request.client.host if request.client else "?"
        recent = [t for t in _failed_logins.get(client, []) if time.time() - t < 300]
        if len(recent) >= 8:
            return render(request, "login.html", status_code=429, no_login=False,
                          error="Too many failed attempts. Wait five minutes and try again.")
        user = auth.check_login(conn, username.strip(), password)
        if user is None:
            _failed_logins[client] = recent + [time.time()]
            return render(request, "login.html", status_code=401, no_login=auth.user_count(conn) == 0,
                          error="Wrong username or password.")
        _failed_logins.pop(client, None)
        request.session.clear()
        request.session["user"] = user["username"]
        request.session["must_change"] = bool(user["must_change_password"])
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/change-password")
    def change_password_page(request: Request):
        return render(request, "change_password.html", error=None, forced=request.session.get("must_change"))

    @app.post("/change-password")
    def change_password(request: Request, current: str = Form(""), new: str = Form(""), confirm: str = Form(""),
                        conn=Depends(get_conn)):
        username = request.session.get("user", "")
        error = None
        if auth.check_login(conn, username, current) is None:
            error = "The current password is wrong."
        elif len(new) < auth.MIN_PASSWORD_LENGTH:
            error = f"The new password needs at least {auth.MIN_PASSWORD_LENGTH} characters."
        elif new != confirm:
            error = "The two new passwords are not the same."
        elif new == current:
            error = "Choose a password different from the current one."
        if error:
            return render(request, "change_password.html", status_code=400, error=error,
                          forced=request.session.get("must_change"))
        auth.set_password(conn, username, new, must_change=False)
        request.session["must_change"] = False
        request.session["flash"] = "Password changed."
        return RedirectResponse("/", status_code=303)

    # ---- search ------------------------------------------------------------

    @app.get("/")
    def search_page(request: Request, q: str = "", tag: str = "", doc_type: str = "", correspondent: str = "",
                    date_from: str = "", date_to: str = "", page: int = 1, conn=Depends(get_conn)):
        filters = index.Filters(tag=tag, doc_type=doc_type, correspondent=correspondent,
                                date_from=date_from, date_to=date_to)
        page = max(page, 1)
        try:
            rows = index.search(conn, q, filters, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE)
        except sqlite3.OperationalError:
            rows = []
        context = dict(
            q=q, filters=filters, results=rows[:PAGE_SIZE], has_more=len(rows) > PAGE_SIZE, page=page,
            tags_by_doc={row["id"]: ingest.get_tags(conn, row["id"]) for row in rows[:PAGE_SIZE]},
            wiki_hits=wiki.search(conn, index.build_match(q)) if page == 1 else [],
        )
        if request.headers.get("HX-Request"):
            return render(request, "_results.html", **context)
        return render(
            request, "search.html", **context,
            total=conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            all_tags=[r[0] for r in conn.execute("SELECT name FROM tags ORDER BY name")],
            all_types=[r[0] for r in conn.execute(
                "SELECT DISTINCT doc_type FROM documents WHERE doc_type != '' ORDER BY 1")],
            all_correspondents=[r[0] for r in conn.execute(
                "SELECT DISTINCT correspondent FROM documents WHERE correspondent != '' ORDER BY 1")],
        )

    # ---- upload ------------------------------------------------------------

    @app.get("/upload")
    def upload_page(request: Request):
        return render(request, "upload.html", accepted=sorted(ingest.MEDIA_TYPES), results=None)

    def ingest_upload(target: Path, name: str, local_only: bool) -> tuple:
        """Runs in a worker thread: hashing and moving a file must not stall the server."""
        conn = db.connect()
        try:
            result = ingest.ingest_file(conn, target, source="upload", original_name=name,
                                        local_only=local_only, settings=get_settings())
        except storage.StorageUnavailable as exc:
            return (name, "error", f"NAS unavailable, not saved: {exc}")
        except OSError as exc:
            return (name, "error", f"Could not save: {exc.strerror or exc}")
        finally:
            conn.close()
        if result.is_duplicate:
            return (name, "duplicate", result.duplicate_of)
        return (name, "ok", result.document_id)

    @app.post("/upload")
    async def upload(request: Request, files: list[UploadFile], local_only: str = Form("")):
        settings = get_settings()
        status = await run_in_threadpool(storage.check_data, settings)
        if not status.ok:
            # Nothing is kept on the container's disk in the NAS's place.
            return render(request, "upload.html", status_code=503, accepted=sorted(ingest.MEDIA_TYPES), nas=status,
                          results=[("", "error", f"NAS unavailable, nothing was saved: {status.reason}")])
        await run_in_threadpool(storage.ensure_dirs, settings)
        settings.work_dir.mkdir(parents=True, exist_ok=True)
        limit = settings.max_upload_mb * 1024 * 1024
        results = []
        for upload_file in files:
            name = ingest.safe_name(upload_file.filename or "upload")
            if Path(name).suffix.lower() not in ingest.MEDIA_TYPES:
                results.append((name, "error", "Unsupported file type."))
                continue
            # Spooled on local disk only for as long as it takes to move it to the NAS.
            spool = Path(tempfile.mkdtemp(prefix="upload-", dir=settings.work_dir))
            try:
                target, size = spool / name, 0
                with open(target, "wb") as handle:
                    while chunk := await upload_file.read(1024 * 1024):
                        size += len(chunk)
                        if size > limit:
                            break
                        handle.write(chunk)
                if size > limit:
                    results.append((name, "error", f"Larger than {settings.max_upload_mb} MB."))
                elif size == 0:
                    results.append((name, "error", "The file is empty."))
                else:
                    results.append(await run_in_threadpool(ingest_upload, target, name, bool(local_only)))
            finally:
                shutil.rmtree(spool, ignore_errors=True)
        return render(request, "upload.html", accepted=sorted(ingest.MEDIA_TYPES), nas=status, results=results)

    # ---- documents ---------------------------------------------------------

    @app.get("/documents/{document_id}")
    def document_page(request: Request, document_id: int, conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        pages = conn.execute("SELECT * FROM pages WHERE document_id = ? ORDER BY page_no", (document_id,)).fetchall()
        return render(request, "document.html", doc=doc, pages=pages, tags=ingest.get_tags(conn, document_id),
                      has_corrected=any(page["corrected_text"] for page in pages), saved=False,
                      entities=json.loads(doc["entities"] or "[]"),
                      suggested_links=[(name, wiki.by_title(conn, name))
                                       for name in json.loads(doc["suggested_links"] or "[]")],
                      wiki_backlinks=wiki.pages_linking_to_document(conn, document_id),
                      review_reasons=[r for r in (doc["review_reason"] or "").split("\n") if r])

    @app.get("/documents/{document_id}/status")
    def document_status(request: Request, document_id: int, conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        if doc["status"] in ("done", "error") and doc["enrich_status"] != "queued":
            return Response(status_code=204, headers={"HX-Refresh": "true"})
        return render(request, "_doc_status.html", doc=doc)

    @app.post("/documents/{document_id}/meta")
    def document_meta(request: Request, document_id: int, title: str = Form(""), summary: str = Form(""),
                      document_date: str = Form(""), correspondent: str = Form(""), doc_type: str = Form(""),
                      tags: str = Form(""), conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE documents SET title = ?, summary = ?, document_date = ?, correspondent = ?, doc_type = ?,"
                " meta_edited = 1, updated_at = ? WHERE id = ?",
                (title.strip() or doc["title"], summary.strip(), document_date.strip() or None,
                 correspondent.strip(), doc_type.strip(), db.now(), document_id),
            )
            ingest.set_tags(conn, document_id, tags.split(","))
            index.reindex(conn, document_id)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return render(request, "_meta_form.html", doc=get_document(conn, document_id),
                      tags=ingest.get_tags(conn, document_id), saved=True)

    @app.post("/documents/{document_id}/reprocess")
    def document_reprocess(request: Request, document_id: int, force_ocr: str = Form(""), conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        if doc["status"] not in ("pending", "processing"):
            conn.execute("UPDATE documents SET status = 'pending', error = NULL, updated_at = ? WHERE id = ?",
                         (db.now(), document_id))
            jobs.enqueue(conn, "process", {"document_id": document_id, "force_ocr": bool(force_ocr)})
        return redirect(request, f"/documents/{document_id}")

    @app.post("/documents/{document_id}/reviewed")
    def document_reviewed(request: Request, document_id: int, conn=Depends(get_conn)):
        get_document(conn, document_id)
        review.clear(conn, document_id)
        return redirect(request, request.query_params.get("next") or f"/documents/{document_id}")

    @app.post("/documents/{document_id}/claude")
    def document_claude(request: Request, document_id: int, conn=Depends(get_conn)):
        """Send the document to Claude (again): pages it has not read, then the summary."""
        doc = get_document(conn, document_id)
        if doc["status"] == "done" and not doc["local_only"] and doc["enrich_status"] != "queued":
            conn.execute("UPDATE pages SET escalated = 0 WHERE document_id = ? AND corrected_text IS NULL",
                         (document_id,))
            claude_steps.enqueue(conn, document_id)
        return redirect(request, f"/documents/{document_id}")

    @app.get("/review")
    def review_page(request: Request, conn=Depends(get_conn)):
        docs = conn.execute(
            "SELECT * FROM documents WHERE needs_review = 1 ORDER BY updated_at DESC LIMIT 200").fetchall()
        return render(request, "review.html", docs=docs)

    def serve(relative: str | None, media_type: str, name: str) -> Response:
        settings = get_settings()
        if not relative:
            raise HTTPException(404, "Not available yet")
        status = storage.check_data(settings, timeout=2, max_age=15)
        if not status.ok:
            return PlainTextResponse(f"NAS unavailable: {status.reason}", status_code=503)
        try:
            path = storage.resolve(relative, settings)
        except ValueError:
            raise HTTPException(404, "Not found")
        if not path.is_file():
            raise HTTPException(404, "The file is missing from the NAS")
        return FileResponse(path, media_type=media_type, filename=name, content_disposition_type="inline")

    @app.get("/documents/{document_id}/original")
    def document_original(document_id: int, conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        return serve(doc["original_path"], doc["media_type"], doc["original_name"])

    @app.get("/documents/{document_id}/archive")
    def document_archive(document_id: int, conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        return serve(doc["archive_path"], "application/pdf", Path(doc["original_name"]).stem + ".pdf")

    @app.get("/documents/{document_id}/page/{page_no}")
    def document_page_image(document_id: int, page_no: int, conn=Depends(get_conn)):
        """One page of the scan as a JPEG, for the viewer. Rendered from the
        archive PDF on first use and kept in a small cache on local disk (a
        preview can always be made again; it is not a copy of record)."""
        settings = get_settings()
        doc = get_document(conn, document_id)
        if not doc["archive_path"] or not 1 <= page_no <= max(doc["page_count"], 1):
            raise HTTPException(404, "No such page")
        cache = settings.work_dir / "previews"
        stamp = "".join(ch for ch in (doc["processed_at"] or "") if ch.isdigit())
        target = cache / f"{document_id}-{page_no}-{stamp}.jpg"
        if not target.is_file():
            status = storage.check_data(settings, timeout=2, max_age=15)
            if not status.ok:
                return PlainTextResponse(f"NAS unavailable: {status.reason}", status_code=503)
            source = storage.resolve(doc["archive_path"], settings)
            if not source.is_file():
                raise HTTPException(404, "The file is missing from the NAS")
            cache.mkdir(parents=True, exist_ok=True)
            old = sorted(cache.glob("*.jpg"), key=lambda path: path.stat().st_mtime)
            for path in old[:-400]:
                path.unlink(missing_ok=True)
            prefix = cache / f".render-{document_id}-{page_no}-{time.time_ns()}"
            try:
                done = subprocess.run(
                    ["pdftoppm", "-r", "110", "-f", str(page_no), "-l", str(page_no), "-singlefile", "-jpeg",
                     str(source), str(prefix)], capture_output=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                raise HTTPException(500, "Could not render the page")
            rendered = prefix.with_suffix(".jpg")
            if done.returncode != 0 or not rendered.is_file():
                raise HTTPException(500, "Could not render the page")
            rendered.replace(target)
        return FileResponse(target, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    # ---- wiki --------------------------------------------------------------

    def get_wiki_page(conn: sqlite3.Connection, page_id: int) -> sqlite3.Row:
        page = wiki.get(conn, page_id)
        if page is None:
            raise HTTPException(404, "No such wiki page")
        return page

    @app.get("/wiki")
    def wiki_index(request: Request, conn=Depends(get_conn)):
        pages = conn.execute("SELECT id, title, is_draft, draft_source, updated_at FROM wiki_pages"
                             " ORDER BY title").fetchall()
        return render(
            request, "wiki_index.html",
            pages=[page for page in pages if not page["is_draft"]],
            drafts=[page for page in pages if page["is_draft"]],
            wanted=wiki.wanted(conn),
            all_tags=[r[0] for r in conn.execute(
                "SELECT name FROM tags WHERE name != ? ORDER BY name", (ingest.LOCAL_ONLY,))],
            all_correspondents=[r[0] for r in conn.execute(
                "SELECT DISTINCT correspondent FROM documents WHERE correspondent != '' ORDER BY 1")],
        )

    @app.get("/wiki/new")
    def wiki_new(request: Request, title: str = "", doc: int | None = None, conn=Depends(get_conn)):
        existing = wiki.by_title(conn, title) if title.strip() else None
        if existing is not None:
            return RedirectResponse(f"/wiki/{existing['id']}", status_code=303)
        body = f"- [[doc:{doc}]]\n" if doc and conn.execute(
            "SELECT 1 FROM documents WHERE id = ?", (doc,)).fetchone() else ""
        return render(request, "wiki_edit.html", page=None, title=" ".join(title.split()), body=body, error=None)

    @app.post("/wiki/new")
    def wiki_create(request: Request, title: str = Form(""), body: str = Form(""), conn=Depends(get_conn)):
        try:
            page_id = wiki.save(conn, title=title, body=body)
        except wiki.WikiError as exc:
            return render(request, "wiki_edit.html", status_code=400, page=None, title=title, body=body,
                          error=str(exc))
        return RedirectResponse(f"/wiki/{page_id}", status_code=303)

    @app.post("/wiki/preview")
    def wiki_preview(body: str = Form(""), conn=Depends(get_conn)):
        return HTMLResponse(wiki.render(conn, body))

    @app.post("/wiki/draft")
    def wiki_draft(request: Request, kind: str = Form(""), tag: str = Form(""), correspondent: str = Form(""),
                   conn=Depends(get_conn)):
        """Claude writes a summary page from the documents with one tag or
        correspondent. It is saved as a draft for the owner to check."""
        try:
            page_id = wiki.draft(conn, kind, tag if kind == "tag" else correspondent)
        except wiki.WikiError as exc:
            request.session["flash"] = str(exc)
            return redirect(request, "/wiki")
        except claude.ClaudeError as exc:
            request.session["flash"] = f"No draft was written: {exc}."
            return redirect(request, "/wiki")
        return redirect(request, f"/wiki/{page_id}")

    @app.get("/wiki/{page_id}")
    def wiki_page(request: Request, page_id: int, conn=Depends(get_conn)):
        page = get_wiki_page(conn, page_id)
        return render(request, "wiki_page.html", page=page, html=wiki.render(conn, page["body"]),
                      backlinks=wiki.pages_linking_to_page(conn, page["title"], exclude_id=page_id),
                      documents=wiki.documents_on_page(conn, page_id))

    @app.get("/wiki/{page_id}/edit")
    def wiki_edit(request: Request, page_id: int, conn=Depends(get_conn)):
        page = get_wiki_page(conn, page_id)
        return render(request, "wiki_edit.html", page=page, title=page["title"], body=page["body"], error=None)

    @app.post("/wiki/{page_id}")
    def wiki_save(request: Request, page_id: int, title: str = Form(""), body: str = Form(""),
                  publish: str = Form(""), conn=Depends(get_conn)):
        page = get_wiki_page(conn, page_id)
        try:
            wiki.save(conn, page_id=page_id, title=title, body=body, is_draft=False if publish else None)
        except wiki.WikiError as exc:
            return render(request, "wiki_edit.html", status_code=400, page=page, title=title, body=body,
                          error=str(exc))
        return RedirectResponse(f"/wiki/{page_id}", status_code=303)

    @app.post("/wiki/{page_id}/publish")
    def wiki_publish(request: Request, page_id: int, conn=Depends(get_conn)):
        get_wiki_page(conn, page_id)
        wiki.publish(conn, page_id)
        return redirect(request, f"/wiki/{page_id}")

    @app.post("/wiki/{page_id}/delete")
    def wiki_delete(request: Request, page_id: int, conn=Depends(get_conn)):
        page = get_wiki_page(conn, page_id)
        wiki.delete(conn, page_id)
        request.session["flash"] = f"Deleted “{page['title']}”."
        return redirect(request, "/wiki")

    # ---- ask ---------------------------------------------------------------

    def answer_context(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        retrieved, cited = json.loads(row["retrieved"]), set(json.loads(row["cited"]))
        docs = {doc["id"]: doc for doc in conn.execute(
            f"SELECT * FROM documents WHERE id IN ({','.join('?' * len(retrieved))})", retrieved)} if retrieved else {}
        ordered = [docs[i] for i in retrieved if i in docs]
        return dict(item=row, answer_html=wiki.render(conn, row["answer"]),
                    cited_docs=[doc for doc in ordered if doc["id"] in cited],
                    other_docs=[doc for doc in ordered if doc["id"] not in cited])

    def recent_questions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute("SELECT id, question, status, created_at FROM questions ORDER BY id DESC LIMIT 30").fetchall()

    @app.get("/ask")
    def ask_page(request: Request, conn=Depends(get_conn)):
        return render(request, "ask.html", item=None, history=recent_questions(conn), error=None)

    @app.post("/ask")
    def ask_question(request: Request, question: str = Form(""), conn=Depends(get_conn)):
        if not question.strip():
            return render(request, "ask.html", status_code=400, item=None, history=recent_questions(conn),
                          error="Type a question first.")
        result = ask.ask(conn, question)
        # A redirect, so reloading the page shows the stored answer instead of asking (and paying) again.
        return redirect(request, f"/ask/{result.question_id}")

    @app.get("/ask/{question_id}")
    def ask_answer(request: Request, question_id: int, conn=Depends(get_conn)):
        row = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "No such question")
        return render(request, "ask.html", history=recent_questions(conn), error=None, **answer_context(conn, row))

    @app.post("/ask/{question_id}/delete")
    def ask_delete(request: Request, question_id: int, conn=Depends(get_conn)):
        conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
        return redirect(request, "/ask")

    # ---- status ------------------------------------------------------------

    @app.get("/status")
    def status_page(request: Request, conn=Depends(get_conn)):
        settings = get_settings()
        nas = storage.check_data(settings, timeout=3)
        heartbeat = db.kv_get(conn, "worker_heartbeat")
        worker_age = time.time() - float(heartbeat) if heartbeat else None
        installed = tesseract_languages()
        local = shutil.disk_usage(settings.db_path.parent)
        return render(
            request, "status.html", nas=nas,
            worker_age=worker_age, worker_alive=worker_age is not None and worker_age < 120,
            worker_nas=db.kv_get(conn, "worker_nas"),
            job_counts=jobs.counts(conn),
            doc_counts={r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM documents GROUP BY status")},
            error_docs=conn.execute(
                "SELECT id, title, error, updated_at FROM documents WHERE status = 'error'"
                " ORDER BY updated_at DESC LIMIT 20").fetchall(),
            failed_jobs=conn.execute(
                "SELECT id, kind, payload, error, finished_at FROM jobs WHERE status = 'failed'"
                " ORDER BY id DESC LIMIT 20").fetchall(),
            consume=conn.execute("SELECT * FROM consume_seen ORDER BY path LIMIT 100").fetchall(),
            languages=[(lang, lang in installed) for lang in settings.languages],
            api_key_set=bool(settings.anthropic_api_key),
            spend_rows=conn.execute(
                "SELECT purpose, model, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens,"
                " SUM(output_tokens) AS output_tokens, SUM(cost_usd) AS cost, SUM(status = 'pending') AS pending"
                " FROM api_calls WHERE created_at >= ? GROUP BY purpose, model ORDER BY cost DESC",
                (spend.month_start(),)).fetchall(),
            unknown_models=[m for m in (settings.model_fast, settings.model_strong)
                            if not spend.price_known(m, settings)],
            claude_error=db.kv_get(conn, "claude_last_error", ""),
            open_batches=conn.execute("SELECT * FROM batches WHERE status = 'in_progress'").fetchall(),
            enrich_counts={r[0] or "none": r[1] for r in conn.execute(
                "SELECT enrich_status, COUNT(*) FROM documents GROUP BY enrich_status")},
            settings=settings, local_free=local.free, local_total=local.total,
            db_size=settings.db_path.stat().st_size if settings.db_path.exists() else 0,
        )

    return app
