-- Pictures pushed to an Immich server on the local network (dms/immich.py).
-- One row per picture that was queued: what happened to it in Immich.
CREATE TABLE immich_uploads (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | sent | duplicate | skipped | failed
    asset_id TEXT,                           -- the asset's id in Immich
    error TEXT,
    queued_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE INDEX immich_uploads_status ON immich_uploads(status);
