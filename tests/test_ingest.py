"""Ingest: stable-file detection, duplicates, local_only, originals layout."""

from __future__ import annotations

import os
from datetime import datetime

from docwiki import ingest

from .conftest import drop


def documents(conn):
    return conn.execute("SELECT * FROM documents ORDER BY id").fetchall()


def test_file_is_taken_on_the_second_poll_and_moved_to_originals(conn, env, consume):
    source = drop(consume, "text_layer.pdf", "lease.pdf")

    first = ingest.scan_consume(conn, env)
    assert first.ingested == [] and first.waiting == 1
    assert source.exists(), "the first poll only records size and mtime"

    second = ingest.scan_consume(conn, env)
    assert len(second.ingested) == 1
    assert not source.exists()

    (doc,) = documents(conn)
    today = datetime.now()
    assert doc["original_path"] == f"originals/{today:%Y}/{today:%m}/lease.pdf"
    assert (env.data_dir / doc["original_path"]).is_file()
    assert doc["sha256"] == ingest.sha256_file(env.data_dir / doc["original_path"])
    assert doc["status"] == "pending" and doc["title"] == "lease"
    job = conn.execute("SELECT kind, payload FROM jobs").fetchone()
    assert job["kind"] == "process" and str(doc["id"]) in job["payload"]


def test_half_copied_file_is_skipped_until_it_stops_changing(conn, env, consume):
    target = consume / "big-scan.pdf"
    target.write_bytes(b"%PDF-1.4 first part")
    assert ingest.scan_consume(conn, env).waiting == 1

    # Still being copied: it has grown since the last poll.
    with open(target, "ab") as handle:
        handle.write(b" second part")
    report = ingest.scan_consume(conn, env)
    assert report.ingested == [] and report.waiting == 1
    assert target.exists() and documents(conn) == []

    # Same size, newer mtime (a copy tool finishing with a touch): still waits.
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    assert ingest.scan_consume(conn, env).ingested == []

    assert len(ingest.scan_consume(conn, env).ingested) == 1


def test_file_must_also_be_quiet_for_the_stable_period(conn, env, consume, monkeypatch):
    monkeypatch.setenv("DOCWIKI_STABLE_SECONDS", "3600")
    from docwiki import config

    config.reset_settings()
    settings = config.get_settings()
    drop(consume, "text_layer.pdf")
    ingest.scan_consume(conn, settings)
    # Two polls in quick succession (a restarting worker) don't count as stable.
    assert ingest.scan_consume(conn, settings).ingested == []


def test_empty_file_is_never_taken(conn, env, consume):
    (consume / "empty.pdf").write_bytes(b"")
    ingest.scan_consume(conn, env)
    assert ingest.scan_consume(conn, env).ingested == []


def test_duplicate_is_skipped_and_parked(conn, env, consume):
    drop(consume, "text_layer.pdf", "lease.pdf")
    ingest.scan_consume(conn, env)
    ingest.scan_consume(conn, env)

    drop(consume, "text_layer.pdf", "same-file-other-name.pdf")
    ingest.scan_consume(conn, env)
    report = ingest.scan_consume(conn, env)

    assert report.duplicates == 1 and report.ingested == []
    assert len(documents(conn)) == 1
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert (consume / ".duplicates" / "same-file-other-name.pdf").is_file(), "duplicates are kept, not deleted"
    # The parked copy is not picked up again.
    ingest.scan_consume(conn, env)
    assert ingest.scan_consume(conn, env).duplicates == 0


def test_local_only_folder_tags_the_document(conn, env, consume):
    drop(consume, "text_layer.pdf", "local_only/medical/lease.pdf")
    drop(consume, "typed_scan.pdf", "typed.pdf")
    ingest.scan_consume(conn, env)
    ingest.scan_consume(conn, env)

    by_name = {doc["original_name"]: doc for doc in documents(conn)}
    assert by_name["lease.pdf"]["local_only"] == 1
    assert ingest.get_tags(conn, by_name["lease.pdf"]["id"]) == ["local_only"]
    assert by_name["typed.pdf"]["local_only"] == 0


def test_local_only_follows_the_tag(conn, env, consume):
    drop(consume, "text_layer.pdf")
    ingest.scan_consume(conn, env)
    (doc_id,) = ingest.scan_consume(conn, env).ingested
    ingest.set_tags(conn, doc_id, ["Bank", " local_only "])
    assert conn.execute("SELECT local_only FROM documents").fetchone()[0] == 1
    ingest.set_tags(conn, doc_id, ["bank"])
    assert conn.execute("SELECT local_only FROM documents").fetchone()[0] == 0


def test_unsupported_and_hidden_files_are_left_alone(conn, env, consume):
    (consume / "notes.docx").write_bytes(b"not a scan")
    (consume / ".hidden.pdf").write_bytes(b"%PDF")
    (consume / "copying.pdf.part").write_bytes(b"%PDF")
    drop(consume, "text_layer.pdf", "backlog/old.pdf")
    ingest.scan_consume(conn, env)
    report = ingest.scan_consume(conn, env)
    assert report.ingested == [] and report.ignored == 1
    assert (consume / "notes.docx").exists() and (consume / "backlog" / "old.pdf").exists()


def test_same_name_different_content_keeps_both(conn, env, consume):
    drop(consume, "text_layer.pdf", "scan.pdf")
    ingest.scan_consume(conn, env)
    ingest.scan_consume(conn, env)
    drop(consume, "typed_scan.pdf", "scan.pdf")
    ingest.scan_consume(conn, env)
    ingest.scan_consume(conn, env)
    paths = [doc["original_path"] for doc in documents(conn)]
    assert len(set(paths)) == 2 and all((env.data_dir / path).is_file() for path in paths)
