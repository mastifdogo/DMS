"""Taking in an uploaded file. Shared by the upload page and the API."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile
from fastapi.concurrency import run_in_threadpool

from .. import db, ingest, storage
from ..config import get_settings


@dataclass
class Outcome:
    name: str
    status: str                 # ok | duplicate | error
    document_id: int | None = None
    message: str = ""
    http_status: int = 200      # what the API answers for this outcome


def _ingest(target: Path, name: str, local_only: bool) -> Outcome:
    """Runs in a worker thread: hashing and moving a file must not stall the server."""
    conn = db.connect()
    try:
        result = ingest.ingest_file(conn, target, source="upload", original_name=name, local_only=local_only,
                                    settings=get_settings())
    except storage.StorageUnavailable as exc:
        return Outcome(name, "error", message=f"NAS unavailable, not saved: {exc}", http_status=503)
    except OSError as exc:
        return Outcome(name, "error", message=f"Could not save: {exc.strerror or exc}", http_status=500)
    finally:
        conn.close()
    if result.is_duplicate:
        return Outcome(name, "duplicate", document_id=result.duplicate_of)
    return Outcome(name, "ok", document_id=result.document_id, http_status=201)


async def receive(upload_file: UploadFile, local_only: bool) -> Outcome:
    """Check one uploaded file and hand it to the pipeline. The caller has
    already made sure the NAS is there: nothing is kept on the container's disk
    in its place."""
    settings = get_settings()
    name = ingest.safe_name(upload_file.filename or "upload")
    if Path(name).suffix.lower() not in ingest.MEDIA_TYPES:
        return Outcome(name, "error", message="Unsupported file type.", http_status=415)
    limit = settings.max_upload_mb * 1024 * 1024
    settings.work_dir.mkdir(parents=True, exist_ok=True)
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
            return Outcome(name, "error", message=f"Larger than {settings.max_upload_mb} MB.", http_status=413)
        if size == 0:
            return Outcome(name, "error", message="The file is empty.", http_status=400)
        return await run_in_threadpool(_ingest, target, name, local_only)
    finally:
        shutil.rmtree(spool, ignore_errors=True)
