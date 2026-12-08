"""Wiki pages: Markdown, links, backlinks and drafts written by Claude."""

from __future__ import annotations

import pytest

from docwiki import claude, ingest, wiki

from .conftest import message
from .test_web import add_document


def test_links_render_and_missing_targets_are_marked(env, conn):
    doc_id = add_document(conn, env, title="Boiler report")
    home = wiki.save(conn, title="Home", body="x")
    html = wiki.render(conn, f"See [[doc:{doc_id}]], [[doc:{doc_id}|the report]], [[home]], [[Garage|the garage]]"
                             " and [[doc:999]].")
    assert f'href="/documents/{doc_id}"' in html and ">Boiler report</a>" in html and ">the report</a>" in html
    assert f'href="/wiki/{home}"' in html, "page titles match whatever the case"
    assert 'class="wl new" href="/wiki/new?title=Garage"' in html and ">the garage</a>" in html
    assert 'class="wl missing"' in html and "document 999" in html


def test_html_in_a_page_is_shown_as_text(env, conn):
    html = wiki.render(conn, 'Hi <script>alert(1)</script> <img src=x onerror=alert(1)>\n\n'
                             '[click](javascript:alert(1)) [[<b>x</b>]] [[A|<i>b</i>]]')
    assert "<script" not in html and "<img" not in html and "<b>" not in html and "<i>" not in html
    assert 'href="javascript:' not in html


def test_links_in_code_are_not_links(env, conn):
    body = "Real [[Garage]].\n\n    [[Indented code]]\n\n`[[inline code]]`"
    assert [link.title for link in wiki.links_in(body)] == ["Garage"]


def test_backlinks_follow_saves(env, conn, client):
    doc_id = add_document(conn, env)
    house = wiki.save(conn, title="House", body=f"The boiler: [[doc:{doc_id}]]. See [[Garage]].")
    assert [row["title"] for row in wiki.pages_linking_to_document(conn, doc_id)] == ["House"]
    assert [row["title"] for row in wiki.wanted(conn)] == ["Garage"]

    garage = wiki.save(conn, title="Garage", body="Part of the [[house]].")
    assert wiki.wanted(conn) == []
    assert [row["title"] for row in wiki.pages_linking_to_page(conn, "House")] == ["Garage"]
    assert "Pages that link here" in client.get(f"/wiki/{house}").text
    assert f'href="/wiki/{house}"' in client.get(f"/documents/{doc_id}").text, "the document lists the page"

    wiki.save(conn, page_id=house, title="House", body="Nothing now.")
    assert wiki.pages_linking_to_document(conn, doc_id) == []
    wiki.delete(conn, garage)
    assert wiki.pages_linking_to_page(conn, "House") == []


def test_renaming_a_page_keeps_links_to_it(env, conn, client):
    garage = wiki.save(conn, title="Garage", body="About the [[garage]] itself.")
    house = wiki.save(conn, title="House", body="See [[Garage]], [[garage|the lock-up]] and [[Garden]].")
    client.post(f"/wiki/{garage}", data={"title": "Lock-up garage", "body": "About the [[garage]] itself."})

    body = wiki.get(conn, house)["body"]
    assert body == "See [[Lock-up garage]], [[Lock-up garage|the lock-up]] and [[Garden]].\n"
    assert wiki.get(conn, garage)["body"] == "About the [[Lock-up garage]] itself.\n"
    assert [row["title"] for row in wiki.pages_linking_to_page(conn, "Lock-up garage", garage)] == ["House"]
    assert [row["title"] for row in wiki.wanted(conn)] == ["Garden"], "the old title is not left dangling"
    assert f'href="/wiki/{garage}"' in client.get(f"/wiki/{house}").text


def test_titles_are_unique_and_linkable(env, conn):
    wiki.save(conn, title="House", body="")
    with pytest.raises(wiki.WikiError, match="already"):
        wiki.save(conn, title="  house ", body="")
    for bad in ("", "a|b", "doc:12", "x]]y"):
        with pytest.raises(wiki.WikiError):
            wiki.save(conn, title=bad, body="")


def test_create_edit_and_delete_through_the_web(env, conn, client):
    doc_id = add_document(conn, env)
    form = client.get("/wiki/new", params={"title": "Heating", "doc": doc_id})
    assert 'value="Heating"' in form.text and f"[[doc:{doc_id}]]" in form.text

    created = client.post("/wiki/new", data={"title": "Heating", "body": f"# Boiler\n\n[[doc:{doc_id}]]"},
                          follow_redirects=False)
    page_url = created.headers["location"]
    page = client.get(page_url)
    assert "<h1>Boiler</h1>" in page.text and "Documents on this page" in page.text

    assert client.get("/wiki/new", params={"title": "heating"}, follow_redirects=False).headers["location"] == page_url
    assert client.post("/wiki/new", data={"title": "Heating", "body": ""}).status_code == 400

    client.post(page_url, data={"title": "Heating system", "body": "Changed **text**"})
    assert "<strong>text</strong>" in client.get(page_url).text
    assert "Heating system" in client.get("/wiki").text
    assert "<em>x</em>" in client.post("/wiki/preview", data={"body": "*x*"}).text

    found = client.get("/", params={"q": "changed"})
    assert "Heating system" in found.text, "wiki pages show up in search"

    client.post(page_url + "/delete")
    assert client.get(page_url).status_code == 404


# ---- drafts -------------------------------------------------------------------

def tagged(conn, env, title, text, tags=(), correspondent=""):
    doc_id = add_document(conn, env, text=text, title=title)
    conn.execute("UPDATE documents SET correspondent = ?, summary = ? WHERE id = ?",
                 (correspondent, f"Summary of {title}", doc_id))
    ingest.set_tags(conn, doc_id, list(tags))
    return doc_id


def test_draft_for_a_tag_is_saved_as_a_draft(env, conn, client, fake_claude):
    first = tagged(conn, env, "Water invoice March", "Total due 87.40 euros", ["housing"])
    second = tagged(conn, env, "Lease", "Rent is 950 euros a month", ["housing"])
    other = tagged(conn, env, "Car insurance", "Premium 400 euros", ["car"])
    fake_claude.answer = lambda params: message(
        f"Housing papers.\n\n- Water: 87.40 euros [[doc:{first}]]\n- Rent: 950 euros [[doc:{second}]]\n"
        f"- Invented [[doc:{other}]] [[doc:4242]]", model=params["model"])

    response = client.post("/wiki/draft", data={"kind": "tag", "tag": "housing"}, follow_redirects=False)
    page = wiki.get(conn, int(response.headers["location"].rsplit("/", 1)[1]))
    assert page["is_draft"] == 1 and page["title"] == "Housing" and page["draft_source"] == "tag: housing"
    assert "claude-sonnet-5-5" in page["drafted_by"] and "wiki_draft.v1" in page["drafted_by"]

    sent = fake_claude.calls[0]
    assert sent["model"] == env.model_strong
    text = sent["messages"][0]["content"]
    assert "87.40 euros" in text and "Rent is 950" in text and "Premium 400" not in text
    assert f"[[doc:{other}]]" not in page["body"] and "4242" not in page["body"], "citations of unseen documents go"
    assert "were removed" in page["draft_note"]

    row = conn.execute("SELECT * FROM api_calls WHERE purpose = 'wiki_draft'").fetchone()
    assert row["status"] == "ok" and row["prompt_version"] == 1 and row["cost_usd"] > 0

    shown = client.get(response.headers["location"])
    assert "Draft written by Claude" in shown.text and "Keep as a page" in shown.text
    assert "Drafts by Claude" in client.get("/wiki").text

    client.post(response.headers["location"] + "/publish")
    assert wiki.get(conn, page["id"])["is_draft"] == 0


def test_draft_covers_every_document_even_when_text_does_not_fit(env, conn, fake_claude, monkeypatch):
    from docwiki import config
    monkeypatch.setenv("DOCWIKI_ENRICH_MAX_CHARS", "2500")
    config.reset_settings()
    ids = [tagged(conn, env, f"Invoice {n}", f"BODYTEXT{n} " * 200, ["housing"]) for n in range(8)]
    conn.execute("UPDATE documents SET entities = ? WHERE id = ?",
                 ('[{"type": "amount", "value": "87.40 euros"}]', ids[0]))
    page = wiki.get(conn, wiki.draft(conn, "tag", "housing"))
    content = fake_claude.calls[0]["messages"][0]["content"]
    for n, doc_id in enumerate(ids):
        assert f'<document id="{doc_id}">' in content and f"Summary of Invoice {n}" in content
    assert "amount: 87.40 euros" in content and "BODYTEXT" not in content
    assert "8 were read from the summary only" in page["draft_note"]


def test_draft_never_replaces_an_existing_page(env, conn, fake_claude):
    tagged(conn, env, "Lease", "Rent", ["housing"])
    mine = wiki.save(conn, title="Housing", body="My own notes.")
    draft_id = wiki.draft(conn, "tag", "housing")
    assert draft_id != mine and wiki.get(conn, mine)["body"] == "My own notes.\n"
    assert wiki.get(conn, draft_id)["title"] == "Housing (draft 2)"


def test_draft_leaves_out_local_only_documents(env, conn, fake_claude):
    tagged(conn, env, "Lease", "Rent is 950 euros", ["housing"], correspondent="Landlord")
    tagged(conn, env, "Medical letter", "SECRET diagnosis", ["housing", "local_only"], correspondent="Landlord")
    for kind, value in (("tag", "housing"), ("correspondent", "Landlord")):
        page = wiki.get(conn, wiki.draft(conn, kind, value))
        assert "1 local_only document was not sent" in page["draft_note"]
    assert len(fake_claude.calls) == 2
    assert all("SECRET" not in str(call) and "Medical" not in str(call) for call in fake_claude.calls)


def test_no_call_when_every_document_is_local_only(env, conn, client, fake_claude, no_claude):
    tagged(conn, env, "Medical letter", "SECRET diagnosis", ["health", "local_only"])
    with pytest.raises(wiki.WikiError, match="local_only"):
        wiki.draft(conn, "tag", "health")
    response = client.post("/wiki/draft", data={"kind": "tag", "tag": "health"})
    assert "nothing was sent to Claude" in response.text
    assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 0


def test_draft_needs_a_key_and_respects_the_cap(env, conn, client, monkeypatch, no_claude):
    tagged(conn, env, "Lease", "Rent", ["housing"])
    with pytest.raises(claude.ClaudeUnavailable):
        wiki.draft(conn, "tag", "housing")
    assert "disabled" in client.get("/wiki").text

    from docwiki import config
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("DOCWIKI_MONTHLY_SPEND_CAP_USD", "0")
    config.reset_settings()
    with pytest.raises(claude.SpendCapReached):
        wiki.draft(conn, "tag", "housing")
    response = client.post("/wiki/draft", data={"kind": "tag", "tag": "housing"})
    assert "No draft was written" in response.text
    assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 0


def test_refused_draft_writes_no_page(env, conn, fake_claude):
    tagged(conn, env, "Lease", "Rent", ["housing"])
    fake_claude.answer = lambda params: message("", model=params["model"], stop_reason="refusal")
    with pytest.raises(claude.ClaudeRefused):
        wiki.draft(conn, "tag", "housing")
    assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM api_calls").fetchone()[0] == "refusal"
