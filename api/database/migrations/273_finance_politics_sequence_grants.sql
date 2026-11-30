-- Migration 273: newsapp USAGE on legacy postgres-owned sequences (finance/politics silos).
-- Without this, topic clustering INSERTs fail: permission denied for sequence article_topic_clusters_id_seq.

GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA finance TO newsapp;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA politics TO newsapp;

ALTER DEFAULT PRIVILEGES IN SCHEMA finance GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO newsapp;
ALTER DEFAULT PRIVILEGES IN SCHEMA politics GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO newsapp;