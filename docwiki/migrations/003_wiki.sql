-- Wiki pages (Markdown), their links, and the questions asked on the Ask page.

CREATE TABLE wiki_pages (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL UNIQUE COLLATE NOCASE,
    body TEXT NOT NULL DEFAULT '',
    is_draft INTEGER NOT NULL DEFAULT 0,  -- 1: written by Claude, not yet accepted by the owner
    drafted_by TEXT,                      -- model that wrote the first version, if Claude did
    draft_source TEXT,                    -- e.g. "tag: housing"
    draft_note TEXT,                      -- what was left out or removed, shown on the draft
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- One row per link in a page's body, rebuilt whenever the page is saved.
-- [[doc:12]] sets document_id; [[Some page]] sets target_title.
CREATE TABLE wiki_links (
    page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
    document_id INTEGER,
    target_title TEXT COLLATE NOCASE
);
CREATE INDEX wiki_links_page ON wiki_links(page_id);
CREATE INDEX wiki_links_document ON wiki_links(document_id);
CREATE INDEX wiki_links_title ON wiki_links(target_title);

CREATE VIRTUAL TABLE wiki_fts USING fts5(
    title, body,
    tokenize = "unicode61 remove_diacritics 2"
);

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
