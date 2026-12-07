CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    original_name TEXT NOT NULL,
    original_path TEXT NOT NULL,          -- relative to the data directory
    archive_path TEXT,                    -- relative to the data directory
    media_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    source TEXT NOT NULL,                 -- consume | upload
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | processing | done | error
    error TEXT,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    document_date TEXT,
    correspondent TEXT NOT NULL DEFAULT '',
    doc_type TEXT NOT NULL DEFAULT '',
    local_only INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    text_source TEXT,                     -- text_layer | ocr | mixed
    mean_confidence REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    processed_at TEXT
);
CREATE INDEX documents_status ON documents(status);
CREATE INDEX documents_created ON documents(created_at);

-- raw_text is what the PDF text layer or Tesseract produced and is only ever
-- replaced by an explicit reprocess. Corrections go in corrected_text.
CREATE TABLE pages (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL,
    raw_text TEXT NOT NULL DEFAULT '',
    corrected_text TEXT,
    confidence REAL,                      -- mean word confidence 0-100; NULL for a text layer
    source TEXT NOT NULL,                 -- text_layer | tesseract
    UNIQUE(document_id, page_no)
);

CREATE TABLE tags (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE document_tags (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (document_id, tag_id)
);

CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | running | done | failed
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX jobs_queue ON jobs(status, run_after);

-- What the consume folder looked like at the last poll. A file is picked up
-- only when its size and mtime are the same on two polls in a row.
CREATE TABLE consume_seen (
    path TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    seen_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting',   -- waiting | ignored | error
    note TEXT
);

CREATE VIRTUAL TABLE documents_fts USING fts5(
    title, summary, corrected_text, raw_text, tags,
    tokenize = "unicode61 remove_diacritics 2"
);
