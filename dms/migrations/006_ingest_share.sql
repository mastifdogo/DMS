-- The ingest share (Settings → Ingest share): files seen on it, so one is
-- taken only once its size and time stop changing, and a failing one is
-- tried a few times and then moved to failed/ on the share.
CREATE TABLE share_seen (
    path TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    mtime REAL NOT NULL,
    seen_at REAL NOT NULL,
    state TEXT NOT NULL,
    note TEXT,
    attempts INTEGER NOT NULL DEFAULT 0
);
