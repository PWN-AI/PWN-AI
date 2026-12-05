-- Versioned Cohere Embed 5 search contract. model_digest stores the SHA-256
-- configuration fingerprint (endpoint, model, dimensions and task protocol),
-- because Cohere does not publish a weight digest.
INSERT INTO kb.embedding_models
    (model_id, dimensions, distance_metric, model_digest, embedding_protocol)
VALUES
    ('cohere-embed-v5.0-pro-768', 768, 'cosine',
     'adf4bc334c281ac5a47b5090ece6c5b34375ababa3024e042e0129ad619ccda0',
     'cohere-v2-search-v1')
ON CONFLICT (model_id) DO NOTHING;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM kb.embedding_models
        WHERE model_id = 'cohere-embed-v5.0-pro-768'
          AND dimensions = 768
          AND distance_metric = 'cosine'
          AND model_digest = 'adf4bc334c281ac5a47b5090ece6c5b34375ababa3024e042e0129ad619ccda0'
          AND embedding_protocol = 'cohere-v2-search-v1'
    ) THEN
        RAISE EXCEPTION 'Cohere embedding model registration differs from migration 007';
    END IF;
END $$;
