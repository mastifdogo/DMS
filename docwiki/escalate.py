"""Step 3 of the pipeline: pages Tesseract could not read well are sent, as
images, to Claude. The answer goes in corrected_text; raw OCR is untouched."""

from __future__ import annotations

import base64
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from . import claude, prompts, storage
from .config import Settings, get_settings

MAX_TOKENS = 16000
RENDER_DPI = 200


def pages_needing_escalation(conn: sqlite3.Connection, document_id: int, settings: Settings) -> list[sqlite3.Row]:
    """OCR'd pages whose mean word confidence is below the threshold, or that
    look handwritten, and that have not been sent before."""
    return conn.execute(
        "SELECT * FROM pages WHERE document_id = ? AND source = 'tesseract' AND escalated = 0"
        " AND corrected_text IS NULL AND (handwritten = 1 OR (confidence IS NOT NULL AND confidence < ?))"
        " ORDER BY page_no",
        (document_id, settings.confidence_threshold),
    ).fetchall()


def render_page(doc: sqlite3.Row, page_no: int, settings: Settings) -> bytes:
    """One page of the archive PDF as a JPEG (rendered in a temp dir on local disk)."""
    storage.require_data(settings)
    source = storage.resolve(doc["archive_path"], settings)
    settings.work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="render-", dir=settings.work_dir) as tmp:
        prefix = Path(tmp) / "page"
        done = subprocess.run(
            ["pdftoppm", "-r", str(RENDER_DPI), "-f", str(page_no), "-l", str(page_no), "-singlefile", "-jpeg",
             str(source), str(prefix)], capture_output=True, timeout=120)
        image = prefix.with_suffix(".jpg")
        if done.returncode != 0 or not image.is_file():
            raise claude.ClaudeError(f"could not render page {page_no} for transcription", retry=False)
        return image.read_bytes()


def build(image: bytes, raw_text: str, settings: Settings) -> tuple[dict, prompts.Prompt]:
    prompt = prompts.load("transcribe")
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                     "data": base64.standard_b64encode(image).decode("ascii")}},
        {"type": "text", "text": "Transcribe this page.\n\nWhat OCR software read from it (unreliable):\n"
                                 f"<ocr>\n{raw_text.strip() or '(nothing)'}\n</ocr>"},
    ]
    params = claude.request_params(model=settings.model_strong, system=prompt.text, content=content,
                                   max_tokens=MAX_TOKENS, effort=settings.effort_strong)
    return params, prompt


def mark_sent(conn: sqlite3.Connection, page_id: int) -> None:
    conn.execute("UPDATE pages SET escalated = 1 WHERE id = ?", (page_id,))


def apply(conn: sqlite3.Connection, page_id: int, text: str, model: str, prompt: prompts.Prompt) -> None:
    """Store a transcription beside the raw OCR, never over it."""
    conn.execute("UPDATE pages SET corrected_text = ?, corrected_model = ?, corrected_prompt = ?, escalated = 1"
                 " WHERE id = ?", (text, model, prompt.label, page_id))


def transcribe_page(conn: sqlite3.Connection, doc: sqlite3.Row, page: sqlite3.Row,
                    settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    image = render_page(doc, page["page_no"], settings)
    params, prompt = build(image, page["raw_text"], settings)
    mark_sent(conn, page["id"])
    text = claude.complete(conn, purpose="transcribe", prompt=prompt, params=params, document_id=doc["id"],
                           page_no=page["page_no"], settings=settings)
    apply(conn, page["id"], text, params["model"], prompt)
