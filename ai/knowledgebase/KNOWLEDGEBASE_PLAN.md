# Knowledgebase build plan

## Goal and exact source scope

Create a PostgreSQL knowledgebase outside the Git checkout, with pgvector
available for later embedding storage. Import only the NVD JSON 2.0 CVE-ID
year feeds **2015–2025 inclusive** and MITRE's pinned comprehensive CWE 5.0
XML. Preserve the existing tool-document service while relocating every
`ai/rag` import and path to `ai/knowledgebase`. The later semantic RAG
implementation is specified separately in `RAG_MIGRATION_PLAN.md`.

## Ordered implementation and verification

1. **Inventory and baseline.** Map all `ai/rag` imports, config paths, index
   files, and tool-document tests. Preserve the original FAISS index and 23
   document records during the path migration.
2. **Prepare storage.** Use PostgreSQL 17 in Debian WSL and install the
   `vector` extension. Create `pwnai_knowledgebase` outside Git and apply
   `schema.sql` as the database owner. Keep source tables, searchable documents,
   source manifests, model metadata, and embeddings in the `kb` schema.
3. **Acquire and verify sources.** Fetch each NVD annual META first, then the
   corresponding ZIP only when its uncompressed SHA-256 differs from the
   imported source. Verify the JSON against the META digest and size. Fetch
   the pinned MITRE CWE XML ZIP, verify the declared XML version, compute both
   archive and XML hashes, and retain source URLs and hashes in the database.
4. **Load atomically.** Import CWE entries, relationships, and external
   references. Stream each NVD year independently, verify its `totalResults`,
   and reject a CVE whose ID year differs from the feed. Store complete NVD
   JSONB records and complete CWE entry XML alongside indexed IDs, status,
   dates, English text, CVE→CWE labels, and CVE reference URLs. Replace one
   source only in a transaction, so failed loads leave prior data intact.
5. **Arrange retrieval.** Give CVE and CWE IDs direct primary-key lookup;
   index CVE year/date/status, weakness labels, and document full text. Keep
   canonical document IDs and source URLs for citation. Add pgvector-backed
   embedding storage with model dimension and content-hash checks, while
   leaving it empty until a model and FAISS/TurboVec retriever are chosen.
6. **Move the service path.** Move the existing `ai/rag` package and index to
   `ai/knowledgebase`. Update all Python imports, config/default paths, tests,
   and CLI module references. Verify the moved index loads and that tool
   identities remain authoritative.
7. **Validate the corpus and project.** Run `verify.sql`, compare per-year
   counts to the import manifest, inspect representative CVE/CWE lookups,
   verify pgvector works, and run the full existing test suite. Rerun the
   loader to prove unchanged sources are skipped without changing the corpus.
8. **Clean and publish.** Remove temporary ZIP/XML/JSON downloads. Ignore
   future local data and database dumps. Commit the schema, loader, manifest,
   relocated service code, tests, and these plans on `AI-development`; push
   that branch. The database and source archives are too large for Git and
   remain local.

## Exit conditions

- Exactly 11 NVD year-source records and one MITRE CWE source record, each
  with a digest and count; no CVE outside ID years 2015–2025.
- The NVD total equals the sum of the 11 yearly feed counts; each CVE and CWE
  has a citable document; all index and extension checks pass.
- No live Python/config reference points to `ai/rag`; the existing tool-doc
  tests pass after relocation.
- No database directory, dump, NVD/CWE archive, or credential is committed.

The PostgreSQL corpus is ready as source storage at this exit point. Full
agent retrieval from it is the next migration stage, not a claim of this one.
