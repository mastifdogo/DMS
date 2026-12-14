"""Connected servers: capability manifests, suggestions, and documents sent
with the details a server asked for."""

from __future__ import annotations

import json

import pytest

from dms import auth, jobs, servers, worker
from dms.config import get_settings

from .conftest import message
from .test_api import tagged

LEDGER = {
    "name": "Ledger",
    "description": "Bookkeeping: records bills and invoices.",
    "accepts": {"doc_types": ["invoice", "receipt"], "tags": ["utilities"], "keywords": ["amount due"]},
    "fields": [
        {"name": "vendor", "source": "correspondent"},
        {"name": "issued", "type": "date", "source": "document_date"},
        {"name": "total", "type": "amount", "description": "The total to pay, taxes included"},
        {"name": "due_date", "type": "date", "description": "When payment is due"},
        {"name": "category", "type": "string", "description": "What the bill is for",
         "choices": ["utilities", "rent", "other"]},
    ],
}


@pytest.fixture
def ledger(conn, client):
    token = auth.create_api_token(conn, "ledger")
    headers = {"Authorization": f"Bearer {token}"}
    response = client.put("/api/v1/capabilities", json=LEDGER, headers=headers)
    assert response.status_code == 200, response.text
    return headers


@pytest.fixture
def wiki(conn):
    return {"Authorization": "Bearer " + auth.create_api_token(conn, "wiki")}


def invoice(conn, env, local_only=False):
    tags = ["housing", "utilities"] + (["local_only"] if local_only else [])
    doc_id = tagged(conn, env, "Water invoice", "Riverside Water. Amount due: 87.40 EUR by 2024-04-14", tags,
                    correspondent="Riverside Water Company")
    conn.execute("UPDATE documents SET doc_type = 'invoice', document_date = '2024-03-14', local_only = ? WHERE id = ?",
                 (1 if local_only else 0, doc_id))
    return doc_id


def run_jobs(conn):
    while (job := jobs.claim(conn)) is not None:
        worker.run_job(conn, job, get_settings())


def fields_answer(params):
    return message(json.dumps({"total": {"value": 87.4, "currency": "EUR"}, "due_date": "2024-04-14",
                               "category": "utilities"}), model=params["model"])


# ---- manifests --------------------------------------------------------------------

def test_publish_read_replace_and_withdraw(env, conn, client, ledger, wiki):
    mine = client.get("/api/v1/capabilities", headers=ledger).json()
    assert mine["server"] == "ledger" and mine["name"] == "Ledger" and mine["include_text"] is True
    assert [field["name"] for field in mine["fields"]] == ["vendor", "issued", "total", "due_date", "category"]

    assert client.get("/api/v1/capabilities", headers=wiki).status_code == 404
    listed = client.get("/api/v1/servers", headers=wiki).json()["servers"]
    assert [entry["server"] for entry in listed] == ["ledger"]

    changed = dict(LEDGER, description="Books")
    assert client.put("/api/v1/capabilities", json=changed, headers=ledger).json()["description"] == "Books"
    assert client.delete("/api/v1/capabilities", headers=ledger).status_code == 204
    assert client.get("/api/v1/servers", headers=wiki).json()["servers"] == []


@pytest.mark.parametrize("bad", [
    {"fields": [{"name": "x", "source": "nonsense"}]},
    {"fields": [{"name": "has space", "source": "title"}]},
    {"fields": [{"name": "a", "source": "title"}, {"name": "a", "source": "summary"}]},
    {"fields": [{"name": "total", "type": "amount"}]},               # Claude would not know what to look for
    {"fields": [{"name": "n", "type": "number", "description": "x", "choices": ["1"]}]},
    {"surprise": True},
])
def test_bad_manifests_are_refused(env, conn, client, wiki, bad):
    response = client.put("/api/v1/capabilities", json=dict({"name": "Wiki"}, **bad), headers=wiki)
    assert response.status_code == 422


def test_read_only_token_cannot_publish_or_send(env, conn, client, ledger):
    doc_id = invoice(conn, env)
    headers = {"Authorization": "Bearer " + auth.create_api_token(conn, "reader", read_only=True)}
    assert client.put("/api/v1/capabilities", json=LEDGER, headers=headers).status_code == 403
    assert client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=headers).status_code == 403
    assert client.get("/api/v1/servers", headers=headers).status_code == 200


def test_revoking_the_token_removes_the_server_and_its_deliveries(env, conn, client, ledger, wiki, no_claude):
    doc_id = invoice(conn, env)
    client.put("/api/v1/capabilities", json=dict(LEDGER, fields=[{"name": "vendor", "source": "correspondent"}]),
               headers=ledger)
    assert client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki).status_code == 202
    auth.revoke_api_token(conn, "ledger")
    assert servers.servers(conn) == [] and conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0


# ---- suggestions ------------------------------------------------------------------

def test_suggestions_match_what_a_server_accepts(env, conn, client, ledger, wiki):
    doc_id = invoice(conn, env)
    other = tagged(conn, env, "Boiler report", "Annual boiler inspection passed", ["housing"])
    found = client.get(f"/api/v1/documents/{doc_id}/suggested-servers", headers=wiki).json()["suggestions"]
    assert [item["server"] for item in found] == ["ledger"]
    reasons = " ".join(found[0]["reasons"])
    assert "its type is invoice" in reasons and "tagged utilities" in reasons and "amount due" in reasons
    assert client.get(f"/api/v1/documents/{other}/suggested-servers", headers=wiki).json()["suggestions"] == []

    # Once sent, it is no longer suggested.
    client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki)
    assert client.get(f"/api/v1/documents/{doc_id}/suggested-servers", headers=wiki).json()["suggestions"] == []


def test_keywords_match_whole_words_only(env, conn):
    manifest = servers.Manifest(name="Car", accepts={"keywords": ["car"]})
    doc = {"doc_type": "", "correspondent": ""}
    assert servers.match(manifest, doc, [], "Your car insurance")[0] == 1
    assert servers.match(manifest, doc, [], "Careful: scarce cards")[0] == 0


# ---- sending ----------------------------------------------------------------------

def test_send_extract_and_collect(env, conn, client, ledger, wiki, fake_claude):
    fake_claude.answer = fields_answer
    doc_id = invoice(conn, env)
    sent = client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki)
    assert sent.status_code == 202 and sent.json()["status"] == "preparing"
    assert client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"] == []

    run_jobs(conn)
    assert len(fake_claude.calls) == 1
    call = fake_claude.calls[0]
    schema = call["output_config"]["format"]["schema"]
    assert set(schema["properties"]) == {"total", "due_date", "category"}, "catalogue fields are not asked for"
    assert "Amount due: 87.40" in call["messages"][0]["content"] and "The total to pay" in call["messages"][0]["content"]
    assert conn.execute("SELECT purpose FROM api_calls").fetchone()[0] == "fields"

    ready = client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"]
    assert len(ready) == 1
    item = ready[0]
    assert item["data"] == {"vendor": "Riverside Water Company", "issued": "2024-03-14",
                            "total": {"value": 87.4, "currency": "EUR"}, "due_date": "2024-04-14",
                            "category": "utilities"}
    assert item["notes"] == [] and item["requested_by"] == "api:wiki"
    assert item["document"]["id"] == doc_id and "Amount due" in item["document"]["pages"][0]["text"]

    # Another server cannot see or collect it.
    assert client.get(f"/api/v1/deliveries/{item['id']}", headers=wiki).status_code == 404
    assert client.post(f"/api/v1/deliveries/{item['id']}/collected", headers=wiki).status_code == 404

    done = client.post(f"/api/v1/deliveries/{item['id']}/collected", json={"note": "Booked as bill 12"}, headers=ledger)
    assert done.status_code == 200 and done.json()["status"] == "collected" and done.json()["reply"] == "Booked as bill 12"
    assert client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"] == []
    assert len(client.get("/api/v1/deliveries", params={"status": "all"}, headers=ledger).json()["deliveries"]) == 1

    page = client.get(f"/documents/{doc_id}")
    assert "collected" in page.text and "Booked as bill 12" in page.text


def test_local_only_documents_are_never_read_by_claude(env, conn, client, ledger, wiki, no_claude):
    doc_id = invoice(conn, env, local_only=True)
    client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki)
    run_jobs(conn)
    item = client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"][0]
    assert item["data"]["vendor"] == "Riverside Water Company" and item["data"]["total"] is None
    assert "local_only" in item["notes"][0] and item["document"]["local_only"] is True


def test_without_claude_the_document_still_goes(env, conn, client, ledger, wiki):
    doc_id = invoice(conn, env)   # no API key configured
    client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki)
    run_jobs(conn)
    item = client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"][0]
    assert item["data"]["issued"] == "2024-03-14" and item["data"]["due_date"] is None
    assert "Claude could not read them" in item["notes"][0]


def test_unreadable_or_invalid_values_become_null(env, conn, client, ledger, wiki, fake_claude):
    fake_claude.answer = lambda params: message(json.dumps(
        {"total": {"value": 87.4, "currency": "EUR"}, "due_date": "14 April", "category": None}))
    doc_id = invoice(conn, env)
    client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki)
    run_jobs(conn)
    item = client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"][0]
    assert item["data"]["due_date"] is None and any("not a date" in note for note in item["notes"])


def test_send_errors(env, conn, client, ledger, wiki):
    doc_id = invoice(conn, env)
    assert client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "nobody"}, headers=wiki).status_code == 404
    assert client.post("/api/v1/documents/999/send", json={"server": "ledger"}, headers=wiki).status_code == 404
    conn.execute("UPDATE documents SET status = 'processing' WHERE id = ?", (doc_id,))
    assert client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki).status_code == 409


def test_include_text_false_sends_only_the_catalogue_entry(env, conn, client, ledger, wiki, no_claude):
    client.put("/api/v1/capabilities", json={"name": "Ledger", "include_text": False}, headers=ledger)
    doc_id = invoice(conn, env)
    client.post(f"/api/v1/documents/{doc_id}/send", json={"server": "ledger"}, headers=wiki)
    run_jobs(conn)
    item = client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"][0]
    assert item["data"] == {} and "pages" not in item["document"] and item["document"]["id"] == doc_id


# ---- the document page --------------------------------------------------------------

def test_document_page_suggests_and_sends(env, conn, client, ledger, fake_claude):
    fake_claude.answer = fields_answer
    doc_id = invoice(conn, env)
    page = client.get(f"/documents/{doc_id}")
    assert "Ledger</strong> may want this" in page.text and "Send to Ledger" in page.text

    response = client.post(f"/documents/{doc_id}/send", data={"server": "ledger"}, follow_redirects=False)
    assert response.status_code == 303
    run_jobs(conn)
    item = client.get("/api/v1/deliveries", headers=ledger).json()["deliveries"][0]
    assert item["requested_by"] == "local" and item["data"]["category"] == "utilities"
    page = client.get(f"/documents/{doc_id}")
    assert "waiting to be collected" in page.text and "may want this" not in page.text


def test_settings_lists_servers(env, conn, client, ledger):
    assert "Server: Ledger, 5 details per document" in client.get("/settings/connections").text
