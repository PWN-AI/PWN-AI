-- PostgreSQL owns lexical corpus statistics; FAISS remains an in-memory projection.
CREATE TABLE IF NOT EXISTS kb.bm25_terms (
    term text PRIMARY KEY,
    document_frequency integer NOT NULL CHECK (document_frequency >= 0),
    total_frequency bigint NOT NULL CHECK (total_frequency >= 0)
);
CREATE TABLE IF NOT EXISTS kb.bm25_corpus (
    corpus_key text PRIMARY KEY,
    document_count bigint NOT NULL CHECK (document_count >= 0),
    total_length bigint NOT NULL CHECK (total_length >= 0),
    built_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS kb.bm25_counted_documents (
    document_id text PRIMARY KEY REFERENCES kb.documents(document_id) ON DELETE CASCADE
);

-- Rebuild after bulk feed imports; runtime scan/evidence inserts update these
-- counters transactionally through the repository.
BEGIN;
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
