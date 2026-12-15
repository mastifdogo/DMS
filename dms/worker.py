"""The worker service: polls the consume folder, runs queued jobs and keeps the Samba
share's folders up to date.

It starts whether or not the NAS is there. While /data is unavailable it does
nothing but check again; it never falls back to the container's disk."""

from __future__ import annotations

import json
import logging
import signal
import sqlite3
import threading
import time

from . import batch, claude, claude_steps, db, immich, ingest, jobs, pipeline, servers, sidecar, smb, storage
from .config import Settings, get_settings
from .extract import ExtractError

log = logging.getLogger("dms.worker")
BATCH_POLL_SECONDS = 60


def run_immich_job(conn: sqlite3.Connection, job: sqlite3.Row, payload: dict, settings: Settings) -> None:
    """Send one picture to Immich. Its failures touch only the picture's
    Immich state, never the document's own status."""
    document_id = payload["immich_document_id"]
    try:
        immich.push(conn, document_id, settings)
        jobs.finish(conn, job["id"])
    except storage.StorageUnavailable as exc:
        jobs.postpone(conn, job, 60, f"NAS unavailable: {exc}")
    except Exception as exc:
        retry = isinstance(exc, immich.ImmichError) and exc.retry
        if not isinstance(exc, immich.ImmichError):
            log.exception("job %s failed", job["id"])
        else:
            log.warning("job %s: %s", job["id"], exc)
        again = jobs.fail(conn, job, str(exc), final=not retry)
        immich.note_error(conn, document_id, str(exc), final=not again)


def run_job(conn: sqlite3.Connection, job: sqlite3.Row, settings: Settings) -> None:
    payload = json.loads(job["payload"] or "{}")
    if job["kind"] == immich.JOB_KIND:
        run_immich_job(conn, job, payload, settings)
        return
    document_id = payload.get("document_id")
    try:
        if job["kind"] == "process":
            pipeline.process_document(conn, document_id, force_ocr=bool(payload.get("force_ocr")), settings=settings)
            # Extraction is done and searchable. Claude's part is its own job,
            # so a slow or failing API never holds up OCR.
            if payload.get("batch"):
                claude_steps.set_status(conn, document_id, "batch_wait")
            else:
                claude_steps.enqueue(conn, document_id)
        elif job["kind"] == "claude":
            claude_steps.run_document(conn, document_id, settings)
        elif job["kind"] == "deliver":
            servers.prepare(conn, payload["delivery_id"], settings)
        else:
            raise ExtractError(f"unknown job kind: {job['kind']}")
        jobs.finish(conn, job["id"])
    except storage.StorageUnavailable as exc:
        log.warning("job %s postponed: %s", job["id"], exc)
        jobs.postpone(conn, job, 60, f"NAS unavailable: {exc}")
        if document_id:
            pipeline.mark_pending(conn, document_id)
    except claude.ClaudeError as exc:
        log.error("job %s: %s", job["id"], exc)
        if not jobs.fail(conn, job, str(exc), final=not exc.retry):
            if job["kind"] == "deliver":
                servers.give_up(conn, payload["delivery_id"], str(exc))
            else:
                claude_steps.give_up(conn, document_id, str(exc))
    except Exception as exc:
        if job["kind"] == "deliver":
            log.exception("job %s failed", job["id"])
            if not jobs.fail(conn, job, str(exc)):
                servers.give_up(conn, payload["delivery_id"], str(exc))
            return
        if job["kind"] == "claude":
            log.exception("job %s failed", job["id"])
            if not jobs.fail(conn, job, str(exc)):
                claude_steps.give_up(conn, document_id, str(exc))
            return
        if not isinstance(exc, ExtractError):
            log.exception("job %s failed", job["id"])
        else:
            log.error("job %s failed: %s", job["id"], exc)
        retry = jobs.fail(conn, job, str(exc))
        if document_id:
            if retry:
                pipeline.mark_pending(conn, document_id)
            else:
                pipeline.mark_error(conn, document_id, str(exc))


def run_once(conn: sqlite3.Connection, settings: Settings | None = None, scan: bool = True) -> dict:
    """One pass: check the NAS, poll the consume folder, run every due job."""
    settings = settings or get_settings()
    status = storage.check_data(settings)
    summary = {"nas_ok": status.ok, "nas_reason": status.reason, "ingested": 0, "jobs": 0}
    db.kv_set(conn, "worker_heartbeat", str(time.time()))
    db.kv_set(conn, "worker_nas", "ok" if status.ok else status.reason)
    try:
        # The Samba share's folders: links on the container's own disk, so
        # they are kept up to date whether or not the NAS answers.
        smb.refresh(conn, settings)
    except Exception:
        log.exception("updating the Samba share's folders failed")
    if not status.ok:
        return summary
    try:
        storage.ensure_dirs(settings)
        if scan:
            report = ingest.scan_consume(conn, settings)
            summary["ingested"] = len(report.ingested)
            summary["duplicates"] = report.duplicates
            summary["waiting"] = report.waiting
    except storage.StorageUnavailable as exc:
        summary.update(nas_ok=False, nas_reason=str(exc))
        return summary
    try:
        claude_steps.resume_waiting(conn, settings)
        last_poll = float(db.kv_get(conn, "batch_last_poll", "0"))
        if time.time() - last_poll >= BATCH_POLL_SECONDS:
            db.kv_set(conn, "batch_last_poll", str(time.time()))
            batch.poll(conn, settings)
    except storage.StorageUnavailable as exc:
        summary.update(nas_ok=False, nas_reason=str(exc))
        return summary
    while True:
        job = jobs.claim(conn)
        if job is None:
            break
        run_job(conn, job, settings)
        summary["jobs"] += 1
        db.kv_set(conn, "worker_heartbeat", str(time.time()))
    try:
        batch.submit(conn, settings)
    except storage.StorageUnavailable:
        pass  # the page images are on the NAS; next pass
    try:
        # Each changed document's details and text, next to its original on the NAS.
        summary["sidecars"] = sidecar.write_due(conn, settings)
    except storage.StorageUnavailable:
        pass  # they stay due; next pass
    return summary


def main() -> None:
    settings = get_settings()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    recovered = jobs.recover(conn)
    if recovered:
        log.info("re-queued %s job(s) left running by a previous worker", recovered)
    log.info("worker started: data=%s languages=%s poll=%ss", settings.data_dir, settings.ocr_langs,
             settings.poll_interval)

    last_scan, nas_was_ok = 0.0, None
    while not stop.is_set():
        scan = time.time() - last_scan >= settings.poll_interval
        try:
            summary = run_once(conn, settings, scan=scan)
        except Exception:
            log.exception("worker pass failed")
            summary = {"nas_ok": nas_was_ok, "nas_reason": ""}
        if scan:
            last_scan = time.time()
        if summary["nas_ok"] != nas_was_ok:
            if summary["nas_ok"]:
                log.info("NAS available at %s", settings.data_dir)
            else:
                log.warning("NAS unavailable: %s. Waiting; nothing is written to the container disk.",
                            summary["nas_reason"])
            nas_was_ok = summary["nas_ok"]
        stop.wait(5)
    conn.close()
    log.info("worker stopped")
