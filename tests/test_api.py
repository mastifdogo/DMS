"""The JSON API that the wiki (a separate container) uses, and its tokens."""

from __future__ import annotations

import json

import pytest

from docwiki import auth, cli, ingest, markup, summary

from .conftest import FIXTURES, message
from .test_ask import answer, ask_calls
from .test_web import add_document


@pytest.fixture
def token(conn):
    return auth.create_api_token(conn, "wiki")


@pytest.fixture
def api(client, token):
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def tagged(conn, env, title, text, tags=(), correspondent=""):
    doc_id = add_document(conn, env, text=text, title=title)
    conn.execute("UPDATE documents SET correspondent = ?, summary = ? WHERE id = ?",
                 (correspondent, f"Summary of {title}", doc_id))
    ingest.set_tags(conn, doc_id, list(tags))
    return doc_id


# ---- tokens ---------------------------------------------------------------------

def test_api_needs_a_token(env, conn, client, token):
    add_document(conn, env)
    for headers in ({}, {"Authorization": "Bearer dwk_wrong"}, {"Authorization": f"Basic {token}"},
                    {"Authorization": "Bearer "}):
        response = client.get("/api/v1/documents", headers=headers)
        assert response.status_code == 401 and "Boiler" not in response.text
    assert client.get("/api/v1/openapi.json").status_code == 401
    assert client.get("/api/v1/documents", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_login_session_does_not_open_the_api_and_a_token_does_not_open_the_pages(env, conn, monkeypatch, token):
    from fastapi.testclient import TestClient

    from docwiki import config
    from docwiki.web.app import create_app

    monkeypatch.delenv("DOCWIKI_AUTH_DISABLED")
    config.reset_settings()
    auth.set_password(conn, "admin", "correct horse battery", must_change=False)
    with TestClient(create_app()) as client:
        client.post("/login", data={"username": "admin", "password": "correct horse battery"})
        assert client.get("/").status_code == 200
        assert client.get("/api/v1/documents").status_code == 401
    with TestClient(create_app()) as client:
        page = client.get("/", headers={"Authorization": f"Bearer {token}"}, follow_redirects=False)
        assert page.status_code == 303 and page.headers["location"] == "/login"
        assert client.get("/api/v1/status", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_only_a_hash_of_the_token_is_stored(env, conn, token):
    assert token.startswith("dwk_") and len(token) > 40
    stored = " ".join(str(value) for row in conn.execute("SELECT * FROM api_tokens") for value in row)
    assert token not in stored


def test_read_only_token_cannot_change_or_spend(env, conn, client, fake_claude):
    doc_id = add_document(conn, env)
    headers = {"Authorization": "Bearer " + auth.create_api_token(conn, "reader", read_only=True)}
    assert client.get(f"/api/v1/documents/{doc_id}", headers=headers).status_code == 200
    assert client.patch(f"/api/v1/documents/{doc_id}", json={"title": "x"}, headers=headers).status_code == 403
    assert client.post("/api/v1/ask", json={"question": "boiler?"}, headers=headers).status_code == 403
    assert fake_claude.calls == []


def test_revoked_token_stops_working_and_bad_tokens_are_limited(env, conn, client, token):
    from docwiki.web import app as web_app

    web_app._failed_logins.clear()
    assert auth.revoke_api_token(conn, "wiki")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/status", headers=headers).status_code == 401
    for _ in range(25):
        last = client.get("/api/v1/status", headers=headers)
    assert last.status_code == 429
    web_app._failed_logins.clear()


def test_token_commands(env, conn, capsys):
    assert cli.main(["api-token", "create", "wiki"]) == 0
    out = capsys.readouterr()
    token = out.out.strip()
    assert token.startswith("dwk_") and "\n" not in token, "stdout carries the token alone"
    assert auth.check_api_token(conn, token)["name"] == "wiki"
    assert cli.main(["api-token", "create", "wiki"]) == 1
    assert cli.main(["api-token", "create", "wiki", "--if-missing"]) == 0
    capsys.readouterr()
    assert cli.main(["api-token", "list"]) == 0
    listing = capsys.readouterr().out
    assert "wiki" in listing and token not in listing
    assert cli.main(["api-token", "revoke", "wiki"]) == 0
    assert auth.check_api_token(conn, token) is None


# ---- reading ----------------------------------------------------------------------

def test_list_search_and_filter(env, conn, api):
    boiler = add_document(conn, env)
    car = tagged(conn, env, "Insurance", "Car insurance renewal", ["car"], correspondent="Acme Insurance")

    listing = api.get("/api/v1/documents").json()
    assert {doc["id"] for doc in listing["documents"]} == {boiler, car} and listing["has_more"] is False

    found = api.get("/api/v1/documents", params={"q": "boiler"}).json()["documents"]
    assert [doc["id"] for doc in found] == [boiler]
    assert "boiler" in found[0]["snippet"].lower() and "<mark>" in found[0]["snippet_html"]
    assert "\x02" not in found[0]["snippet"]

    assert [d["id"] for d in api.get("/api/v1/documents", params={"tag": "car"}).json()["documents"]] == [car]
    page = api.get("/api/v1/documents", params={"limit": 1}).json()
    assert len(page["documents"]) == 1 and page["has_more"] is True
    assert api.get("/api/v1/documents", params={"updated_since": "2999-01-01"}).json()["documents"] == []
    assert api.get("/api/v1/documents", params={"limit": 5000}).status_code == 422

    assert api.get("/api/v1/tags").json() == {"tags": [{"name": "car", "documents": 1}]}
    assert api.get("/api/v1/correspondents").json()["correspondents"] == [{"name": "Acme Insurance", "documents": 1}]


def test_one_document_with_pages(env, conn, api):
    doc_id = tagged(conn, env, "Note", "Cal the plumbr", ["housing", "local_only"])
    conn.execute("UPDATE pages SET corrected_text = 'Call the plumber' WHERE document_id = ?", (doc_id,))
    conn.execute("UPDATE documents SET entities = ?, suggested_links = ? WHERE id = ?",
                 ('[{"type": "person", "value": "The plumber"}]', '["Kitchen"]', doc_id))
    doc = api.get(f"/api/v1/documents/{doc_id}").json()
    assert doc["title"] == "Note" and doc["tags"] == ["housing", "local_only"] and doc["local_only"] is True
    assert doc["pages"] == [{"page_no": 1, "text": "Call the plumber", "raw_text": "Cal the plumbr", "corrected": True,
                             "confidence": 55.0, "source": "tesseract", "handwritten": False, "image": None}]
    assert doc["entities"][0]["value"] == "The plumber" and doc["suggested_wiki_links"] == ["Kitchen"]
    assert doc["links"]["self"] == f"/api/v1/documents/{doc_id}"
    assert api.get("/api/v1/documents/9999").status_code == 404


def test_status(env, conn, api):
    add_document(conn, env)
    status = api.get("/api/v1/status").json()
    assert status["nas"]["ok"] is True and status["claude"]["state"] == "no_key" and status["documents"] == {"done": 1}


def test_openapi_describes_the_api(env, api):
    spec = api.get("/api/v1/openapi.json").json()
    assert {"/documents", "/documents/{document_id}", "/ask", "/summaries", "/tags"} <= set(spec["paths"])


# ---- changing ---------------------------------------------------------------------

def test_patch_changes_only_what_is_sent(env, conn, api):
    doc_id = tagged(conn, env, "Scan 12", "Car insurance renewal", ["car"], correspondent="Acme")
    doc = api.patch(f"/api/v1/documents/{doc_id}", json={"title": "Car insurance 2024",
                                                          "document_date": "2024-02-01"}).json()
    assert (doc["title"], doc["document_date"], doc["correspondent"], doc["tags"]) == (
        "Car insurance 2024", "2024-02-01", "Acme", ["car"])
    assert doc["edited_by_hand"] is True
    assert [d["id"] for d in api.get("/api/v1/documents", params={"q": "2024"}).json()["documents"]] == [doc_id]

    doc = api.patch(f"/api/v1/documents/{doc_id}", json={"tags": ["Car", "local_only"], "document_date": None}).json()
    assert doc["tags"] == ["car", "local_only"] and doc["local_only"] is True and doc["document_date"] is None
    assert api.patch(f"/api/v1/documents/{doc_id}", json={"document_date": "next week"}).status_code == 422
    assert api.patch(f"/api/v1/documents/{doc_id}", json={"title": ""}).status_code == 422
    assert api.patch("/api/v1/documents/9999", json={"title": "x"}).status_code == 404


def test_upload_and_files(env, conn, api, consume):
    with open(FIXTURES / "text_layer.pdf", "rb") as handle:
        created = api.post("/api/v1/documents", files={"file": ("lease.pdf", handle, "application/pdf")},
                           data={"local_only": "true"})
    assert created.status_code == 201 and created.json()["duplicate"] is False
    doc = created.json()["document"]
    assert doc["local_only"] is True and doc["status"] == "pending"

    with open(FIXTURES / "text_layer.pdf", "rb") as handle:
        again = api.post("/api/v1/documents", files={"file": ("copy.pdf", handle, "application/pdf")})
    assert again.status_code == 200 and again.json() == {"duplicate": True, "document": doc}

    original = api.get(doc["links"]["original"])
    assert original.status_code == 200 and original.content[:5] == b"%PDF-"
    assert api.get(f"/api/v1/documents/{doc['id']}/archive").status_code == 404, "not processed yet"
    assert api.post("/api/v1/documents", files={"file": ("x.exe", b"MZ", "application/octet-stream")}).status_code == 415
    assert api.post("/api/v1/documents", files={"file": ("x.pdf", b"", "application/pdf")}).status_code == 400


def test_upload_is_refused_when_the_nas_is_missing(env, conn, api, monkeypatch):
    import shutil

    from docwiki import storage
    shutil.rmtree(env.data_dir)
    storage._cache = None
    response = api.post("/api/v1/documents", files={"file": ("lease.pdf", b"%PDF-1.4", "application/pdf")})
    assert response.status_code == 503 and "nothing was saved" in response.text
    assert api.get("/api/v1/status").json()["nas"]["ok"] is False
    assert not env.work_dir.exists() or list(env.work_dir.glob("upload-*")) == [], "nothing kept locally"


# ---- asking -----------------------------------------------------------------------

def test_ask_through_the_api(env, conn, api, fake_claude):
    water = add_document(conn, env, text="Riverside Water invoice. Total due 87.40 euros.", title="Water")
    private = add_document(conn, env, text="Water damage claim SECRET", title="Private claim")
    ingest.set_tags(conn, private, ["local_only"])
    fake_claude.answer = answer(True, f"It is 87.40 euros [[doc:{water}]].")
    body = api.post("/api/v1/ask", json={"question": "How much is the water invoice?"}).json()
    assert body["status"] == "answered" and body["answer"] == f"It is 87.40 euros [[doc:{water}]]."
    assert [doc["id"] for doc in body["cited"]] == [water] and body["withheld_local_only"] == 1
    assert "SECRET" not in str(fake_claude.calls)
    assert "87.40 euros" in api.get(f"/ask/{body['id']}").text, "it is in the Ask page's history too"

    assert api.post("/api/v1/ask", json={"question": ""}).status_code == 422
    nothing = api.post("/api/v1/ask", json={"question": "zebra xylophone?"}).json()
    assert nothing["status"] == "no_match" and nothing["answer"] == "" and len(ask_calls(fake_claude)) == 1


def test_ask_without_a_key_lists_documents(env, conn, api, no_claude):
    doc_id = add_document(conn, env, text="Riverside Water invoice 87.40 euros", title="Water")
    body = api.post("/api/v1/ask", json={"question": "How much is the water invoice?"}).json()
    assert body["status"] == "documents_only" and [doc["id"] for doc in body["retrieved"]] == [doc_id]


# ---- summaries --------------------------------------------------------------------

def test_summary_for_a_tag(env, conn, api, fake_claude):
    first = tagged(conn, env, "Water invoice March", "Total due 87.40 euros", ["housing"])
    second = tagged(conn, env, "Lease", "Rent is 950 euros a month", ["housing"])
    other = tagged(conn, env, "Car insurance", "Premium 400 euros", ["car"])
    fake_claude.answer = lambda params: message(
        f"Housing papers.\n\n- Water: 87.40 euros [[doc:{first}]]\n- Rent: 950 euros [[doc:{second}]]\n"
        f"- Invented [[doc:{other}]] [[doc:4242]]", model=params["model"])

    body = api.post("/api/v1/summaries", json={"kind": "tag", "value": "housing"}).json()
    assert f"[[doc:{first}]]" in body["markdown"] and f"[[doc:{second}]]" in body["markdown"]
    assert f"[[doc:{other}]]" not in body["markdown"] and "4242" not in body["markdown"]
    assert "were removed" in body["note"] and [doc["id"] for doc in body["documents"]] == [first, second]
    assert body["model"] == env.model_strong and body["prompt"] == "summary.v1"

    sent = fake_claude.calls[0]["messages"][0]["content"]
    assert "87.40 euros" in sent and "Rent is 950" in sent and "Premium 400" not in sent
    row = conn.execute("SELECT * FROM api_calls WHERE purpose = 'summary'").fetchone()
    assert row["status"] == "ok" and row["cost_usd"] > 0


def test_summary_leaves_out_local_only_documents(env, conn, fake_claude):
    tagged(conn, env, "Lease", "Rent is 950 euros", ["housing"], correspondent="Landlord")
    tagged(conn, env, "Medical letter", "SECRET diagnosis", ["housing", "local_only"], correspondent="Landlord")
    for kind, value in (("tag", "housing"), ("correspondent", "landlord")):
        result = summary.summarise(conn, kind, value)
        assert result.withheld == 1 and "1 local_only document was not sent" in result.note
    assert all("SECRET" not in str(call) and "Medical" not in str(call) for call in fake_claude.calls)


def test_summary_makes_no_call_when_it_must_not(env, conn, api, monkeypatch, fake_claude, no_claude):
    tagged(conn, env, "Medical letter", "SECRET diagnosis", ["health", "local_only"])
    tagged(conn, env, "Lease", "Rent", ["housing"])
    refused = api.post("/api/v1/summaries", json={"kind": "tag", "value": "health"})
    assert refused.status_code == 404 and "nothing was sent to Claude" in refused.json()["detail"]
    assert api.post("/api/v1/summaries", json={"kind": "tag", "value": "nope"}).status_code == 404
    assert api.post("/api/v1/summaries", json={"kind": "page", "value": "x"}).status_code == 422

    from docwiki import config
    monkeypatch.setenv("DOCWIKI_MONTHLY_SPEND_CAP_USD", "0")
    config.reset_settings()
    capped = api.post("/api/v1/summaries", json={"kind": "tag", "value": "housing"})
    assert capped.status_code == 503 and "spend cap" in capped.json()["detail"]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    config.reset_settings()
    assert api.post("/api/v1/summaries", json={"kind": "tag", "value": "housing"}).status_code == 503


def test_summary_covers_every_document_even_when_text_does_not_fit(env, conn, fake_claude, monkeypatch):
    from docwiki import config
    monkeypatch.setenv("DOCWIKI_ENRICH_MAX_CHARS", "2500")
    config.reset_settings()
    ids = [tagged(conn, env, f"Invoice {n}", f"BODYTEXT{n} " * 200, ["housing"]) for n in range(8)]
    conn.execute("UPDATE documents SET entities = ? WHERE id = ?",
                 ('[{"type": "amount", "value": "87.40 euros"}]', ids[0]))
    result = summary.summarise(conn, "tag", "housing")
    content = fake_claude.calls[0]["messages"][0]["content"]
    for n, doc_id in enumerate(ids):
        assert f'<document id="{doc_id}">' in content and f"Summary of Invoice {n}" in content
    assert "amount: 87.40 euros" in content and "BODYTEXT" not in content
    assert "8 were read from the summary only" in result.note


def test_refused_summary(env, conn, api, fake_claude):
    tagged(conn, env, "Lease", "Rent", ["housing"])
    fake_claude.answer = lambda params: message("", model=params["model"], stop_reason="refusal")
    assert api.post("/api/v1/summaries", json={"kind": "tag", "value": "housing"}).status_code == 422


# ---- citations in answers ---------------------------------------------------------

def test_citations_render_as_links_and_html_is_shown_as_text(env, conn):
    doc_id = add_document(conn, env, title="Boiler report")
    html = markup.render(conn, f"See [[doc:{doc_id}]], [[doc:{doc_id}|the report]], [[doc:999]] and [[Garage]].\n\n"
                               "<script>alert(1)</script> [x](javascript:alert(1)) [[doc:1|<b>x</b>]]")
    assert f'href="/documents/{doc_id}"' in html and ">Boiler report</a>" in html and ">the report</a>" in html
    assert 'class="cite missing"' in html and "[[Garage]]" in html
    assert "<script" not in html and "<b>" not in html and 'href="javascript:' not in html
    assert markup.cited(f"a [[doc:{doc_id}]] b [[doc:7]]\n\n    [[doc:8]]\n\n`[[doc:9]]`") == [doc_id, 7]


# ---- the skill for programs that use the API ----------------------------------------

def test_skill_reference_is_the_api_document():
    root = FIXTURES.parent.parent
    assert (root / "skills/docwiki-api/references/api.md").read_text() == (root / "docs/api.md").read_text(), \
        "docs/api.md changed: copy it to skills/docwiki-api/references/api.md"
