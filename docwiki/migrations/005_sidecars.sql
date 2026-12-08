-- Sidecar files: each document's details and text, written next to its
-- original on the NAS, so a lost container loses nothing (docwiki/sidecar.py).
-- sidecar_rev goes up whenever anything a sidecar holds changes;
-- sidecar_written is the rev the file on the NAS was written from. Triggers
-- do the counting, so no code path can forget to.
ALTER TABLE documents ADD COLUMN sidecar_rev INTEGER NOT NULL DEFAULT 1;
ALTER TABLE documents ADD COLUMN sidecar_written INTEGER NOT NULL DEFAULT 0;
CREATE INDEX documents_sidecar ON documents(sidecar_written, sidecar_rev);

CREATE TRIGGER documents_sidecar_rev AFTER UPDATE OF
    original_name, original_path, archive_path, media_type, size_bytes, source, status, error, title, summary,
    document_date, correspondent, doc_type, local_only, page_count, text_source, mean_confidence, processed_at,
    enrich_status, enriched_at, enrich_note, needs_review, review_reason, entities, suggested_links, meta_edited
ON documents
BEGIN
    UPDATE documents SET sidecar_rev = sidecar_rev + 1 WHERE id = NEW.id;
END;

CREATE TRIGGER pages_sidecar_insert AFTER INSERT ON pages
BEGIN
    UPDATE documents SET sidecar_rev = sidecar_rev + 1 WHERE id = NEW.document_id;
END;
CREATE TRIGGER pages_sidecar_update AFTER UPDATE ON pages
BEGIN
    UPDATE documents SET sidecar_rev = sidecar_rev + 1 WHERE id = NEW.document_id;
END;
CREATE TRIGGER pages_sidecar_delete AFTER DELETE ON pages
BEGIN
    UPDATE documents SET sidecar_rev = sidecar_rev + 1 WHERE id = OLD.document_id;
END;
CREATE TRIGGER tags_sidecar_insert AFTER INSERT ON document_tags
BEGIN
    UPDATE documents SET sidecar_rev = sidecar_rev + 1 WHERE id = NEW.document_id;
END;
CREATE TRIGGER tags_sidecar_delete AFTER DELETE ON document_tags
BEGIN
    UPDATE documents SET sidecar_rev = sidecar_rev + 1 WHERE id = OLD.document_id;
END;
