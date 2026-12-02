-- Run after the public-source and tool-document backfill completes.
DO $$
DECLARE missing_count bigint;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM kb.embedding_models
        WHERE model_id = 'nomic-embed-text' AND dimensions = 768
          AND model_digest IS NOT NULL
          AND embedding_protocol = 'nomic-rag-prefix-v1'
    ) THEN
        RAISE EXCEPTION 'The Nomic embedding model is not pinned to the expected digest and protocol';
    END IF;

    SELECT count(*) INTO missing_count
    FROM kb.documents d LEFT JOIN kb.document_embeddings e
      ON e.model_id = 'nomic-embed-text' AND e.document_id = d.document_id
    WHERE d.source_kind IN ('nvd_cve', 'mitre_cwe', 'tool_doc')
      AND (e.document_id IS NULL OR e.content_sha256 <> d.content_sha256);
    IF missing_count <> 0 THEN
        RAISE EXCEPTION '% public-source or tool documents lack current embeddings', missing_count;
    END IF;
END $$;

SELECT d.source_kind, count(*) AS documents, count(e.document_id) AS embeddings
FROM kb.documents d LEFT JOIN kb.document_embeddings e
  ON e.model_id = 'nomic-embed-text' AND e.document_id = d.document_id
WHERE d.source_kind IN ('nvd_cve', 'mitre_cwe', 'tool_doc')
GROUP BY d.source_kind ORDER BY d.source_kind;
