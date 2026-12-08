"""The Ask page: retrieval, answers with citations, and "not found"."""

from __future__ import annotations

import json

from docwiki import ask, config, index, ingest

from .conftest import message
from .test_web import add_document


def is_terms(params) -> bool:
    return "search terms" in params["system"]


def answer(found, text, terms=()):
    """Claude's side: search terms for the first (fast model) call, then the answer."""
    def reply(params):
        if is_terms(params):
            return message(json.dumps({"terms": list(terms)}), model=params["model"])
        return message(json.dumps({"found": found, "answer": text}), model=params["model"])
    return reply


def ask_calls(fake):
    return [call for call in fake.calls if not is_terms(call)]


def test_question_words_become_an_or_query():
    assert ask.terms("What did the water company charge in March?") == ["water", "company", "charge", "march"]
    assert ask.build_match("How much were the invoices in 2024?") == '"invoice"* OR "2024"'
    assert ask.build_match("Combien pour l'électricité ?") == '"électricité"*'
    assert ask.build_match("?!") is None
    assert ask.build_match("deposit?", ["Security payment", "caution", "deposit", "a|b\"c"]) == (
        '"deposit"* OR "security payment" OR "caution"* OR "a b c"')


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

    sent = ask_calls(fake_claude)[0]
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
    assert len(ask_calls(fake_claude)) == 1, "reloading the answer does not ask again"


def test_not_found_is_said_plainly(env, conn, client, fake_claude):
    add_document(conn, env, text="Riverside Water invoice. Total due 87.40 euros.", title="Water")
    fake_claude.answer = answer(False, "The documents do not say when the meter was last read.")
    response = client.post("/ask", data={"question": "When was the water meter last read?"})
    assert "Not found in your documents" in response.text and "do not say" in response.text
    assert conn.execute("SELECT status FROM questions").fetchone()[0] == "not_found"


def test_nothing_matching_means_no_call_and_no_guess(env, conn, client, fake_claude):
    add_document(conn, env, text="Riverside Water invoice", title="Water")
    fake_claude.answer = answer(True, "must not be used", terms=["cup", "coupe du monde"])
    response = client.post("/ask", data={"question": "Who won the 1998 football final?"})
    assert "Not found" in response.text and "nothing was sent" in response.text
    assert ask_calls(fake_claude) == [], "only the question went out, for search terms"
    assert "Riverside" not in str(fake_claude.calls)
    assert conn.execute("SELECT status FROM questions").fetchone()[0] == "no_match"
    assert conn.execute("SELECT COUNT(*) FROM api_calls WHERE purpose = 'ask'").fetchone()[0] == 0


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


def test_only_local_only_matches_means_no_call(env, conn, client, fake_claude):
    private = add_document(conn, env, text="Water damage claim SECRET", title="Private claim")
    ingest.set_tags(conn, private, ["local_only"])
    fake_claude.answer = answer(True, "must not be used")
    response = client.post("/ask", data={"question": "water damage claim?"})
    assert "Not found" in response.text and "1 matching document is" in response.text
    assert ask_calls(fake_claude) == [] and "SECRET" not in str(fake_claude.calls)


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
    assert result.status == "error" and len(ask_calls(fake_claude)) == 2


def test_refusal_is_reported(env, conn, client, fake_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = lambda params: (answer(True, "")(params) if is_terms(params) else
                                         message("", model=params["model"], stop_reason="refusal"))
    response = client.post("/ask", data={"question": "How much is the water invoice?"})
    assert "declined" in response.text and len(ask_calls(fake_claude)) == 1


def long_document(conn, env, title, pages):
    doc_id = add_document(conn, env, text=pages[0], title=title)
    for page_no, text in enumerate(pages[1:], start=2):
        conn.execute("INSERT INTO pages(document_id, page_no, raw_text, confidence, source)"
                     " VALUES (?, ?, ?, 90, 'tesseract')", (doc_id, page_no, text))
    index.reindex(conn, doc_id)
    return doc_id


def test_long_documents_are_cut_to_the_matching_pages_and_their_neighbours(env, conn, fake_claude):
    filler = "lorem ipsum dolor " * 500
    doc_id = long_document(conn, env, "Long contract", [
        filler, "Clause nine continues. " + filler[:2000], "The deposit is 1900 euros. " + filler[:2000],
        "It is repaid within two months. " + filler[:2000], filler, filler])
    fake_claude.answer = answer(True, f"1900 euros [[doc:{doc_id}]]")
    ask.ask(conn, "How much is the deposit?")
    content = ask_calls(fake_claude)[0]["messages"][0]["content"]
    assert "The deposit is 1900 euros" in content
    assert "Clause nine continues" in content and "repaid within two months" in content, "neighbouring pages"
    assert "only pages 2, 3, 4 of 6 are included" in content


def test_a_page_deep_in_a_long_document_is_found(env, conn, fake_claude):
    """Ranked as a whole, a long document loses to short ones; its one matching page still gets it sent."""
    for n in range(12):
        add_document(conn, env, text=f"Paid in at the counter: {n}0 euros", title=f"Bank deposit {n}")
    lease = long_document(conn, env, "Lease", ["lorem ipsum dolor " * 600] * 5 + ["The deposit is 1900 euros."])
    fake_claude.answer = answer(True, f"1900 euros [[doc:{lease}]]")
    result = ask.ask(conn, "How much is the deposit?")
    assert lease in result.retrieved and result.cited == [lease]
    assert "The deposit is 1900 euros." in ask_calls(fake_claude)[0]["messages"][0]["content"]


def test_search_terms_from_claude_find_other_wordings(env, conn, fake_claude):
    lease = add_document(conn, env, text="Le dépôt de garantie est de 1900 euros.", title="Bail")
    fake_claude.answer = answer(True, f"1900 euros [[doc:{lease}]]", terms=["security deposit", "dépôt de garantie"])
    result = ask.ask(conn, "How much did I pay up front for the flat?")
    assert result.status == "answered" and result.cited == [lease]

    terms_call = fake_claude.calls[0]
    assert terms_call["model"] == env.model_fast
    assert terms_call["messages"][0]["content"] == "Question: How much did I pay up front for the flat?"
    assert "1900" not in str(terms_call), "no document text goes with the search-terms request"
    assert conn.execute("SELECT COUNT(*) FROM api_calls WHERE purpose = 'ask_terms'").fetchone()[0] == 1


def test_search_terms_can_be_switched_off_or_fail_quietly(env, conn, fake_claude, monkeypatch):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = lambda params: message("not json", model=params["model"])
    assert ask.expand(conn, "water invoice?", config.get_settings()) == []
    monkeypatch.setenv("DOCWIKI_ASK_EXPAND", "0")
    config.reset_settings()
    fake_claude.calls.clear()
    fake_claude.answer = answer(True, "x")
    ask.ask(conn, "How much is the water invoice?")
    assert len(fake_claude.calls) == 1 and not is_terms(fake_claude.calls[0])


def test_not_found_gets_one_wider_look(env, conn, fake_claude):
    filler = "lorem ipsum dolor " * 500
    doc_id = long_document(conn, env, "Lease", [
        "The deposit is mentioned here. " + filler, filler, filler, filler, "Repayment: within two months. " + filler])
    seen = []

    def reply(params):
        if is_terms(params):
            return message(json.dumps({"terms": []}), model=params["model"])
        content = params["messages"][0]["content"]
        seen.append(content)
        if "Repayment: within two months" in content:
            return message(json.dumps({"found": True, "answer": f"Within two months [[doc:{doc_id}]]."}),
                           model=params["model"])
        return message(json.dumps({"found": False, "answer": "Not in these pages."}), model=params["model"])

    fake_claude.answer = reply
    result = ask.ask(conn, "When is the deposit paid back?")
    assert len(seen) == 2 and len(seen[1]) > len(seen[0])
    assert result.status == "answered" and "second, wider reading" in result.note


def test_no_second_look_when_everything_was_already_read(env, conn, fake_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = answer(False, "Not there.")
    assert ask.ask(conn, "When was the water meter read?").status == "not_found"
    assert len(ask_calls(fake_claude)) == 1


def test_reprocessing_keeps_the_page_index_in_step(env, conn):
    doc_id = long_document(conn, env, "Lease", ["first page", "The deposit is 1900 euros."])
    assert ask.retrieve(conn, "deposit").page_hits == {doc_id: [2]}
    conn.execute("DELETE FROM pages WHERE document_id = ? AND page_no = 2", (doc_id,))
    index.reindex(conn, doc_id)
    assert ask.retrieve(conn, "deposit").docs == []
    assert conn.execute("SELECT COUNT(*) FROM pages_fts").fetchone()[0] == 1


def test_history_and_delete(env, conn, client, fake_claude):
    add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    fake_claude.answer = answer(True, "x")
    client.post("/ask", data={"question": "How much is the water invoice?"})
    assert "Earlier questions" in client.get("/ask").text
    client.post("/ask/1/delete")
    assert "Earlier questions" not in client.get("/ask").text
    assert client.post("/ask", data={"question": "  "}).status_code == 400
