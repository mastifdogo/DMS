"""Sidecar files: a document's details and text next to its original on the NAS."""

from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from docwiki import cli, db, index, ingest, review, sidecar, storage, worker


def add_document(conn, env, text="Annual boiler inspection passed", title="Boiler report"):
    """A processed document with a real original on the NAS, without running OCR."""
    folder = env.originals_dir / "2026" / "12"
    folder.mkdir(parents=True, exist_ok=True)
    name = title.lower().replace(" ", "-") + ".pdf"
    (folder / name).write_bytes(b"%PDF-1.4 " + text.encode())
    sha = __import__("hashlib").sha256((title + text).encode()).hexdigest()
    conn.execute(
        "INSERT INTO documents(sha256, original_name, original_path, media_type, size_bytes, source, status,"
        " title, page_count, created_at, updated_at) VALUES (?, ?, ?, 'application/pdf', 10, 'upload', 'done',"
        " ?, 1, ?, ?)", (sha, name, f"originals/2026/12/{name}", title, db.now(), db.now()))
    doc_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("INSERT INTO pages(document_id, page_no, raw_text, confidence, source)"
                 " VALUES (?, 1, ?, 55.0, 'tesseract')", (doc_id, text))
    index.reindex(conn, doc_id)
    return doc_id


def read(env, conn, document_id):
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    return json.loads(sidecar.path_for(doc, env).read_text())


def test_sidecar_is_written_next_to_the_original_and_holds_everything(env, conn):
    doc_id = add_document(conn, env, text="Annual boiler inspection passed", title="Boiler report")
    ingest.update_meta(conn, doc_id, {"correspondent": "Heatco", "tags": ["house", "boiler"], "document_date": "2026-03-04"})
    assert sidecar.due(conn) == 1
    assert sidecar.write_due(conn, env) == 1
    assert sidecar.due(conn) == 0
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    path = sidecar.path_for(doc, env)
    assert path == storage.resolve(doc["original_path"], env).with_name(path.name)
    assert path.name.endswith(".dms.json") and not list(path.parent.glob("*.part"))
    data = read(env, conn, doc_id)
    assert data["dms_sidecar"] == 1 and data["sha256"] == doc["sha256"] and data["id"] == doc_id
    assert data["title"] == "Boiler report" and data["correspondent"] == "Heatco" and data["document_date"] == "2026-03-04"
    assert data["tags"] == ["boiler", "house"]
    assert data["pages"][0]["raw_text"] == "Annual boiler inspection passed"
    assert "password" not in json.dumps(data) and "token" not in json.dumps(data)


def test_every_kind_of_change_makes_the_sidecar_due_again(env, conn):
    doc_id = add_document(conn, env)
    sidecar.write_due(conn, env)
    changes = [
        lambda: ingest.update_meta(conn, doc_id, {"title": "New title"}),
        lambda: ingest.set_tags(conn, doc_id, ["tax"]),
        lambda: conn.execute("UPDATE pages SET corrected_text = 'read by Claude' WHERE document_id = ?", (doc_id,)),
        lambda: review.add(conn, doc_id, "look at page 1"),
        lambda: conn.execute("UPDATE documents SET summary = 'A summary' WHERE id = ?", (doc_id,)),
    ]
    for change in changes:
        change()
        assert sidecar.due(conn) == 1
        assert sidecar.write_due(conn, env) == 1
        assert sidecar.due(conn) == 0
    data = read(env, conn, doc_id)
    assert data["title"] == "New title" and data["tags"] == ["tax"] and data["summary"] == "A summary"
    assert data["pages"][0]["corrected_text"] == "read by Claude" and data["needs_review"] == 1
    # Writing the sidecar is not itself a change.
    assert sidecar.write_due(conn, env) == 0


def test_a_document_still_being_processed_waits(env, conn):
    doc_id = add_document(conn, env)
    conn.execute("UPDATE documents SET status = 'processing' WHERE id = ?", (doc_id,))
    assert sidecar.write_due(conn, env) == 0
    conn.execute("UPDATE documents SET status = 'done' WHERE id = ?", (doc_id,))
    assert sidecar.write_due(conn, env) == 1


def test_nothing_is_written_while_the_nas_is_away(env, conn, monkeypatch):
    add_document(conn, env)
    shutil.move(env.data_dir, env.data_dir.with_name("gone"))
    storage._cache = None
    with pytest.raises(storage.StorageUnavailable):
        sidecar.write_due(conn, env)
    assert sidecar.due(conn) == 1
    assert not env.data_dir.exists()
    assert worker.run_once(conn, env)["nas_ok"] is False


def test_the_worker_writes_sidecars(env, conn):
    doc_id = add_document(conn, env)
    summary = worker.run_once(conn, env)
    assert summary["sidecars"] == 1
    assert read(env, conn, doc_id)["title"] == "Boiler report"


def fresh_database(env) -> sqlite3.Connection:
    """The container is lost: a new, empty database, the NAS as it was."""
    for suffix in ("", "-wal", "-shm"):
        env.db_path.with_name(env.db_path.name + suffix).unlink(missing_ok=True)
    db.migrate(env.db_path)
    return db.connect(env.db_path)


def test_restore_brings_documents_back_without_ocr(env, conn):
    first = add_document(conn, env, text="Annual boiler inspection passed", title="Boiler report")
    second = add_document(conn, env, text="Water bill for March", title="Water bill")
    ingest.update_meta(conn, second, {"tags": ["utilities", "local_only"], "summary": "March water"})
    conn.execute("UPDATE pages SET corrected_text = 'Water bill for March, corrected' WHERE document_id = ?", (second,))
    conn.execute("UPDATE documents SET enrich_status = 'queued' WHERE id = ?", (first,))
    sidecar.write_due(conn, env)
    conn.close()

    new = fresh_database(env)
    try:
        dry = sidecar.restore(new, env, dry_run=True)
        assert len(dry.added) == 2 and new.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
        report = sidecar.restore(new, env)
        assert len(report.added) == 2 and not report.skipped and not report.no_sidecar
        docs = {row["title"]: row for row in new.execute("SELECT * FROM documents")}
        # The same numbers as before: citations and the wiki's links still point at them.
        assert docs["Boiler report"]["id"] == first and docs["Water bill"]["id"] == second
        water = docs["Water bill"]
        assert water["local_only"] == 1 and water["summary"] == "March water" and water["status"] == "done"
        assert ingest.get_tags(new, second) == ["local_only", "utilities"]
        page = new.execute("SELECT * FROM pages WHERE document_id = ?", (second,)).fetchone()
        assert page["corrected_text"] == "Water bill for March, corrected"
        assert [row["id"] for row in index.search(new, "boiler")] == [first]
        assert [row["id"] for row in index.search(new, "corrected")] == [second]
        # Caught mid-flight: waits for Claude again instead of hanging in "queued".
        assert docs["Boiler report"]["enrich_status"] == "waiting_key"
        assert new.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0   # no OCR, no Claude
        assert sidecar.due(new) == 0
        again = sidecar.restore(new, env)
        assert not again.added and not again.updated and again.unchanged == 2
    finally:
        new.close()


def test_restore_updates_what_was_edited_after_the_backup_and_leaves_newer_alone(env, conn):
    doc_id = add_document(conn, env, title="Old title")
    sidecar.write_due(conn, env)
    conn.execute("UPDATE documents SET updated_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (doc_id,))
    # The sidecar on the NAS is newer than this (restored) database row.
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    path = sidecar.path_for(doc, env)
    data = json.loads(path.read_text())
    data.update(title="Edited after the backup", updated_at="2026-06-01T00:00:00+00:00", tags=["edited"])
    data["pages"][0]["corrected_text"] = "new text"
    path.write_text(json.dumps(data))
    report = sidecar.restore(conn, env)
    assert len(report.updated) == 1 and not report.added
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    assert doc["title"] == "Edited after the backup" and doc["updated_at"] == "2026-06-01T00:00:00+00:00"
    assert ingest.get_tags(conn, doc_id) == ["edited"]
    assert [row["id"] for row in index.search(conn, "edited backup")] == [doc_id]
    # Now the database is newer than the file: restore does not go backwards.
    ingest.update_meta(conn, doc_id, {"title": "Newest"})
    conn.execute("UPDATE documents SET updated_at = '2026-07-01T00:00:00+00:00' WHERE id = ?", (doc_id,))
    assert sidecar.restore(conn, env).unchanged == 1
    assert conn.execute("SELECT title FROM documents WHERE id = ?", (doc_id,)).fetchone()[0] == "Newest"


def test_restore_skips_bad_sidecars_and_reports_originals_without_one(env, conn):
    doc_id = add_document(conn, env)
    sidecar.write_due(conn, env)
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    folder = sidecar.path_for(doc, env).parent
    (folder / "broken.pdf.dms.json").write_text("{not json")
    (folder / "other.pdf.dms.json").write_text(json.dumps({"dms_sidecar": 99}))
    (folder / "orphan.pdf.dms.json").write_text(sidecar.path_for(doc, env).read_text().replace(doc["sha256"], "f" * 64))
    (folder / "no-sidecar.pdf").write_bytes(b"%PDF-1.4 arrived just before the crash")
    conn.close()
    new = fresh_database(env)
    try:
        report = sidecar.restore(new, env)
        assert len(report.added) == 1
        assert sorted(line.split(":")[0].rsplit("/", 1)[1] for line in report.skipped) == [
            "broken.pdf.dms.json", "orphan.pdf.dms.json", "other.pdf.dms.json"]
        assert [path.rsplit("/", 1)[1] for path in report.no_sidecar] == ["no-sidecar.pdf"]
    finally:
        new.close()


def test_restore_cannot_be_pointed_outside_the_data_folder(env, conn):
    doc_id = add_document(conn, env)
    sidecar.write_due(conn, env)
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    path = sidecar.path_for(doc, env)
    data = json.loads(path.read_text())
    data.update(original_path="../../etc/passwd", archive_path="../../etc/shadow")
    path.write_text(json.dumps(data))
    conn.close()
    new = fresh_database(env)
    try:
        sidecar.restore(new, env)
        row = new.execute("SELECT original_path, archive_path FROM documents").fetchone()
        assert row["original_path"] == doc["original_path"] and row["archive_path"] is None
    finally:
        new.close()


def test_cli_write_and_restore(env, conn, capsys):
    add_document(conn, env)
    assert cli.main(["sidecars", "write"]) == 0
    assert "wrote 1 sidecar file(s); 0 still due" in capsys.readouterr().out
    conn.close()
    fresh_database(env).close()
    assert cli.main(["sidecars", "restore", "--dry-run"]) == 0
    assert "1 would be added" in capsys.readouterr().out
    assert cli.main(["sidecars", "restore"]) == 0
    assert "1 added, 0 updated" in capsys.readouterr().out
