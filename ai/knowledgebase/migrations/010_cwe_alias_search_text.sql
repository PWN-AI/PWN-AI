-- Preserve MITRE's alternate CWE names in the canonical search documents.
-- The original XML and source manifest remain unchanged. Updating content hashes
-- invalidates old vectors, and the BM25 corpus is rebuilt in the same transaction.
BEGIN;
WITH alternate_terms AS (
    SELECT c.cwe_id,
           string_agg(btrim(term::text), ', ' ORDER BY ord) AS aliases
    FROM kb.cwe_entries c
    CROSS JOIN LATERAL unnest(xpath(
        '//c:Alternate_Term/c:Term/text()', c.raw_xml::xml,
        ARRAY[ARRAY['c', 'http://cwe.mitre.org/cwe-8']]
    )) WITH ORDINALITY AS t(term, ord)
    WHERE btrim(term::text) <> ''
    GROUP BY c.cwe_id
), revised AS (
    SELECT d.document_id,
           concat_ws(E'\n', 'CWE-' || c.cwe_id || ': ' || c.name,
                     CASE WHEN a.aliases IS NOT NULL
                          THEN 'Alternate terms: ' || a.aliases END,
                     nullif(c.summary, ''), nullif(c.extended_description, '')) AS body
    FROM kb.cwe_entries c
    JOIN kb.documents d ON d.document_id = 'CWE-' || c.cwe_id
    LEFT JOIN alternate_terms a USING (cwe_id)
    WHERE d.source_kind = 'mitre_cwe'
)
UPDATE kb.documents d
SET body = r.body,
    content_sha256 = encode(sha256(convert_to(r.body, 'UTF8')), 'hex')
FROM revised r
WHERE d.document_id = r.document_id AND d.body <> r.body;

TRUNCATE kb.bm25_terms;
TRUNCATE kb.bm25_counted_documents;
INSERT INTO kb.bm25_terms (term, document_frequency, total_frequency)
SELECT word, ndoc, nentry
FROM ts_stat('SELECT search_tsv FROM kb.documents');
INSERT INTO kb.bm25_counted_documents(document_id)
SELECT document_id FROM kb.documents;
INSERT INTO kb.bm25_corpus (corpus_key, document_count, total_length, built_at)
SELECT 'all', (SELECT count(*) FROM kb.documents),
       coalesce((SELECT sum(total_frequency) FROM kb.bm25_terms), 0), now()
ON CONFLICT (corpus_key) DO UPDATE SET
    document_count = EXCLUDED.document_count,
    total_length = EXCLUDED.total_length,
    built_at = EXCLUDED.built_at;
COMMIT;
