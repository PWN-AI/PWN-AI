# PWN-AI knowledgebase

This directory now owns the existing tool-document retriever and the schema and
loader for the new PostgreSQL source corpus. The current agent still retrieves
its 23 tool-document chunks from the moved FAISS index. The NVD/CWE corpus is
loaded into PostgreSQL for the later RAG migration described in
[`RAG_MIGRATION_PLAN.md`](RAG_MIGRATION_PLAN.md). No NVD/CWE embeddings or
semantic retriever have been built yet.

## Source scope and provenance

- NVD JSON 2.0 **CVE-ID year** feeds 2015 through 2025, inclusive. The year is
  taken from `CVE-YYYY-...`, not the publication date. These historical feeds
  can be revised by NVD after the stated year.
- MITRE's comprehensive CWE XML version 5.0, including weakness, grouping,
  view, and external-reference records. This version is pinned so a rerun does
  not silently switch the taxonomy.
- The loader verifies each NVD uncompressed JSON against its official META
  SHA-256 and size. It also records the CWE archive and content hashes. Each
  source is replaced in a single database transaction and can be rerun.
- `source-manifest.json` records the actual imported source URLs, hashes,
  timestamps, versions, and counts. It contains no CVE/CWE data dump.

Official source pages: [NVD feeds](https://nvd.nist.gov/vuln/data-feeds),
[CWE downloads](https://cwe.mitre.org/data/downloads.html), and
[pgvector](https://github.com/pgvector/pgvector).

## Local setup

PostgreSQL 17 with pgvector is installed in the Debian 13 WSL environment used
for this import. The database is named `pwnai_knowledgebase` and resides in
PostgreSQL's normal data directory, outside this Git repository. The local
`eljooker` PostgreSQL role owns it and connects through the WSL Unix socket.

On a fresh Debian 13/WSL installation, install PostgreSQL and pgvector, create
a database owned by your local PostgreSQL login role, and apply the schema:

```bash
sudo apt-get install postgresql-17 postgresql-17-pgvector python3-venv
sudo -u postgres createuser "$USER"                 # only if the role is absent
sudo -u postgres createdb -O "$USER" pwnai_knowledgebase
sudo -u postgres psql -d pwnai_knowledgebase -c 'CREATE EXTENSION IF NOT EXISTS vector'
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/schema.sql
python3 -m venv ~/.venvs/pwnai-kb
~/.venvs/pwnai-kb/bin/pip install -r ai/knowledgebase/requirements.txt
~/.venvs/pwnai-kb/bin/python ai/knowledgebase/sync_sources.py
```

Run those commands from the repository root. A nonlocal database can be
selected with `--dsn` (or the standard libpq connection-string format).
Keep credentials out of Git. `--years` is for a partial verification run;
omit it for the full 2015–2025 corpus. Downloads live in a temporary directory
and are removed after the run. A failed source transaction rolls back without
leaving partially replaced records.

## Data organization

`kb.cves` stores the complete NVD record as JSONB plus indexed ID, year,
dates, status, and English description. `kb.cve_cwes` includes a generated
numeric CWE ID for fast joins; `kb.cve_references` preserves source URLs.
`kb.cwe_entries` stores all CWE
entity types and their XML; `kb.cwe_relationships` and
`kb.cwe_external_references` preserve the catalog's link structure.
`kb.documents` exposes canonical, citable source documents for full-text
retrieval. `kb.embedding_models` and `kb.document_embeddings` reserve pgvector
storage for future semantic retrieval, with dimensions and content-hash checks.
The embedding table is intentionally empty until a model and retriever are
chosen. Approximate-neighbor indexes will be created only after that choice.

Useful verification queries:

```sql
SELECT cve_year, count(*) FROM kb.cves GROUP BY cve_year ORDER BY cve_year;
SELECT kind, count(*) FROM kb.cwe_entries GROUP BY kind ORDER BY kind;
SELECT source_kind, count(*) FROM kb.documents GROUP BY source_kind;
SELECT source_key, record_count, content_sha256 FROM kb.source_imports ORDER BY source_key;
SELECT cve_id, description_en FROM kb.cves WHERE cve_id = 'CVE-2021-44228';
SELECT cwe_id, name FROM kb.cwe_entries WHERE cwe_id = 79;
SELECT w.weakness_code, e.name
FROM kb.cve_cwes AS w LEFT JOIN kb.cwe_entries AS e USING (cwe_id)
WHERE w.cve_id = 'CVE-2021-44228';
```
