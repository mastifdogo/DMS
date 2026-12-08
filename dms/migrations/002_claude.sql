-- Every call to the Claude API: what it was for, which model and prompt
-- version, and what it used. The monthly spend cap is the sum of cost_usd.
CREATE TABLE api_calls (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    purpose TEXT NOT NULL,                -- enrich | transcribe | ask | wiki_draft
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    page_no INTEGER,
    model TEXT NOT NULL,
    prompt_name TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    is_batch INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL,                 -- ok | pending | refusal | truncated | invalid | error
    error TEXT,
    request_id TEXT,
    custom_id TEXT                        -- for a request inside a batch
);
CREATE INDEX api_calls_created ON api_calls(created_at);
CREATE INDEX api_calls_custom ON api_calls(custom_id);

CREATE TABLE batches (
    id TEXT PRIMARY KEY,                  -- the Message Batches API id
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,                 -- in_progress | ended
    request_count INTEGER NOT NULL,
    ended_at TEXT
);

-- enrich_status: NULL (not attempted) | queued | done | review | local_only |
--   waiting_key | paused_cap | error | batch_wait | batch_transcribe | batch_enrich
ALTER TABLE documents ADD COLUMN enrich_status TEXT;
ALTER TABLE documents ADD COLUMN enriched_at TEXT;
ALTER TABLE documents ADD COLUMN enrich_note TEXT;
ALTER TABLE documents ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0;
ALTER TABLE documents ADD COLUMN review_reason TEXT;
ALTER TABLE documents ADD COLUMN entities TEXT NOT NULL DEFAULT '[]';
ALTER TABLE documents ADD COLUMN suggested_links TEXT NOT NULL DEFAULT '[]';
ALTER TABLE documents ADD COLUMN meta_edited INTEGER NOT NULL DEFAULT 0;
ALTER TABLE documents ADD COLUMN batch_mode INTEGER NOT NULL DEFAULT 0;
CREATE INDEX documents_review ON documents(needs_review);
CREATE INDEX documents_enrich ON documents(enrich_status);

ALTER TABLE pages ADD COLUMN word_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE pages ADD COLUMN handwritten INTEGER NOT NULL DEFAULT 0;
ALTER TABLE pages ADD COLUMN escalated INTEGER NOT NULL DEFAULT 0;   -- sent to Claude vision (whatever came back)
ALTER TABLE pages ADD COLUMN corrected_model TEXT;
ALTER TABLE pages ADD COLUMN corrected_prompt TEXT;
