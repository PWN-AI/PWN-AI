-- Run as a PostgreSQL administrator after all schema migrations.
-- Set the role password interactively with: \password pwnai_runtime
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pwnai_runtime') THEN
        CREATE ROLE pwnai_runtime LOGIN;
    END IF;
END $$;
GRANT CONNECT ON DATABASE pwnai_knowledgebase TO pwnai_runtime;
GRANT USAGE ON SCHEMA kb TO pwnai_runtime;
GRANT SELECT ON ALL TABLES IN SCHEMA kb TO pwnai_runtime;
GRANT INSERT ON kb.documents, kb.runtime_documents,
    kb.bm25_counted_documents, kb.bm25_terms,
    kb.document_embeddings, kb.vector_index_builds,
    kb.retrieval_logs TO pwnai_runtime;
GRANT UPDATE ON kb.bm25_terms, kb.bm25_corpus,
    kb.document_embeddings, kb.embedding_models TO pwnai_runtime;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA kb TO pwnai_runtime;
