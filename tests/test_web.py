"""The web interface, through FastAPI's test client."""

from __future__ import annotations

import pytest

from docwiki import auth, config, db, index, ingest, worker

from .conftest import FIXTURES, drop


def add_document(conn, env, text="Annual boiler inspection passed", title="Boiler report"):
    """A processed document without running OCR."""
    env.originals_dir.mkdir(parents=True, exist_ok=True)
    conn.execute(
        "INSERT INTO documents(sha256, original_name, original_path, media_type, size_bytes, source, status,"
        " title, page_count, created_at, updated_at) VALUES (?, 'b.pdf', 'originals/b.pdf', 'application/pdf',"
        " 10, 'upload', 'done', ?, 1, ?, ?)", (title + text, title, db.now(), db.now()))
    doc_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("INSERT INTO pages(document_id, page_no, raw_text, confidence, source)"
                 " VALUES (?, 1, ?, 55.0, 'tesseract')", (doc_id, text))
    index.reindex(conn, doc_id)
    return doc_id


def test_runs_without_an_api_key(env, client):
    assert env.anthropic_api_key == ""
    assert client.get("/healthz").text == "ok"
    assert client.get("/").status_code == 200
    status = client.get("/status")
    assert "Tesseract only" in status.text and "ANTHROPIC_API_KEY" in status.text


def test_search_page_filters_and_highlights(env, conn, client):
    doc_id = add_document(conn, env)
    other = add_document(conn, env, text="Car insurance renewal", title="Insurance")
    ingest.set_tags(conn, other, ["car"])
    index.reindex(conn, other)

    page = client.get("/", params={"q": "boiler insp"})
    assert f'href="/documents/{doc_id}"' in page.text and "Insurance" not in page.text
    assert "<mark>boiler</mark>" in page.text

    partial = client.get("/", params={"tag": "car"}, headers={"HX-Request": "true"})
    assert "Insurance" in partial.text and "Boiler report" not in partial.text
    assert "<html" not in partial.text, "htmx gets only the results"

    assert client.get("/", params={"q": '"unbalanced AND ('}).status_code == 200


def test_snippets_are_escaped(env, conn, client):
    add_document(conn, env, text="<script>alert(1)</script> boiler", title="Report")
    page = client.get("/", params={"q": "boiler"})
    assert "<script>alert(1)" not in page.text and "&lt;script&gt;" in page.text


def test_document_page_shows_text_and_flags_low_confidence(env, conn, client):
    doc_id = add_document(conn, env)
    page = client.get(f"/documents/{doc_id}")
    assert page.status_code == 200
    assert "Annual boiler inspection passed" in page.text
    assert 'class="badge warn"' in page.text and "confidence 55" in page.text
    assert client.get("/documents/9999").status_code == 404


def test_metadata_can_be_edited_and_is_indexed(env, conn, client):
    doc_id = add_document(conn, env)
    response = client.post(f"/documents/{doc_id}/meta", data={
        "title": "Boiler inspection 2024", "document_date": "2024-02-11", "correspondent": "HeatCo",
        "doc_type": "report", "tags": "house, Heating", "summary": "Passed."})
    assert response.status_code == 200 and "Saved" in response.text
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    assert (doc["title"], doc["document_date"], doc["correspondent"]) == ("Boiler inspection 2024", "2024-02-11", "HeatCo")
    assert ingest.get_tags(conn, doc_id) == ["heating", "house"]
    assert len(index.search(conn, "heating")) == 1
    assert len(index.search(conn, "", index.Filters(correspondent="HeatCo", date_from="2024-01-01", date_to="2024-12-31"))) == 1
    assert index.search(conn, "", index.Filters(date_from="2025-01-01")) == []


def test_upload_ingests_and_reports_duplicates(env, conn, client):
    def upload():
        with open(FIXTURES / "text_layer.pdf", "rb") as handle:
            return client.post("/upload", data={"local_only": "1"},
                               files={"files": ("My Lease.pdf", handle, "application/pdf")})

    first = upload()
    assert first.status_code == 200 and "queued" in first.text
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["source"] == "upload" and doc["local_only"] == 1
    assert (env.data_dir / doc["original_path"]).is_file()
    assert not any(env.work_dir.iterdir()), "the upload spool on local disk is emptied"

    second = upload()
    assert "already here" in second.text
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1

    bad = client.post("/upload", files={"files": ("virus.exe", b"MZ", "application/octet-stream")})
    assert "Unsupported file type" in bad.text


def test_reprocess_queues_a_job(env, conn, client):
    doc_id = add_document(conn, env)
    response = client.post(f"/documents/{doc_id}/reprocess", data={"force_ocr": "1"}, follow_redirects=False)
    assert response.status_code == 303
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["kind"] == "process" and '"force_ocr": true' in job["payload"]
    assert conn.execute("SELECT status FROM documents").fetchone()[0] == "pending"
    client.post(f"/documents/{doc_id}/reprocess", follow_redirects=False)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1, "not queued twice"


def test_files_are_served_only_from_the_data_dir(env, conn, client):
    doc_id = add_document(conn, env)
    (env.originals_dir / "b.pdf").write_bytes(b"%PDF-1.4 original")
    assert client.get(f"/documents/{doc_id}/original").content == b"%PDF-1.4 original"
    assert client.get(f"/documents/{doc_id}/archive").status_code == 404
    conn.execute("UPDATE documents SET original_path = '../local/docwiki.db'")
    assert client.get(f"/documents/{doc_id}/original").status_code == 404


def test_cross_site_post_is_refused(env, conn, client):
    doc_id = add_document(conn, env)
    response = client.post(f"/documents/{doc_id}/reprocess", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


@pytest.fixture
def auth_client(env, monkeypatch):
    from fastapi.testclient import TestClient

    from docwiki.web.app import create_app

    monkeypatch.delenv("DOCWIKI_AUTH_DISABLED")
    config.reset_settings()
    conn = db.connect(env.db_path)
    auth.set_password(conn, "admin", "generated-password", must_change=True)
    conn.close()
    with TestClient(create_app()) as test_client:
        yield test_client


def test_login_is_required_and_first_login_forces_a_new_password(auth_client):
    client = auth_client
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/status", follow_redirects=False).status_code == 303
    assert client.get("/healthz").status_code == 200

    assert client.post("/login", data={"username": "admin", "password": "wrong"}).status_code == 401
    ok = client.post("/login", data={"username": "admin", "password": "generated-password"}, follow_redirects=False)
    assert ok.status_code == 303

    # Nothing else is reachable until the password is changed.
    assert client.get("/", follow_redirects=False).headers["location"] == "/change-password"
    assert client.get("/upload", follow_redirects=False).headers["location"] == "/change-password"

    short = client.post("/change-password", data={"current": "generated-password", "new": "abc", "confirm": "abc"})
    assert short.status_code == 400 and "at least 4 characters" in short.text
    changed = client.post("/change-password", data={
        "current": "generated-password", "new": "a much better one", "confirm": "a much better one"},
        follow_redirects=False)
    assert changed.status_code == 303
    assert client.get("/").status_code == 200

    client.post("/logout")
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.post("/login", data={"username": "admin", "password": "generated-password"}).status_code == 401
    assert client.post("/login", data={"username": "admin", "password": "a much better one"},
                       follow_redirects=False).status_code == 303


def test_htmx_request_without_a_session_is_sent_to_login(auth_client):
    response = auth_client.get("/", headers={"HX-Request": "true"})
    assert response.status_code == 204 and response.headers["HX-Redirect"] == "/login"


@pytest.mark.ocr
def test_whole_flow_from_consume_folder_to_search_page(env, conn, client, consume):
    drop(consume, "typed_scan.pdf")
    worker.run_once(conn, env)
    worker.run_once(conn, env)
    page = client.get("/", params={"q": "invoice 48213"})
    assert "typed_scan" in page.text and "<mark>" in page.text
    doc_id = conn.execute("SELECT id FROM documents").fetchone()[0]
    archive = client.get(f"/documents/{doc_id}/archive")
    assert archive.status_code == 200 and archive.content.startswith(b"%PDF")
    assert archive.headers["content-type"] == "application/pdf"
    image = client.get(f"/documents/{doc_id}/page/1")
    assert image.status_code == 200 and image.content[:2] == b"\xff\xd8", "the viewer gets the page as a JPEG"
    assert client.get(f"/documents/{doc_id}/page/2").status_code == 404
    assert f'src="/documents/{doc_id}/page/1"' in client.get(f"/documents/{doc_id}").text
