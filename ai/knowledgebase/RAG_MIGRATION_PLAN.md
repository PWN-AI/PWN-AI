# Runner RAG migration plan and acceptance gates

This implementation stops at BM25 lexical retrieval. It retains the ReAct
implementor, head planner, feedback agent, approval checks and actual tool
execution flow. The requested Notion page was not supplied, so its numbered
points cannot yet be checked against this plan.

## 1. Canonical database and access

Use PostgreSQL for NVD/CWE text, all 23 tool chunks, scans/evidence,
provenance, embedding metadata and pgvector values. Give the runner a
password-authenticated role with only the read/write access it needs. Load
the DSN from an ignored `.env`. Fail startup for missing tool documents or
stale BM25 corpus statistics. Verify source counts, hashes and joins with
`verify.sql`.

## 2. Exact and structured retrieval

Route CVE/CWE IDs to indexed document keys. Fetch a named tool's complete
documentation through `(tool_name,position)` so no parameter is lost to top-k.
Escape literal flags, paths, parameters, errors and payloads before searching
the trigram-backed body index. Filter prior scans/evidence to the target
scope. Return database IDs, source URLs and types. Only `tool_doc` records
may add to the implementor's tool execution gate.

## 3. Semantic FAISS projection

Pin `nomic-embed-text` at 768 dimensions, an Ollama manifest digest, and the
model's RAG task-prefix protocol (`search_document: ` for documents,
`search_query: ` for queries). Store normalized vectors in pgvector with
content-hash validation. Backfill missing NVD/CWE vectors in
resumable batches and embed new scans/evidence when captured. Build
`IndexIDMap2(IndexFlatIP)` from database IDs/vectors at startup; fetch the
authoritative text from PostgreSQL. Never load or save a FAISS file. Reject
dimension mismatches. If the model is offline, exact/BM25 still work and
semantic unavailability is reported.

## 4. BM25 and runner wiring

Use PostgreSQL GIN full-text search for bounded candidates, then rank them
with BM25 using corpus-wide document frequencies and average length in
`kb.bm25_terms`/`kb.bm25_corpus`. Rebuild after bulk imports and increment
statistics transactionally for runtime records. Wire tool, knowledge and
exact retrieval actions into the ReAct loop. Give the head a bounded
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
| `models.local.yaml`, `ollama_client.py`, dependency lists | Remove file-index settings, align the embedding model ID, configure local URLs through environment variables and install psycopg. |
| SQL migrations, source loader and tests | Keep source IDs, vector dimensions, BM25 statistics, exact literals and target scoping verifiable after refreshes. |

- Test source IDs, tool parameters, BM25, FAISS IDs, action gating, technical
  literals and target isolation against live PostgreSQL. Run a full scripted
  graph without probing an external target.
- Complete semantic CVE/CWE coverage requires finishing the embedding
  backfill for all 262,463 public-source documents. Exact/BM25 already cover
  every imported source document. Check vector counts by source before
  claiming full semantic coverage.
- A source refresh invalidates changed embeddings. Rebuild BM25, backfill
  vectors, then restart the runner to reconstruct FAISS. A model or prefix
  protocol change requires a complete vector rebuild under a new model ID.
- Do not push the database, source archives, model files, credentials or a
  FAISS snapshot. Commit only code, schema, migration seed, plans and tests.
