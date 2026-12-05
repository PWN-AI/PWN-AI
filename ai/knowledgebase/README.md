# PostgreSQL knowledgebase

PostgreSQL is the runner's only source of knowledge. `kb.documents` holds
canonical text and `kb.document_embeddings` holds pgvector embeddings. FAISS
is rebuilt in memory from these rows by `ai/rag_pipeline`; no index file is
loaded or saved. Small source-specific FAISS projections keep tool-doc, CWE,
and runtime-only searches from scanning the whole CVE corpus. A failed FAISS
build or query can use exact pgvector cosine search over the same rows.

## Source scope

- NVD JSON 2.0 CVE-ID years **2015–2025**: 260,986 CVEs.
- MITRE CWE comprehensive XML **5.0**: 1,477 entities.
- 23 tool-document chunks, imported from a versioned seed. The runner never
  reads this seed at runtime.
- Actual scans and evidence, stored under a target scope for later sessions.

The NVD/CWE URLs, source hashes, versions and counts are in
`source-manifest.json` and `kb.source_imports`. The database lives outside Git;
feed archives, dumps and model files stay local.

## Setup

Install PostgreSQL 17 with pgvector and create `pwnai_knowledgebase`. Run the
following from the repository root in a shell on the PostgreSQL host (or WSL
with the repository mounted), using the database owner for schema and imports.
The Python loader needs `ai/knowledgebase/requirements.txt`:

```bash
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/schema.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/002_rag_runtime.sql
python ai/knowledgebase/sync_sources.py
python ai/knowledgebase/migrate_tool_docs.py
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/003_bm25.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/005_embedding_digest.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/006_retrieval_observability.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/007_remote_embedding.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/008_retire_local_embeddings.sql
sudo -u postgres psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/004_runtime_grants.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/verify.sql
```

`sync_sources.py` checks official NVD META digests and the pinned CWE version,
imports in transactions and deletes temporary downloads. Rerun `003_bm25.sql`
after any bulk source or tool-document refresh. New runtime scan/evidence
records update BM25 statistics transactionally. The runner refuses stale
statistics.

For Windows access, give the runtime role a password with the PostgreSQL
interactive `\password pwnai_runtime` command, then set its DSN in the
ignored repo-root `.env`:

```env
PWN_AI_KB_DSN=postgresql://pwnai_runtime:YOUR_PASSWORD@127.0.0.1:5432/pwnai_knowledgebase
PWN_AI_KB_WSL_DISTRO=Debian13-WSL1
DEEPSEEK_API_KEY=YOUR_DEEPSEEK_KEY
COHERE_API_KEY=YOUR_COHERE_KEY
# Optional for Z.AI chat roles when the account has a balance:
Z_AI_API_KEY=YOUR_Z_AI_KEY
```

DeepSeek supplies the runner's chat models but does not expose an embedding
endpoint; its key cannot be used for this backfill.

The configured embedding model is `cohere-embed-v5.0-pro-768`. Backfill
missing vectors in resumable batches after migration 007:

```bash
python -m ai.rag_pipeline.embed_corpus --source-kind tool_doc --source-kind mitre_cwe
python -m ai.rag_pipeline.embed_corpus --source-kind nvd_cve --batch-size 96 --workers 4
```

Exact and BM25 retrieval cover all imported text before vector backfill
finishes. The retriever excludes a partial CVE semantic index to avoid
year-biased results. Full semantic CVE coverage requires the NVD backfill to
complete. The observed Cohere trial key has a 100,000 token/minute limit, and
the published trial allowance is 1,000 calls/month. At 96 documents/call,
the 260,986 CVEs alone require at least 2,719 calls; use a production key to
complete this backfill. The command is resumable after a key upgrade.
After the backfill, run `verify_embeddings.sql` with `psql` to require current
vectors for every NVD, CWE and tool document:

```bash
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/verify_embeddings.sql
```
The model registration stores a SHA-256 configuration fingerprint for the
versioned endpoint, model name, dimension and task protocol. It is not a
provider weight digest. Cohere uses `search_document` for stored text and
`search_query` for queries. Query embedding refuses a changed fingerprint or
protocol behind the same model ID. Register a new ID and regenerate vectors
for an intentional model change. A legacy model's rows can be removed from
`kb.document_embeddings` after full cutover without changing source text.

`PWN_AI_KB_WSL_DISTRO` is optional. On Windows it starts a dormant local WSL
database if the first connection fails; leave it unset for other PostgreSQL
hosts.

## Index layout

- CVE/CWE primary keys and `kb.documents.document_id`: exact IDs.
- `kb.documents.row_id`: indexed integer mapping for FAISS candidates in the
  current database snapshot; a source refresh rebuilds the projection.
- `kb.tool_documents(tool_name,position)`: ordered tool and parameter lookup.
- `kb.documents.search_tsv` plus `kb.bm25_terms`: GIN candidates and BM25.
- Trigram GIN on `kb.documents.body`: literal flags, paths, parameters, errors
  and payloads, with wildcard escaping.
- `kb.runtime_documents(target_scope,record_kind,observed_at)`: prior scans
  and evidence isolated by target.
- `kb.document_embeddings(model_id,document_id)`: pgvector with dimension
  and content-hash guards; exact scoped cosine search is the FAISS fallback.
- `kb.vector_index_builds`: model digest, protocol, source counts and corpus
  hash for each in-memory FAISS reconstruction.
- `kb.retrieval_logs`: query hash, mode, scope, returned database IDs and
  latency. Raw search strings are not duplicated in this audit table.

Official sources: [NVD feeds](https://nvd.nist.gov/vuln/data-feeds),
[MITRE CWE downloads](https://cwe.mitre.org/data/downloads.html),
[pgvector](https://github.com/pgvector/pgvector).
