"""FAISS candidates rebuilt from PostgreSQL pgvector rows."""

from __future__ import annotations

import json
import hashlib
import re
import time
import urllib.error
import urllib.request
from typing import Mapping, Sequence

import faiss
import numpy as np

from ai.rag_pipeline.repository import KnowledgeHit, KnowledgeRepository


EMBEDDING_PROTOCOL = "nomic-rag-prefix-v1"


class OllamaEmbedder:
    def __init__(self, model: str, base_url: str, headers: Mapping[str, str] | None = None,
                 expected_digest: str | None = None):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.expected_digest = expected_digest
        self._verified_digest = False

    def digest(self) -> str:
        request = urllib.request.Request(f"{self.base_url}/api/tags", headers=self.headers)
        with urllib.request.urlopen(request, timeout=10) as response:
            models = json.load(response)["models"]
        expected_name = self.model if ":" in self.model else f"{self.model}:latest"
        match = next((item for item in models if item.get("name") == expected_name), None)
        if match is None:
            raise LookupError(f"Embedding model {expected_name!r} is not available in Ollama")
        digest = str(match.get("digest", ""))
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Ollama returned an invalid model digest")
        return digest

    def _verify_model(self) -> None:
        if self._verified_digest:
            return
        if not self.expected_digest:
            raise ValueError("Embedding model digest is not pinned in PostgreSQL")
        current = self.digest()
        if current != self.expected_digest:
            raise ValueError("Ollama embedding model digest differs from PostgreSQL; re-embed with a new model ID")
        self._verified_digest = True

    def embed(self, texts: Sequence[str], *, task: str = "document") -> np.ndarray:
        if not texts:
            raise ValueError("At least one text is required")
        if task not in {"document", "query"}:
            raise ValueError("Embedding task must be document or query")
        self._verify_model()
        prefix = "search_document: " if task == "document" else "search_query: "
        request = urllib.request.Request(
            f"{self.base_url}/api/embed",
            data=json.dumps({"model": self.model,
                             "input": [prefix + text for text in texts]}).encode("utf-8"),
            headers=self.headers,
        )
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    result = json.load(response)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 400 and len(texts) > 1:
                    midpoint = len(texts) // 2
                    return np.vstack((self.embed(texts[:midpoint], task=task),
                                      self.embed(texts[midpoint:], task=task)))
                if exc.code == 400 and len(texts) == 1 and len(texts[0]) > 512:
                    return self.embed([texts[0][:max(512, len(texts[0]) // 2)]], task=task)
                if exc.code not in {429, 502, 503, 504} or attempt == 2:
                    raise
                time.sleep(2 ** attempt)
        vectors = np.asarray(result["embeddings"], dtype=np.float32)
        if vectors.ndim != 2 or vectors.shape[0] != len(texts) or not np.isfinite(vectors).all():
            raise ValueError("Embedding provider returned invalid vectors")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if np.any(norms == 0):
            raise ValueError("Embedding provider returned zero vectors")
        return vectors / norms


class FaissProjection:
    """Rebuildable, in-memory semantic index. No FAISS files are read or written."""

    engine = "faiss"

    def __init__(self, repo: KnowledgeRepository, model_id: str, embedder: OllamaEmbedder):
        self.repo = repo
        self.model_id = model_id
        self.embedder = embedder
        self.dimensions = repo.embedding_dimensions(model_id)
        protocol = repo.embedding_protocol(model_id)
        self.index = faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimensions))
        self.kind_indexes = {kind: faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimensions))
                             for kind in ("tool_doc", "mitre_cwe", "scan", "evidence")}
        self.runtime_index = faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimensions))
        corpus_digest = hashlib.sha256()
        source_counts: dict[str, int] = {}
        for batch in repo.iter_embedding_batches(model_id):
            if protocol != EMBEDDING_PROTOCOL:
                raise ValueError("PostgreSQL embeddings use an incompatible task-prefix protocol")
            ids = np.asarray([row_id for row_id, _, _, _ in batch], dtype=np.int64)
            vectors = np.stack([np.fromstring(value.strip("[]"), sep=",", dtype=np.float32)
                                for _, _, _, value in batch])
            if vectors.shape != (len(batch), self.dimensions) or not np.isfinite(vectors).all():
                raise ValueError("PostgreSQL embeddings have inconsistent dimensions or non-finite values")
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if np.any(norms == 0):
                raise ValueError("PostgreSQL contains zero embeddings")
            vectors /= norms
            self.index.add_with_ids(vectors, ids)
            for row_id, source_kind, content_sha256, embedding_text in batch:
                corpus_digest.update(f"{row_id}:{source_kind}:{content_sha256}:".encode("ascii"))
                corpus_digest.update(embedding_text.encode("ascii"))
                corpus_digest.update(b"\n")
                source_counts[source_kind] = source_counts.get(source_kind, 0) + 1
            for kind, subindex in self.kind_indexes.items():
                positions = [i for i, (_, source_kind, _, _) in enumerate(batch)
                             if source_kind == kind]
                if positions:
                    subindex.add_with_ids(vectors[positions], ids[positions])
            runtime_positions = [i for i, (_, kind, _, _) in enumerate(batch)
                                 if kind in {"scan", "evidence"}]
            if runtime_positions:
                self.runtime_index.add_with_ids(vectors[runtime_positions], ids[runtime_positions])
        repo.record_index_build(model_id, dimensions=self.dimensions,
                                vector_count=self.index.ntotal,
                                corpus_sha256=corpus_digest.hexdigest(),
                                source_counts=source_counts)

    @property
    def count(self) -> int:
        return self.index.ntotal

    def add_vector(self, row_id: int, vector: Sequence[float], *, source_kind: str) -> None:
        values = np.asarray([vector], dtype=np.float32)
        if values.shape != (1, self.dimensions) or not np.isfinite(values).all():
            raise ValueError("New embedding has invalid dimensions or values")
        if np.linalg.norm(values) == 0:
            raise ValueError("New embedding is zero")
        faiss.normalize_L2(values)
        ids = np.asarray([row_id], dtype=np.int64)
        self.index.remove_ids(ids)
        self.index.add_with_ids(values, ids)
        if source_kind in self.kind_indexes:
            subindex = self.kind_indexes[source_kind]
            subindex.remove_ids(ids)
            subindex.add_with_ids(values, ids)
        if source_kind in {"scan", "evidence"}:
            self.runtime_index.remove_ids(ids)
            self.runtime_index.add_with_ids(values, ids)

    def search_vector(self, vector: Sequence[float], *, top_k: int = 10,
                      target_scope: str | None = None,
                      source_kinds: Sequence[str] | None = None) -> list[KnowledgeHit]:
        if self.count == 0:
            return []
        allowed = set(source_kinds or ())
        if len(allowed) == 1 and next(iter(allowed)) in self.kind_indexes:
            search_index = self.kind_indexes[next(iter(allowed))]
        elif allowed and allowed <= {"scan", "evidence"}:
            search_index = self.runtime_index
        else:
            search_index = self.index
        if search_index.ntotal == 0:
            return []
        query = np.asarray([vector], dtype=np.float32)
        if query.shape != (1, self.dimensions) or not np.isfinite(query).all():
            raise ValueError("Query embedding dimensions or values are invalid")
        norm = np.linalg.norm(query)
        if norm == 0:
            raise ValueError("Query embedding is zero")
        query /= norm
        search_k = min(search_index.ntotal, max(32, top_k * 4))
        while True:
            scores, ids = search_index.search(query, search_k)
            ranked = [(int(row_id), float(score)) for row_id, score in zip(ids[0], scores[0])
                      if row_id >= 0]
            hits = self.repo.documents_by_row_ids(
                [row_id for row_id, _ in ranked], target_scope=target_scope,
                source_kinds=source_kinds,
            )
            by_id = {hit.row_id: hit for hit in hits}
            found = [KnowledgeHit(**{**by_id[row_id].__dict__, "score": score,
                                     "score_type": "faiss_cosine"})
                     for row_id, score in ranked if row_id in by_id]
            if len(found) >= top_k or search_k == search_index.ntotal:
                return found[:top_k]
            search_k = min(search_index.ntotal, search_k * 2)

    def search(self, query: str, **kwargs: object) -> list[KnowledgeHit]:
        vector = self.embedder.embed([query], task="query")
        if vector.shape[1] != self.dimensions:
            raise ValueError(f"Embedding model dimension changed from {self.dimensions} to {vector.shape[1]}")
        return self.search_vector(vector[0], **kwargs)


class PgvectorProjection:
    """Semantic fallback when the in-memory FAISS projection cannot be built."""

    engine = "pgvector"

    def __init__(self, repo: KnowledgeRepository, model_id: str, embedder: OllamaEmbedder):
        self.repo = repo
        self.model_id = model_id
        self.embedder = embedder
        self.dimensions = repo.embedding_dimensions(model_id)
        if repo.embedding_protocol(model_id) != EMBEDDING_PROTOCOL:
            raise ValueError("PostgreSQL embeddings use an incompatible task-prefix protocol")
        row = repo.conn.execute("""
            SELECT count(*) AS n FROM kb.document_embeddings e
            JOIN kb.documents d USING (document_id)
            WHERE e.model_id = %s AND e.content_sha256 = d.content_sha256
        """, (model_id,)).fetchone()
        self.count = int(row["n"])

    def search(self, query: str, **kwargs: object) -> list[KnowledgeHit]:
        vector = self.embedder.embed([query], task="query")
        return self.repo.vector_search(
            self.model_id, vector[0], target_scope=kwargs.get("target_scope"),
            source_kinds=kwargs.get("source_kinds"), limit=kwargs.get("top_k", 10))

    def add_vector(self, row_id: int, vector: Sequence[float], *, source_kind: str) -> None:
        # The caller has already written the vector to canonical PostgreSQL.
        pass
