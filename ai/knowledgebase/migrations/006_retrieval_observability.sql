-- Durable audit records for the in-memory FAISS projection and retrieval.
-- Queries are hashed so secrets in technical search strings are not copied
-- into an additional logging table.
CREATE TABLE IF NOT EXISTS kb.vector_index_builds (
    build_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    engine text NOT NULL CHECK (engine = 'faiss'),
    model_id text NOT NULL REFERENCES kb.embedding_models(model_id),
    model_digest text NOT NULL CHECK (model_digest ~ '^[a-f0-9]{64}$'),
    embedding_protocol text NOT NULL,
    dimensions integer NOT NULL CHECK (dimensions > 0),
    vector_count bigint NOT NULL CHECK (vector_count >= 0),
    corpus_sha256 char(64) NOT NULL,
    source_counts jsonb NOT NULL,
    built_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS vector_index_builds_model_time_idx
    ON kb.vector_index_builds (model_id, built_at DESC);

CREATE TABLE IF NOT EXISTS kb.retrieval_logs (
    retrieval_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    query_sha256 char(64) NOT NULL,
    query_length integer NOT NULL CHECK (query_length >= 0),
    retrieval_mode text NOT NULL CHECK (retrieval_mode IN ('tool', 'tool_all', 'knowledge')),
    source_kinds text[] NOT NULL,
    target_scope text,
    result_document_ids text[] NOT NULL,
    semantic_engine text,
    latency_ms double precision NOT NULL CHECK (latency_ms >= 0),
    retrieved_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS retrieval_logs_scope_time_idx
    ON kb.retrieval_logs (target_scope, retrieved_at DESC);
