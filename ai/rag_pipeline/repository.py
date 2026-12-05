"""PostgreSQL source of truth for knowledge and runtime evidence."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Sequence
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row


_TS_LEXEME = re.compile(r"'((?:''|[^'])+)':([0-9A-D,]+)")
_CVE = re.compile(r"(?i)\bCVE-(?:201[5-9]|202[0-5])-\d{4,}\b")
_CWE = re.compile(r"(?i)\bCWE-\d+\b")


def scope_from_target(target: dict[str, Any]) -> str:
    """Partition previous runtime evidence by destination, without URL credentials."""
    if target.get("url"):
        parsed = urlsplit(str(target["url"]))
        if parsed.hostname:
            return f"{parsed.scheme.lower()}://{parsed.hostname.lower()}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
    return "request_file:" + str(target.get("request_file", ""))


@dataclass(frozen=True)
class KnowledgeHit:
    document_id: str
    row_id: int
    source_kind: str
    source_id: str
    title: str
    body: str
    source_url: str
    score: float
    score_type: str
    tool_name: str | None = None
    category: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def lexeme_counts(tsvector_text: str) -> dict[str, int]:
    """Count PostgreSQL tsvector positions, using its quoted text representation."""
    return {word.replace("''", "'"): len(positions.split(","))
            for word, positions in _TS_LEXEME.findall(tsvector_text)}


class KnowledgeRepository:
    def __init__(self, dsn: str | None = None):
        dsn = dsn or os.environ.get("PWN_AI_KB_DSN")
        if not dsn:
            raise RuntimeError("PWN_AI_KB_DSN is required for PostgreSQL knowledgebase access")
        try:
            self.conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row,
                                        connect_timeout=5)
        except psycopg.OperationalError as exc:
            distro = os.environ.get("PWN_AI_KB_WSL_DISTRO")
            if sys.platform != "win32" or not distro or exc.sqlstate is not None:
                raise
            # A local WSL database is dormant until its distro starts. Keep the
            # distro alive after the launcher returns; an existing instance is
            # used directly and never starts a second keeper.
            subprocess.Popen(["wsl.exe", "-d", distro, "--", "sleep", "infinity"],
                             creationflags=subprocess.CREATE_NO_WINDOW,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for attempt in range(30):
                time.sleep(0.5)
                try:
                    self.conn = psycopg.connect(dsn, autocommit=True,
                                                row_factory=dict_row, connect_timeout=2)
                    break
                except psycopg.OperationalError:
                    if attempt == 29:
                        raise RuntimeError(f"PostgreSQL did not start in WSL distro {distro!r}")
        self.conn.execute("SET statement_timeout = '30s'")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "KnowledgeRepository":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def require_ready(self) -> int:
        audit = self.conn.execute("""
            SELECT to_regclass('kb.vector_index_builds') IS NOT NULL AS builds,
                   to_regclass('kb.retrieval_logs') IS NOT NULL AS logs
        """).fetchone()
        if not audit["builds"] or not audit["logs"]:
            raise RuntimeError("PostgreSQL retrieval audit tables are missing; run migrations/006_retrieval_observability.sql")
        row = self.conn.execute("""
            SELECT (SELECT count(*) FROM kb.tool_documents) AS n,
                   (SELECT record_count FROM kb.source_imports
                    WHERE source_key = 'tool-docs-v1') AS expected,
                   (SELECT count(*) FROM kb.documents) AS documents,
                   (SELECT document_count FROM kb.bm25_corpus
                    WHERE corpus_key = 'all') AS lexical_documents,
                   (SELECT count(*) FROM kb.bm25_counted_documents) AS counted_documents
        """).fetchone()
        if not row or row["n"] < 1 or row["n"] != row["expected"]:
            raise RuntimeError("PostgreSQL tool-document import is incomplete")
        if row["documents"] != row["lexical_documents"] or row["documents"] != row["counted_documents"]:
            raise RuntimeError("PostgreSQL BM25 statistics are stale; rebuild migrations/003_bm25.sql")
        return int(row["n"])

    @staticmethod
    def _hit(row: dict[str, Any], score: float, score_type: str) -> KnowledgeHit:
        return KnowledgeHit(
            document_id=row["document_id"], row_id=row["row_id"],
            source_kind=row["source_kind"], source_id=row["source_id"],
            title=row["title"], body=row["body"], source_url=row["source_url"],
            tool_name=row.get("tool_name"), category=row.get("category"),
            score=float(score), score_type=score_type,
            metadata=row.get("metadata") or {},
        )

    def tool_documents(self, tool_name: str) -> list[KnowledgeHit]:
        rows = self.conn.execute("""
            SELECT d.*, t.tool_name, t.category FROM kb.tool_documents t
            JOIN kb.documents d USING (document_id)
            WHERE t.tool_name = %s ORDER BY t.position
        """, (tool_name,)).fetchall()
        return [self._hit(row, 1.0, "exact_tool") for row in rows]

    def documents_by_row_ids(self, ids: Sequence[int], *, target_scope: str | None = None,
                             source_kinds: Sequence[str] | None = None) -> list[KnowledgeHit]:
        if not ids:
            return []
        rows = self.conn.execute("""
            SELECT d.*, t.tool_name, t.category FROM kb.documents d
            LEFT JOIN kb.tool_documents t USING (document_id)
            LEFT JOIN kb.runtime_documents r USING (document_id)
            WHERE d.row_id = ANY(%s) AND (%s::text[] IS NULL OR d.source_kind = ANY(%s))
              AND (r.document_id IS NULL OR r.target_scope = %s)
        """, (list(ids), list(source_kinds) if source_kinds else None,
              list(source_kinds) if source_kinds else None, target_scope)).fetchall()
        by_id = {row["row_id"]: row for row in rows}
        return [self._hit(by_id[row_id], 0.0, "candidate") for row_id in ids if row_id in by_id]

    def embeddings(self, model_id: str) -> tuple[int, list[tuple[int, list[float]]]]:
        model = self.conn.execute("""
            SELECT dimensions FROM kb.embedding_models WHERE model_id = %s
        """, (model_id,)).fetchone()
        if model is None:
            raise LookupError(f"Embedding model {model_id!r} is not registered")
        rows = self.conn.execute("""
            SELECT d.row_id, e.embedding::text AS embedding
            FROM kb.document_embeddings e JOIN kb.documents d USING (document_id)
            WHERE e.model_id = %s AND e.content_sha256 = d.content_sha256
            ORDER BY d.row_id
        """, (model_id,)).fetchall()
        vectors = [(row["row_id"], json.loads(row["embedding"])) for row in rows]
        return int(model["dimensions"]), vectors

    def embedding_dimensions(self, model_id: str) -> int:
        row = self.conn.execute("SELECT dimensions FROM kb.embedding_models WHERE model_id = %s",
                                (model_id,)).fetchone()
        if row is None:
            raise LookupError(f"Embedding model {model_id!r} is not registered")
        return int(row["dimensions"])

    def embedded_count(self, model_id: str, source_kind: str) -> int:
        row = self.conn.execute("""
            SELECT count(*) AS n FROM kb.document_embeddings e
            JOIN kb.documents d USING (document_id)
            WHERE e.model_id = %s AND d.source_kind = %s
              AND e.content_sha256 = d.content_sha256
        """, (model_id, source_kind)).fetchone()
        return int(row["n"])

    def document_count(self, source_kind: str) -> int:
        row = self.conn.execute(
            "SELECT count(*) AS n FROM kb.documents WHERE source_kind = %s",
            (source_kind,)).fetchone()
        return int(row["n"])

    def model_digest(self, model_id: str) -> str | None:
        row = self.conn.execute("SELECT model_digest FROM kb.embedding_models WHERE model_id = %s",
                                (model_id,)).fetchone()
        if row is None:
            raise LookupError(f"Embedding model {model_id!r} is not registered")
        return row["model_digest"]

    def embedding_protocol(self, model_id: str) -> str | None:
        row = self.conn.execute("SELECT embedding_protocol FROM kb.embedding_models WHERE model_id = %s",
                                (model_id,)).fetchone()
        if row is None:
            raise LookupError(f"Embedding model {model_id!r} is not registered")
        return row["embedding_protocol"]

    def iter_embedding_batches(self, model_id: str, batch_size: int = 512):
        """Stream rows so a large NVD index does not duplicate all vectors in RAM."""
        with self.conn.transaction():
            with self.conn.cursor(name="kb_faiss_build") as cursor:
                cursor.execute("""
                    SELECT d.row_id, d.source_kind, d.content_sha256,
                           e.embedding::text AS embedding
                    FROM kb.document_embeddings e JOIN kb.documents d USING (document_id)
                    WHERE e.model_id = %s AND e.content_sha256 = d.content_sha256
                    ORDER BY d.row_id
                """, (model_id,))
                while rows := cursor.fetchmany(batch_size):
                    yield [(row["row_id"], row["source_kind"], row["content_sha256"],
                            row["embedding"]) for row in rows]

    def record_index_build(self, model_id: str, *, dimensions: int, vector_count: int,
                           corpus_sha256: str, source_counts: dict[str, int]) -> None:
        digest = self.model_digest(model_id)
        protocol = self.embedding_protocol(model_id)
        if not digest or not protocol:
            raise ValueError("Embedding model digest and protocol must be pinned")
        self.conn.execute("""
            INSERT INTO kb.vector_index_builds
              (engine, model_id, model_digest, embedding_protocol, dimensions,
               vector_count, corpus_sha256, source_counts)
            VALUES ('faiss', %s, %s, %s, %s, %s, %s, %s::jsonb)
        """, (model_id, digest, protocol, dimensions, vector_count,
              corpus_sha256, json.dumps(source_counts)))

    def record_retrieval(self, query: str, *, mode: str, source_kinds: Sequence[str],
                         target_scope: str | None, hits: Sequence[KnowledgeHit],
                         semantic_engine: str | None, latency_ms: float) -> None:
        encoded = query.encode("utf-8")
        self.conn.execute("""
            INSERT INTO kb.retrieval_logs
              (query_sha256, query_length, retrieval_mode, source_kinds,
               target_scope, result_document_ids, semantic_engine, latency_ms)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """, (hashlib.sha256(encoded).hexdigest(), len(encoded), mode,
              list(source_kinds), target_scope, [hit.document_id for hit in hits],
              semantic_engine, max(0.0, latency_ms)))

    def vector_search(self, model_id: str, vector: Sequence[float], *,
                      target_scope: str | None = None,
                      source_kinds: Sequence[str] | None = None,
                      limit: int = 10) -> list[KnowledgeHit]:
        """Exact pgvector fallback, with the same hydration and scope as FAISS."""
        dimensions = self.embedding_dimensions(model_id)
        if len(vector) != dimensions or not all(math.isfinite(float(value)) for value in vector):
            raise ValueError("Query embedding dimensions or values are invalid")
        if not any(float(value) for value in vector):
            raise ValueError("Query embedding is zero")
        literal = "[" + ",".join(format(float(value), ".9g") for value in vector) + "]"
        allowed = list(source_kinds) if source_kinds else None
        rows = self.conn.execute("""
            SELECT d.*, t.tool_name, t.category,
                   e.embedding <=> %s::vector AS distance
            FROM kb.document_embeddings e
            JOIN kb.documents d USING (document_id)
            LEFT JOIN kb.tool_documents t USING (document_id)
            LEFT JOIN kb.runtime_documents r USING (document_id)
            WHERE e.model_id = %s AND e.content_sha256 = d.content_sha256
              AND (%s::text[] IS NULL OR d.source_kind = ANY(%s))
              AND (r.document_id IS NULL OR r.target_scope = %s)
            ORDER BY e.embedding <=> %s::vector, d.document_id LIMIT %s
        """, (literal, model_id, allowed, allowed, target_scope, literal, limit)).fetchall()
        return [self._hit(row, 1.0 - row["distance"], "pgvector_cosine") for row in rows]

    def exact_search(self, query: str, *, target_scope: str | None = None,
                     source_kinds: Sequence[str] | None = None, limit: int = 10) -> list[KnowledgeHit]:
        if not query.strip():
            return []
        allowed = list(source_kinds) if source_kinds else None
        ids = [identifier.upper() for identifier in _CVE.findall(query)]
        ids += [identifier.upper() for identifier in _CWE.findall(query)]
        if ids:
            rows = self.conn.execute("""
                SELECT d.*, t.tool_name, t.category FROM kb.documents d
                LEFT JOIN kb.tool_documents t USING (document_id)
                WHERE d.document_id = ANY(%s)
                  AND (%s::text[] IS NULL OR d.source_kind = ANY(%s))
                ORDER BY d.source_kind, d.document_id LIMIT %s
            """, (ids, allowed, allowed, limit)).fetchall()
            if rows:
                return [self._hit(row, 1.0, "exact_id") for row in rows]
        # Literal substring matching keeps punctuation in flags, paths, parameters,
        # error strings and payloads. pg_trgm accelerates selective terms.
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.conn.execute("""
            SELECT d.*, t.tool_name, t.category FROM kb.documents d
            LEFT JOIN kb.tool_documents t USING (document_id)
            LEFT JOIN kb.runtime_documents r USING (document_id)
            WHERE d.body LIKE %s ESCAPE '\\'
              AND (%s::text[] IS NULL OR d.source_kind = ANY(%s))
              AND (r.document_id IS NULL OR r.target_scope = %s)
            ORDER BY CASE WHEN d.source_kind = 'tool_doc' THEN 0 ELSE 1 END,
                     d.document_id LIMIT %s
        """, (f"%{escaped}%", allowed, allowed, target_scope, limit)).fetchall()
        return [self._hit(row, 1.0, "exact_literal") for row in rows]

    def lexical_candidates(self, query: str, *, target_scope: str | None = None,
                           source_kinds: Sequence[str] | None = None,
                           tool_filter: str | None = None,
                           limit: int = 300) -> tuple[list[tuple[KnowledgeHit, dict[str, int]]], dict[str, int], int, float]:
        allowed = list(source_kinds) if source_kinds else None
        terms = self.conn.execute(
            "SELECT tsvector_to_array(to_tsvector('english', %s)) AS terms", (query,)
        ).fetchone()["terms"]
        if not terms:
            return [], {}, 0, 0.0
        or_query = " | ".join("'" + term.replace("'", "''") + "'" for term in terms)
        rows = self.conn.execute("""
            SELECT d.*, d.search_tsv::text AS vector_text, t.tool_name, t.category
            FROM kb.documents d LEFT JOIN kb.tool_documents t USING (document_id)
            LEFT JOIN kb.runtime_documents r USING (document_id)
            WHERE d.search_tsv @@ to_tsquery('english', %s)
              AND (%s::text[] IS NULL OR d.source_kind = ANY(%s))
              AND (%s::text IS NULL OR t.tool_name = %s)
              AND (r.document_id IS NULL OR r.target_scope = %s)
            ORDER BY ts_rank_cd(d.search_tsv, to_tsquery('english', %s)) DESC,
                     d.document_id LIMIT %s
        """, (or_query, allowed, allowed, tool_filter, tool_filter,
              target_scope, or_query, limit)).fetchall()
        stats = self.conn.execute("""
            SELECT term, document_frequency FROM kb.bm25_terms WHERE term = ANY(%s)
        """, (terms,)).fetchall()
        corpus = self.conn.execute("""
            SELECT document_count, total_length FROM kb.bm25_corpus WHERE corpus_key = 'all'
        """).fetchone()
        if corpus is None or corpus["document_count"] < 1:
            raise RuntimeError("BM25 corpus statistics are missing; run migrations/003_bm25.sql")
        df = {row["term"]: row["document_frequency"] for row in stats}
        avgdl = corpus["total_length"] / corpus["document_count"]
        return [(self._hit(row, 0.0, "bm25_candidate"), lexeme_counts(row["vector_text"]))
                for row in rows], df, int(corpus["document_count"]), float(avgdl)

    def add_runtime_document(self, *, kind: str, session_id: str, target_scope: str,
                             task_id: str, body: str, title: str, source_ref: str,
                             details: dict[str, Any] | None = None) -> str:
        if kind not in {"scan", "evidence"}:
            raise ValueError("Runtime knowledge kind must be scan or evidence")
        if not all((session_id, target_scope, task_id, body.strip())):
            raise ValueError("Runtime knowledge requires session, target, task and body")
        document_id = f"{kind}:{session_id}:{task_id}"
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        with self.conn.transaction():
            self.conn.execute("""
                INSERT INTO kb.documents (document_id, source_kind, source_id, title,
                                          body, source_url, content_sha256, metadata)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                ON CONFLICT (document_id) DO NOTHING
            """, (document_id, kind, document_id, title, body, source_ref, digest,
                  json.dumps(details or {})))
            self.conn.execute("""
                INSERT INTO kb.runtime_documents
                    (document_id, record_kind, session_id, target_scope, task_id, source_ref, details)
                VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)
                ON CONFLICT (document_id) DO NOTHING
            """, (document_id, kind, session_id, target_scope, task_id,
                  source_ref, json.dumps(details or {})))
            # The document is immutable by ID. Count only a new entry.
            row = self.conn.execute("""
                SELECT search_tsv::text AS vector_text, content_sha256
                FROM kb.documents WHERE document_id = %s
            """, (document_id,)).fetchone()
            if row["content_sha256"].strip() != digest:
                raise ValueError(f"Runtime document ID {document_id!r} already has different content")
            runtime_row = self.conn.execute("""
                SELECT target_scope FROM kb.runtime_documents WHERE document_id = %s
            """, (document_id,)).fetchone()
            if runtime_row["target_scope"] != target_scope:
                raise ValueError("Runtime document target scope changed for an existing ID")
            # Statistics are rebuilt after bulk imports; a separate bookkeeping
            # table prevents duplicate increments on a repeated session event.
            counted = self.conn.execute("""
                INSERT INTO kb.bm25_counted_documents(document_id) VALUES (%s)
                ON CONFLICT DO NOTHING RETURNING document_id
            """, (document_id,)).fetchone()
            if counted:
                counts = lexeme_counts(row["vector_text"])
                for term, frequency in counts.items():
                    self.conn.execute("""
                        INSERT INTO kb.bm25_terms(term, document_frequency, total_frequency)
                        VALUES (%s, 1, %s)
                        ON CONFLICT (term) DO UPDATE SET
                          document_frequency = kb.bm25_terms.document_frequency + 1,
                          total_frequency = kb.bm25_terms.total_frequency + EXCLUDED.total_frequency
                    """, (term, frequency))
                self.conn.execute("""
                    UPDATE kb.bm25_corpus SET document_count = document_count + 1,
                        total_length = total_length + %s WHERE corpus_key = 'all'
                """, (sum(counts.values()),))
        return document_id

    def upsert_embedding(self, document_id: str, model_id: str,
                         vector: Sequence[float]) -> int:
        row = self.conn.execute("""
            SELECT row_id, content_sha256 FROM kb.documents WHERE document_id = %s
        """, (document_id,)).fetchone()
        if row is None:
            raise LookupError(f"No document {document_id!r}")
        literal = "[" + ",".join(format(float(value), ".9g") for value in vector) + "]"
        self.conn.execute("""
            INSERT INTO kb.document_embeddings
              (model_id, document_id, content_sha256, embedding)
            VALUES (%s, %s, %s, %s::vector)
            ON CONFLICT (model_id, document_id) DO UPDATE SET
              content_sha256 = EXCLUDED.content_sha256,
              embedding = EXCLUDED.embedding
        """, (model_id, document_id, row["content_sha256"], literal))
        return int(row["row_id"])
