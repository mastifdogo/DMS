-- Connected servers (API clients such as the wiki or Ledger) publish what they
-- do and which details they want with a document (dms/servers.py). One
-- manifest per token: revoking the token removes it.
CREATE TABLE server_capabilities (
    token_id INTEGER PRIMARY KEY REFERENCES api_tokens(id) ON DELETE CASCADE,
    manifest TEXT NOT NULL,               -- JSON, as validated by servers.Manifest
    updated_at TEXT NOT NULL
);

-- A document sent to a server, with the details DMS pulled out of it for that
-- server. The server collects ready ones through GET /api/v1/deliveries.
CREATE TABLE deliveries (
    id INTEGER PRIMARY KEY,
    token_id INTEGER NOT NULL REFERENCES api_tokens(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'preparing',   -- preparing | ready | collected | failed
    manifest TEXT NOT NULL,               -- the manifest as it was when the document was sent
    data TEXT,                            -- JSON: field name -> value
    notes TEXT NOT NULL DEFAULT '[]',     -- JSON list of strings: what could not be filled in, and why
    error TEXT,
    requested_by TEXT NOT NULL,           -- the login, or api:<token name>
    reply TEXT,                           -- what the server said when it collected the delivery
    created_at TEXT NOT NULL,
    ready_at TEXT,
    collected_at TEXT
);
CREATE INDEX deliveries_server ON deliveries(token_id, status);
CREATE INDEX deliveries_document ON deliveries(document_id);
