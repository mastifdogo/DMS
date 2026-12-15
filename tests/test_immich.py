"""Immich: settings, new photos queued, existing photos sent, failures."""

from __future__ import annotations

import json
import shutil
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dms import db, immich, ingest, jobs, storage, worker

from .conftest import FIXTURES

KEY = "AbCdEf0123456789xyzKEY"


@pytest.fixture
def server():
    """A stand-in Immich: GET /api/users/me and POST /api/assets with x-api-key."""
    state = {"uploads": [], "known": set(), "fail": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("x-api-key") != KEY:
                return self._answer(401, {"message": "Invalid API key"})
            if self.path == "/api/users/me":
                return self._answer(200, {"id": "u1", "email": "me@example.com"})
            self._answer(404, {"message": "not found"})

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.headers.get("x-api-key") != KEY:
                return self._answer(401, {"message": "Invalid API key"})
            if state["fail"]:
                return self._answer(state["fail"], {"message": "boom"})
            assert self.path == "/api/assets"
            assert self.headers["Content-Type"].startswith("multipart/form-data; boundary=")
            for field in (b'name="assetData"', b'name="fileCreatedAt"', b'name="fileModifiedAt"', b'name="deviceAssetId"'):
                assert field in body
            size = len(body)
            if size in state["known"]:
                return self._answer(200, {"id": "dup-1", "status": "duplicate"})
            state["known"].add(size)
            state["uploads"].append(body)
            self._answer(201, {"id": f"asset-{len(state['uploads'])}", "status": "created"})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{httpd.server_port}"
    yield state
    httpd.shutdown()


def add(conn, env, fixture, name=None):
    storage.ensure_dirs(env)
    source = env.work_dir / (name or fixture)
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / fixture, source)
    return ingest.ingest_file(conn, source, source="upload", original_name=name or fixture, settings=env).document_id


def setup(conn, env, server, send_new=True):
    immich.save_key(KEY, env)
    immich.save_settings(conn, server["url"] + "/api/", send_new)


def run_immich_jobs(conn, env):
    while True:
        job = jobs.claim(conn)
        if job is None:
            return
        if job["kind"] != "immich":
            jobs.finish(conn, job["id"])  # OCR is not what these tests are about
            continue
        worker.run_job(conn, job, env)


def status(conn, document_id):
    return conn.execute("SELECT * FROM immich_sends WHERE document_id = ?", (document_id,)).fetchone()


def test_off_by_default_nothing_is_queued(conn, env):
    document_id = add(conn, env, "skewed_photo.jpg")
    assert status(conn, document_id) is None
    assert not conn.execute("SELECT 1 FROM jobs WHERE kind = 'immich'").fetchone()


def test_new_photos_are_sent_and_pdfs_are_not(conn, env, server):
    setup(conn, env, server)
    assert db.kv_get(conn, "immich_url") == server["url"], "the /api/ ending is taken off"
    photo = add(conn, env, "skewed_photo.jpg")
    pdf = add(conn, env, "text_layer.pdf")
    assert status(conn, pdf) is None
    assert status(conn, photo)["status"] == "queued"
    run_immich_jobs(conn, env)
    row = status(conn, photo)
    assert row["status"] == "sent" and row["asset_id"] == "asset-1"
    assert len(server["uploads"]) == 1 and b"skewed_photo.jpg" in server["uploads"][0]


def test_existing_photos_are_sent_once(conn, env, server):
    first = add(conn, env, "skewed_photo.jpg")
    second = add(conn, env, "handwritten_note.png")
    add(conn, env, "typed_scan.pdf")
    setup(conn, env, server, send_new=False)
    assert immich.counts(conn)["not_sent"] == 2
    assert immich.queue_existing(conn) == 2
    assert immich.queue_existing(conn) == 0, "already queued: not twice"
    run_immich_jobs(conn, env)
    assert status(conn, first)["status"] == "sent" and status(conn, second)["status"] == "sent"
    assert immich.queue_existing(conn) == 0
    counts = immich.counts(conn)
    assert counts["sent"] == 2 and counts["not_sent"] == 0 and counts["photos"] == 2


def test_a_photo_immich_already_has_counts_as_done(conn, env, server):
    setup(conn, env, server)
    photo = add(conn, env, "skewed_photo.jpg")
    run_immich_jobs(conn, env)
    conn.execute("DELETE FROM immich_sends")
    assert immich.queue_existing(conn) == 1
    run_immich_jobs(conn, env)
    assert status(conn, photo)["status"] == "duplicate" and len(server["uploads"]) == 1


def test_a_refused_key_fails_without_retrying_and_can_be_sent_again(conn, env, server):
    setup(conn, env, server)
    photo = add(conn, env, "skewed_photo.jpg")
    immich.save_key("WrongKey0123456789abcd", env)
    run_immich_jobs(conn, env)
    row = status(conn, photo)
    assert row["status"] == "failed" and "refused the API key" in row["error"]
    job = conn.execute("SELECT * FROM jobs WHERE kind = 'immich'").fetchone()
    assert job["status"] == "failed" and job["attempts"] == 1
    immich.save_key(KEY, env)
    assert immich.queue_existing(conn) == 1
    run_immich_jobs(conn, env)
    assert status(conn, photo)["status"] == "sent"


def test_server_errors_are_retried(conn, env, server):
    setup(conn, env, server)
    photo = add(conn, env, "skewed_photo.jpg")
    server["fail"] = 503
    run_immich_jobs(conn, env)
    job = conn.execute("SELECT * FROM jobs WHERE kind = 'immich'").fetchone()
    assert job["status"] == "queued" and "503" in job["error"]
    assert status(conn, photo)["status"] == "queued"


def test_check_says_why(server):
    assert immich.check(server["url"], KEY) == "ok"
    assert "refused the API key" in immich.check(server["url"], "NotTheKey0123456789abc")
    assert "could not be reached" in immich.check("http://127.0.0.1:9", KEY)


@pytest.mark.parametrize("url", ["immich.lan", "ftp://immich.lan", "http://user:pw@immich.lan", "http://"])
def test_bad_addresses_are_refused(url):
    with pytest.raises(immich.InvalidSetting):
        immich.clean_url(url)


def test_settings_page_saves_the_key_privately_and_never_shows_it(env, conn, client, server):
    page = client.get("/settings/immich")
    assert page.status_code == 200 and "Not set up" in page.text
    answer = client.post("/settings/immich", data={"url": server["url"], "key": KEY, "send_new": "on"}, follow_redirects=False)
    assert answer.status_code == 303
    path = immich.key_file(env)
    assert path.read_text().strip() == KEY and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert env.data_dir not in path.parents
    page = client.get("/settings/immich").text
    assert "Connected" in page and KEY not in page and KEY[-4:] in page and "New photos are sent" in page
    assert not conn.execute("SELECT 1 FROM kv WHERE value LIKE ?", (f"%{KEY}%",)).fetchone()


def test_settings_page_refuses_a_key_immich_refuses(env, client, server):
    answer = client.post("/settings/immich", data={"url": server["url"], "key": "NotTheKey0123456789abc"})
    assert answer.status_code == 400 and "Nothing was saved" in answer.text
    assert not immich.key_file(env).exists()


def test_send_existing_button(env, conn, client, server):
    add(conn, env, "skewed_photo.jpg")
    assert client.post("/settings/immich/send-existing").status_code == 400
    setup(conn, env, server, send_new=False)
    answer = client.post("/settings/immich/send-existing", follow_redirects=False)
    assert answer.status_code == 303
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'immich'").fetchone()[0] == 1
    assert "Send existing photos" not in client.get("/settings/immich").text
