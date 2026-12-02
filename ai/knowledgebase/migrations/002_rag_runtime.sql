-- Run after schema.sql. Source text and embeddings remain in PostgreSQL.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

ALTER TABLE kb.source_imports DROP CONSTRAINT IF EXISTS source_imports_source_kind_check;
ALTER TABLE kb.source_imports ADD CONSTRAINT source_imports_source_kind_check
    CHECK (source_kind IN ('nvd_cve', 'mitre_cwe', 'tool_doc'));

ALTER TABLE kb.documents DROP CONSTRAINT IF EXISTS documents_source_kind_check;
ALTER TABLE kb.documents ADD CONSTRAINT documents_source_kind_check
    CHECK (source_kind IN ('nvd_cve', 'mitre_cwe', 'tool_doc', 'scan', 'evidence'));

-- FAISS uses this indexed integer as its stable ID within a validated snapshot.
ALTER TABLE kb.documents ADD COLUMN IF NOT EXISTS row_id bigint GENERATED ALWAYS AS IDENTITY;
CREATE UNIQUE INDEX IF NOT EXISTS documents_row_id_idx ON kb.documents (row_id);
CREATE INDEX IF NOT EXISTS documents_body_trgm_idx
    ON kb.documents USING gin (body gin_trgm_ops);

CREATE TABLE IF NOT EXISTS kb.tool_documents (
    document_id text PRIMARY KEY REFERENCES kb.documents(document_id) ON DELETE CASCADE,
    tool_name text NOT NULL,
    category text NOT NULL,
    position integer NOT NULL CHECK (position >= 0),
    UNIQUE (tool_name, category),
    UNIQUE (tool_name, position)
);
CREATE INDEX IF NOT EXISTS tool_documents_lookup_idx
    ON kb.tool_documents (tool_name, position) INCLUDE (category, document_id);

CREATE TABLE IF NOT EXISTS kb.runtime_documents (
    document_id text PRIMARY KEY REFERENCES kb.documents(document_id) ON DELETE CASCADE,
    record_kind text NOT NULL CHECK (record_kind IN ('scan', 'evidence')),
    session_id text NOT NULL,
    target_scope text NOT NULL,
    task_id text,
    observed_at timestamptz NOT NULL DEFAULT now(),
    source_ref text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS runtime_documents_scope_idx
    ON kb.runtime_documents (target_scope, record_kind, observed_at DESC);
CREATE INDEX IF NOT EXISTS runtime_documents_session_idx
    ON kb.runtime_documents (session_id, observed_at DESC);

INSERT INTO kb.embedding_models(model_id, dimensions, distance_metric)
VALUES ('nomic-embed-text', 768, 'inner_product')
ON CONFLICT (model_id) DO NOTHING;
DO $$
BEGIN
    IF (SELECT dimensions FROM kb.embedding_models WHERE model_id = 'nomic-embed-text') <> 768 THEN
        RAISE EXCEPTION 'nomic-embed-text must have 768 dimensions';
    END IF;
END $$;
