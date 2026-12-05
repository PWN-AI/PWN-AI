# Runner RAG migration plan and acceptance gates

This implementation follows points 1–4 of the
[RAG Engine Component](https://app.notion.com/p/RAG-Engine-Component-3915a5933d4e802480f6fe2c6f844112)
reference and stops at BM25 lexical retrieval. It retains the ReAct
implementor, head planner, feedback agent, approval checks and actual tool
execution flow. The retriever de-duplicates results across its existing
routes; point-5 RRF/boosted fusion, reranking and later components remain
outside this migration.

## Acceptance state (2026-12-06)

The head, implementor and feedback roles now use DeepSeek's
OpenAI-compatible `deepseek-flash` chat API. A live local-fixture run retrieved
tool parameters from PostgreSQL, executed the documented sqlmap action, and
produced model feedback. DeepSeek's `/embeddings` endpoint returned HTTP 404;
the pinned local Nomic v1.5 FP16 ONNX model now provides all embeddings.
`verify_embeddings.sql` passes for all 23 tool chunks, all 1,477 CWE entities,
and all 260,986 CVEs. The full 154-test suite, including live model and
PostgreSQL cases, passed with one unrelated skip. Exact ID, BM25, FAISS and
pgvector retrieval cover the complete imported corpus. MITRE alternate CWE
names are included in search text, so a cross-site scripting query ranks
CWE-79 first.

## 1. Canonical database and access

Use PostgreSQL for NVD/CWE text, all 23 tool chunks, scans/evidence,
provenance, embedding metadata and pgvector values. Give the runner a
password-authenticated role with only the read/write access it needs. Load
the DSN from an ignored `.env`. Fail startup for missing tool documents or
stale BM25 corpus statistics. Store FAISS reconstruction versions and
retrieval audit records in PostgreSQL, hashing query text to avoid copying
technical secrets into another table. Verify source counts, hashes and joins
with `verify.sql`.

## 2. pgvector embedding management

Pin `nomic-embed-text-v1.5-fp16-768` at 768 dimensions and a fingerprint
for the model revision, weight/tokenizer SHA-256 hashes, 4,096-token limit,
task prefixes and mean-pooling protocol (`search_document:` for documents,
`search_query:` for queries). The 274 MB FP16 ONNX model stays outside Git;
only embedding inference is local. Store normalized vectors in pgvector with
content-hash validation and reject dimension mismatches. Backfill missing
NVD/CWE/tool vectors in resumable batches and embed new scans/evidence when
captured. Provide exact pgvector cosine search for filtered subsets and as a
semantic fallback. A local full-corpus fallback returned a stored CVE vector
in about 1.4 seconds during verification.

## 3. Semantic FAISS projection

Build `IndexIDMap2(IndexFlatIP)` from database IDs/vectors at startup; fetch the
authoritative text from PostgreSQL. Keep small in-memory source projections
for tool docs, CWE, and runtime records to avoid full-CVE overfetch. Never
load or save a FAISS file. If FAISS build or query execution fails, use the
pgvector route. The runner requires the pinned local encoder to start; direct
PostgreSQL exact/BM25 queries remain available for recovery.

## 4. BM25 lexical search, exact lookup and runner wiring

Use PostgreSQL GIN full-text search for bounded candidates, then rank them
with BM25 using corpus-wide document frequencies and average length in
`kb.bm25_terms`/`kb.bm25_corpus`. Rebuild after bulk imports and increment
statistics transactionally for runtime records. Route CVE/CWE IDs to indexed
document keys. Fetch a named tool's complete documentation through
`(tool_name, position)` so no parameter is lost to top-k. Escape literal
flags, paths, parameters, errors and payloads before searching the
trigram-backed body index. Filter prior scans/evidence to the target scope.
Only `tool_doc` records may add to the implementor's tool execution gate.
Wire tool, knowledge and exact retrieval actions into the ReAct loop. Give
the head a bounded
knowledgebase context; preserve the current-session evidence ledger. Record
actual scans/findings for later sessions. Missing tool documentation remains
a hard stop to execution.

## Verification and risks

| Call site | Migration check |
| --- | --- |
| `ai/main.py` and API session entry | Preserve CLI/API arguments and hand the run to `session_controller`. |
| `session_controller.py` | Load the DSN, verify 23 tool chunks and BM25 counts, build FAISS from pgvector, then close the connection after the graph. |
| `react_agent.py` and `implementor/compiler.py` | Route the five retrieval actions to PostgreSQL; only returned tool-document identities authorize `execute_tool`. |
| `langgraph_flow.py` and head working memory | Provide bounded source context and record actual run/evidence, without treating LLM prose as execution proof. |
| `models.yaml`, `openai_client.py`, `nomic.py`, dependency lists | Configure DeepSeek chat and pinned local Nomic embeddings; align the database model ID and install psycopg/ONNX Runtime. |
| SQL migrations, source loader and tests | Keep source IDs, vector dimensions, BM25 statistics, exact literals and target scoping verifiable after refreshes. |

## Cutover risks and required checks

| Risk | Control and acceptance check |
| --- | --- |
| A partial or changed NVD/CWE feed | Import each source transactionally, record archive/content hashes and feed counts, and run `verify.sql` plus the checked-in manifest comparison. A failed import leaves the prior source version intact. |
| Missing or reordered tool parameters | Compare all 23 database chunks and their `(tool_name, position)` order with the versioned seed; complete tool lookup is a hard pre-execution gate. |
| Stale or mixed vectors | Pin the provider configuration fingerprint and document/query task protocol, invalidate changed document hashes, run the resumable backfill, then require zero missing public/tool vectors with `verify_embeddings.sql`. |
| Partial CVE vectors | Withhold partial CVE vectors from semantic retrieval and use exact IDs plus BM25. Resume the local backfill after interruption and require `verify_embeddings.sql` to pass before enabling CVE semantic retrieval. |
| Missing or changed model files | Verify the pinned download revision and file hashes before loading ONNX; compare the full encoder fingerprint with PostgreSQL on every runner start. Keep the model outside Git and require explicit CPU selection when CUDA is unavailable. |
| Long ONNX inputs | Pad batches to a multiple of eight so the exported rotary-position graph handles sequences above 2,048 tokens; cap inputs at 4,096 tokens and check dimension, finiteness and normalization. |
| Slow or incorrect candidate lookup | Use primary keys for CVE/CWE IDs, B-tree tool order, trigram literal lookup and BM25 for lexical candidates. Keep source-specific in-memory FAISS indexes for small collections and resolve every vector ID back to PostgreSQL. |
| Cross-target prior-scan leakage | Store observed scans/evidence with a normalized target scope and filter exact, lexical and semantic candidates before returning text. Check isolation in the live database test. |
| Database or embedding-model outage | Fail runner startup when PostgreSQL, tool docs, BM25 or the pinned local encoder are unavailable; do not silently use a mismatched vector space. Exact/BM25 remain directly queryable in PostgreSQL for recovery. |
| A missed old `ai/rag` reference or accidentally pushed data | Search imports/config/docs for old paths, verify the tracked Git tree has no old directory, feed archive, dump or FAISS file, then push only code and small migration inputs. |

- Test source IDs, tool parameters, BM25, FAISS IDs, action gating, technical
  literals, audit records and target isolation against live PostgreSQL. Run a
  full scripted graph without probing an external target.
- Run `verify_embeddings.sql` after the selected provider's backfill before
  claiming full semantic coverage. Existing vectors under a retired model ID
  do not count toward this gate.
- A source refresh invalidates changed embeddings. Rebuild BM25, backfill
  vectors, then restart the runner to reconstruct FAISS. A model or prefix
  protocol change requires a complete vector rebuild under a new model ID.
- Do not push the database, source archives, model files, credentials or a
  FAISS snapshot. Commit only code, schema, migration seed, plans and tests.
