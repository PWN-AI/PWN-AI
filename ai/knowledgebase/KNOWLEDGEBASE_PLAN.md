# Knowledgebase migration plan

1. **Verify scope and provenance.** Import only NVD CVE-ID years 2015–2025
   and MITRE CWE 5.0. Check source hashes, record counts and versions. Keep
   complete raw records, links, statuses, dates and source URLs in PostgreSQL.
   Refresh yearly feeds transactionally; keep archives and dumps outside Git.
2. **Build canonical storage.** Apply `schema.sql` and
   `migrations/002_rag_runtime.sql`. Retain primary-key CVE/CWE lookup,
   pgvector model/dimension/hash guards, ordered tool IDs, target-scoped
   runtime records, full-text and trigram indexes. Import the 23 versioned
   tool chunks with `migrate_tool_docs.py`.
3. **Prepare retrieval.** Apply `migrations/003_bm25.sql` after bulk loads,
   `migrations/005_embedding_digest.sql` before embedding, and
   `migrations/006_retrieval_observability.sql` before starting the runner.
   Generate compatible 768-dimensional vectors with the model digest and
   document/query task prefixes pinned by the resumable backfill.
   Keep FAISS as an in-memory projection; resolve candidate IDs back to
   PostgreSQL for authoritative text and provenance.
4. **Cut over and verify.** Wire the runner and agent to `ai/rag_pipeline`.
   Remove the checked-in index and relocated retriever code. Check exact
   source IDs, ordered tool parameters, technical literals, BM25, FAISS ID
   mapping, target isolation, execution gating and scan capture. Run the full
   suite, `verify.sql`, `verify_embeddings.sql` after backfill, and a
   fixture-controlled graph against PostgreSQL.

Git holds schema, code and migration inputs only. A fresh clone must run the
imports and embedding backfill; the local database is not pushed.
