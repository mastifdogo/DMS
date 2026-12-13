from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from dms import config, db, storage

FIXTURES = Path(__file__).parent / "fixtures"
HAVE_OCR = all(shutil.which(tool) for tool in ("tesseract", "ocrmypdf", "pdftotext", "pdftoppm"))


def pytest_collection_modifyitems(config, items):
    if HAVE_OCR:
        return
    skip = pytest.mark.skip(reason="tesseract, ocrmypdf and poppler are not all installed")
    for item in items:
        if "ocr" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fresh installation in a temp dir: data directory, database, no API key."""
    data = tmp_path / "data"
    data.mkdir()
    for name in list(__import__("os").environ):
        if name.startswith("DMS_") or name == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(name)
    monkeypatch.setenv("DMS_ENV_FILE", str(tmp_path / "dms.env"))
    monkeypatch.setenv("DMS_DATA_DIR", str(data))
    monkeypatch.setenv("DMS_DB_PATH", str(tmp_path / "local" / "dms.db"))
    monkeypatch.setenv("DMS_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("DMS_SECRET_KEY", "test-secret")
    monkeypatch.setenv("DMS_AUTH_DISABLED", "1")
    # Most tests talk to the app directly over plain http; test_tls.py turns this on.
    monkeypatch.setenv("DMS_BEHIND_CADDY", "0")
    monkeypatch.setenv("DMS_CADDY_DIR", str(tmp_path / "caddy"))
    monkeypatch.delenv("TLS_NAMES", raising=False)
    monkeypatch.setenv("DMS_STABLE_SECONDS", "0")
    config.reset_settings()
    storage._cache = None
    settings = config.get_settings()
    db.migrate(settings.db_path)
    yield settings
    config.reset_settings()
    storage._cache = None


@pytest.fixture
def conn(env):
    connection = db.connect(env.db_path)
    yield connection
    connection.close()


@pytest.fixture
def consume(env):
    storage.ensure_dirs(env)
    return env.consume_dir


@pytest.fixture
def client(env):
    from fastapi.testclient import TestClient

    from dms.web.app import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def drop(consume_dir: Path, fixture: str, name: str | None = None) -> Path:
    target = consume_dir / (name or fixture)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / fixture, target)
    return target


# ---- a stand-in for the Claude API -------------------------------------------

import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

GOOD_ENRICHMENT = {
    "title": "Water invoice, March 2024",
    "summary": "Quarterly water charge of 87.40 euros from Riverside Water Company, due before the end of April.",
    "document_date": "2024-03-14",
    "correspondent": "Riverside Water Company",
    "doc_type": "invoice",
    "tags": ["Housing", "utilities"],
    "entities": [
        {"type": "organization", "value": "Riverside Water Company"},
        {"type": "amount", "value": "87.40 euros"},
        {"type": "reference_number", "value": "RWC-2024-0931"},
    ],
    "suggested_wiki_links": ["Riverside Water Company"],
}


def message(text, *, model="claude-haiku-5-5", stop_reason="end_turn", input_tokens=1200, output_tokens=300):
    """Shaped like the SDK's Message, starting with a thinking block as real ones can."""
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason, model=model, _request_id="req_test",
        stop_details=SimpleNamespace(category="general_harms") if stop_reason == "refusal" else None,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                              cache_read_input_tokens=0, cache_creation_input_tokens=0),
    )


class FakeClaude:
    """Records every request. `answer(params)` decides what comes back; by
    default a valid enrichment for JSON requests and a transcription otherwise."""

    def __init__(self):
        self.calls: list[dict] = []
        self.beta_calls: list[dict] = []
        self.batches_created: list[list] = []
        self.batch_results: dict[str, list] = {}
        self.batch_status: dict[str, str] = {}
        self.answer = self.default_answer
        self.messages = SimpleNamespace(create=self._create, batches=SimpleNamespace(
            create=self._batch_create, retrieve=self._batch_retrieve, results=self._batch_results))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._beta_create))

    @staticmethod
    def is_enrich(params) -> bool:
        return "format" in params.get("output_config", {})

    def default_answer(self, params):
        if self.is_enrich(params):
            return message(json.dumps(GOOD_ENRICHMENT), model=params["model"])
        return message("Call the plumber Tuesday\nabout the kitchen tap", model=params["model"])

    def _create(self, **params):
        self.calls.append(params)
        return self.answer(params)

    def _beta_create(self, *, betas, fallbacks, **params):
        self.beta_calls.append({"betas": betas, "fallbacks": fallbacks})
        return self._create(**params)

    def _batch_create(self, *, requests):
        batch_id = f"msgbatch_{len(self.batches_created) + 1}"
        self.batches_created.append(list(requests))
        self.batch_status[batch_id] = "in_progress"
        return SimpleNamespace(id=batch_id, processing_status="in_progress")

    def _batch_retrieve(self, batch_id):
        return SimpleNamespace(id=batch_id, processing_status=self.batch_status[batch_id])

    def _batch_results(self, batch_id):
        return iter(self.batch_results[batch_id])

    def finish_batch(self, batch_id, outcome=None):
        """Complete a batch: each request answered as a direct call would be,
        unless outcome(custom_id) returns something else."""
        results = []
        for request in self.batches_created[int(batch_id.split("_")[1]) - 1]:
            result = outcome(request["custom_id"]) if outcome else None
            if result is None:
                result = SimpleNamespace(type="succeeded", message=self.answer(request["params"]))
            results.append(SimpleNamespace(custom_id=request["custom_id"], result=result))
        self.batch_results[batch_id] = list(reversed(results))   # results come back in any order
        self.batch_status[batch_id] = "ended"

    @property
    def enrich_calls(self):
        return [call for call in self.calls if self.is_enrich(call)]

    @property
    def transcribe_calls(self):
        return [call for call in self.calls if not self.is_enrich(call)]


API_KEY = "sk-ant-test-THIS-MUST-NEVER-BE-LOGGED"


@pytest.fixture
def fake_claude(env, monkeypatch):
    """An API key is configured and the SDK client is replaced by FakeClaude."""
    from dms import claude, escalate

    monkeypatch.setenv("ANTHROPIC_API_KEY", API_KEY)
    config.reset_settings()
    fake = FakeClaude()
    monkeypatch.setattr(claude, "get_client", lambda settings=None: fake)
    monkeypatch.setattr(escalate, "render_page", lambda doc, page_no, settings: b"\xff\xd8 fake jpeg")
    return fake


@pytest.fixture
def no_claude(monkeypatch):
    """Any attempt to build an API client fails the test."""
    from dms import claude

    def forbidden(settings=None):
        raise AssertionError("the Claude API must not be called here")

    monkeypatch.setattr(claude, "get_client", forbidden)


def make_document(conn, pages=((95.0, "Riverside Water Company invoice 48213"),), *, local_only=False, name="scan.pdf",
                  handwritten=(), text_layer=False, status=None):
    """A document as it is after extraction, without running OCR.
    pages: (confidence, raw text) per page."""
    from dms import index, ingest

    count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    conn.execute(
        "INSERT INTO documents(sha256, original_name, original_path, archive_path, media_type, size_bytes, source,"
        " status, title, page_count, created_at, updated_at, processed_at, enrich_status)"
        " VALUES (?, ?, ?, ?, 'application/pdf', 10, 'consume', 'done', ?, ?, ?, ?, ?, ?)",
        (f"sha-{count}", name, f"originals/{count}-{name}", f"archive/{count}.pdf", Path(name).stem, len(pages),
         db.now(), db.now(), db.now(), status))
    doc_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    for number, (confidence, text) in enumerate(pages, start=1):
        conn.execute(
            "INSERT INTO pages(document_id, page_no, raw_text, confidence, source, word_count, handwritten)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (doc_id, number, text, None if text_layer else confidence, "text_layer" if text_layer else "tesseract",
             len(text.split()), 1 if number in handwritten else 0))
    if local_only:
        ingest.set_tags(conn, doc_id, ["local_only"])
    index.reindex(conn, doc_id)
    return doc_id


@pytest.fixture
def nfs_root(tmp_path, monkeypatch):
    """A fake NFS server (tests/fake_nfs.py) over tmp_path/server; the client is pointed at it."""
    from tests.fake_nfs import start_fake_nfs

    root = tmp_path / "server"
    root.mkdir()
    server = start_fake_nfs(str(root))
    monkeypatch.setenv("NFS_CLIENT_PORT", str(server.port))
    monkeypatch.setenv("NFS_CLIENT_RESERVED_PORT", "0")
    yield root
    server.close()

