"""Repeatable import of versioned tool documentation into PostgreSQL.

The JSON seed is migration input, never a runtime retrieval store. Generate
embeddings with ai.rag_pipeline.embed_corpus after a fresh import.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import psycopg


SEED = Path(__file__).with_name("migrations") / "tool_docs_v1.json"


def document_id(tool: str, category: str) -> str:
    return f"tool:{tool}:{category}"


def migrate(conn: psycopg.Connection) -> int:
    seed_bytes = SEED.read_bytes()
    docs = json.loads(seed_bytes)
    if not isinstance(docs, list) or not docs:
        raise ValueError("Tool-document seed is empty")
    keys = [(item["tool"], item["category"]) for item in docs]
    if len(set(keys)) != len(keys):
        raise ValueError("Tool-document seed has duplicate tool/category pairs")

    positions: dict[str, int] = {}
    rows = []
    for item in docs:
        tool, category, content = item["tool"], item["category"], item["content"].strip()
        if not tool or not category or not content:
            raise ValueError("Tool documents need tool, category and content")
        position = positions.get(tool, 0)
        positions[tool] = position + 1
        doc_id = document_id(tool, category)
        body = f"[{tool}] [{category}]\n{content}"
        body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
        rows.append((doc_id, tool, category, position, body, body_hash))

    with conn.transaction():
        for doc_id, tool, category, _position, body, body_hash in rows:
            conn.execute(
                """INSERT INTO kb.documents
                   (document_id, source_kind, source_id, title, body, source_url,
                    content_sha256, metadata)
                   VALUES (%s, 'tool_doc', %s, %s, %s, %s, %s, %s::jsonb)
                   ON CONFLICT (document_id) DO UPDATE SET
                     source_kind = EXCLUDED.source_kind, source_id = EXCLUDED.source_id,
                     title = EXCLUDED.title, body = EXCLUDED.body,
                     source_url = EXCLUDED.source_url,
                     content_sha256 = EXCLUDED.content_sha256,
                     metadata = EXCLUDED.metadata""",
                (doc_id, doc_id, f"{tool} / {category}", body,
                 f"pwnai://tool/{tool}/{category}", body_hash,
                 json.dumps({"tool": tool, "category": category, "seed_version": 1})),
            )
        conn.execute("DELETE FROM kb.tool_documents")
        for doc_id, tool, category, position, _body, _hash in rows:
            conn.execute(
                """INSERT INTO kb.tool_documents (document_id, tool_name, category, position)
                   VALUES (%s, %s, %s, %s)""",
                (doc_id, tool, category, position),
            )
        conn.execute(
            "DELETE FROM kb.documents WHERE source_kind = 'tool_doc' AND document_id <> ALL(%s)",
            ([row[0] for row in rows],),
        )
        # A rerun after BM25 initialization must force a corpus rebuild. The
        # seed may have changed terms without changing the document count.
        if conn.execute("SELECT to_regclass('kb.bm25_counted_documents')").fetchone()[0]:
            conn.execute("DELETE FROM kb.bm25_counted_documents WHERE document_id = ANY(%s)",
                         ([row[0] for row in rows],))
        seed_hash = hashlib.sha256(seed_bytes).hexdigest()
        conn.execute(
            """INSERT INTO kb.source_imports
               (source_key, source_kind, source_version, source_url,
                archive_sha256, content_sha256, record_count, details)
               VALUES ('tool-docs-v1', 'tool_doc', '1',
                       'repo:ai/knowledgebase/migrations/tool_docs_v1.json',
                       %s, %s, %s, %s::jsonb)
               ON CONFLICT (source_key) DO UPDATE SET
                 archive_sha256 = EXCLUDED.archive_sha256,
                 content_sha256 = EXCLUDED.content_sha256,
                 record_count = EXCLUDED.record_count, details = EXCLUDED.details,
                 imported_at = now()""",
            (seed_hash, seed_hash, len(rows),
             json.dumps({"tools": positions})),
        )
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default="dbname=pwnai_knowledgebase")
    args = parser.parse_args()
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        count = migrate(conn)
    print(f"Imported {count} tool documents into PostgreSQL")


if __name__ == "__main__":
    main()
