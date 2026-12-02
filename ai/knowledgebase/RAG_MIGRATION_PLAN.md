# RAG service migration plan

## Current behavior and migration boundary

The existing tool-document RAG has 23 checked-in chunks and a small FAISS
index. `session_controller.run_session()` initializes that index at startup
using the configured Ollama embedding model, then passes `ToolRetriever` to
`ImplementorCompiler`. The implementor must retrieve authoritative tool
documentation before a tool action can execute. Retrieval failures stop
execution. This safety behavior must remain intact while adding NVD/CWE
knowledge.

The `ai/rag` package and all imports/configuration that named it have already
been moved to `ai/knowledgebase`. This is a path migration, with the existing
tool-document RAG still running. The PostgreSQL corpus is a new source layer;
it is **not yet** wired into the agent. The remaining steps below are for the
subsequent semantic RAG implementation.

## 1. Establish a behavioral baseline

1. Run the entire `ai/tests` suite and a local session with a working Ollama
   embedding endpoint. Capture results for `retrieve_tool_info`,
   `retrieve_args`, `retrieve_all_for_tool`, tool eligibility, missing docs,
   and retrieval failure. Record the query, returned tool identities, order,
   score, and action decision for representative SQLi, command injection,
   nuclei/XSS, and brute-force requests.
2. Record the existing index's model, dimension, and document hash. The
   checked-in metadata says `nomic-embed-text`, 768 dimensions, while the
   default config says `nomic-embed-text:latest`; resolve and pin the exact
   model/version before re-embedding. Current `ToolVectorStore.load()` does
   not reject a model mismatch, so matching filenames alone is insufficient.
3. Preserve the baseline fixture and a rollback commit. Stop if existing tool
   document behavior is already failing; fix that baseline before comparing a
   new retriever.

## 2. Define a single source and retrieval contract

1. Keep PostgreSQL as the canonical store for source records, document text,
   provenance, model metadata, and embeddings. Do not store a second mutable
   copy of source truth in FAISS/TurboVec files. A retriever index is a
   rebuildable projection identified by source-manifest hash, model ID,
   content hash, dimension, and build timestamp.
2. Define typed results with `document_id`, source kind/ID, original URL,
   source version, content hash, score and score type, and retrieved text.
   Preserve `RetrievedDocumentation.tools` as an authoritative set derived
   **only from tool-document records**. NVD/CWE text must never grant tool
   execution eligibility, even when it mentions a tool name.
3. Move the 23 tool documents into a dedicated `tool_docs` collection/table
   with stable IDs and the same category and text. Keep exact-tool retrieval
   deterministic and complete; semantic top-k alone is insufficient for
   `retrieve_all_for_tool`. Keep the public retriever methods and formatting
   compatible until all callers are migrated.
4. Use explicit source filters: tool docs for implementor action preparation;
   NVD/CWE for vulnerability background. Keep CVE-ID exact lookup and CWE-ID
   exact lookup ahead of approximate semantic search. Keep withdrawn/rejected
   NVD status visible and show NVD-CWE-NoInfo/Other as unmapped values, never
   as MITRE weakness definitions.

## 3. Build and choose the semantic index

1. Select and pin one embedding model and output dimension. Normalize vectors
   consistently if cosine/inner-product search is chosen. Embed deterministic
   chunks of source text with overlap based on actual token limits, retaining
   `document_id`, chunk ordinal, source URL, version, and content hash. Start
   with the canonical documents already in `kb.documents`; add chunk tables
   only after measuring whether CWE extended descriptions need splitting.
2. Write vectors into `kb.document_embeddings` (or a versioned chunk embedding
   table if chunking is necessary). Check model dimension, finite values,
   content hash, and source row presence on every write. Refresh only changed
   content and invalidate stale embeddings. Never serve a mixed model build.
3. Compare FAISS and the in-process `turbovec` library against exact pgvector
   nearest-neighbor results on this corpus. Use the same embeddings, query set,
   filters, top-k, hardware, and memory budget. Measure Recall@k, p50/p95
   latency, startup time, build time, disk/RAM, and update/delete behavior.
   TurboVec's 2/4-bit quantization is lossy and its project notes linear scan
   cost; its own benchmarks are not a substitute for local acceptance tests.
   Choose the backend based on these results and pin its version. This plan
   refers to the Python/Rust `turbovec` index, not the separate PostgreSQL
   `pg_turbovec` extension.
4. Export an ID-mapped index from a consistent PostgreSQL snapshot. Build to
   a temporary path, verify counts/hash/recall, then atomically publish it.
   On startup compare manifest and DB state; fail closed or rebuild when stale.
   Store local index files outside Git. Query PostgreSQL for authoritative
   content/citations after receiving candidate IDs.

## 4. Replace all runtime wiring

1. Add a database configuration section with a connection URL supplied via
   environment variable, timeouts, pool limits, and a read-only application
   role. The present WSL peer-auth loader connection is local only; Windows
   and deployments need explicit TCP connectivity and credential handling.
2. Replace `ToolVectorStore`/`ensure_index_ready` in
   `ai/knowledgebase/vector_store.py`, `ingest.py`, and
   `ai/orchestration/session_controller.py` with the new repository, embedder,
   and retriever abstractions. Update `ToolRetriever` methods in
   `ai/knowledgebase/retriever.py` and both consumers,
   `ai/agents/implementor/compiler.py` and `ai/agents/react_agent.py`.
   Keep startup's mandatory-documentation check and clear failure messages.
3. Replace the legacy `rag.persist_dir` setting and documentation with DB and
   local-index settings. Search the whole repository for old paths, package
   imports, filenames, tests, CLI examples, and environment variables.
   Remove legacy index artifacts and the temporary compatibility code only
   when the replacement passes all gates.
4. For NVD/CWE answers, use hybrid retrieval: exact CVE/CWE IDs first,
   PostgreSQL full-text and structured filters second, semantic candidates
   third, then a bounded reranker if needed. Enforce source/year/status
   filters before ranking. Return source URLs and versions with the answer;
   do not present a semantic score as evidence of factual correctness.

## 5. Validate, roll out, and maintain

1. Run existing tests unchanged plus contract tests for each retrieval action,
   completeness of exact-tool docs, model mismatch, empty/stale index,
   database outage, stale content hash, and no tool eligibility from NVD/CWE.
   Add integration tests against a disposable PostgreSQL+pgvector database.
2. Verify all 11 NVD feed counts against their `totalResults` and META hashes;
   verify CWE version/entity counts and a sample of CVE→CWE joins, references,
   status changes, ID lookup, and original URLs. Compare answer citations to
   source records. Test a real local end-to-end session using the new backend.
3. Keep a release switch between the verified old and new retrievers while
   shadowing representative queries. Cut over only after no action-gate
   regression and agreed relevance/latency targets; retain a rollback path
   until the new flow has passed live use. Do not silently fall back to
   unsupported tool actions on database or index errors.
4. Refresh only the 2015–2025 NVD ID-year feeds using META checks. Historical
   entries change after publication, so re-import an updated yearly feed in a
   transaction and rebuild only affected embeddings/index entries. Upgrade
   the pinned CWE version deliberately, with count/link checks. Back up the
   database before refreshes and test restore separately. Never commit feed
   archives, dumps, credentials, or large index files.

## Acceptance criteria

- No `ai/rag` package reference remains, and all existing tool-document
  retrieval and action gates work with the new path and then the new backend.
- Exact CVE/CWE queries return the correct canonical record with source URL;
  date/year filters use the intended CVE-ID year and UTC timestamps.
- Only verified, matching-model embeddings are searched; index and database
  document IDs/counts agree; stale indexes and outages fail visibly.
- Benchmark-selected semantic search meets agreed relevance and p95 latency
  targets on representative queries, with direct source records for citations.
- The full test suite and a real end-to-end local session pass before rollout.
