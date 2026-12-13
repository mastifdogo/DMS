# DMS API

DMS keeps the documents; the wiki is a separate program (in a container of
its own) that reads and changes them through this API. Anything else on your
network can use it the same way.

- Base address: `https://<dms-name>/api/v1` (port 443), for example
  `https://dms.lan/api/v1`. Paths, bodies and tokens are the same as in API
  1.0; only the scheme and port changed.
- Every request needs a token: `Authorization: Bearer <token>`
- Bodies and answers are JSON, except file uploads (multipart) and file
  downloads.
- A machine-readable description (OpenAPI) is at `/api/v1/openapi.json`, also
  behind the token. Each release also carries it as the file `openapi.json`.
- An error is `{"detail": "what went wrong"}` with a 4xx or 5xx status.
- API version: 1.1 (`api_version` in `GET /status`).

## HTTPS and the certificate

DMS is served only over HTTPS. The old address `http://…:8080` no longer
answers: the app listens on the container itself only, behind Caddy.

The certificate is signed by a certificate authority that this DMS
container created for itself, so no client trusts it until told to. A client
needs two things:

1. **The root certificate.** It is public and is served without a token at
   `http://<dms-name>/ca.crt` (plain HTTP, so it can be fetched before
   anything is trusted) and at `https://<dms-name>/ca.crt`. It is a PEM
   file. Signed in to DMS, **Settings → Connect another server →
   Download root certificate** saves the same file as `dms-root.crt` and
   shows its fingerprint and the addresses the certificate covers.
2. **A check that it is the right one.** Compare its SHA-256 fingerprint
   with the one DMS prints on its own console (in the login message, and
   from `dms doctor`):

   ```bash
   openssl x509 -in ca.crt -noout -fingerprint -sha256
   ```

Then have the program trust that file **in addition to** its normal
certificate store: `curl --cacert ca.crt`, Python
`ssl.create_default_context().load_verify_locations("ca.crt")`, Node
`NODE_EXTRA_CA_CERTS=ca.crt`, or install it in the machine's trust store
(Debian/Ubuntu: copy to `/usr/local/share/ca-certificates/dms-root.crt`
and run `update-ca-certificates`). Never turn certificate checking off
instead.

Use a name the certificate covers: `GET /status` lists them in `tls.names`.
The owner adds one in DMS under **Settings → Connect another server**, or on
the DMS machine with `dms tls add-name <name>`.
Connecting by IP address works when that address is in the list.

A rebuilt DMS container has a new root: every client must fetch and
trust the new `ca.crt` (the fingerprint changes). The leaf certificate is
replaced every few hours by itself; clients that trust the root notice
nothing.

Port 80 answers only `GET /ca.crt`; every other request there is redirected
to HTTPS. Do not rely on the redirect for API calls: a client that follows it
has already sent its token in clear text.

## Tokens

Create and revoke tokens in DMS under **Settings → API tokens** (a new token
is shown once), or on the DMS machine:

```bash
dms api-token create wiki
```

```bash
dms api-token create dashboard --read-only
```

```bash
dms api-token list
```

```bash
dms api-token revoke wiki
```

`create` prints the token once; DMS keeps only a hash, so it cannot be
shown again. A read-only token can use every `GET` below but cannot change
documents, upload, ask or request summaries (the last two cost API money).
After 20 requests with a bad token in five minutes, an address is refused for
the rest of that time (429). The Status page lists tokens and when each was
last used.

A login session for the web pages does not open the API, and a token does not
open the web pages.

## Documents

### `GET /documents`

Search or list. All parameters are optional.

| Parameter | Meaning |
|---|---|
| `q` | Words to search for; every word must match, the last as a prefix |
| `tag`, `doc_type`, `correspondent` | Exact filters; `tag` also finds the documents of its subtags (`tag=finance` finds `finance/taxes`) |
| `date_from`, `date_to` | `YYYY-MM-DD`, on the document's date (or arrival date if it has none) |
| `updated_since` | ISO time; only documents changed since then, for keeping a copy in step |
| `limit` (1-200, default 50), `offset` | Paging; `has_more` says whether to ask again |

```json
{"documents": [{
   "id": 1, "title": "Water invoice, March 2024", "summary": "…",
   "document_date": "2024-03-14", "correspondent": "Riverside Water Company",
   "doc_type": "invoice", "tags": ["housing", "utilities"], "local_only": false,
   "status": "done", "needs_review": false, "page_count": 1,
   "created_at": "…", "updated_at": "…",
   "links": {"self": "/api/v1/documents/1", "original": "/api/v1/documents/1/original",
             "archive": "/api/v1/documents/1/archive", "web": "/documents/1"},
   "snippet": "…water charge is 87.40 euros…",
   "snippet_html": "…<mark>water</mark> charge is 87.40 euros…"}],
 "limit": 50, "offset": 0, "has_more": false}
```

`snippet` and `snippet_html` are present only when `q` was given.
`snippet_html` is already escaped, apart from the `<mark>` tags.

`status` is `pending`, `processing`, `done` or `error`. `local_only: true`
means DMS never sends the document to the Claude API. The API still
returns it to you; a program that passes text on to an AI service should
honour the flag as well.

### `GET /documents/{id}`

Everything in the list entry, plus `original_name`, `media_type`,
`size_bytes`, `sha256`, `source`, `error`, `processed_at`, `text_source`,
`mean_confidence`, `claude_status`, `summarised_at`, `edited_by_hand`,
`entities` (`[{"type": "amount", "value": "87.40 euros"}]`),
`suggested_wiki_links` (page names Claude proposed for this document),
`review_reasons`, and `pages`:

```json
{"page_no": 1, "text": "…", "raw_text": "…", "corrected": false,
 "confidence": 93.1, "source": "tesseract", "handwritten": false,
 "image": "/api/v1/documents/1/pages/1/image"}
```

`text` is the best text there is: Claude's reading of the scan when it made
one (`corrected: true`), otherwise the OCR. `raw_text` is always the OCR.
`[?]` in a text marks a character that could not be read.

### Files

- `GET /documents/{id}/original`: the file as it arrived.
- `GET /documents/{id}/archive`: the searchable PDF (404 until processed).
- `GET /documents/{id}/pages/{n}/image`: one page as a JPEG.

All three answer 503 while the NAS is unavailable.

### `PATCH /documents/{id}`

Send only the fields to change: `title`, `summary`, `document_date`
(`YYYY-MM-DD`, or `null` to clear), `correspondent`, `doc_type`, `tags` (a
list that replaces all tags; a subtag is written as a path from the general
to the specific, `finance/taxes/2025`, and folders on the Samba share follow it). Adding the tag `local_only` stops the document
from being sent to Claude from then on. Returns the full document. A document
changed this way counts as edited by hand: Claude will not overwrite those
fields later.

### `POST /documents`

Upload one file as multipart field `file` (PDF, JPEG, PNG, TIFF, HEIC), with
optional field `local_only=true`.

- `201` with `{"duplicate": false, "document": {…}}`: accepted; OCR and the
  rest happen in the background, so poll `GET /documents/{id}` until `status`
  is `done`.
- `200` with `{"duplicate": true, "document": {…}}`: the same file is already
  in the archive; that document is returned.
- `415` unsupported type, `413` too large, `503` NAS unavailable (nothing is
  kept).

### `GET /tags`, `GET /correspondents`

`{"tags": [{"name": "housing", "documents": 12}]}` and the same shape under
`correspondents`.

## Asking

### `POST /ask`

```json
{"question": "How much was the water invoice in March?"}
```

DMS finds the pages most likely to hold the answer and has Claude answer
from those alone. This can take up to a minute and costs API money.

```json
{"id": 7, "question": "…", "status": "answered",
 "answer": "The charge is **87.40 euros** [[doc:1]].",
 "note": "", "cited": [{…document…}], "retrieved": [{…}, {…}],
 "withheld_local_only": 0}
```

`answer` is Markdown; `[[doc:1]]` cites document 1 (`[[doc:1|some words]]`
may also appear). Every cited id is in `cited`; citations of documents Claude
was not given are removed before you see the answer.

| `status` | Meaning |
|---|---|
| `answered` | An answer with citations. If `note` says it names no source, treat it as unverified. |
| `not_found` | The documents read do not hold the answer. `answer` may say what they do hold. |
| `no_match` | No document matched the question; nothing was sent to Claude. |
| `documents_only` | Claude is unavailable (no API key, or the spend cap is reached). `retrieved` lists the matching documents. |
| `refused` | Claude declined the question. |
| `error` | The call failed; `note` says why. |

`withheld_local_only` counts matching documents that were not sent because
they are `local_only`. Questions are kept in the Ask page's history
(`/ask/{id}` in the web interface).

## Summaries

### `POST /summaries`

```json
{"kind": "tag", "value": "housing"}
```

`kind` is `tag` or `correspondent`. Claude writes a summary page from the
documents that carry it and DMS returns it; nothing is stored here. Save
it in the wiki as a draft for a person to check. This can take a minute or
two and costs API money on every call.

```json
{"kind": "tag", "value": "housing",
 "markdown": "Papers about the home…\n\n## Water\n\n… [[doc:1]]\n",
 "note": "Written from 2 documents.",
 "documents": [{…}, {…}], "withheld_local_only": 0,
 "model": "claude-sonnet-5-5", "prompt": "summary.v1"}
```

`[[doc:N]]` in the Markdown cites document N, as in answers. `note` says what
was left out (for example `local_only` documents). Errors: `404` no usable
documents with that tag or correspondent, `422` Claude declined, `503` no API
key, spend cap reached, or the Claude API could not be reached.

## Status

### `GET /status`

```json
{"version": "0.2.0", "api_version": "1.1.0",
 "nas": {"ok": true, "reason": ""},
 "claude": {"state": "ok", "spent_usd": 0.42, "cap_usd": 10.0},
 "documents": {"done": 128, "pending": 2}, "needs_review": 3,
 "tls": {"root_sha256": "3B:9F:…:A1", "names": ["dms", "dms.lan", "192.168.1.50"],
         "leaf_expires": "2026-12-08T13:20:11Z"}}
```

`claude.state` is `ok`, `no_key` or `cap`.

`tls.root_sha256` is the fingerprint of the root certificate served at
`/ca.crt`, in the form `openssl x509 -fingerprint -sha256` prints. A client
can compare it with the root it trusts to notice that DMS was rebuilt.
`tls.names` are the names and addresses the certificate covers.
`tls.leaf_expires` is when the certificate in use ends (UTC); it is renewed
long before that, and `null` means DMS could not see its own
certificate.
