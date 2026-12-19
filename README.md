# DMS

A self-hosted document archive that turns scans (PDFs, photos, images) into
searchable, catalogued documents, and serves them to a separate wiki through
an API. Tesseract does the OCR locally; the
Claude API (optional) cleans up text, reads hard pages, fills in metadata and
answers questions. It ships as a Proxmox LXC template.

It is served over HTTPS only, through Caddy with a certificate authority
that each container creates for itself at first boot; you install its root
certificate once on each device ([docs/https.md](docs/https.md)).

- Install on Proxmox: [docs/install-proxmox.md](docs/install-proxmox.md)
- Trusting the certificate, names, rebuilds: [docs/https.md](docs/https.md)
- Backups to the NAS: the Proxmox host passes a folder in at `/backup`
  (`sh pve-template.sh backup <ctid> /mnt/pve/nas/dms`), step by step:
  [docs/backup-folder.md](docs/backup-folder.md)
- Updates (DMS installs new releases from GitHub itself), backups to an NFS
  export (the older way), the Samba share desktops browse (a folder per tag and subtag) and
  drop new documents into, the sidecar file
  kept next to each document on the NAS, restore:
  [docs/operations.md](docs/operations.md)
- The API, for the wiki and other programs: [docs/api.md](docs/api.md)

**What has been tested and what has not.** The template is built and checked
on every push (`.github/workflows/ci.yml`): unit tests, the image's contents,
and first boot in a chroot of the image with Caddy running as its own user
and the API called over HTTPS. It has **not** been booted on a real Proxmox
host by the author, nor run against real NFS or the live Claude API. The
first-boot checklist is in [docs/install-proxmox.md](docs/install-proxmox.md),
steps 7 to 10.

Build the template yourself (as root, on Debian or Ubuntu with `mmdebstrap`,
`zstd` and `debian-archive-keyring`):

```sh
make template VERSION=v0.2.0       # dist/debian-13-dms_v0.2.0_amd64.tar.zst
make check VERSION=v0.2.0          # static checks on the image
make test-template VERSION=v0.2.0  # first boot in a chroot of the image
```

Releasing: push to `main`, wait for CI, then run the Release workflow with
the tag (Actions → Release → Run workflow, or
`gh api -X POST repos/mastifdogo/DMS/actions/workflows/release.yml/dispatches -f ref=main -f 'inputs[tag]=v0.2.1'`).
Where neither is possible, pushing a branch named `release/v0.2.1` at `main`'s
commit starts it too (`release-template/v0.2.1` also rebuilds the template).
It publishes the app tarball, which running containers install from their
Updates page. The template is rebuilt only when the middle number goes up or
when asked, into the fixed
[`lxc-template`](https://github.com/mastifdogo/DMS/releases/tag/lxc-template)
release, so its download link never changes.

The pages use the shared look of the proxmox-lxc-template skill
(`dms/web/static/app.css`, `shell.js`, `theme.js`); DMS's own pieces
are in `dms.css` and use only that stylesheet's colour variables.

The wiki itself is a separate program in a container of its own. It reads and
changes documents, asks questions and requests summary pages through the API:
see [docs/api.md](docs/api.md).

For building such a program with Claude, the repository carries a skill:
`skills/dms-api/` (instructions, the API reference and a small Python
client with no dependencies).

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
export DMS_ENV_FILE=dev/dev.env
.venv/bin/dms create-admin --no-force-change    # prints the login
.venv/bin/dms worker &                          # polls dev/data/consume
.venv/bin/dms web                               # http://127.0.0.1:8080
```

Copy a PDF or a photo into `dev/data/consume/` (or use Upload). It is picked
up once its size and modification time are the same on two polls in a row.
`dms doctor` checks the installation.

## How it is laid out

| Where | What |
|---|---|
| `/data/consume` | Drop files here (or into the Samba share's Import folder, which is this folder). A subfolder named `local_only` tags what is in it; those documents are never sent to the Claude API. Duplicates are moved to `consume/.duplicates`. |
| `/data/originals/YYYY/MM` | Every file exactly as it arrived. |
| `/data/archive/YYYY/MM` | A searchable PDF/A of each document. |
| `/var/lib/dms/dms.db` | The SQLite database, on the container's own disk, never on the NAS. |

`/data` is the NAS. If it is missing, not writable or not responding, the web
interface and the worker keep running, say "NAS unavailable", and try again;
nothing is written to the container's disk in its place.

## Claude

Without `ANTHROPIC_API_KEY` everything above works with Tesseract alone, and
documents wait; once a key is set they are picked up on their own.

- **Hard pages.** A page whose mean OCR word confidence is below
  `DMS_CONFIDENCE_THRESHOLD` (70), or that looks handwritten, is sent as an
  image to the strong model. Its transcription is stored beside the raw OCR,
  never over it, with `[?]` wherever a character could not be read.
- **Catalogue entry.** One call per document on the fast model returns JSON
  (title, summary, date, correspondent, type, tags, entities, suggested wiki
  links), checked with Pydantic. A bad answer is asked for once more, then the
  document goes to the review queue. Details you typed in yourself are kept.
- **`local_only`.** A document with this tag (or from a `local_only` folder)
  is never sent to the API, by any route.
- **Spend cap.** Every call is recorded with its model, prompt version and
  token counts. When the month's total reaches `DMS_MONTHLY_SPEND_CAP_USD`,
  calls stop and every page says so; waiting documents resume next month or
  when the cap is raised.
- **Backlogs.** `dms import --batch /data/consume/backlog` ingests a
  folder and sends Claude's part through the Message Batches API at half
  price; results arrive within a day.
- **Prompts** are files in `prompts/`, named `<name>.v<N>.md`. To change one,
  add the next version; the number is recorded with each call.

## Ask, summaries and the API

- **Ask.** A question is matched against the documents with the full-text
  index (no embeddings). Because that matches exact words, the fast model
  first suggests synonyms and French/English equivalents to search for; only
  the question is sent for that. Whole documents and single pages are both
  searched, and the best eight documents go to the strong model, long ones
  cut to their matching pages and the pages either side. Claude answers from
  those alone and cites them (`[[doc:12]]`). When they do not hold the answer
  and there was more to read, it is asked once more with a wider selection,
  and only then says "not found". When nothing matches, nothing is sent.
  Questions and answers are kept in a history; reloading an answer does not
  ask again.
- **Summaries.** Through the API, Claude writes a Markdown summary page for
  one tag or one correspondent, citing each document. DMS does not keep
  it: the wiki saves it as a draft. Every document's own summary and details
  are included; full text as far as it fits.
- **`local_only`** documents are left out of questions and summaries, and
  the answer says how many were held back. Both stop at the spend cap and
  need an API key; without one, Ask still lists the matching documents.
- **API.** `/api/v1`, JSON, with a secret token per program:
  `dms api-token create wiki`. Full reference in
  [docs/api.md](docs/api.md).
- **Connected servers.** A program with a token (Ledger, say) publishes what
  it does, which documents it wants and which details it needs from each.
  A document's page suggests the servers it matches (no API call), and
  **Send** queues it for the server with those details filled in: copied from
  the catalogue, or read by Claude (never for `local_only` documents). The
  server collects it through the API.

## Tests

```bash
.venv/bin/pip install --require-hashes -r requirements-dev.lock
.venv/bin/python -m pytest
```

```bash
make test-update
```

The second one runs the updater (`deploy/dms-update.sh`) against a
pretend GitHub on localhost: install, up to date, rollback, bad checksum.

Tests marked `ocr` run the real Tesseract and OCRmyPDF and are skipped when
those are not installed. `tests/make_fixtures.py` regenerates the sample
documents in `tests/fixtures`.
