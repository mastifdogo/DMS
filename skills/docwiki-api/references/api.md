# DocWiki API

DocWiki keeps the documents; the wiki is a separate program (in a container of
its own) that reads and changes them through this API. Anything else on your
network can use it the same way.

- Base address: `http://<docwiki-address>:8080/api/v1`
- Every request needs a token: `Authorization: Bearer <token>`
- Bodies and answers are JSON, except file uploads (multipart) and file
  downloads.
- A machine-readable description (OpenAPI) is at `/api/v1/openapi.json`, also
  behind the token.
- An error is `{"detail": "what went wrong"}` with a 4xx or 5xx status.

The API is served over plain HTTP. Keep it on your LAN or Tailscale; do not
put port 8080 on the internet.

## Tokens

Create, list and revoke tokens on the DocWiki machine:

```bash
docwiki api-token create wiki
```

```bash
docwiki api-token create dashboard --read-only
```

```bash
docwiki api-token list
```

```bash
docwiki api-token revoke wiki
```

`create` prints the token once; DocWiki keeps only a hash, so it cannot be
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
| `tag`, `doc_type`, `correspondent` | Exact filters |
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
means DocWiki never sends the document to the Claude API. The API still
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
list that replaces all tags). Adding the tag `local_only` stops the document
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

DocWiki finds the pages most likely to hold the answer and has Claude answer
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
documents that carry it and DocWiki returns it; nothing is stored here. Save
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
{"version": "0.1.0", "nas": {"ok": true, "reason": ""},
 "claude": {"state": "ok", "spent_usd": 0.42, "cap_usd": 10.0},
 "documents": {"done": 128, "pending": 2}, "needs_review": 3}
```

`claude.state` is `ok`, `no_key` or `cap`.
