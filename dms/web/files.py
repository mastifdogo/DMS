"""Serving a document's files from the NAS: the original, the searchable PDF,
and page previews. Shared by the web pages and the API."""

from __future__ import annotations

import sqlite3
import subprocess
import time

from fastapi import HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, Response

from .. import storage
from ..config import get_settings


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


def page_image(doc: sqlite3.Row, page_no: int) -> Response:
    """One page of the scan as a JPEG. Rendered from the archive PDF on first
    use and kept in a small cache on local disk (a preview can always be made
    again; it is not a copy of record)."""
    settings = get_settings()
    if not doc["archive_path"] or not 1 <= page_no <= max(doc["page_count"], 1):
        raise HTTPException(404, "No such page")
    cache = settings.work_dir / "previews"
    stamp = "".join(ch for ch in (doc["processed_at"] or "") if ch.isdigit())
    target = cache / f"{doc['id']}-{page_no}-{stamp}.jpg"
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
        prefix = cache / f".render-{doc['id']}-{page_no}-{time.time_ns()}"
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
