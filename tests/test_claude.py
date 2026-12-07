"""Enrichment, vision escalation, the review queue and the spend cap, with the
Claude API replaced by a recording fake."""

from __future__ import annotations

import json
import logging

import anthropic
import httpx2
import pytest

from docwiki import claude, claude_steps, cli, config, db, enrich, escalate, index, ingest, jobs, prompts, spend, worker

from .conftest import API_KEY, GOOD_ENRICHMENT, make_document, message


def doc_row(conn, doc_id):
    return conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()


def page_rows(conn, doc_id):
    return conn.execute("SELECT * FROM pages WHERE document_id = ? ORDER BY page_no", (doc_id,)).fetchall()


def api_calls(conn):
    return conn.execute("SELECT * FROM api_calls ORDER BY id").fetchall()


# ---- enrichment --------------------------------------------------------------

def test_enrichment_fills_in_the_catalogue_entry(conn, env, fake_claude):
    doc_id = make_document(conn)
    assert claude_steps.run_document(conn, doc_id) == "done"

    doc = doc_row(conn, doc_id)
    assert doc["title"] == "Water invoice, March 2024" and doc["document_date"] == "2024-03-14"
    assert doc["correspondent"] == "Riverside Water Company" and doc["doc_type"] == "invoice"
    assert ingest.get_tags(conn, doc_id) == ["housing", "utilities"]
    assert {"type": "amount", "value": "87.40 euros"} in json.loads(doc["entities"])
    assert json.loads(doc["suggested_links"]) == ["Riverside Water Company"]
    assert doc["needs_review"] == 0 and doc["enriched_at"]
    assert [row["id"] for row in index.search(conn, "quarterly charge utilities")] == [doc_id], "summary and tags are indexed"

    (request,) = fake_claude.calls
    assert request["model"] == "claude-haiku-5-5", "the fast model does enrichment"
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert "invoice 48213" in request["messages"][0]["content"]
    assert "temperature" not in request and "thinking" not in request


def test_every_call_records_model_prompt_version_and_tokens(conn, env, fake_claude):
    doc_id = make_document(conn, pages=((40.0, "Cyl le Pybe"),))
    claude_steps.run_document(conn, doc_id)
    transcribe, enriched = api_calls(conn)
    assert (transcribe["purpose"], transcribe["model"], transcribe["page_no"]) == ("transcribe", "claude-sonnet-5-5", 1)
    assert (enriched["purpose"], enriched["model"], enriched["document_id"]) == ("enrich", "claude-haiku-5-5", doc_id)
    for row, name in ((transcribe, "transcribe"), (enriched, "enrich")):
        assert row["prompt_name"] == name and row["prompt_version"] == prompts.load(name).version
        assert row["input_tokens"] == 1200 and row["output_tokens"] == 300 and row["status"] == "ok"
        assert row["cost_usd"] > 0 and row["request_id"] == "req_test"
    assert transcribe["cost_usd"] == pytest.approx((1200 * 2 + 300 * 10) / 1e6)
    assert enriched["cost_usd"] == pytest.approx((1200 * 0.10 + 300 * 0.50) / 1e6)


def test_invalid_json_is_retried_once_then_sent_to_review(conn, env, fake_claude):
    fake_claude.answer = lambda params: message('{"title": "", "summary": 3}')
    doc_id = make_document(conn)
    assert claude_steps.run_document(conn, doc_id) == "review"

    assert len(fake_claude.calls) == 2, "one retry, no more"
    doc = doc_row(conn, doc_id)
    assert doc["needs_review"] == 1 and "did not pass validation" in doc["review_reason"]
    assert doc["title"] == "scan", "nothing invalid was stored"
    assert [row["status"] for row in api_calls(conn)] == ["invalid", "invalid"]
    assert all(row["cost_usd"] > 0 for row in api_calls(conn)), "failed calls still count towards the cap"


def test_second_attempt_can_succeed(conn, env, fake_claude):
    answers = iter([message("not json at all"), message(json.dumps(GOOD_ENRICHMENT))])
    fake_claude.answer = lambda params: next(answers)
    doc_id = make_document(conn)
    assert claude_steps.run_document(conn, doc_id) == "done"
    assert doc_row(conn, doc_id)["needs_review"] == 0 and len(fake_claude.calls) == 2


@pytest.mark.parametrize("change, problem", [
    ({"document_date": "14 March 2024"}, "date"),
    ({"document_date": "2190-01-01"}, "plausible"),
    ({"title": "   "}, "title"),
    ({"entities": [{"type": "spaceship", "value": "x"}]}, "entities"),
])
def test_schema_rejects_bad_values(change, problem):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        enrich.parse(json.dumps({**GOOD_ENRICHMENT, **change}))


def test_claude_cannot_tag_a_document_local_only(conn, env, fake_claude):
    fake_claude.answer = lambda params: message(json.dumps({**GOOD_ENRICHMENT, "tags": ["local_only", "Bank"]}))
    doc_id = make_document(conn)
    claude_steps.run_document(conn, doc_id)
    assert ingest.get_tags(conn, doc_id) == ["bank"] and doc_row(conn, doc_id)["local_only"] == 0


def test_details_edited_by_hand_are_kept(conn, env, fake_claude, client):
    doc_id = make_document(conn)
    client.post(f"/documents/{doc_id}/meta", data={"title": "My own title", "tags": "mine", "summary": "",
                                                    "correspondent": "", "doc_type": "", "document_date": ""})
    claude_steps.run_document(conn, doc_id)
    doc = doc_row(conn, doc_id)
    assert doc["title"] == "My own title", "a title typed in by hand is not replaced"
    assert doc["correspondent"] == "Riverside Water Company", "empty fields are still filled"
    assert ingest.get_tags(conn, doc_id) == ["housing", "mine", "utilities"]


def test_refusal_goes_to_review(conn, env, fake_claude):
    fake_claude.answer = lambda params: message("", stop_reason="refusal")
    doc_id = make_document(conn)
    assert claude_steps.run_document(conn, doc_id) == "review"
    assert "declined" in doc_row(conn, doc_id)["review_reason"]
    assert api_calls(conn)[0]["status"] == "refusal"


def test_long_document_is_cut_at_a_page_and_says_so(conn, env, fake_claude, monkeypatch):
    monkeypatch.setenv("DOCWIKI_ENRICH_MAX_CHARS", "60")
    config.reset_settings()
    doc_id = make_document(conn, pages=((95.0, "first page " * 4), (95.0, "second page " * 4), (95.0, "third")))
    claude_steps.run_document(conn, doc_id)
    sent = fake_claude.calls[0]["messages"][0]["content"]
    assert "first page" in sent and "second page" not in sent
    assert "pages 1-1 of 3" in doc_row(conn, doc_id)["enrich_note"]


# ---- escalation --------------------------------------------------------------

def test_only_low_confidence_and_handwritten_pages_are_sent_as_images(conn, env, fake_claude):
    doc_id = make_document(conn, pages=(
        (96.0, "Clean typed page"),            # fine
        (41.0, "Cyl le Pybe Wesey"),           # below the threshold of 70
        (82.0, "abou thf chNth"),              # above it, but looks handwritten
        (None, ""),                            # blank: nothing to read
    ), handwritten=(3,))
    claude_steps.run_document(conn, doc_id)

    assert len(fake_claude.transcribe_calls) == 2
    for request in fake_claude.transcribe_calls:
        assert request["model"] == "claude-sonnet-5-5", "the stronger model reads hard pages"
        image, text = request["messages"][0]["content"]
        assert image["type"] == "image" and image["source"]["media_type"] == "image/jpeg"
        assert "[?]" in request["system"], "the prompt asks for uncertain characters to be marked"
    assert fake_claude.beta_calls == [{"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}] * 2

    pages = page_rows(conn, doc_id)
    assert [bool(page["corrected_text"]) for page in pages] == [False, True, True, False]
    assert pages[1]["raw_text"] == "Cyl le Pybe Wesey", "raw OCR is never overwritten"
    assert pages[1]["corrected_text"].startswith("Call the plumber")
    assert pages[1]["corrected_model"] == "claude-sonnet-5-5" and pages[1]["corrected_prompt"] == "transcribe.v1"

    enrich_text = fake_claude.enrich_calls[0]["messages"][0]["content"]
    assert "Call the plumber" in enrich_text and "Cyl le Pybe" not in enrich_text, "enrichment reads the corrected text"
    assert [row["id"] for row in index.search(conn, "plumber")] == [doc_id]
    assert [row["id"] for row in index.search(conn, "Wesey")] == [doc_id], "raw text stays searchable too"


def test_threshold_is_configurable(conn, env, fake_claude, monkeypatch):
    monkeypatch.setenv("DOCWIKI_CONFIDENCE_THRESHOLD", "90")
    config.reset_settings()
    doc_id = make_document(conn, pages=((85.0, "fairly clean"),))
    claude_steps.run_document(conn, doc_id)
    assert len(fake_claude.transcribe_calls) == 1


def test_text_layer_pages_are_never_escalated(conn, env, fake_claude):
    doc_id = make_document(conn, text_layer=True)
    claude_steps.run_document(conn, doc_id)
    assert fake_claude.transcribe_calls == []


def test_uncertain_marks_send_the_document_to_review(conn, env, fake_claude):
    fake_claude.answer = lambda params: (fake_claude.default_answer(params) if fake_claude.is_enrich(params)
                                         else message("Total: 3[?]2.50 euros, due 1[?] May"))
    doc_id = make_document(conn, pages=((30.0, "Tota1 3x2,5O"),))
    assert claude_steps.run_document(conn, doc_id) == "done"
    doc = doc_row(conn, doc_id)
    assert doc["needs_review"] == 1 and "2 places it could not read" in doc["review_reason"]


def test_a_page_is_not_sent_twice(conn, env, fake_claude):
    fake_claude.answer = lambda params: (fake_claude.default_answer(params) if fake_claude.is_enrich(params)
                                         else message("", stop_reason="refusal", model="claude-sonnet-5-5"))
    doc_id = make_document(conn, pages=((30.0, "unreadable"),))
    claude_steps.run_document(conn, doc_id)
    claude_steps.run_document(conn, doc_id)
    assert len(fake_claude.transcribe_calls) == 1
    assert "could not transcribe page 1" in doc_row(conn, doc_id)["review_reason"], "still flagged on a later run"


# ---- local_only --------------------------------------------------------------

def test_local_only_is_never_sent(conn, env, fake_claude):
    doc_id = make_document(conn, pages=((30.0, "private and hard to read"), (95.0, "private")), local_only=True)
    assert claude_steps.run_document(conn, doc_id) == "local_only"
    assert fake_claude.calls == [] and fake_claude.batches_created == [] and api_calls(conn) == []
    doc = doc_row(conn, doc_id)
    assert doc["needs_review"] == 1 and "local_only, so not sent" in doc["review_reason"]
    assert page_rows(conn, doc_id)[0]["corrected_text"] is None


def test_local_only_is_respected_by_every_route_in(conn, env, fake_claude, client):
    from docwiki import batch

    doc_id = make_document(conn, pages=((30.0, "private"),), local_only=True, status="batch_wait")
    batch.submit(conn)                                            # batch import
    client.post(f"/documents/{doc_id}/claude")                    # the button
    cli.main(["enrich"])                                          # the command
    claude_steps.resume_waiting(conn)                             # waiting documents
    worker.run_once(conn)
    assert fake_claude.calls == [] and fake_claude.batches_created == []
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'claude'").fetchone()[0] == 0


def test_tagging_local_only_later_stops_further_calls(conn, env, fake_claude):
    doc_id = make_document(conn)
    ingest.set_tags(conn, doc_id, ["local_only"])
    claude_steps.enqueue(conn, doc_id)
    worker.run_once(conn)
    assert fake_claude.calls == [] and doc_row(conn, doc_id)["enrich_status"] == "local_only"


# ---- no API key --------------------------------------------------------------

def test_without_an_api_key_nothing_is_called_and_documents_wait(conn, env, no_claude, client):
    doc_id = make_document(conn, pages=((30.0, "hard to read"),))
    claude_steps.enqueue(conn, doc_id)
    summary = worker.run_once(conn)
    assert summary["jobs"] == 1
    doc = doc_row(conn, doc_id)
    assert doc["status"] == "done" and doc["enrich_status"] == "waiting_key"
    assert "no API key is set" in doc["review_reason"]
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "done", "not an error, and not retried forever"

    page = client.get("/")
    assert "Tesseract only" in page.text and "ANTHROPIC_API_KEY=" in page.text and str(env.env_file) in page.text
    assert client.get(f"/documents/{doc_id}").status_code == 200
    assert client.get("/review").status_code == 200


def test_documents_are_picked_up_once_a_key_is_added(conn, env, monkeypatch):
    doc_id = make_document(conn)
    claude_steps.run_document(conn, doc_id)
    assert doc_row(conn, doc_id)["enrich_status"] == "waiting_key"

    from .conftest import FakeClaude

    monkeypatch.setenv("ANTHROPIC_API_KEY", API_KEY)
    config.reset_settings()
    fake = FakeClaude()
    monkeypatch.setattr(claude, "get_client", lambda settings=None: fake)
    worker.run_once(conn, config.get_settings())
    assert doc_row(conn, doc_id)["enrich_status"] == "done" and len(fake.calls) == 1


# ---- spend cap ---------------------------------------------------------------

def spend_now(conn, usd):
    conn.execute("INSERT INTO api_calls(created_at, purpose, model, prompt_name, prompt_version, cost_usd, status)"
                 " VALUES (?, 'enrich', 'claude-haiku-5-5', 'enrich', 1, ?, 'ok')", (db.now(), usd))


def test_spend_cap_blocks_calls_and_shows_a_warning(conn, env, fake_claude, client):
    spend_now(conn, 10.00)                       # the default cap is $10
    doc_id = make_document(conn, pages=((30.0, "hard"),))
    claude_steps.enqueue(conn, doc_id)
    worker.run_once(conn)

    assert fake_claude.calls == [], "no call is made once the cap is reached"
    assert doc_row(conn, doc_id)["enrich_status"] == "paused_cap"
    with pytest.raises(claude.SpendCapReached):
        claude.complete(conn, purpose="enrich", prompt=prompts.load("enrich"),
                        params={"model": "claude-haiku-5-5", "max_tokens": 10, "system": "", "messages": []})

    page = client.get("/")
    assert "Claude is paused" in page.text and "$10.00 of $10.00" in page.text
    assert "cap reached, calls paused" in client.get("/status").text


def test_raising_the_cap_resumes_waiting_documents(conn, env, fake_claude, monkeypatch):
    spend_now(conn, 10.00)
    doc_id = make_document(conn)
    claude_steps.run_document(conn, doc_id)
    assert doc_row(conn, doc_id)["enrich_status"] == "paused_cap"

    monkeypatch.setenv("DOCWIKI_MONTHLY_SPEND_CAP_USD", "25")
    config.reset_settings()
    worker.run_once(conn, config.get_settings())
    assert doc_row(conn, doc_id)["enrich_status"] == "done" and len(fake_claude.calls) == 1


def test_cap_reached_halfway_through_a_document_stops_it_there(conn, env, fake_claude, monkeypatch):
    monkeypatch.setenv("DOCWIKI_MONTHLY_SPEND_CAP_USD", "0.004")   # one transcription costs $0.0054
    config.reset_settings()
    doc_id = make_document(conn, pages=((30.0, "one"), (30.0, "two")))
    assert claude_steps.run_document(conn, doc_id, config.get_settings()) == "paused_cap"
    assert len(fake_claude.calls) == 1, "the second page and the enrichment were not sent"


def test_last_months_spend_does_not_count(conn, env, fake_claude):
    conn.execute("INSERT INTO api_calls(created_at, purpose, model, prompt_name, prompt_version, cost_usd, status)"
                 " VALUES ('2020-01-15T00:00:00+00:00', 'enrich', 'm', 'enrich', 1, 999, 'ok')")
    assert spend.month_spend(conn) == 0 and spend.state(conn).usable


def test_cost_rules():
    cost = spend.cost_usd
    assert cost("claude-sonnet-5-5", input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(12.0)
    assert cost("claude-haiku-5-5", input_tokens=100_000) == pytest.approx(0.01)
    assert cost("claude-haiku-5-5", input_tokens=200_000) == pytest.approx(0.10), "long prompts cost more on Haiku 5.5"
    assert cost("claude-sonnet-5-5", input_tokens=1_000_000, batch=True) == pytest.approx(1.0), "batches are half price"
    assert cost("claude-sonnet-5-5", cache_read_tokens=1_000_000) == pytest.approx(0.2)
    assert cost("some-future-model", input_tokens=1_000_000) == pytest.approx(10.0), "unknown models count high"
    assert not spend.price_known("some-future-model")


def test_price_overrides(env, monkeypatch):
    monkeypatch.setenv("DOCWIKI_PRICE_OVERRIDES", "some-future-model=1/2, broken")
    config.reset_settings()
    assert spend.cost_usd("some-future-model", input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(3.0)


# ---- failures ----------------------------------------------------------------

def test_network_failure_is_retried_then_given_up_on(conn, env, fake_claude):
    def down(params):
        raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))

    fake_claude.answer = down
    doc_id = make_document(conn)
    claude_steps.enqueue(conn, doc_id)
    worker.run_once(conn)
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["status"] == "queued" and job["attempts"] == 1, "tried again later"

    conn.execute("UPDATE jobs SET attempts = max_attempts - 1, run_after = '2000-01-01T00:00:00+00:00'")
    worker.run_once(conn)
    doc = doc_row(conn, doc_id)
    assert doc["enrich_status"] == "error" and doc["status"] == "done", "OCR results are unaffected"
    assert "could not be reached" in doc["review_reason"]


def test_rejected_key_is_not_retried_and_is_shown(conn, env, fake_claude, client):
    def rejected(params):
        response = httpx2.Response(401, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
        raise anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)

    fake_claude.answer = rejected
    doc_id = make_document(conn)
    claude_steps.enqueue(conn, doc_id)
    worker.run_once(conn)
    assert conn.execute("SELECT status, attempts FROM jobs").fetchone()[:] == ("failed", 1)
    assert "API key was rejected" in client.get("/status").text
    assert doc_row(conn, doc_id)["enrich_status"] == "error"


def test_api_failure_does_not_block_ocr_results(conn, env, fake_claude):
    """Claude's part is a separate job: a document is searchable before it runs."""
    doc_id = make_document(conn)
    assert [row["id"] for row in index.search(conn, "Riverside")] == [doc_id]


# ---- the key stays secret ----------------------------------------------------

def test_api_key_is_never_logged_or_shown(conn, env, fake_claude, client, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    settings = config.get_settings()
    assert settings.anthropic_api_key == API_KEY
    assert API_KEY not in repr(settings) and API_KEY not in str(settings)

    doc_id = make_document(conn, pages=((30.0, "hard"),))
    claude_steps.enqueue(conn, doc_id)
    worker.run_once(conn, settings)
    cli.main(["doctor"])
    pages = client.get("/status").text + client.get("/").text + client.get(f"/documents/{doc_id}").text
    stored = " ".join(str(tuple(row)) for row in api_calls(conn))
    for where in (caplog.text, capsys.readouterr().out, pages, stored):
        assert API_KEY not in where and "sk-ant" not in where


# ---- prompts -----------------------------------------------------------------

def test_prompts_are_versioned_files(env, tmp_path, monkeypatch):
    (tmp_path / "enrich.v1.md").write_text("old")
    (tmp_path / "enrich.v12.md").write_text("new")
    (tmp_path / "enrich.v2.md").write_text("middle")
    monkeypatch.setenv("DOCWIKI_PROMPTS_DIR", str(tmp_path))
    config.reset_settings()
    prompt = prompts.load("enrich")
    assert (prompt.version, prompt.text, prompt.label) == (12, "new", "enrich.v12")
    with pytest.raises(FileNotFoundError):
        prompts.load("missing")


def test_shipped_prompts_ask_for_uncertain_characters_to_be_marked(env):
    transcribe = prompts.load("transcribe").text
    assert "[?]" in transcribe and "never guess a digit" in transcribe
    for word in ("numbers", "dates", "amounts"):
        assert word in transcribe
    assert "[?]" in prompts.load("enrich").text


# ---- review queue in the UI --------------------------------------------------

def test_review_queue_lists_reasons_and_can_be_cleared(conn, env, fake_claude, client):
    fake_claude.answer = lambda params: message("{}")
    doc_id = make_document(conn)
    claude_steps.run_document(conn, doc_id)

    page = client.get("/review")
    assert f'href="/documents/{doc_id}"' in page.text and "did not pass validation" in page.text
    assert "Needs review" in client.get(f"/documents/{doc_id}").text
    assert '<span class="count">1</span>' in client.get("/").text

    client.post(f"/documents/{doc_id}/reviewed")
    assert doc_row(conn, doc_id)["needs_review"] == 0
    assert f'href="/documents/{doc_id}"' not in client.get("/review").text


def test_send_to_claude_button_queues_one_job(conn, env, fake_claude, client):
    doc_id = make_document(conn)
    client.post(f"/documents/{doc_id}/claude")
    client.post(f"/documents/{doc_id}/claude")
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'claude'").fetchone()[0] == 1
    worker.run_once(conn)
    assert doc_row(conn, doc_id)["enrich_status"] == "done"
