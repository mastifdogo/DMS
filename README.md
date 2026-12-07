# DocWiki

A self-hosted personal wiki that turns scanned documents (PDFs, photos,
images) into searchable, organised pages. Tesseract does the OCR locally; the
Claude API (optional) cleans up text, reads hard pages, fills in metadata and
answers questions. It ships as a Proxmox LXC template.

**Status: milestone 1 of 5.** Working now: ingest from a watched folder or by
upload, text extraction (PDF text layer, otherwise OCRmyPDF/Tesseract),
searchable PDF/A archive copies, full-text search, and the basic web
interface. Not yet built: everything that uses Claude, wiki pages, the Ask
page, the LXC template and the release workflow.

## Run it locally

Needs Python 3.11+ and, on Debian/Ubuntu:

```bash
sudo apt install tesseract-ocr tesseract-ocr-eng tesseract-ocr-fra ocrmypdf poppler-utils ghostscript unpaper pngquant
```

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
.venv/bin/pip install --no-deps -e .
mkdir -p dev/data && cp dev.env.example dev/dev.env
export DOCWIKI_ENV_FILE=dev/dev.env
.venv/bin/docwiki create-admin --no-force-change    # prints the login
.venv/bin/docwiki worker &                          # polls dev/data/consume
.venv/bin/docwiki web                               # http://127.0.0.1:8080
```

Copy a PDF or a photo into `dev/data/consume/` (or use Upload). It is picked
up once its size and modification time are the same on two polls in a row.
`docwiki doctor` checks the installation.

## How it is laid out

| Where | What |
|---|---|
| `/data/consume` | Drop files here. A subfolder named `local_only` tags what is in it; those documents are never sent to the Claude API. Duplicates are moved to `consume/.duplicates`. |
| `/data/originals/YYYY/MM` | Every file exactly as it arrived. |
| `/data/archive/YYYY/MM` | A searchable PDF/A of each document. |
| `/data/backups` | Nightly copies of the database. |
| `/var/lib/docwiki/docwiki.db` | The SQLite database, on the container's own disk, never on the NAS. |

`/data` is the NAS. If it is missing, not writable or not responding, the web
interface and the worker keep running, say "NAS unavailable", and try again;
nothing is written to the container's disk in its place.

## Tests

```bash
.venv/bin/pip install --require-hashes -r requirements-dev.lock
.venv/bin/python -m pytest
```

Tests marked `ocr` run the real Tesseract and OCRmyPDF and are skipped when
those are not installed. `tests/make_fixtures.py` regenerates the sample
documents in `tests/fixtures`.
