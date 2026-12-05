-- Run after the public-source and tool-document backfill completes.
DO $$
DECLARE missing_count bigint;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM kb.embedding_models
        WHERE model_id = 'nomic-embed-text-v1.5-fp16-768' AND dimensions = 768
          AND model_digest = 'ac8ad6021d8761ea8d6c8b0d438c8b125eb331c5aea0a87c2c013ecd384551f9'
          AND embedding_protocol = 'nomic-v1.5-onnx-fp16-search-mean-layernorm-l2-v1'
    ) THEN
        RAISE EXCEPTION 'The Nomic embedding model is not pinned to the expected fingerprint and protocol';
    END IF;

    SELECT count(*) INTO missing_count
    FROM kb.documents d LEFT JOIN kb.document_embeddings e
      ON e.model_id = 'nomic-embed-text-v1.5-fp16-768' AND e.document_id = d.document_id
    WHERE e.document_id IS NULL OR e.content_sha256 <> d.content_sha256;
    IF missing_count <> 0 THEN
        RAISE EXCEPTION '% knowledgebase documents lack current embeddings', missing_count;
    END IF;
END $$;

SELECT d.source_kind, count(*) AS documents, count(e.document_id) AS embeddings
FROM kb.documents d LEFT JOIN kb.document_embeddings e
  ON e.model_id = 'nomic-embed-text-v1.5-fp16-768' AND e.document_id = d.document_id
GROUP BY d.source_kind ORDER BY d.source_kind;
