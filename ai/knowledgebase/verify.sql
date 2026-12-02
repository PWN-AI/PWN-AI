-- Run with: psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/verify.sql
DO $$
DECLARE feed_year integer;
DECLARE actual_count integer;
DECLARE reported_count integer;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        RAISE EXCEPTION 'pgvector is not installed in this database';
    END IF;
    IF to_regclass('kb.vector_index_builds') IS NULL OR
       to_regclass('kb.retrieval_logs') IS NULL THEN
        RAISE EXCEPTION 'Retrieval audit migration is missing';
    END IF;
    IF NOT has_table_privilege('pwnai_runtime', 'kb.vector_index_builds', 'INSERT') OR
       NOT has_table_privilege('pwnai_runtime', 'kb.retrieval_logs', 'INSERT') THEN
        RAISE EXCEPTION 'Runtime role lacks retrieval audit grants';
    END IF;
    IF (SELECT count(*) FROM kb.source_imports WHERE source_kind = 'nvd_cve') <> 11 THEN
        RAISE EXCEPTION 'Expected all 11 NVD feeds';
    END IF;
    IF (SELECT count(*) FROM kb.source_imports WHERE source_kind = 'mitre_cwe'
        AND source_version = '5.0') <> 1 THEN
        RAISE EXCEPTION 'Expected the pinned MITRE CWE 5.0 source';
    END IF;
    FOR feed_year IN 2015..2025 LOOP
        SELECT count(*) INTO actual_count FROM kb.cves WHERE cve_year = feed_year;
        SELECT record_count INTO reported_count FROM kb.source_imports
        WHERE source_key = 'nvd-' || feed_year;
        IF reported_count IS NULL OR actual_count <> reported_count THEN
            RAISE EXCEPTION 'NVD %: % records versus % in manifest',
                feed_year, actual_count, reported_count;
        END IF;
    END LOOP;
    IF (SELECT count(*) FROM kb.cwe_entries) <>
       (SELECT record_count FROM kb.source_imports WHERE source_key = 'mitre-cwe-5.0') THEN
        RAISE EXCEPTION 'CWE entry count does not match the source import';
    END IF;
    IF (SELECT count(*) FROM kb.documents) <>
       (SELECT count(*) FROM kb.cves) + (SELECT count(*) FROM kb.cwe_entries) +
       (SELECT count(*) FROM kb.tool_documents) +
       (SELECT count(*) FROM kb.runtime_documents) THEN
        RAISE EXCEPTION 'Canonical source-document count mismatch';
    END IF;
    IF (SELECT count(*) FROM kb.tool_documents) <>
       (SELECT record_count FROM kb.source_imports WHERE source_key = 'tool-docs-v1') THEN
        RAISE EXCEPTION 'Tool-document import count mismatch';
    END IF;
    IF (SELECT count(*) FROM kb.documents) <>
       (SELECT document_count FROM kb.bm25_corpus WHERE corpus_key = 'all') OR
       (SELECT count(*) FROM kb.bm25_counted_documents) <>
       (SELECT count(*) FROM kb.documents) THEN
        RAISE EXCEPTION 'BM25 statistics are stale';
    END IF;
    IF EXISTS (
        SELECT 1 FROM kb.document_embeddings e
        JOIN kb.embedding_models m USING (model_id)
        WHERE m.model_digest IS NULL OR
              m.embedding_protocol IS DISTINCT FROM 'nomic-rag-prefix-v1'
    ) THEN
        RAISE EXCEPTION 'Embeddings exist without a pinned model digest and task-prefix protocol';
    END IF;
    IF (SELECT count(*) FROM kb.cve_cwes) <>
       (SELECT sum((details->>'weakness_links')::integer) FROM kb.source_imports
        WHERE source_kind = 'nvd_cve') THEN
        RAISE EXCEPTION 'CVE weakness-link count mismatch';
    END IF;
    IF (SELECT count(*) FROM kb.cve_references) <>
       (SELECT sum((details->>'references')::integer) FROM kb.source_imports
        WHERE source_kind = 'nvd_cve') THEN
        RAISE EXCEPTION 'CVE reference count mismatch';
    END IF;
    IF (SELECT count(*) FROM kb.cwe_relationships) <>
       (SELECT (details->>'relationships')::integer FROM kb.source_imports
        WHERE source_key = 'mitre-cwe-5.0') THEN
        RAISE EXCEPTION 'CWE relationship count mismatch';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM kb.cves WHERE cve_id = 'CVE-2021-44228') OR
       NOT EXISTS (SELECT 1 FROM kb.cwe_entries WHERE cwe_id = 79) THEN
        RAISE EXCEPTION 'Representative CVE/CWE lookup failed';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM kb.cve_cwes AS w JOIN kb.cwe_entries AS e USING (cwe_id)
        WHERE w.cve_id = 'CVE-2021-44228'
    ) THEN
        RAISE EXCEPTION 'Representative CVE to CWE join failed';
    END IF;
    IF vector_dims('[1,0,0]'::vector) <> 3 THEN
        RAISE EXCEPTION 'pgvector dimension check failed';
    END IF;
END $$;

-- Prove a pgvector value can be stored and checked without leaving test data.
BEGIN;
INSERT INTO kb.embedding_models (model_id, dimensions, distance_metric)
VALUES ('verification-3d', 3, 'cosine');
INSERT INTO kb.document_embeddings (model_id, document_id, content_sha256, embedding)
SELECT 'verification-3d', document_id, content_sha256, '[1,0,0]'::vector
FROM kb.documents WHERE document_id = 'CVE-2021-44228';
DO $$
BEGIN
    IF (SELECT vector_dims(embedding) FROM kb.document_embeddings
        WHERE model_id = 'verification-3d') <> 3 THEN
        RAISE EXCEPTION 'Embedding storage check failed';
    END IF;
    BEGIN
        UPDATE kb.document_embeddings SET embedding = '[1,0]'::vector
        WHERE model_id = 'verification-3d';
        RAISE EXCEPTION 'Dimension guard failed to reject an invalid vector';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM NOT LIKE 'Embedding dimensions do not match model %' THEN
            RAISE;
        END IF;
    END;
END $$;
ROLLBACK;

SELECT cve_year, count(*) AS cves FROM kb.cves GROUP BY cve_year ORDER BY cve_year;
SELECT kind, count(*) AS entries FROM kb.cwe_entries GROUP BY kind ORDER BY kind;
SELECT source_kind, count(*) AS documents FROM kb.documents GROUP BY source_kind;
SELECT tool_name, count(*) AS documents FROM kb.tool_documents GROUP BY tool_name ORDER BY tool_name;
SELECT cve_id, vuln_status, left(description_en, 120) AS description
FROM kb.cves WHERE cve_id = 'CVE-2021-44228';
SELECT cwe_id, name, status FROM kb.cwe_entries WHERE cwe_id = 79;
SELECT count(*) AS embeddings FROM kb.document_embeddings;
