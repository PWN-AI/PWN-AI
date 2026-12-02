-- Source data lives in PostgreSQL, outside the Git checkout.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS kb;

CREATE TABLE IF NOT EXISTS kb.source_imports (
    source_key text PRIMARY KEY,
    source_kind text NOT NULL CHECK (source_kind IN ('nvd_cve', 'mitre_cwe')),
    source_version text NOT NULL,
    source_url text NOT NULL,
    archive_sha256 char(64) NOT NULL,
    content_sha256 char(64) NOT NULL,
    source_modified timestamptz,
    record_count integer NOT NULL CHECK (record_count > 0),
    imported_at timestamptz NOT NULL DEFAULT now(),
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS kb.cwe_entries (
    cwe_id integer PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('weakness', 'grouping', 'view')),
    name text NOT NULL,
    status text,
    abstraction text,
    summary text NOT NULL DEFAULT '',
    extended_description text NOT NULL DEFAULT '',
    raw_xml text NOT NULL,
    search_tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(name, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(summary, '') || ' ' || coalesce(extended_description, '')), 'B')
    ) STORED
);
CREATE INDEX IF NOT EXISTS cwe_entries_search_idx ON kb.cwe_entries USING gin (search_tsv);
CREATE INDEX IF NOT EXISTS cwe_entries_kind_idx ON kb.cwe_entries (kind, status);

CREATE TABLE IF NOT EXISTS kb.cwe_relationships (
    source_id integer NOT NULL REFERENCES kb.cwe_entries(cwe_id) ON DELETE CASCADE,
    target_id integer NOT NULL,
    nature text NOT NULL,
    view_id integer NOT NULL DEFAULT 0,
    ordinal text,
    PRIMARY KEY (source_id, target_id, nature, view_id)
);
CREATE INDEX IF NOT EXISTS cwe_relationships_target_idx ON kb.cwe_relationships (target_id);

CREATE TABLE IF NOT EXISTS kb.cwe_external_references (
    reference_id text PRIMARY KEY,
    title text,
    url text,
    raw_xml text NOT NULL
);

CREATE TABLE IF NOT EXISTS kb.cves (
    cve_id text PRIMARY KEY CHECK (cve_id ~ '^CVE-(201[5-9]|202[0-5])-[0-9]{4,}$'),
    cve_year smallint NOT NULL CHECK (cve_year BETWEEN 2015 AND 2025),
    source_identifier text,
    published timestamptz,
    last_modified timestamptz,
    vuln_status text,
    description_en text NOT NULL DEFAULT '',
    raw jsonb NOT NULL,
    search_tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', cve_id), 'A') ||
        setweight(to_tsvector('english', coalesce(description_en, '')), 'B')
    ) STORED
);
CREATE INDEX IF NOT EXISTS cves_year_published_idx ON kb.cves (cve_year, published DESC);
CREATE INDEX IF NOT EXISTS cves_last_modified_idx ON kb.cves (last_modified DESC);
CREATE INDEX IF NOT EXISTS cves_status_idx ON kb.cves (vuln_status);
CREATE INDEX IF NOT EXISTS cves_search_idx ON kb.cves USING gin (search_tsv);

CREATE TABLE IF NOT EXISTS kb.cve_cwes (
    cve_id text NOT NULL REFERENCES kb.cves(cve_id) ON DELETE CASCADE,
    weakness_code text NOT NULL,
    source text NOT NULL DEFAULT '',
    assessment_type text NOT NULL DEFAULT '',
    PRIMARY KEY (cve_id, weakness_code, source, assessment_type)
);
-- NVD also uses labels such as NVD-CWE-NoInfo; keep those labels verbatim.
ALTER TABLE kb.cve_cwes ADD COLUMN IF NOT EXISTS cwe_id integer
    GENERATED ALWAYS AS (
        CASE WHEN weakness_code ~ '^CWE-[0-9]+$'
             THEN substring(weakness_code from 5)::integer END
    ) STORED;
CREATE INDEX IF NOT EXISTS cve_cwes_code_idx ON kb.cve_cwes (weakness_code, cve_id);
CREATE INDEX IF NOT EXISTS cve_cwes_cwe_id_idx ON kb.cve_cwes (cwe_id, cve_id)
    WHERE cwe_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS kb.cve_references (
    cve_id text NOT NULL REFERENCES kb.cves(cve_id) ON DELETE CASCADE,
    url text NOT NULL,
    source text NOT NULL DEFAULT '',
    tags jsonb NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (cve_id, url, source)
);

CREATE TABLE IF NOT EXISTS kb.documents (
    document_id text PRIMARY KEY,
    source_kind text NOT NULL CHECK (source_kind IN ('nvd_cve', 'mitre_cwe')),
    source_id text NOT NULL,
    source_year smallint,
    title text NOT NULL,
    body text NOT NULL,
    source_url text NOT NULL,
    content_sha256 char(64) NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    search_tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', title), 'A') ||
        setweight(to_tsvector('english', body), 'B')
    ) STORED,
    UNIQUE (source_kind, source_id)
);
CREATE INDEX IF NOT EXISTS documents_source_idx ON kb.documents (source_kind, source_year, source_id);
CREATE INDEX IF NOT EXISTS documents_search_idx ON kb.documents USING gin (search_tsv);

-- Embeddings are intentionally empty until a model and retriever are selected.
-- A model-specific ANN index can then be built on (embedding::vector(dimensions)).
CREATE TABLE IF NOT EXISTS kb.embedding_models (
    model_id text PRIMARY KEY,
    dimensions integer NOT NULL CHECK (dimensions BETWEEN 1 AND 16000),
    distance_metric text NOT NULL CHECK (distance_metric IN ('cosine', 'l2', 'inner_product')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS kb.document_embeddings (
    model_id text NOT NULL REFERENCES kb.embedding_models(model_id),
    document_id text NOT NULL REFERENCES kb.documents(document_id) ON DELETE CASCADE,
    content_sha256 char(64) NOT NULL,
    embedding vector NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (model_id, document_id)
);

CREATE OR REPLACE FUNCTION kb.check_document_embedding() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE expected_dimensions integer;
DECLARE current_hash char(64);
BEGIN
    SELECT dimensions INTO expected_dimensions FROM kb.embedding_models WHERE model_id = NEW.model_id;
    SELECT content_sha256 INTO current_hash FROM kb.documents WHERE document_id = NEW.document_id;
    IF vector_dims(NEW.embedding) <> expected_dimensions THEN
        RAISE EXCEPTION 'Embedding dimensions do not match model %', NEW.model_id;
    END IF;
    IF NEW.content_sha256 <> current_hash THEN
        RAISE EXCEPTION 'Embedding content hash is stale for document %', NEW.document_id;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS check_document_embedding ON kb.document_embeddings;
CREATE TRIGGER check_document_embedding BEFORE INSERT OR UPDATE ON kb.document_embeddings
FOR EACH ROW EXECUTE FUNCTION kb.check_document_embedding();

CREATE OR REPLACE FUNCTION kb.invalidate_document_embeddings() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.content_sha256 <> OLD.content_sha256 THEN
        DELETE FROM kb.document_embeddings WHERE document_id = NEW.document_id;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS invalidate_document_embeddings ON kb.documents;
CREATE TRIGGER invalidate_document_embeddings AFTER UPDATE OF content_sha256 ON kb.documents
FOR EACH ROW EXECUTE FUNCTION kb.invalidate_document_embeddings();
