"""The app keeps running when /data is missing, and never writes elsewhere."""

from __future__ import annotations

import os
import shutil
import threading

import pytest

from docwiki import config, db, ingest, jobs, storage, worker

from .conftest import FIXTURES, drop


def files_under(path):
    return sorted(str(p.relative_to(path)) for p in path.rglob("*") if p.is_file())


@pytest.fixture
def no_data(env, monkeypatch):
    """/data does not exist at all (bind mount never configured)."""
    shutil.rmtree(env.data_dir)
    return env


def test_missing_data_dir_is_reported(no_data):
    status = storage.check_data(no_data)
    assert not status.ok and "does not exist" in status.reason
    with pytest.raises(storage.StorageUnavailable):
        storage.require_data(no_data)


def test_unmounted_data_dir_is_refused_and_untouched(env, monkeypatch):
    """In the container /data must be a mount. An empty directory there is the
    container's own disk, and nothing may be written to it."""
    monkeypatch.setenv("DOCWIKI_REQUIRE_MOUNT", "1")
    config.reset_settings()
    settings = config.get_settings()
    status = storage.check_data(settings)
    assert status.exists and not status.mounted and not status.ok
    assert "not a mount" in status.reason

    conn = db.connect(settings.db_path)
    summary = worker.run_once(conn, settings)
    assert summary["nas_ok"] is False
    with pytest.raises(storage.StorageUnavailable):
        storage.ensure_dirs(settings)
    assert list(settings.data_dir.iterdir()) == [], "nothing was created on the container disk"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_read_only_data_dir_is_reported(env):
    env.data_dir.chmod(0o555)
    try:
        status = storage.check_data(env)
        assert not status.ok and "not writable" in status.reason
    finally:
        env.data_dir.chmod(0o755)


def test_hanging_nas_does_not_block(env, monkeypatch):
    """A hard NFS mount blocks forever when the NAS is away."""
    release = threading.Event()
    monkeypatch.setattr(storage, "_probe", lambda settings: release.wait(30))
    try:
        status = storage.check_data(env, timeout=0.2)
        assert not status.ok and "did not respond" in status.reason
        # While the first probe is stuck, another check answers at once.
        assert "not responding" in storage.check_data(env, timeout=5).reason
    finally:
        release.set()
        storage._inflight.join(5)


def test_worker_waits_and_keeps_jobs_while_data_is_missing(no_data, conn):
    job_id = jobs.enqueue(conn, "process", {"document_id": 1})
    summary = worker.run_once(conn, no_data)
    assert summary["nas_ok"] is False and summary["jobs"] == 0
    assert conn.execute("SELECT status, attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()[:] == ("queued", 0)
    assert db.kv_get(conn, "worker_nas") != "ok"


def test_job_is_postponed_not_failed_when_data_goes_away_mid_run(env, conn, consume):
    drop(consume, "text_layer.pdf")
    ingest.scan_consume(conn, env)
    (doc_id,) = ingest.scan_consume(conn, env).ingested
    shutil.rmtree(env.data_dir)

    job = jobs.claim(conn)
    worker.run_job(conn, job, env)
    row = conn.execute("SELECT status, attempts, error FROM jobs").fetchone()
    assert row["status"] == "queued" and row["attempts"] == 0 and "NAS unavailable" in row["error"]
    assert conn.execute("SELECT status FROM documents WHERE id = ?", (doc_id,)).fetchone()[0] == "pending"


def test_web_runs_and_says_so_when_data_is_missing(no_data, client, tmp_path):
    before = files_under(tmp_path)
    page = client.get("/")
    assert page.status_code == 200 and "NAS unavailable" in page.text
    status = client.get("/status")
    assert status.status_code == 200 and "does not exist" in status.text and "pct set" in status.text

    with open(FIXTURES / "text_layer.pdf", "rb") as handle:
        upload = client.post("/upload", files={"files": ("lease.pdf", handle, "application/pdf")})
    assert upload.status_code == 503 and "nothing was saved" in upload.text
    after = [f for f in files_under(tmp_path) if not f.startswith("local/")]  # the database may grow
    assert after == [f for f in before if not f.startswith("local/")], "no upload was kept on local disk"


def test_data_coming_back_is_noticed(no_data, conn):
    assert worker.run_once(conn, no_data)["nas_ok"] is False
    no_data.data_dir.mkdir()
    summary = worker.run_once(conn, no_data)
    assert summary["nas_ok"] is True
    assert sorted(p.name for p in no_data.data_dir.iterdir()) == ["archive", "backups", "consume", "originals"]
