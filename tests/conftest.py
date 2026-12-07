from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from docwiki import config, db, storage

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
        if name.startswith("DOCWIKI_") or name == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(name)
    monkeypatch.setenv("DOCWIKI_ENV_FILE", str(tmp_path / "docwiki.env"))
    monkeypatch.setenv("DOCWIKI_DATA_DIR", str(data))
    monkeypatch.setenv("DOCWIKI_DB_PATH", str(tmp_path / "local" / "docwiki.db"))
    monkeypatch.setenv("DOCWIKI_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("DOCWIKI_SECRET_KEY", "test-secret")
    monkeypatch.setenv("DOCWIKI_AUTH_DISABLED", "1")
    monkeypatch.setenv("DOCWIKI_STABLE_SECONDS", "0")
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

    from docwiki.web.app import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def drop(consume_dir: Path, fixture: str, name: str | None = None) -> Path:
    target = consume_dir / (name or fixture)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / fixture, target)
    return target
