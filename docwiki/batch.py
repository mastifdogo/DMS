"""Backlog imports through the Message Batches API (half price, results
within a day). `docwiki import --batch DIR` only ingests; the worker does the
rest in rounds: OCR everything, send the hard pages for transcription in one
batch, then send every document for enrichment in the next."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pydantic import ValidationError

from . import claude, claude_steps, enrich, escalate, index, ingest, jobs, prompts, review, spend, storage
from .config import Settings, get_settings
from .db import now

log = logging.getLogger("docwiki.batch")

MAX_TRANSCRIBE_REQUESTS = 100   # each carries a page image; keeps a batch well under the 256 MB limit
MAX_ENRICH_REQUESTS = 2000
EST_OUTPUT_TOKENS = 1500
EST_IMAGE_TOKENS = 4000


def import_backlog(conn: sqlite3.Connection, directory: Path, *, batch: bool, settings: Settings | None = None) -> dict:
    """Ingest every supported file under a folder (duplicates are skipped, as
    always). With batch=True their Claude work is saved up for the Batches API."""
    settings = settings or get_settings()
    storage.require_data(settings)
    storage.ensure_dirs(settings)
    report = {"ingested": 0, "duplicates": 0, "ignored": 0, "errors": 0}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if not path.is_file() or any(part.startswith(".") for part in relative.parts):
            continue
        if path.suffix.lower() not in ingest.MEDIA_TYPES:
            report["ignored"] += 1
            continue
        local_only = any(part.lower() == ingest.LOCAL_ONLY for part in relative.parts[:-1])
        try:
            result = ingest.ingest_file(conn, path, source="import", local_only=local_only, settings=settings,
                                        job_payload={"batch": True} if batch else None)
        except storage.StorageUnavailable:
            raise
        except Exception as exc:
            log.error("could not import %s: %s", relative, exc)
            report["errors"] += 1
            continue
        if result.is_duplicate:
            report["duplicates"] += 1
        else:
            report["ingested"] += 1
            if batch:
                conn.execute("UPDATE documents SET batch_mode = 1 WHERE id = ?", (result.document_id,))
    return report


def _estimate(model: str, chars: int, images: int, settings: Settings) -> float:
    tokens = chars // 3 + images * EST_IMAGE_TOKENS
    return spend.cost_usd(model, input_tokens=tokens, output_tokens=EST_OUTPUT_TOKENS, batch=True, settings=settings)


def submit(conn: sqlite3.Connection, settings: Settings | None = None) -> str | None:
    """Send one batch for documents waiting in batch mode, if there are any and
    OCR of the backlog has finished. Returns the batch id."""
    settings = settings or get_settings()
    waiting = conn.execute(
        "SELECT * FROM documents WHERE enrich_status = 'batch_wait' AND status = 'done' ORDER BY id").fetchall()
    if not waiting:
        return None
    still_ocr = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind = 'process' AND status IN ('queued', 'running')").fetchone()[0]
    if still_ocr:
        return None

    requests: list[Request] = []
    pending: list[tuple] = []     # rows for api_calls
    new_status: dict[int, str] = {}
    transcribe_count = 0
    for doc in waiting:
        if not claude_steps.gate(conn, doc, settings):
            continue  # local_only, no key, or the cap: gate() has recorded which
        pages = escalate.pages_needing_escalation(conn, doc["id"], settings)[: settings.escalate_max_pages]
        if pages:
            if transcribe_count + len(pages) > MAX_TRANSCRIBE_REQUESTS and requests:
                claude_steps.set_status(conn, doc["id"], "batch_wait")
                continue
            for page in pages:
                image = escalate.render_page(doc, page["page_no"], settings)
                params, prompt = escalate.build(image, page["raw_text"], settings)
                custom_id = f"t-{doc['id']}-{page['page_no']}"
                requests.append(Request(custom_id=custom_id, params=MessageCreateParamsNonStreaming(**params)))
                pending.append(("transcribe", doc["id"], page["page_no"], params["model"], prompt, custom_id,
                                _estimate(params["model"], len(page["raw_text"]), 1, settings)))
                escalate.mark_sent(conn, page["id"])
                transcribe_count += 1
            new_status[doc["id"]] = "batch_transcribe"
        else:
            if sum(1 for status in new_status.values() if status == "batch_enrich") >= MAX_ENRICH_REQUESTS:
                claude_steps.set_status(conn, doc["id"], "batch_wait")
                continue
            params, prompt, note = enrich.build(conn, doc, settings)
            custom_id = f"e-{doc['id']}"
            requests.append(Request(custom_id=custom_id, params=MessageCreateParamsNonStreaming(**params)))
            pending.append(("enrich", doc["id"], None, params["model"], prompt, custom_id,
                            _estimate(params["model"], len(params["messages"][0]["content"]), 0, settings)))
            conn.execute("UPDATE documents SET enrich_note = ? WHERE id = ?", (note, doc["id"]))
            new_status[doc["id"]] = "batch_enrich"
        # Stop adding once the estimates would take the month over its cap.
        if spend.month_spend(conn) + sum(row[6] for row in pending) >= settings.monthly_spend_cap_usd:
            break
    if not requests:
        return None

    try:
        created = claude.get_client(settings).messages.batches.create(requests=requests)
    except Exception as exc:
        # Nothing was sent: let the pages be sent next time.
        for purpose, document_id, page_no, *_ in pending:
            if purpose == "transcribe":
                conn.execute("UPDATE pages SET escalated = 0 WHERE document_id = ? AND page_no = ?",
                             (document_id, page_no))
        log.error("could not create a batch: %s", type(exc).__name__)
        return None
    conn.execute("INSERT INTO batches(id, created_at, status, request_count) VALUES (?, ?, 'in_progress', ?)",
                 (created.id, now(), len(requests)))
    for purpose, document_id, page_no, model, prompt, custom_id, estimate in pending:
        spend.record(conn, purpose=purpose, model=model, prompt=prompt, status="pending", document_id=document_id,
                     page_no=page_no, batch=True, custom_id=custom_id, estimate_usd=estimate, settings=settings)
    for document_id, status in new_status.items():
        claude_steps.set_status(conn, document_id, status)
    log.info("batch %s sent with %s request(s)", created.id, len(requests))
    return created.id


def _handle_result(conn: sqlite3.Connection, result, settings: Settings) -> None:
    custom_id = result.custom_id
    kind, _, rest = custom_id.partition("-")
    document_id = int(rest.split("-")[0])
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    outcome = result.result
    if doc is None:
        return

    if outcome.type != "succeeded":
        # errored, canceled or expired: nothing was charged; do it directly instead.
        conn.execute("UPDATE api_calls SET status = 'error', cost_usd = 0, error = ? WHERE custom_id = ?"
                     " AND status = 'pending'", (outcome.type, custom_id))
        if kind == "t":
            conn.execute("UPDATE pages SET escalated = 0 WHERE document_id = ? AND page_no = ?",
                         (document_id, int(rest.split("-")[1])))
        _fall_back(conn, document_id)
        return

    message = outcome.message
    try:
        claude.check_stop(message)
    except claude.ClaudeError as exc:
        status = "refusal" if isinstance(exc, claude.ClaudeRefused) else "truncated"
        spend.settle(conn, custom_id, model=message.model, usage=message.usage, status=status, error=str(exc),
                     settings=settings)
        if kind == "t":
            review.add(conn, document_id, f"Claude could not transcribe page {rest.split('-')[1]} (it declined, or "
                                          "the answer was cut off); only the OCR text is there.")
        else:
            review.add(conn, document_id, "Claude declined to summarise this document.")
            claude_steps.set_status(conn, document_id, "review")
        return

    text = claude.text_of(message)
    if kind == "t":
        page_no = int(rest.split("-")[1])
        page = conn.execute("SELECT id FROM pages WHERE document_id = ? AND page_no = ?",
                            (document_id, page_no)).fetchone()
        spend.settle(conn, custom_id, model=message.model, usage=message.usage, status="ok", settings=settings)
        if page:
            escalate.apply(conn, page["id"], text, message.model, prompts.load("transcribe"))
        return
    try:
        parsed = enrich.parse(text)
    except ValidationError as exc:
        spend.settle(conn, custom_id, model=message.model, usage=message.usage, status="invalid",
                     error=str(exc), settings=settings)
        _fall_back(conn, document_id)   # the one retry, made directly
        return
    spend.settle(conn, custom_id, model=message.model, usage=message.usage, status="ok", settings=settings)
    enrich.apply(conn, document_id, parsed, doc["enrich_note"])
    claude_steps.note_uncertain(conn, document_id)


def _fall_back(conn: sqlite3.Connection, document_id: int) -> None:
    status = conn.execute("SELECT enrich_status FROM documents WHERE id = ?", (document_id,)).fetchone()[0]
    if status != "queued":
        claude_steps.enqueue(conn, document_id)


def poll(conn: sqlite3.Connection, settings: Settings | None = None) -> int:
    """Collect the results of batches that have finished. Returns how many did."""
    settings = settings or get_settings()
    open_batches = conn.execute("SELECT id FROM batches WHERE status = 'in_progress' ORDER BY created_at").fetchall()
    if not open_batches or not settings.anthropic_api_key:
        return 0
    client = claude.get_client(settings)
    finished = 0
    for row in open_batches:
        try:
            batch = client.messages.batches.retrieve(row["id"])
            if batch.processing_status != "ended":
                continue
            for result in client.messages.batches.results(row["id"]):   # in any order: keyed by custom_id
                _handle_result(conn, result, settings)
        except Exception as exc:
            log.error("could not read batch %s: %s", row["id"], type(exc).__name__)
            continue
        conn.execute("UPDATE batches SET status = 'ended', ended_at = ? WHERE id = ?", (now(), row["id"]))
        # Documents whose pages were transcribed go round again, this time for enrichment.
        for doc in conn.execute("SELECT id FROM documents WHERE enrich_status = 'batch_transcribe'").fetchall():
            if not conn.execute("SELECT 1 FROM api_calls WHERE document_id = ? AND status = 'pending'",
                                (doc["id"],)).fetchone():
                index.reindex(conn, doc["id"])
                claude_steps.set_status(conn, doc["id"], "batch_wait")
        finished += 1
        log.info("batch %s finished", row["id"])
    return finished
