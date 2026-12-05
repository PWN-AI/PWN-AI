"""Resumable PostgreSQL pgvector backfill using task-aware embeddings.

PostgreSQL remains authoritative; the runner rebuilds its FAISS index from
these rows. Re-running the command only embeds missing or changed documents.
"""

from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

from ai.config.env_loader import load_project_env
from ai.llm.openai_client import load_model_config
from ai.rag_pipeline.semantic import EmbeddingClient, embedder_from_config


SOURCE_KINDS = ("nvd_cve", "mitre_cwe", "scan", "evidence", "tool_doc")


def _check_model(conn: psycopg.Connection, embedder: EmbeddingClient) -> None:
    fingerprint = embedder.digest()
    row = conn.execute("""
        SELECT dimensions, model_digest, embedding_protocol
        FROM kb.embedding_models WHERE model_id = %s
    """, (embedder.model_id,)).fetchone()
    if row is None:
        raise LookupError("Register the configured embedding model before backfill")
    if (int(row[0]) != embedder.dimensions or row[1] != fingerprint
            or row[2] != embedder.protocol):
        raise ValueError("Registered embedding contract differs from configuration")
    embedder.expected_digest = fingerprint


def backfill(conn: psycopg.Connection, embedder: EmbeddingClient,
             *, source_kinds: tuple[str, ...], batch_size: int = 96,
             workers: int = 1, max_documents: int | None = None) -> int:
    if (not 1 <= batch_size <= getattr(embedder, "batch_size_limit", 96)
            or not 1 <= workers <= getattr(embedder, "max_workers", 16)
            or not source_kinds or not set(source_kinds).issubset(SOURCE_KINDS)):
        raise ValueError("Invalid batch size, worker count or source kind")
    _check_model(conn, embedder)
    last_id, count = 0, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            remaining = max_documents - count if max_documents is not None else batch_size * workers
            if remaining <= 0:
                break
            rows = conn.execute("""
                SELECT d.row_id, d.document_id, d.body, d.content_sha256
                FROM kb.documents d LEFT JOIN kb.document_embeddings e
                  ON e.model_id = %s AND e.document_id = d.document_id
                WHERE d.row_id > %s AND d.source_kind = ANY(%s)
                  AND (e.document_id IS NULL OR e.content_sha256 <> d.content_sha256)
                ORDER BY d.row_id LIMIT %s
            """, (embedder.model_id, last_id, list(source_kinds),
                  min(batch_size * workers, remaining))).fetchall()
            if not rows:
                break
            chunks = [rows[index:index + batch_size]
                      for index in range(0, len(rows), batch_size)]
            futures = [pool.submit(embedder.embed, [row[2][:12000] for row in chunk],
                                   task="document") for chunk in chunks]
            for chunk, future in zip(chunks, futures):
                vectors = future.result()
                if vectors.shape != (len(chunk), embedder.dimensions):
                    raise ValueError("Embedding response dimensions changed")
                values = []
                for row, vector in zip(chunk, vectors):
                    literal = "[" + ",".join(format(float(value), ".9g") for value in vector) + "]"
                    values.append((embedder.model_id, row[1], row[3], literal))
                with conn.transaction():
                    with conn.cursor() as cursor:
                        cursor.executemany("""
                            INSERT INTO kb.document_embeddings
                              (model_id, document_id, content_sha256, embedding)
                            VALUES (%s, %s, %s, %s::vector)
                            ON CONFLICT (model_id, document_id) DO UPDATE SET
                              content_sha256 = EXCLUDED.content_sha256,
                              embedding = EXCLUDED.embedding
                        """, values)
                count += len(chunk)
            last_id = rows[-1][0]
            print(f"Embedded {count} documents (through row_id {last_id})", flush=True)
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="ai/config/models.yaml")
    parser.add_argument("--batch-size", type=int, default=96)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--source-kind", choices=SOURCE_KINDS, action="append",
                        dest="source_kinds")
    parser.add_argument("--max-documents", type=int)
    args = parser.parse_args()
    project_root = Path(__file__).resolve().parents[2]
    load_project_env(project_root)
    dsn = os.environ.get("PWN_AI_KB_DSN")
    if not dsn:
        raise RuntimeError("PWN_AI_KB_DSN is required")
    cfg = load_model_config(project_root / args.config)
    embedder = embedder_from_config(cfg, bulk=True)
    with psycopg.connect(dsn, autocommit=True) as conn:
        count = backfill(conn, embedder,
                         source_kinds=tuple(args.source_kinds or SOURCE_KINDS),
                         batch_size=args.batch_size, workers=args.workers,
                         max_documents=args.max_documents)
    print(f"Backfill complete: {count} new embeddings")


if __name__ == "__main__":
    main()
