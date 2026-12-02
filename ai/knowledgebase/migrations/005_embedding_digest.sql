-- Bind a model name to its concrete Ollama manifest digest. This prevents a
-- later mutable `latest` tag from mixing incompatible vectors in pgvector.
ALTER TABLE kb.embedding_models
    ADD COLUMN IF NOT EXISTS model_digest text;
ALTER TABLE kb.embedding_models
    ADD COLUMN IF NOT EXISTS embedding_protocol text;
ALTER TABLE kb.embedding_models
    DROP CONSTRAINT IF EXISTS embedding_models_model_digest_check;
ALTER TABLE kb.embedding_models
    ADD CONSTRAINT embedding_models_model_digest_check
    CHECK (model_digest IS NULL OR model_digest ~ '^[a-f0-9]{64}$');
