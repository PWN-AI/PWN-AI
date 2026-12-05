-- Retire the previous local embedding model after the API-based cutover.
-- Canonical documents, BM25 statistics and all Cohere vectors are preserved.
BEGIN;
DELETE FROM kb.vector_index_builds WHERE model_id = 'nomic-embed-text';
DELETE FROM kb.document_embeddings WHERE model_id = 'nomic-embed-text';
DELETE FROM kb.embedding_models WHERE model_id = 'nomic-embed-text';
COMMIT;
