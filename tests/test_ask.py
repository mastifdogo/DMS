"""The Ask page: retrieval, answers with citations, and "not found"."""

from __future__ import annotations

import json

from docwiki import ask, config, ingest

from .conftest import message
from .test_web import add_document


def answer(found, text):
    return lambda params: message(json.dumps({"found": found, "answer": text}), model=params["model"])


def test_question_words_become_an_or_query():
    assert ask.terms("What did the water company charge in March?") == ["water", "company", "charge", "march"]
    assert ask.build_match("How much were the invoices in 2024?") == '"invoice"* OR "2024"'
    assert ask.build_match("Combien pour l'électricité ?") == '"électricité"*'
    assert ask.build_match("?!") is None


def test_answer_cites_the_documents_it_was_given(env, conn, client, fake_claude):
    water = add_document(conn, env, text="Riverside Water invoice. Total due 87.40 euros by 30 April.", title="Water")
    lease = add_document(conn, env, text="Lease: the water charge is paid by the tenant.", title="Lease")
    add_document(conn, env, text="Car insurance renewal premium", title="Insurance")
    fake_claude.answer = answer(True, f"The water invoice is 87.40 euros [[doc:{water}]] [[doc:777]].")

    response = client.post("/ask", data={"question": "How much is the water invoice?"}, follow_redirects=False)
    assert response.status_code == 303
    page = client.get(response.headers["location"])
    assert "87.40 euros" in page.text and f'href="/documents/{water}"' in page.text
    assert "Sources" in page.text and "Also read, not cited" in page.text
    assert "777" not in page.text and "citations were removed" in page.text

    sent = fake_claude.calls[0]
    assert sent["model"] == env.model_strong and "format" in sent["output_config"]
    assert fake_claude.beta_calls, "the strong model call allows a server-side fallback"
    content = sent["messages"][0]["content"]
    assert f'<document id="{water}">' in content and f'<document id="{lease}">' in content
    assert "Car insurance" not in content, "only matching documents are sent"

    row = conn.execute("SELECT * FROM questions").fetchone()
    assert row["status"] == "answered" and json.loads(row["cited"]) == [water]
    assert set(json.loads(row["retrieved"])) == {water, lease}
    call = conn.execute("SELECT * FROM api_calls WHERE purpose = 'ask'").fetchone()
    assert call["status"] == "ok" and call["prompt_name"] == "ask"

    client.get(response.headers["location"])
    assert len(fake_claude.calls) == 1, "reloading the answer does not ask again"


def test_not_found_is_said_plainly(env, conn, client, fake_claude):
    add_document(conn, env, text="Riverside Water invoice. Total due 87.40 euros.", title="Water")
    fake_claude.answer = answer(False, "The documents do not say when the meter was last read.")
    response = client.post("/ask", data={"question": "When was the water meter last read?"})
    assert "Not found in your documents" in response.text and "do not say" in response.text
    assert conn.execute("SELECT status FROM questions").fetchone()[0] == "not_found"


def test_nothing_matching_means_no_call_and_no_guess(env, conn, client, fake_claude, no_claude):
    add_document(conn, env, text="Riverside Water invoice", title="Water")
    response = client.post("/ask", data={"question": "Who won the 1998 football final?"})
    assert "Not found" in response.text and "nothing was sent" in response.text
    assert conn.execute("SELECT status FROM questions").fetchone()[0] == "no_match"
    assert conn.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0] == 0


def test_answer_without_a_source_is_flagged(env, conn, fake_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = answer(True, "It is 87.40 euros.")
    result = ask.ask(conn, "How much is the water invoice?")
    assert result.status == "answered" and result.cited == [] and "unverified" in result.note


def test_local_only_documents_are_never_sent(env, conn, client, fake_claude):
    private = add_document(conn, env, text="Water damage claim SECRET-POLICY-42", title="Private claim")
    ingest.set_tags(conn, private, ["local_only"])
    public = add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = answer(True, f"87.40 euros [[doc:{public}]] and [[doc:{private}]].")

    response = client.post("/ask", data={"question": "What do I have about water?"})
    assert "SECRET" not in str(fake_claude.calls) and "Private claim" not in str(fake_claude.calls)
    assert "1 matching document is" in response.text and "local_only" in response.text
    row = conn.execute("SELECT * FROM questions").fetchone()
    assert json.loads(row["retrieved"]) == [public] and json.loads(row["cited"]) == [public]
    assert f'href="/documents/{private}"' not in response.text, "a citation of a document not sent is dropped"


def test_only_local_only_matches_means_no_call(env, conn, client, fake_claude, no_claude):
    private = add_document(conn, env, text="Water damage claim SECRET", title="Private claim")
    ingest.set_tags(conn, private, ["local_only"])
    response = client.post("/ask", data={"question": "water damage claim?"})
    assert "Not found" in response.text and "1 matching document is" in response.text


def test_without_a_key_the_matching_documents_are_shown(env, conn, client, no_claude):
    doc_id = add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    response = client.post("/ask", data={"question": "How much is the water invoice?"})
    assert "Claude did not answer" in response.text and f'href="/documents/{doc_id}"' in response.text
    assert conn.execute("SELECT status FROM questions").fetchone()[0] == "documents_only"


def test_spend_cap_blocks_the_question(env, conn, client, monkeypatch, no_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("DOCWIKI_MONTHLY_SPEND_CAP_USD", "0")
    config.reset_settings()
    response = client.post("/ask", data={"question": "How much is the water invoice?"})
    assert "spend cap" in response.text and "Claude did not answer" in response.text


def test_bad_json_is_retried_once_then_reported(env, conn, fake_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = lambda params: message("not json", model=params["model"])
    result = ask.ask(conn, "How much is the water invoice?")
    assert result.status == "error" and len(fake_claude.calls) == 2


def test_refusal_is_reported(env, conn, client, fake_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = lambda params: message("", model=params["model"], stop_reason="refusal")
    response = client.post("/ask", data={"question": "How much is the water invoice?"})
    assert "declined" in response.text and len(fake_claude.calls) == 1


def test_long_documents_are_cut_to_the_relevant_pages(env, conn, fake_claude):
    doc_id = add_document(conn, env, text="filler " * 1500, title="Long contract")
    for page_no, text in ((2, "filler " * 1500), (3, "The deposit is 1900 euros. " + "filler " * 800)):
        conn.execute("INSERT INTO pages(document_id, page_no, raw_text, confidence, source)"
                     " VALUES (?, ?, ?, 90, 'tesseract')", (doc_id, page_no, text))
    from docwiki import index
    index.reindex(conn, doc_id)
    fake_claude.answer = answer(True, f"1900 euros [[doc:{doc_id}]]")
    ask.ask(conn, "How much is the deposit?")
    content = fake_claude.calls[0]["messages"][0]["content"]
    assert "The deposit is 1900 euros" in content and "[page 3]" in content
    assert "only pages" in content and len(content) < 3 * ask.CHARS_PER_DOCUMENT


def test_history_and_delete(env, conn, client, fake_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = answer(True, "x")
    client.post("/ask", data={"question": "How much is the water invoice?"})
    assert "Earlier questions" in client.get("/ask").text
    client.post("/ask/1/delete")
    assert "Earlier questions" not in client.get("/ask").text
    assert client.post("/ask", data={"question": "  "}).status_code == 400
