"""The web interface: FastAPI, Jinja2 templates and htmx. No JS build step."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.concurrency import run_in_threadpool
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import json

from .. import __version__, ask, auth, backup, claude_key, claude_steps, db, immich, index, ingest, jobs, markup, review, servers, smb, spend, storage, tls, updates
from . import api, files, uploads
from ..config import get_settings

HERE = Path(__file__).parent
PUBLIC_PATHS = ("/login", "/static/", "/healthz")
PAGE_SIZE = 50

templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["highlight"] = index.highlight
templates.env.filters["bytes"] = storage.human_bytes
templates.env.filters["epoch"] = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(float(t)))
templates.env.globals["version"] = __version__

_failed_logins: dict[str, list[float]] = {}


def get_conn():
    # One connection per request, used by one thread at a time; but the server
    # may open it in one worker thread and close it in another.
    conn = db.connect(same_thread=False)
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


def settings_tabs(settings) -> dict[str, tuple[str, str]]:
    """Settings' tabs, in order: the visitor's own first, then the admin's.
    Each is (label, title); a tab not listed here is refused."""
    tabs: dict[str, tuple[str, str]] = {}
    if settings.auth_enabled:
        tabs["account"] = ("Account", "Your login and password")
    tabs["appearance"] = ("Appearance", "Theme")
    tabs["claude"] = ("Claude", "The Claude API key, and what is set on the console")
    tabs["connections"] = ("Connections", "Names in the certificate, and API tokens for other programs")
    tabs["samba"] = ("Samba", "The Samba share desktops browse")
    tabs["immich"] = ("Immich", "Send photos to Immich")
    tabs["backups"] = ("Backups", "Backups to an NFS export on the NAS")
    tabs["updates"] = ("Updates", "New releases from GitHub")
    return tabs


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


def check_api_request(request: Request) -> Response | None:
    """The API's door: a valid token, and a full one for anything but reading.
    Returns the refusal, or None to let the request through."""
    client = request.client.host if request.client else "?"
    key = f"api:{client}"
    recent = [t for t in _failed_logins.get(key, []) if time.time() - t < 300]
    if len(recent) >= 20:
        return JSONResponse({"detail": "Too many requests with a bad token. Wait five minutes."}, status_code=429)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    conn = db.connect()
    try:
        row = auth.check_api_token(conn, token.strip()) if scheme.lower() == "bearer" else None
    finally:
        conn.close()
    if row is None:
        _failed_logins[key] = recent + [time.time()]
        return JSONResponse({"detail": "Send a valid API token as 'Authorization: Bearer <token>'. "
                                       "Create one on the machine with `dms api-token create <name>`."},
                            status_code=401, headers={"WWW-Authenticate": "Bearer"})
    if row["read_only"] and request.method not in ("GET", "HEAD", "OPTIONS"):
        return JSONResponse({"detail": "This token is read-only."}, status_code=403)
    request.state.user = f"api:{row['name']}"
    request.state.api_token = {"id": row["id"], "name": row["name"]}
    return None


def create_app() -> FastAPI:
    settings = get_settings()
    db.migrate(settings.db_path)
    app = FastAPI(title="DMS", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.mount(api.PREFIX, api.create_api())

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if path.startswith(api.PREFIX + "/") or path == api.PREFIX:
            refused = check_api_request(request)
            if refused is not None:
                return refused
            return await call_next(request)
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
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # Around the guard, so refusals and API answers carry them too.
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.url.path.startswith("/static/"):
            # Ask each time whether it changed (an ETag answer is tiny), so the
            # pages after an update never run with the stylesheet from before it.
            response.headers.setdefault("Cache-Control", "no-cache")
        if settings.behind_caddy:
            response.headers.setdefault("Strict-Transport-Security", tls.HSTS)
        return response

    # The login cookie: HttpOnly always (Starlette), SameSite=Lax, and Secure
    # whenever the app is served through Caddy, which is always in a container.
    app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="dms_session",
                       same_site="lax", https_only=settings.behind_caddy, max_age=30 * 24 * 3600)
    # Outermost: Caddy, on this machine, says who the client really is and
    # that the request came over https. Believed from 127.0.0.1 only, so the
    # lockouts count per client and nobody else can pretend to be another.
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="127.0.0.1")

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
        return render(request, "change_password.html", error=None, forced=request.session.get("must_change"),
                      min_length=auth.MIN_PASSWORD_LENGTH)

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
                          forced=request.session.get("must_change"), min_length=auth.MIN_PASSWORD_LENGTH)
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
        )
        if request.headers.get("HX-Request"):
            return render(request, "_results.html", **context)
        return render(
            request, "search.html", **context,
            total=conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            all_tags=ingest.tag_tree([r[0] for r in conn.execute("SELECT name FROM tags")]),
            all_types=[r[0] for r in conn.execute(
                "SELECT DISTINCT doc_type FROM documents WHERE doc_type != '' ORDER BY 1")],
            all_correspondents=[r[0] for r in conn.execute(
                "SELECT DISTINCT correspondent FROM documents WHERE correspondent != '' ORDER BY 1")],
        )

    # ---- upload ------------------------------------------------------------

    @app.get("/upload")
    def upload_page(request: Request):
        return render(request, "upload.html", accepted=sorted(ingest.MEDIA_TYPES), results=None)

    @app.post("/upload")
    async def upload(request: Request, files: list[UploadFile], local_only: str = Form("")):
        settings = get_settings()
        status = await run_in_threadpool(storage.check_data, settings)
        if not status.ok:
            # Nothing is kept on the container's disk in the NAS's place.
            return render(request, "upload.html", status_code=503, accepted=sorted(ingest.MEDIA_TYPES), nas=status,
                          results=[("", "error", f"NAS unavailable, nothing was saved: {status.reason}")])
        await run_in_threadpool(storage.ensure_dirs, settings)
        results = []
        for upload_file in files:
            outcome = await uploads.receive(upload_file, bool(local_only))
            results.append((outcome.name, outcome.status, outcome.document_id or outcome.message))
        return render(request, "upload.html", accepted=sorted(ingest.MEDIA_TYPES), nas=status, results=results)

    # ---- documents ---------------------------------------------------------

    @app.get("/documents/{document_id}")
    def document_page(request: Request, document_id: int, conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        pages = conn.execute("SELECT * FROM pages WHERE document_id = ? ORDER BY page_no", (document_id,)).fetchall()
        return render(request, "document.html", doc=doc, pages=pages, tags=ingest.get_tags(conn, document_id),
                      has_corrected=any(page["corrected_text"] for page in pages), saved=False,
                      entities=json.loads(doc["entities"] or "[]"),
                      suggested_links=json.loads(doc["suggested_links"] or "[]"),
                      review_reasons=[r for r in (doc["review_reason"] or "").split("\n") if r],
                      servers=servers.servers(conn), server_suggestions=servers.suggestions(conn, doc),
                      deliveries=[dict(row, notes=json.loads(row["notes"] or "[]"))
                                  for row in servers.for_document(conn, document_id)])

    @app.post("/documents/{document_id}/send")
    def document_send(request: Request, document_id: int, server: str = Form(""), conn=Depends(get_conn)):
        """Send the document to a connected server, which collects it with the details it asked for."""
        get_document(conn, document_id)
        try:
            servers.send(conn, document_id, server, request.state.user)
        except servers.SendError as exc:
            raise HTTPException(exc.status, str(exc))
        request.session["flash"] = f"Sending to {server}: it collects the document once its details are filled in."
        return redirect(request, f"/documents/{document_id}#send")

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
        get_document(conn, document_id)
        try:
            ingest.update_meta(conn, document_id, dict(title=title, summary=summary, document_date=document_date,
                                                       correspondent=correspondent, doc_type=doc_type,
                                                       tags=tags.split(",")))
        except ValueError:
            raise HTTPException(400, "The date is not a valid date")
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

    @app.get("/documents/{document_id}/original")
    def document_original(document_id: int, conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        return files.serve(doc["original_path"], doc["media_type"], doc["original_name"])

    @app.get("/documents/{document_id}/archive")
    def document_archive(document_id: int, conn=Depends(get_conn)):
        doc = get_document(conn, document_id)
        return files.serve(doc["archive_path"], "application/pdf", Path(doc["original_name"]).stem + ".pdf")

    @app.get("/documents/{document_id}/page/{page_no}")
    def document_page_image(document_id: int, page_no: int, conn=Depends(get_conn)):
        return files.page_image(get_document(conn, document_id), page_no)

    # ---- ask ---------------------------------------------------------------

    def answer_context(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        retrieved, cited = json.loads(row["retrieved"]), set(json.loads(row["cited"]))
        docs = {doc["id"]: doc for doc in conn.execute(
            f"SELECT * FROM documents WHERE id IN ({','.join('?' * len(retrieved))})", retrieved)} if retrieved else {}
        ordered = [docs[i] for i in retrieved if i in docs]
        return dict(item=row, answer_html=markup.render(conn, row["answer"]),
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

    def settings_view(request: Request, conn, tab: str, status_code: int = 200, **extra):
        settings = get_settings()
        if tab not in settings_tabs(settings):
            raise HTTPException(404, "No such page")
        names = None
        if settings.behind_caddy:
            names = {"available": tls.requests_available(settings), "pending": tls.pending(settings),
                     "result": tls.last_result(settings), "host": (request.headers.get("host") or "").split(":")[0].lower()}
        response = render(request, "settings.html", status_code=status_code,
                          tab=tab, tabs=settings_tabs(settings),
                          updates=updates.view(settings) if tab == "updates" else None,
                          tls=tls.info(settings) if settings.behind_caddy else None, names=names,
                          tokens=auth.list_api_tokens(conn), key=claude_key.view(settings),
                          manifests={entry["server"]: entry["manifest"] for entry in servers.servers(conn)},
                          backup_form=extra.pop("backup_form", None) or backup.load(conn),
                          backup_last=backup.last(conn),
                          smb_form=extra.pop("smb_form", None) or smb.load(conn),
                          immich=immich.load(conn, settings) if tab == "immich" else None,
                          immich_counts=immich.counts(conn) if tab == "immich" else None,
                          smb_state={"available": smb.requests_available(settings), "pending": smb.pending(settings),
                                     "result": smb.last_result(settings), "view": smb.view_state(conn),
                                     "host": (request.headers.get("host") or "").split(":")[0] or "dms"},
                          **extra)
        # The page can carry a token that is shown once: never keep a copy.
        response.headers["Cache-Control"] = "no-store"
        return response

    def settings_done(request: Request, message: str, tab: str) -> Response:
        request.session["flash"] = message
        return redirect(request, f"/settings/{tab}")

    # Settings is one window with a row of tabs, each a page of its own
    # (/settings/<tab>), Updates among them. /settings opens the first.
    @app.get("/settings")
    def settings_first(request: Request):
        return RedirectResponse("/settings/" + next(iter(settings_tabs(get_settings()))), status_code=303)

    # The Claude API key. It arrives in a form body (never in a URL, never
    # logged), goes to one file on the container's disk and is not shown again.
    @app.post("/settings/claude-key")
    def claude_key_save(request: Request, key: str = Form(""), conn=Depends(get_conn)):
        try:
            key = claude_key.clean(key)
        except claude_key.InvalidKey as exc:
            return settings_view(request, conn, "claude", status_code=400, key_error=str(exc))
        verdict = claude_key.check(key)
        if verdict == "rejected":
            return settings_view(request, conn, "claude", status_code=400,
                                 key_error="Anthropic did not accept that key. Nothing was saved.")
        claude_key.save(key)
        db.kv_set(conn, "claude_last_error", "")
        return settings_done(request, "Claude API key saved and accepted by Anthropic. Waiting documents continue within a minute."
                             if verdict == "ok" else
                             "Claude API key saved. Anthropic could not be reached to check it; Status shows whether it works.",
                             "claude")

    @app.post("/settings/claude-key/remove")
    def claude_key_remove(request: Request):
        claude_key.remove()
        return settings_done(request, "The saved Claude API key was removed.", "claude")

    # Immich: where photos go, and whether each new one is sent. The key arrives
    # in the form body, goes to one file beside the database and is not shown again.
    @app.post("/settings/immich")
    def immich_save(request: Request, url: str = Form(""), key: str = Form(""), send_new: str = Form(""),
                    send_local_only: str = Form(""), verify_tls: str = Form(""), conn=Depends(get_conn)):
        settings = get_settings()
        try:
            clean = immich.clean_url(url) if url.strip() else ""
            new_key = immich.clean_key(key) if key.strip() else ""
        except immich.InvalidSetting as exc:
            return settings_view(request, conn, "immich", status_code=400, immich_error=str(exc))
        use_key = new_key or immich.read_key(settings)
        if send_new == "on" and not (clean and use_key):
            return settings_view(request, conn, "immich", status_code=400,
                                 immich_error="Enter Immich's address and an API key before switching on sending new photos.")
        verdict = immich.check(clean, use_key, verify_tls == "on") if clean and use_key else ""
        if new_key and verdict and verdict != "ok" and "refused the API key" in verdict:
            return settings_view(request, conn, "immich", status_code=400, immich_error=verdict + " Nothing was saved.")
        if new_key:
            immich.save_key(new_key, settings)
        immich.save_settings(conn, clean, send_new == "on", send_local_only == "on", verify_tls == "on")
        if not verdict:
            message = "Saved."
        elif verdict == "ok":
            message = "Saved. Immich accepted the key." + (" New photos are sent from now on." if send_new == "on" else "")
        else:
            message = f"Saved, but the check failed: {verdict}"
        return settings_done(request, message, "immich")

    @app.post("/settings/immich/test")
    def immich_test(request: Request, url: str = Form(""), key: str = Form(""), verify_tls: str = Form(""),
                    conn=Depends(get_conn)):
        """Check the address and key as typed, without saving anything."""
        try:
            clean = immich.clean_url(url)
            use_key = immich.clean_key(key) if key.strip() else immich.read_key(get_settings())
        except immich.InvalidSetting as exc:
            return settings_view(request, conn, "immich", status_code=400, immich_error=str(exc))
        if not use_key:
            return settings_view(request, conn, "immich", status_code=400, immich_error="Enter an API key to test.")
        verdict = immich.check(clean, use_key, verify_tls == "on")
        if verdict == "ok":
            return settings_view(request, conn, "immich", immich_ok=f"Immich at {clean} accepted the key. Nothing was saved yet: press Save.")
        return settings_view(request, conn, "immich", status_code=502, immich_error=verdict + " Nothing was saved.")

    @app.post("/settings/immich/key/remove")
    def immich_key_remove(request: Request, conn=Depends(get_conn)):
        immich.remove_key()
        db.kv_set(conn, "immich_send_new", "0")
        return settings_done(request, "The Immich API key was removed, and sending new photos is off.", "immich")

    @app.post("/settings/immich/send-existing")
    def immich_send_existing(request: Request, conn=Depends(get_conn)):
        if not immich.load(conn)["ready"]:
            return settings_view(request, conn, "immich", status_code=400,
                                 immich_error="Enter Immich's address and an API key first.")
        queued = immich.queue_existing(conn)
        return settings_done(request, f"{queued} photo{'' if queued == 1 else 's'} queued for Immich. They go one at a time; this page shows how far it is."
                             if queued else "Every photo has been sent already.", "immich")

    # API tokens for other programs.
    @app.post("/settings/tokens/create")
    def token_create(request: Request, name: str = Form(""), read_only: str = Form(""), conn=Depends(get_conn)):
        try:
            if len(name) > 60:
                raise ValueError("keep the name under 60 characters")
            token = auth.create_api_token(conn, name, read_only=read_only == "on")
        except ValueError as exc:
            return settings_view(request, conn, "connections", status_code=400, token_error=str(exc)[:1].upper() + str(exc)[1:] + ".")
        conn.commit()
        return settings_view(request, conn, "connections", new_token={"name": " ".join(name.split()), "value": token})

    @app.post("/settings/tokens/revoke")
    def token_revoke(request: Request, name: str = Form(""), conn=Depends(get_conn)):
        found = auth.revoke_api_token(conn, name)
        conn.commit()
        return settings_done(request, f"Token '{name}' revoked. Programs using it are refused from now on." if found
                             else f"There is no token named '{name}'.", "connections")

    # Names in the certificate: the app asks, root applies (dms-tls.path).
    @app.post("/settings/names/{action}")
    def names_change(request: Request, action: str, name: str = Form(""), conn=Depends(get_conn)):
        settings = get_settings()
        try:
            if action not in ("add", "remove") or not tls.requests_available(settings):
                raise tls.TlsError("Names cannot be changed from here on this machine")
            host = (request.headers.get("host") or "").split(":")[0].lower()
            if action == "remove" and name.strip().lower() == host:
                raise tls.TlsError(f"You are using {host} right now. Open DMS by another name first, then remove this one")
            name = tls.ask(action, name, settings)
        except tls.TlsError as exc:
            return settings_view(request, conn, "connections", status_code=400, names_error=str(exc)[:1].upper() + str(exc)[1:] + ".")
        return settings_done(request, f"Asked to {action} {name}. It is applied within a few seconds: reload this page.", "connections")

    # Backups go to an NFS export DMS writes to itself. NFS has no password,
    # so this is Settings-only (the one admin login; API tokens never reach
    # these routes).
    @app.post("/settings/backups")
    def backups_save(request: Request, server: str = Form(""), export: str = Form(""),
                     directory: str = Form(""), uid: str = Form("990"), gid: str = Form("990"),
                     keep_days: str = Form("30"), conn=Depends(get_conn)):
        cfg, errors = backup.from_form(server, export, directory, uid, gid, keep_days)
        if errors:
            return settings_view(request, conn, "backups", status_code=400, backup_form=cfg, backup_errors=errors)
        backup.save(conn, cfg)
        return settings_done(request, "Backups now go to " + backup.where(cfg) + ". The next one is tonight;"
                             " Back up now makes one at once.", "backups")

    @app.post("/settings/backups/test")
    def backups_test(request: Request, server: str = Form(""), export: str = Form(""),
                     directory: str = Form(""), uid: str = Form("990"), gid: str = Form("990"),
                     keep_days: str = Form("30"), conn=Depends(get_conn)):
        cfg, errors = backup.from_form(server, export, directory, uid, gid, keep_days)
        if errors:
            return settings_view(request, conn, "backups", status_code=400, backup_form=cfg, backup_errors=errors)
        ok, message, _ = backup.nfs.test_target(backup.target(cfg), app="DMS")
        return settings_view(request, conn, "backups", backup_form=cfg, backup_test={"ok": ok, "message": message})

    @app.post("/settings/backups/now")
    def backups_now(request: Request, conn=Depends(get_conn)):
        try:
            message = backup.run(get_settings())
        except backup.BackupError as exc:
            message = str(exc)
            return settings_view(request, conn, "backups", status_code=502,
                                 backup_test={"ok": False, "message": "The backup failed: " + message[:1].upper() + message[1:] + "."})
        return settings_done(request, message, "backups")

    @app.get("/settings/backups/list")
    def backups_list(request: Request, conn=Depends(get_conn)):
        cfg = backup.load(conn)
        if not backup.configured(cfg):
            return redirect(request, "/settings/backups")
        try:
            found = backup.list_nfs(cfg)
        except backup.BackupError as exc:
            return settings_view(request, conn, "backups", backup_test={"ok": False, "message": str(exc)})
        return settings_view(request, conn, "backups", nfs_backups=found)

    @app.get("/settings/backups/fetch/{name}")
    def backups_fetch(name: str, conn=Depends(get_conn)):
        settings = get_settings()
        try:
            path = backup.fetch_nfs(backup.load(conn), name, settings)
        except backup.BackupError as exc:
            raise HTTPException(404, str(exc)) from exc
        folder = path.parent
        return FileResponse(path, media_type="application/vnd.sqlite3", filename=f"{name}.db",
                            headers={"Cache-Control": "no-store"},
                            background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True))

    @app.post("/settings/smb")
    def smb_save(request: Request, enabled: str = Form(""), username: str = Form("dms"), password: str = Form(""),
                 password2: str = Form(""), import_enabled: str = Form(""), include_local_only: str = Form(""),
                 conn=Depends(get_conn)):
        settings = get_settings()
        cfg, password, errors = smb.from_form(enabled, username, password, import_enabled, include_local_only)
        if password != password2 and "password" not in errors:
            errors["password"] = "and its repetition differ"
        result = smb.last_result(settings)
        if cfg["enabled"] and not password and not (result and result["password_set"]) and "password" not in errors:
            errors["password"] = "is needed the first time the share is switched on"
        if not smb.requests_available(settings):
            errors["enabled"] = "cannot be changed on this page: this install has no dms-smb unit (run deploy/install.sh)"
        if errors:
            return settings_view(request, conn, "samba", status_code=400, smb_form=cfg, smb_errors=errors)
        smb.save(conn, cfg)
        smb.ask(cfg, password, settings)
        message = ("The Samba share is being switched on. Reload this page in a few seconds; the folders are filled "
                   "within a minute." if cfg["enabled"] else "The Samba share is being switched off.")
        return settings_done(request, message, "samba")

    @app.get("/settings/root-certificate")
    def root_certificate(request: Request):
        """The root certificate as a download. It is public (Caddy also serves
        it at /ca.crt); this is the same file, never a key."""
        path = tls.root_file(get_settings())
        if tls.fingerprint(path) is None:
            raise HTTPException(404, "The root certificate has not been created yet: run dms upgrade-tls on the console.")
        return Response(path.read_bytes(), media_type="application/x-pem-file",
                        headers={"Content-Disposition": 'attachment; filename="dms-root.crt"'})

    # After every other /settings/... page, so a tab's name never hides one.
    @app.get("/settings/{tab}")
    def settings_page(request: Request, tab: str, conn=Depends(get_conn)):
        return settings_view(request, conn, tab)

    @app.get("/updates")
    def updates_page():
        return RedirectResponse("/settings/updates", status_code=303)

    @app.post("/updates/check")
    def update_check(request: Request):
        if updates.available():
            updates.request_check()
        return redirect(request, "/settings/updates")

    @app.post("/updates/token")
    def update_token(request: Request, token: str = Form(""), clear: str = Form("")):
        if updates.available():
            try:
                updates.save_token("clear" if clear else token)
            except ValueError:
                return redirect(request, "/settings/updates?token=bad")
        return redirect(request, "/settings/updates")

    @app.post("/updates/auto")
    def update_auto(request: Request, auto: str = Form("")):
        if updates.available():
            updates.set_auto(auto == "on")
        return redirect(request, "/settings/updates")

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
            backup_cfg=backup.load(conn), backup_last=backup.last(conn), backup_where=backup.where(backup.load(conn)),
            languages=[(lang, lang in installed) for lang in settings.languages],
            api_key_set=bool(settings.anthropic_api_key),
            tls=tls.info(settings), tls_served=tls.served(settings) if settings.behind_caddy else None,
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
            api_tokens=auth.list_api_tokens(conn),
            settings=settings, local_free=local.free, local_total=local.total,
            db_size=settings.db_path.stat().st_size if settings.db_path.exists() else 0,
        )

    return app
