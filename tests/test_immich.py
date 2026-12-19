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


# ---- local_only, Test, self-signed certificates -----------------------------------

def test_local_only_photos_can_be_kept_back(conn, env, server):
    setup(conn, env, server)
    immich.save_settings(conn, server["url"], True, send_local_only=False)
    storage.ensure_dirs(env)
    source = env.work_dir / "private.jpg"
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / "skewed_photo.jpg", source)
    private = ingest.ingest_file(conn, source, source="upload", local_only=True, settings=env).document_id
    assert status(conn, private) is None
    assert immich.counts(conn)["not_sent"] == 0 and immich.queue_existing(conn) == 0

    # Tagged local_only after it was queued: dropped from the queue, not failed.
    public = add(conn, env, "handwritten_note.png")
    assert status(conn, public)["status"] == "queued"
    ingest.set_tags(conn, public, ["local_only"])
    run_immich_jobs(conn, env)
    assert status(conn, public) is None and server["uploads"] == []

    # Allowed again: both go with "Send existing photos".
    immich.save_settings(conn, server["url"], True, send_local_only=True)
    assert immich.queue_existing(conn) == 2
    run_immich_jobs(conn, env)
    assert len(server["uploads"]) == 2


def test_test_button_checks_without_saving(env, conn, client, server):
    page = client.post("/settings/immich/test", data={"url": server["url"], "key": KEY})
    assert page.status_code == 200 and "accepted the key" in page.text
    assert not immich.key_file(env).exists() and immich.load(conn, env)["url"] == ""
    page = client.post("/settings/immich/test", data={"url": server["url"], "key": "NotTheKey0123456789abc"})
    assert page.status_code == 502 and "refused the API key" in page.text
    page = client.post("/settings/immich/test", data={"url": server["url"]})
    assert page.status_code == 400 and "Enter an API key" in page.text
    # With a saved key, the key field may be left empty.
    setup(conn, env, server)
    assert client.post("/settings/immich/test", data={"url": server["url"]}).status_code == 200


@pytest.fixture
def https_server(server, tmp_path):
    """The stand-in Immich again, behind https with a self-signed certificate."""
    import socket
    import ssl
    import subprocess

    if not shutil.which("openssl"):
        pytest.skip("openssl is not installed")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    plain_port = int(server["url"].rsplit(":", 1)[1])
    stop = threading.Event()

    def relay(client_sock):
        try:
            tls = context.wrap_socket(client_sock, server_side=True)
        except (ssl.SSLError, OSError):
            client_sock.close()
            return
        upstream = socket.create_connection(("127.0.0.1", plain_port))

        def pipe(src, dst):
            try:
                while data := src.recv(65536):
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                for sock in (src, dst):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        threading.Thread(target=pipe, args=(upstream, tls), daemon=True).start()
        pipe(tls, upstream)

    def accept():
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                sock, _ = listener.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=relay, args=(sock,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    yield {**server, "url": f"https://127.0.0.1:{port}"}
    stop.set()
    listener.close()


def test_a_self_signed_immich_needs_the_certificate_check_off(conn, env, https_server):
    verdict = immich.check(https_server["url"], KEY)
    assert "not trusted" in verdict and "Check Immich's certificate" in verdict
    assert immich.check(https_server["url"], KEY, verify_tls=False) == "ok"

    immich.save_key(KEY, env)
    immich.save_settings(conn, https_server["url"], True, verify_tls=False)
    document_id = add(conn, env, "skewed_photo.jpg")
    run_immich_jobs(conn, env)
    assert status(conn, document_id)["status"] == "sent"
