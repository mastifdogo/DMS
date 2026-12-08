-- A full-text index with one row per page, so a question can be matched to
-- the pages that bear on it, not just to whole documents.
CREATE VIRTUAL TABLE pages_fts USING fts5(
    text, document_id UNINDEXED, page_no UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
);

INSERT INTO pages_fts(text, document_id, page_no)
SELECT CASE WHEN corrected_text IS NULL OR corrected_text = '' THEN raw_text
            ELSE corrected_text || char(10) || raw_text END,
       document_id, page_no
FROM pages;
