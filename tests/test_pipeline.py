"""Extraction with the real Tesseract, OCRmyPDF and poppler."""

from __future__ import annotations

import subprocess

import pytest

from docwiki import index, ingest, worker

from .conftest import drop

pytestmark = pytest.mark.ocr


def run(conn, env, consume, fixture, name=None):
    drop(consume, fixture, name)
    worker.run_once(conn, env)
    worker.run_once(conn, env)
    doc = conn.execute("SELECT * FROM documents ORDER BY id DESC LIMIT 1").fetchone()
    pages = conn.execute("SELECT * FROM pages WHERE document_id = ? ORDER BY page_no", (doc["id"],)).fetchall()
    return doc, pages


def test_pdf_with_text_layer_is_not_ocred(conn, env, consume):
    doc, pages = run(conn, env, consume, "text_layer.pdf")
    assert doc["status"] == "done" and doc["text_source"] == "text_layer" and doc["page_count"] == 2
    assert [page["source"] for page in pages] == ["text_layer", "text_layer"]
    assert all(page["confidence"] is None for page in pages)
    assert "Monthly rent 950 euros" in pages[0]["raw_text"]
    assert "washing machine" in pages[1]["raw_text"]
    assert doc["mean_confidence"] is None
    assert (env.data_dir / doc["archive_path"]).is_file()


def test_typed_scan_is_ocred_with_confidence_and_a_searchable_pdfa(conn, env, consume):
    doc, pages = run(conn, env, consume, "typed_scan.pdf")
    assert doc["status"] == "done" and doc["text_source"] == "ocr" and len(pages) == 1
    page = pages[0]
    assert page["source"] == "tesseract" and page["confidence"] > 85
    assert "Invoice number 48213" in page["raw_text"]
    assert "RWC-2024-0931" in page["raw_text"]
    assert "période" in page["raw_text"], "the French language pack is in use"
    assert page["corrected_text"] is None, "nothing but Claude writes corrected text"

    archive = env.data_dir / doc["archive_path"]
    assert archive.parent.parent.parent.name == "archive"
    text = subprocess.run(["pdftotext", str(archive), "-"], capture_output=True, text=True).stdout
    assert "Riverside Water Company" in text, "the archive copy is searchable"
    info = subprocess.run(["pdfinfo", "-meta", str(archive)], capture_output=True, text=True).stdout
    assert "pdfaid" in info, "the archive copy declares PDF/A"
    assert not list(env.work_dir.iterdir()), "the temp dir on local disk is cleaned up"


def test_skewed_phone_photo_is_read(conn, env, consume):
    doc, pages = run(conn, env, consume, "skewed_photo.jpg")
    assert doc["status"] == "done" and doc["media_type"] == "image/jpeg"
    text = pages[0]["raw_text"]
    assert "Garage Lemoine" in text and "312.50" in text and "84213" in text
    assert pages[0]["confidence"] > 70
    assert (env.data_dir / doc["original_path"]).suffix == ".jpg", "the original photo is kept as it was"


def test_handwritten_note_gets_a_low_confidence(conn, env, consume):
    doc, pages = run(conn, env, consume, "handwritten_note.png")
    assert doc["status"] == "done"
    assert pages[0]["confidence"] is None or pages[0]["confidence"] < env.confidence_threshold


def test_search_finds_ocr_text_with_a_highlighted_snippet(conn, env, consume):
    run(conn, env, consume, "typed_scan.pdf")
    run(conn, env, consume, "text_layer.pdf")

    (hit,) = index.search(conn, "quarterly water")
    assert hit["original_name"] == "typed_scan.pdf"
    assert "<mark>quarterly</mark> <mark>water</mark>" in index.highlight(hit["snippet"])

    assert [row["original_name"] for row in index.search(conn, "periode")] == ["typed_scan.pdf"], \
        "accents are ignored when searching"
    assert [row["original_name"] for row in index.search(conn, "refrig")] == ["text_layer.pdf"], \
        "the last word matches as a prefix"
    assert index.search(conn, "water refrigerator") == []


def test_broken_pdf_ends_as_an_error_after_retries(conn, env, consume):
    (consume / "broken.pdf").write_bytes(b"%PDF-1.4 this is not really a PDF")
    worker.run_once(conn, env)
    worker.run_once(conn, env)
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["status"] == "pending", "a failure is retried before it is final"
    conn.execute("UPDATE jobs SET run_after = '2000-01-01T00:00:00+00:00', attempts = max_attempts - 1")
    worker.run_once(conn, env)
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["status"] == "error" and "PDF" in doc["error"]


def test_reprocess_with_forced_ocr_replaces_the_text_layer(conn, env, consume):
    from docwiki import pipeline

    doc, _ = run(conn, env, consume, "text_layer.pdf")
    pipeline.process_document(conn, doc["id"], force_ocr=True, settings=env)
    pages = conn.execute("SELECT * FROM pages WHERE document_id = ? ORDER BY page_no", (doc["id"],)).fetchall()
    assert [page["source"] for page in pages] == ["tesseract", "tesseract"]
    assert pages[0]["confidence"] is not None and "Lease agreement" in pages[0]["raw_text"]


def test_tags_are_searchable(conn, env, consume):
    doc, _ = run(conn, env, consume, "text_layer.pdf")
    ingest.set_tags(conn, doc["id"], ["housing"])
    index.reindex(conn, doc["id"])
    assert len(index.search(conn, "housing")) == 1
    assert len(index.search(conn, "", index.Filters(tag="housing"))) == 1
    assert index.search(conn, "", index.Filters(tag="other")) == []
