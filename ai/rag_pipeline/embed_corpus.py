"""Resumable pgvector backfill from PostgreSQL documents using Ollama embeddings.

The database remains authoritative. This process stores embeddings in pgvector;
the runner builds a read-only FAISS candidate index in memory on startup.
"""

from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

from ai.config.env_loader import load_project_env
from ai.rag_pipeline.semantic import EMBEDDING_PROTOCOL, OllamaEmbedder


SOURCE_KINDS = ("nvd_cve", "mitre_cwe", "scan", "evidence", "tool_doc")


def backfill(conn: psycopg.Connection, embedder: OllamaEmbedder,
             *, source_kinds: tuple[str, ...], batch_size: int = 32,
             workers: int = 1,
             max_documents: int | None = None) -> int:
    if batch_size < 1 or not 1 <= workers <= 16 or not set(source_kinds).issubset(SOURCE_KINDS):
        raise ValueError("Invalid batch size or source kind")
    model = conn.execute("SELECT dimensions, model_digest, embedding_protocol FROM kb.embedding_models WHERE model_id = %s",
                         (embedder.model,)).fetchone()
    if model is None:
        raise LookupError(f"Register embedding model {embedder.model!r} in kb.embedding_models first")
    dimension = int(model[0])
    current_digest = embedder.digest()
    if model[1] and model[1] != current_digest:
        raise ValueError("Ollama model digest changed; choose a new model ID before backfilling")
    if model[2] and model[2] != EMBEDDING_PROTOCOL:
        raise ValueError("Embedding prefix protocol changed; choose a new model ID")
    if not model[1] or not model[2]:
        existing = conn.execute("SELECT count(*) FROM kb.document_embeddings WHERE model_id = %s",
                                (embedder.model,)).fetchone()[0]
        if existing:
            raise ValueError("Existing embeddings lack a pinned digest or prefix protocol")
        conn.execute("""UPDATE kb.embedding_models
                        SET model_digest = %s, embedding_protocol = %s WHERE model_id = %s""",
                     (current_digest, EMBEDDING_PROTOCOL, embedder.model))
    embedder.expected_digest = current_digest
    embedder._verified_digest = True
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
            """, (embedder.model, last_id, list(source_kinds),
                  min(batch_size * workers, remaining))).fetchall()
            if not rows:
                break
            chunks = [rows[index:index + batch_size]
                      for index in range(0, len(rows), batch_size)]
            futures = [pool.submit(embedder.embed, [row[2][:12000] for row in chunk])
                       for chunk in chunks]
            for chunk, future in zip(chunks, futures):
                vectors = future.result()
                if vectors.shape != (len(chunk), dimension):
                    raise ValueError(f"Model produced {vectors.shape[1]} dimensions; expected {dimension}")
                values = []
                for row, vector in zip(chunk, vectors):
                    literal = "[" + ",".join(format(float(value), ".9g") for value in vector) + "]"
                    values.append((embedder.model, row[1], row[3], literal))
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
    parser.add_argument("--model", default="nomic-embed-text")
    parser.add_argument("--url", default="http://127.0.0.1:11435")
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--source-kind", choices=SOURCE_KINDS, action="append",
                        dest="source_kinds")
    parser.add_argument("--max-documents", type=int)
    args = parser.parse_args()
    load_project_env(Path(__file__).resolve().parents[2])
    dsn = os.environ.get("PWN_AI_KB_DSN")
    if not dsn:
        raise RuntimeError("PWN_AI_KB_DSN is required")
    with psycopg.connect(dsn, autocommit=True) as conn:
        count = backfill(conn, OllamaEmbedder(args.model, args.url),
                         source_kinds=tuple(args.source_kinds or SOURCE_KINDS),
                         batch_size=args.batch_size, workers=args.workers,
                         max_documents=args.max_documents)
    print(f"Backfill complete: {count} new embeddings")


if __name__ == "__main__":
    main()
