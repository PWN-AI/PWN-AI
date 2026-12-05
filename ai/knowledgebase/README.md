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
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/009_nomic_onnx_embedding.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/010_cwe_alias_search_text.sql
sudo -u postgres psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/migrations/004_runtime_grants.sql
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/verify.sql
```

`sync_sources.py` checks official NVD META digests and the pinned CWE version,
imports in transactions and deletes temporary downloads. Rerun `003_bm25.sql`
after any bulk source or tool-document refresh. New runtime scan/evidence
records update BM25 statistics transactionally. The runner refuses stale
statistics. Migration 010 adds MITRE's alternate CWE names to searchable
documents and rebuilds BM25; it is safe to rerun after a source refresh.

For Windows access, give the runtime role a password with the PostgreSQL
interactive `\password pwnai_runtime` command, then set its DSN in the
ignored repo-root `.env`:

```env
PWN_AI_KB_DSN=postgresql://pwnai_runtime:YOUR_PASSWORD@127.0.0.1:5432/pwnai_knowledgebase
PWN_AI_KB_WSL_DISTRO=Debian13-WSL1
DEEPSEEK_API_KEY=YOUR_DEEPSEEK_KEY
PWN_AI_NOMIC_MODEL_DIR=D:\PWN-AI-Models\nomic-embed-text-v1.5-e9b6763
# Optional for Z.AI chat roles when the account has a balance:
Z_AI_API_KEY=YOUR_Z_AI_KEY
```

DeepSeek supplies the runner's chat models. Nomic v1.5 runs locally for
embeddings through ONNX Runtime; no Ollama service is used. Download the
pinned 274 MB FP16 model to a directory outside Git, then set that directory
as `PWN_AI_NOMIC_MODEL_DIR`. The downloader verifies each SHA-256 hash:

```powershell
.\.venv\Scripts\python.exe -m ai.knowledgebase.download_nomic --output-dir 'D:\PWN-AI-Models\nomic-embed-text-v1.5-e9b6763'
```

The configured model ID is `nomic-embed-text-v1.5-fp16-768`. The 768-dimensional
vectors have a separate fingerprint from older Cohere/Nomic vectors. Backfill
all missing or changed text in resumable batches after migrations 009–010:

```bash
python -m ai.rag_pipeline.embed_corpus --batch-size 512 --workers 1
```

Exact and BM25 retrieval cover all imported text before vector backfill
finishes. The retriever excludes a partial CVE semantic index to avoid
year-biased results. Full semantic CVE coverage requires the NVD backfill to
complete. The command is resumable and includes tool, CWE, CVE, scan and
evidence documents. The checked-in config selects CUDA for the RTX 5070 Ti;
set `models.embedding.device: cpu` on hosts without a compatible GPU.
After the backfill, run `verify_embeddings.sql` with `psql` to require current
vectors for every document:

```bash
psql -d pwnai_knowledgebase -v ON_ERROR_STOP=1 -f ai/knowledgebase/verify_embeddings.sql
```
The model registration pins the revision, verified weight/tokenizer hashes,
sequence limit and prefix/pooling protocol. Stored text uses `search_document:`
and queries use `search_query:`. Query embedding refuses a changed fingerprint
behind the same model ID. Register a new ID and regenerate vectors for an
intentional model change. Older model rows can be removed after full cutover
without changing the source text.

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
