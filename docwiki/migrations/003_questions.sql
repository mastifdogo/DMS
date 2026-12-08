-- Questions asked on the Ask page (or through the API), and API tokens.

CREATE TABLE questions (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    question TEXT NOT NULL,
    -- answered | not_found | no_match | documents_only | refused | error
    status TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    retrieved TEXT NOT NULL DEFAULT '[]', -- JSON list of document ids sent to Claude
    cited TEXT NOT NULL DEFAULT '[]',     -- JSON list of document ids the answer cites
    withheld INTEGER NOT NULL DEFAULT 0,  -- matching local_only documents that were not sent
    model TEXT,
    note TEXT
);

-- Tokens for other programs (the wiki) to use the API. Only a hash is kept:
-- the token itself is shown once, when it is created.
CREATE TABLE api_tokens (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL UNIQUE,
    read_only INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
