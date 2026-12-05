-- Nomic v1.5 FP16 ONNX vectors use a separate ID from Cohere and earlier Nomic vectors.
-- The fingerprint pins the revision, verified model/tokenizer hashes, 4096-token
-- truncation and document/query prefix + pooling protocol.
INSERT INTO kb.embedding_models
    (model_id, dimensions, distance_metric, model_digest, embedding_protocol)
VALUES
    ('nomic-embed-text-v1.5-fp16-768', 768, 'cosine',
     'ac8ad6021d8761ea8d6c8b0d438c8b125eb331c5aea0a87c2c013ecd384551f9',
     'nomic-v1.5-onnx-fp16-search-mean-layernorm-l2-v1')
ON CONFLICT (model_id) DO NOTHING;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM kb.embedding_models
        WHERE model_id = 'nomic-embed-text-v1.5-fp16-768'
          AND dimensions = 768
          AND distance_metric = 'cosine'
          AND model_digest = 'ac8ad6021d8761ea8d6c8b0d438c8b125eb331c5aea0a87c2c013ecd384551f9'
          AND embedding_protocol = 'nomic-v1.5-onnx-fp16-search-mean-layernorm-l2-v1'
    ) THEN
        RAISE EXCEPTION 'Nomic embedding registration differs from migration 009';
    END IF;
END $$;
