-- Photos sent to Immich (dms/immich.py). One row per document: queued until
-- the worker has uploaded it, then sent (or duplicate: Immich had it already),
-- or failed with the reason. The connection itself (address, whether new
-- photos go) is in kv; the API key is in a file beside the database.
CREATE TABLE immich_sends (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | sent | duplicate | failed
    asset_id TEXT,                           -- Immich's id for it
    error TEXT,
    requested_by TEXT NOT NULL DEFAULT '',   -- new upload | send existing
    updated_at TEXT NOT NULL
);
CREATE INDEX immich_sends_status ON immich_sends(status);
