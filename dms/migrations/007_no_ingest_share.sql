-- The NFS ingest share is gone: the Samba share's Import folder (the consume
-- folder) takes its place. Its table and settings go with it.
DROP TABLE IF EXISTS share_seen;
DELETE FROM kv WHERE key IN ('ingest_share', 'ingest_share_last', 'ingest_share_checked');
