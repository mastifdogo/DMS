"""Pictures to Immich: queued at ingest, sent by the worker, set up on Settings → Immich."""

import json
import shutil
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dms import immich, ingest, jobs, worker
from tests.conftest import FIXTURES

KEY = "immichKey" + "x1Y2" * 8


class FakeImmich:
    """A tiny Immich: /api/users/me, /api/server/about and /api/assets."""

    def __init__(self):
        self.uploads: list[dict] = []
        self.status = 201
        self.seen: set[bytes] = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get("x-api-key") != KEY:
                    return self._answer(401, {"message": "Invalid API key"})
                if self.path == "/api/users/me":
                    return self._answer(200, {"email": "marcus@example.test"})
                if self.path == "/api/server/about":
                    return self._answer(200, {"version": "v2.4.0"})
                self._answer(404, {})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("x-api-key") != KEY:
                    return self._answer(401, {"message": "Invalid API key"})
                if self.path != "/api/assets":
                    return self._answer(404, {})
                if fake.status >= 500:
                    return self._answer(fake.status, {"message": "down"})
                fake.uploads.append({"type": self.headers["Content-Type"], "body": body})
                content = body.partition(b'name="assetData"')[2].partition(b"\r\n\r\n")[2].rpartition(b"\r\n--")[0]
                if content in fake.seen:
                    return self._answer(200, {"id": "asset-old", "status": "duplicate"})
                fake.seen.add(content)
                self._answer(201, {"id": f"asset-{len(fake.uploads)}", "status": "created"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake_immich():
    server = FakeImmich()
    yield server
    server.close()


@pytest.fixture
def setup_immich(env, conn, fake_immich):
    immich.save(conn, {"enabled": True, "url": fake_immich.url, "include_local_only": True, "verify_tls": True})
    immich.save_key(KEY, env)
    return fake_immich


def _picture(tmp_path, name="photo.jpg"):
    path = tmp_path / name
    shutil.copy(FIXTURES / "skewed_photo.jpg", path)
    return path


def _push_all(conn, env):
    """Run only the Immich jobs (the OCR jobs need tesseract)."""
    for job in conn.execute("SELECT * FROM jobs WHERE kind = 'immich' AND status = 'queued'").fetchall():
        conn.execute("UPDATE jobs SET status = 'running', attempts = attempts + 1 WHERE id = ?", (job["id"],))
        worker.run_job(conn, conn.execute("SELECT * FROM jobs WHERE id = ?", (job["id"],)).fetchone(), env)


def test_a_picture_is_sent_after_upload_and_a_pdf_is_not(env, conn, setup_immich, tmp_path):
    photo = ingest.ingest_file(conn, _picture(tmp_path), source="upload", settings=env)
    pdf_path = tmp_path / "scan.pdf"
    shutil.copy(FIXTURES / "text_layer.pdf", pdf_path)
    ingest.ingest_file(conn, pdf_path, source="upload", settings=env)

    _push_all(conn, env)

    assert len(setup_immich.uploads) == 1
    upload = setup_immich.uploads[0]
    assert upload["type"].startswith("multipart/form-data; boundary=")
    assert b'name="deviceAssetId"\r\n\r\ndms-' in upload["body"]
    assert b'filename="photo.jpg"' in upload["body"] and b"Content-Type: image/jpeg" in upload["body"]
    row = conn.execute("SELECT * FROM immich_uploads WHERE document_id = ?", (photo.document_id,)).fetchone()
    assert row["status"] == "sent" and row["asset_id"] == "asset-1"
    assert conn.execute("SELECT COUNT(*) FROM immich_uploads").fetchone()[0] == 1
    # The document itself is untouched: still waiting for OCR.
    assert conn.execute("SELECT status FROM documents WHERE id = ?", (photo.document_id,)).fetchone()[0] == "pending"


def test_nothing_is_queued_while_immich_is_not_set_up(env, conn, tmp_path):
    ingest.ingest_file(conn, _picture(tmp_path), source="upload", settings=env)
    assert conn.execute("SELECT COUNT(*) FROM immich_uploads").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'immich'").fetchone()[0] == 0


def test_older_pictures_go_only_when_asked(env, conn, fake_immich, tmp_path):
    old = ingest.ingest_file(conn, _picture(tmp_path), source="upload", settings=env)
    immich.save(conn, {"enabled": True, "url": fake_immich.url, "include_local_only": True, "verify_tls": True})
    immich.save_key(KEY, env)
    assert immich.backlog(conn) == 1
    assert immich.queue_backlog(conn) == 1
    assert immich.backlog(conn) == 0 and immich.queue_backlog(conn) == 0
    _push_all(conn, env)
    assert immich.counts(conn)["sent"] == 1
    assert conn.execute("SELECT status FROM immich_uploads WHERE document_id = ?",
                        (old.document_id,)).fetchone()[0] == "sent"


def test_a_duplicate_in_immich_is_not_an_error(env, conn, setup_immich, tmp_path):
    first = ingest.ingest_file(conn, _picture(tmp_path), source="upload", settings=env)
    _push_all(conn, env)
    conn.execute("UPDATE immich_uploads SET status = 'failed' WHERE document_id = ?", (first.document_id,))
    assert immich.retry_failed(conn) == 1
    _push_all(conn, env)
    assert immich.counts(conn) == {"queued": 0, "sent": 0, "duplicate": 1, "skipped": 0, "failed": 0}


def test_an_unreachable_immich_is_tried_again_then_marked_failed(env, conn, setup_immich, tmp_path):
    setup_immich.status = 503
    doc = ingest.ingest_file(conn, _picture(tmp_path), source="upload", settings=env)
    _push_all(conn, env)
    row = conn.execute("SELECT * FROM immich_uploads WHERE document_id = ?", (doc.document_id,)).fetchone()
    assert row["status"] == "queued" and "503" in row["error"]
    job = conn.execute("SELECT * FROM jobs WHERE kind = 'immich'").fetchone()
    assert job["status"] == "queued"
    conn.execute("UPDATE jobs SET attempts = ?, run_after = '' WHERE id = ?", (immich.MAX_ATTEMPTS - 1, job["id"]))
    _push_all(conn, env)
    assert conn.execute("SELECT status FROM immich_uploads").fetchone()[0] == "failed"
    assert conn.execute("SELECT status FROM documents WHERE id = ?", (doc.document_id,)).fetchone()[0] == "pending"

    setup_immich.status = 201
    assert immich.retry_failed(conn) == 1
    _push_all(conn, env)
    assert immich.counts(conn)["sent"] == 1


def test_a_rejected_key_is_not_retried(env, conn, setup_immich, tmp_path):
    immich.save_key("wrongKey" + "z" * 30, env)
    ingest.ingest_file(conn, _picture(tmp_path), source="upload", settings=env)
    _push_all(conn, env)
    row = conn.execute("SELECT * FROM immich_uploads").fetchone()
    assert row["status"] == "failed" and "refused the API key" in row["error"]


def test_local_only_pictures_can_be_kept_back(env, conn, setup_immich, tmp_path):
    immich.save(conn, {**immich.load(conn), "include_local_only": False})
    ingest.ingest_file(conn, _picture(tmp_path), source="upload", local_only=True, settings=env)
    _push_all(conn, env)
    assert setup_immich.uploads == []
    assert immich.counts(conn)["skipped"] == 1


@pytest.mark.parametrize("typed, kept", [
    ("192.168.1.20:2283", "http://192.168.1.20:2283"),
    ("https://photos.lan/", "https://photos.lan"),
    ("http://immich.local:2283/api", "http://immich.local:2283"),
])
def test_the_address_is_tidied(typed, kept):
    assert immich.clean_url(typed) == kept


def test_bad_addresses_are_refused():
    for typed in ("", "ftp://nas", "http://user:pw@nas", "http://nas:port"):
        with pytest.raises(ValueError):
            immich.clean_url(typed)


def test_settings_page_saves_tests_and_queues(env, client, conn, fake_immich, tmp_path):
    ingest.ingest_file(conn, _picture(tmp_path), source="upload", settings=env)
    assert "Immich" in client.get("/settings/immich").text

    page = client.post("/settings/immich", data={"enabled": "on", "url": fake_immich.url})
    assert page.status_code == 400 and "is needed the first time" in page.text

    page = client.post("/settings/immich", data={"url": fake_immich.url, "key": KEY, "test": "1"})
    assert page.status_code == 200 and "Connected to Immich v2.4.0" in page.text and "marcus@example.test" in page.text
    assert not immich.read_key(env)    # a test saves nothing

    page = client.post("/settings/immich", data={"url": fake_immich.url, "key": "wrongKey" + "z" * 30, "test": "1"})
    assert page.status_code == 502 and "refused the API key" in page.text

    page = client.post("/settings/immich", data={"enabled": "on", "url": fake_immich.url + "/api/", "key": KEY,
                                                 "verify_tls": "on", "include_local_only": "on"})
    assert page.status_code == 200
    assert immich.load(conn)["url"] == fake_immich.url
    assert stat.S_IMODE(immich.key_file(env).stat().st_mode) == 0o600
    text = client.get("/settings/immich").text
    assert KEY not in text and "Send pictures already in DMS" in text and "1 picture from before" in text

    client.post("/settings/immich/backlog")
    assert immich.counts(conn)["queued"] == 1

    client.post("/settings/immich/remove-key")
    assert not immich.read_key(env) and not immich.load(conn)["enabled"]
