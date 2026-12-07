"""Backlog import through the Message Batches API (faked)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from docwiki import batch, cli, storage, worker

from .conftest import FIXTURES, GOOD_ENRICHMENT, drop, make_document, message


def status(conn, doc_id):
    return conn.execute("SELECT enrich_status FROM documents WHERE id = ?", (doc_id,)).fetchone()[0]


def test_backlog_goes_through_two_batch_rounds_at_half_price(conn, env, fake_claude):
    clean = make_document(conn, status="batch_wait", name="clean.pdf")
    hard = make_document(conn, pages=((30.0, "Cyl le Pybe"), (96.0, "typed")), status="batch_wait", name="hard.pdf")
    private = make_document(conn, local_only=True, status="batch_wait", name="private.pdf")

    # Round 1: the clean document's enrichment and the hard page's transcription.
    first = batch.submit(conn)
    (requests,) = fake_claude.batches_created
    assert sorted(r["custom_id"] for r in requests) == [f"e-{clean}", f"t-{hard}-1"]
    assert (status(conn, clean), status(conn, hard), status(conn, private)) == \
        ("batch_enrich", "batch_transcribe", "local_only")
    assert fake_claude.calls == [], "nothing is sent directly"
    transcribe = next(r for r in requests if r["custom_id"].startswith("t-"))["params"]
    assert transcribe["model"] == "claude-sonnet-5-5" and transcribe["messages"][0]["content"][0]["type"] == "image"
    assert "fallbacks" not in transcribe, "the Batches API does not take fallbacks"

    pending = conn.execute("SELECT * FROM api_calls WHERE status = 'pending'").fetchall()
    assert len(pending) == 2 and all(row["cost_usd"] > 0 and row["is_batch"] for row in pending), \
        "estimates count towards the cap while the batch runs"
    assert batch.submit(conn) is None, "nothing more to send until results are in"
    assert batch.poll(conn) == 0, "still in progress"

    fake_claude.finish_batch(first)
    assert batch.poll(conn) == 1
    assert status(conn, clean) == "done" and status(conn, hard) == "batch_wait"
    page = conn.execute("SELECT * FROM pages WHERE document_id = ? AND page_no = 1", (hard,)).fetchone()
    assert page["corrected_text"].startswith("Call the plumber") and page["raw_text"] == "Cyl le Pybe"
    settled = conn.execute("SELECT * FROM api_calls WHERE custom_id = ?", (f"t-{hard}-1",)).fetchone()
    assert settled["status"] == "ok" and settled["input_tokens"] == 1200
    assert settled["cost_usd"] == pytest.approx((1200 * 2 + 300 * 10) / 1e6 / 2), "actual usage, at half price"

    # Round 2: the hard document is enriched from its corrected text.
    second = batch.submit(conn)
    (request,) = fake_claude.batches_created[1]
    assert request["custom_id"] == f"e-{hard}" and "Call the plumber" in request["params"]["messages"][0]["content"]
    fake_claude.finish_batch(second)
    batch.poll(conn)
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (hard,)).fetchone()
    assert doc["enrich_status"] == "done" and doc["title"] == GOOD_ENRICHMENT["title"]
    assert conn.execute("SELECT COUNT(*) FROM api_calls WHERE status = 'pending'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM batches WHERE status = 'in_progress'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM api_calls WHERE document_id = ?", (private,)).fetchone()[0] == 0


def test_failed_and_invalid_batch_results_are_retried_directly(conn, env, fake_claude):
    expired = make_document(conn, status="batch_wait", name="a.pdf")
    invalid = make_document(conn, status="batch_wait", name="b.pdf")
    batch_id = batch.submit(conn)

    def outcome(custom_id):
        if custom_id == f"e-{expired}":
            return SimpleNamespace(type="expired")
        return SimpleNamespace(type="succeeded", message=message("not json"))

    fake_claude.finish_batch(batch_id, outcome)
    batch.poll(conn)
    assert status(conn, expired) == "queued" and status(conn, invalid) == "queued"
    row = conn.execute("SELECT * FROM api_calls WHERE custom_id = ?", (f"e-{expired}",)).fetchone()
    assert row["status"] == "error" and row["cost_usd"] == 0, "an expired request costs nothing"
    assert conn.execute("SELECT status FROM api_calls WHERE custom_id = ?", (f"e-{invalid}",)).fetchone()[0] == "invalid"

    worker.run_once(conn)   # the direct retry
    assert status(conn, expired) == "done" and status(conn, invalid) == "done"
    assert len(fake_claude.calls) == 2


def test_batch_waits_for_ocr_to_finish_and_for_the_cap(conn, env, fake_claude):
    from docwiki import jobs

    doc_id = make_document(conn, status="batch_wait")
    job_id = jobs.enqueue(conn, "process", {"document_id": 999})
    assert batch.submit(conn) is None, "one batch for the whole backlog, not one per document"
    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    conn.execute("INSERT INTO api_calls(created_at, purpose, model, prompt_name, prompt_version, cost_usd, status)"
                 " VALUES (datetime('now'), 'enrich', 'm', 'enrich', 1, 10, 'ok')")
    assert batch.submit(conn) is None and fake_claude.batches_created == []
    assert status(conn, doc_id) == "paused_cap"


def test_import_command_ingests_a_folder(conn, env, consume, capsys):
    backlog = consume / "backlog"
    drop(backlog, "text_layer.pdf", "2019/lease.pdf")
    drop(backlog, "text_layer.pdf", "2019/lease-again.pdf")
    drop(backlog, "typed_scan.pdf", "local_only/private.pdf")
    (backlog / "notes.txt").write_text("not a scan")

    assert cli.main(["import", "--batch", str(backlog)]) == 0
    assert "imported 2, skipped 1 duplicate(s), ignored 1" in capsys.readouterr().out
    docs = conn.execute("SELECT * FROM documents ORDER BY original_name").fetchall()
    assert [(d["original_name"], d["batch_mode"], d["local_only"], d["source"]) for d in docs] == \
        [("lease-again.pdf", 1, 0, "import"), ("private.pdf", 1, 1, "import")]
    payloads = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM jobs")]
    assert all(payload["batch"] is True for payload in payloads)
    assert not (backlog / "2019" / "lease-again.pdf").exists() and (backlog / "2019" / "lease.pdf").exists(), \
        "imported files move to originals; the duplicate stays where it was"


def test_import_fails_cleanly_without_the_nas(conn, env, tmp_path, capsys):
    source = tmp_path / "elsewhere"
    source.mkdir()
    env.data_dir.rmdir()
    storage._cache = None
    assert cli.main(["import", "--batch", str(source)]) == 1
    assert "NAS unavailable" in capsys.readouterr().err


@pytest.mark.ocr
def test_imported_scan_is_ocred_then_waits_for_the_batch(conn, env, consume, fake_claude, monkeypatch):
    backlog = consume / "backlog"
    drop(backlog, "handwritten_note.png")
    cli.main(["import", "--batch", str(backlog)])
    worker.run_once(conn)

    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["status"] == "done" and doc["enrich_status"] == "batch_transcribe"
    assert fake_claude.calls == [] and len(fake_claude.batches_created) == 1
    assert fake_claude.batches_created[0][0]["custom_id"] == f"t-{doc['id']}-1"
