"""One test against the real Claude API. Opt in with:

    DOCWIKI_LIVE_TESTS=1 ANTHROPIC_API_KEY=... python -m pytest tests/test_live.py

It makes one enrichment call on the fast model (a fraction of a cent)."""

from __future__ import annotations

import os

import pytest

from docwiki import claude_steps, config

from .conftest import make_document

pytestmark = pytest.mark.live


@pytest.mark.skipif(os.environ.get("DOCWIKI_LIVE_TESTS") != "1" or not os.environ.get("ANTHROPIC_API_KEY"),
                    reason="live API test: set DOCWIKI_LIVE_TESTS=1 and ANTHROPIC_API_KEY")
def test_live_enrichment(tmp_path, monkeypatch):
    key = os.environ["ANTHROPIC_API_KEY"]
    from docwiki import db, storage

    monkeypatch.setenv("DOCWIKI_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("DOCWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DOCWIKI_DB_PATH", str(tmp_path / "live.db"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    config.reset_settings()
    storage._cache = None
    settings = config.get_settings()
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    doc_id = make_document(conn, pages=((95.0, "Riverside Water Company\nInvoice number 48213\nDate: 14 March 2024\n"
                                         "Your quarterly water charge is 87.40 euros.\nReference: RWC-2024-0931"),))
    assert claude_steps.run_document(conn, doc_id, settings) == "done"
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    assert doc["document_date"] == "2024-03-14" and "48213" in doc["entities"] + doc["summary"] + doc["title"]
    call = conn.execute("SELECT * FROM api_calls").fetchone()
    assert call["status"] == "ok" and call["input_tokens"] > 0 and call["cost_usd"] > 0
    config.reset_settings()
