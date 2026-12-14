---
name: dms-api
description: Build or fix a program that talks to DMS, the self-hosted document archive (mastifdogo/DMS) that OCRs scans and serves them over a JSON API at /api/v1. Use whenever another server, container, script or app needs to search, read, upload or edit DMS documents, show scans or page images, ask DMS questions answered by Claude, fetch Claude-written summary pages, or receive documents DMS sends it (publish capabilities, collect deliveries with extracted details). Typical cases are the separate wiki, a dashboard, a bot, a sync or backup job, a scanner upload script. Also use when debugging such a client (401, 403, 429, 503, certificate not trusted, missing citations, local_only handling) or when the task mentions a DMS token (dwk_...), [[doc:123]] citations, or "the document archive API".
---

# Using the DMS API

DMS keeps one person's scanned documents: it OCRs them, has Claude fill in
titles, dates and summaries, and answers questions about them. It has no wiki
of its own. Other programs, each usually in its own container on the same
Proxmox host, get at the documents through its JSON API. This skill is for
writing those programs.

Read `references/api.md` before writing any call: it lists every endpoint
with its parameters, answers and status codes. If you can reach a running
DMS, `GET /api/v1/openapi.json` (with a token) is the live description and
wins over the reference if they differ.

## What you need from the user

- **The address** of DMS, always `https://` and a name its certificate
  covers, for example `https://dms.lan` or its Tailscale name. The API is
  under `/api/v1`. An address of the form `http://…:8080` is from before
  API 1.1 and no longer answers: change it.
- **DMS's root certificate.** DMS signs its own certificate with a
  certificate authority it created, so your program must be given the root
  once. It is public: `http://<dms-name>/ca.crt`. Have the user confirm
  its fingerprint against DMS's console (see "HTTPS" below), then keep
  the file with the program's config and point `DMS_CA` at it.
- **A token.** The user creates one per program in DMS under **Settings →
  API tokens**, or on the DMS machine, and it is shown once:

  ```bash
  dms api-token create wiki
  ```

  Add `--read-only` for a program that only displays things. Ask the user to
  put the token in the program's own config; do not ask them to paste it into
  the chat, and never write it into code, a repository, an image or a log.

Read the address and token from the environment (`DMS_URL`,
`DMS_TOKEN`, and `DMS_CA` for the root's path) or a config file that
only the service user can read (mode 0600 or 0640). The root certificate is
not a secret and can be world-readable. If the program
ships as a container template, leave the token out of the image and have it
set on first boot or by hand, the same as any other secret.

## Start from the bundled client

`scripts/dms_client.py` is a small Python client with no dependencies
beyond the standard library. For a Python program, copy it in and use it
rather than writing HTTP calls again; for another language, read it as the
worked example of authentication, error handling, uploads and paging.

```python
from dms_client import DMS, DMSError

dw = DMS()                       # DMS_URL, DMS_TOKEN and DMS_CA from the environment
for doc in dw.documents(q="water invoice", tag="housing"):
    print(doc["id"], doc["title"], doc["document_date"])

doc = dw.document(12)                # full details and text, page by page
text = "\n\n".join(page["text"] for page in doc["pages"])

result = dw.ask("How much was the water invoice in March?")
if result["status"] == "answered":
    print(result["answer"])          # Markdown with [[doc:12]] citations
```

It also runs from a shell, which is the quickest way to check an address,
certificate and token: `python dms_client.py status`.

## Things that are easy to get wrong

**Send the token on every request, as `Authorization: Bearer <token>`.** A
web login does not open the API. Twenty requests with a bad token within five
minutes get the calling address refused (429) for the rest of that time, so a
client must stop on 401 and report it, not retry in a loop.

**`local_only` is a promise you inherit.** A document with
`"local_only": true` is one the owner has said must never go to an AI
service. DMS keeps it away from Claude itself, but the API still returns
it to you, text included, so that it can be shown and searched. If your
program sends document text anywhere outside the owner's machines (an LLM, a
translation or embedding service, a hosted search index, an error tracker),
skip these documents and say so in the interface. This is the one rule in
this skill with no exceptions, because the owner cannot see a violation
happen.

**Uploads are processed in the background.** `POST /documents` answers at
once with `status: "pending"`; OCR can take a minute or more per document.
Poll `GET /documents/{id}` every few seconds until `status` is `done` or
`error` (the client's `wait_until_processed` does this). `200` with
`duplicate: true` is a success: the file was already there, and you get the
existing document.

**The NAS can be away.** Documents' files live on a network share. While it
is unavailable, search and text still work, but uploads and file downloads
answer 503, and `GET /status` reports `nas.ok: false`. Treat 503 as "try
again later": queue the work or tell the user, and never fall back to
keeping your own copy somewhere else as if it had been archived.

**Asking and summarising cost the owner money and take time.** `POST /ask`
and `POST /summaries` each call the Claude API (up to a minute or two), under
a monthly spend cap. So: call them when a person asks, not on a timer or for
every page view; set an HTTP timeout of at least 180 seconds; save what comes
back instead of asking again; and handle the cap being reached (`ask` returns
`status: "documents_only"`, `summaries` returns 503). Reading and searching
are free and fast.

**Check `status` on an answer before showing it.** `not_found` and
`no_match` are proper answers ("it is not in your documents"), not errors,
and should be shown as such. Never replace them with a guess from another
source. If `note` is not empty, show it: it carries warnings such as "this
answer names no source".

**Citations are `[[doc:123]]` in Markdown.** Answers and summaries cite
documents this way (sometimes `[[doc:123|words to show]]`). Turn each into a
link to the document, in your own interface or to DMS's page for it
(`links.web`, relative to DMS's address). The answer's `cited` or
`documents` list gives the title for each id. Render the Markdown with raw
HTML switched off: the text is written by a model that has read scanned
documents, so treat it as untrusted. `[?]` inside text marks a character
that could not be read; keep it visible and never "repair" it, above all in
amounts, dates and reference numbers.

**A summary is a draft.** `POST /summaries` returns Markdown and stores
nothing. Save it in your program marked as written by Claude and unchecked,
until a person accepts it, and keep `note`, `model` and `prompt` with it so
it is clear later where it came from.

**Edits made through the API count as the owner's.** After a `PATCH`,
DMS will not let Claude overwrite those fields again. Send only the
fields the person changed. `tags` replaces the whole list, so read the
current tags first and send the full new list; dropping `local_only` from it
by accident would make the document sendable to Claude.

**Keeping a copy in step.** To mirror documents (for a search index or page
links), page through `GET /documents` once, then poll with
`updated_since=<time of the last poll>` every few minutes. Use `id` as the
key: titles change, ids do not. Nothing is ever deleted through the API.

**Receiving documents: publish capabilities, then collect.** A program that
wants documents sent to it (Ledger, say) publishes a manifest with
`PUT /capabilities`: what it does, which documents it `accepts` (types,
tags, correspondents, keywords) and the `fields` it wants with each. Prefer
a `source` (copied from DMS's catalogue, free) over a field Claude must
read (one paid call per document sent), and describe each read field as you
would to a person. DMS suggests matching documents to the owner and sends
them only when asked. Poll `GET /deliveries` every few minutes, take each
`ready` one in, then `POST /deliveries/{id}/collected`. A `null` in `data`
means DMS could not fill it in (`notes` says why): ask a person, never guess.
Values were read from a scan, so show them before acting on them where money
or deadlines are involved. Publishing, sending and collecting need a full
token, not a read-only one.

**HTTPS, with a root you have to be given.** DMS answers only over
HTTPS, with a certificate from its own certificate authority. Three rules:

- *Trust the root, never skip the check.* Load DMS's `ca.crt` in
  addition to the system's certificates (the client does this from
  `DMS_CA`; in other languages: `curl --cacert`, Node's
  `NODE_EXTRA_CA_CERTS`, Go's `x509.SystemCertPool()` plus
  `AppendCertsFromPEM`). Do not write `verify=False`, `-k`,
  `rejectUnauthorized: false` or `InsecureSkipVerify`, not even "for now" or
  behind a setting: the token and the documents would go to whoever answers.
- *Fetch the root over HTTP, but check it out of band.* `/ca.crt` on port 80
  is the only thing DMS serves without TLS. A file fetched that way
  proves nothing by itself, so show its SHA-256 fingerprint
  (`openssl x509 -in ca.crt -noout -fingerprint -sha256`) and have the user
  compare it with the one on DMS's console (`dms doctor`, or the
  login message) before the program starts trusting it. If your program has
  a setup step, make this comparison part of it.
- *Report a certificate failure as what it is.* It is not "unreachable" and
  not a bad token. The client raises `DMSError` with
  `certificate_problem` true and the message "certificate not trusted:
  install DMS's root from /ca.crt and check its fingerprint". Causes, in
  the order to check them: `DMS_CA` not set or pointing at an old file;
  DMS was rebuilt and has a new root (`tls.root_sha256` in `/status`
  changed; fetch and confirm the new one); the address is a name or IP the
  certificate does not cover (the owner adds it under Settings, or runs `dms tls add-name <name>`
  on the DMS machine); the program's clock is badly wrong.

Send API calls to `https://` directly. Port 80 redirects, but a client that
relies on the redirect has already sent its token unencrypted.

If your program is reachable from the internet, it must not forward requests
to DMS without its own login in front, and the browser must never see
the token: fetch files and page images on your server and pass them on, do
not hand out DMS URLs that need the token. A person's browser opening
DMS's own pages (`links.web`) needs the root installed on that device
too.

## Checking your work

Before calling a client finished, run it against a real DMS if one is
reachable and confirm: `status` succeeds over https with the root loaded and
fails with the certificate error without it; a wrong token gives one clear
error and no retry storm; a search returns documents; a document's pages
have text; and, if the program writes, a test upload reaches `done` and a
`PATCH` shows up on re-reading. If no instance is reachable, say plainly
that the client is untested against a live server.
