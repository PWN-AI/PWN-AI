"""FAISS candidates rebuilt from PostgreSQL pgvector rows."""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any, Mapping, Protocol, Sequence

import faiss
import numpy as np
import requests

from ai.llm.openai_client import resolve_model_config, resolve_model_connection
from ai.rag_pipeline.repository import KnowledgeHit, KnowledgeRepository


EMBEDDING_PROTOCOL = "cohere-v2-search-v1"


class EmbeddingClient(Protocol):
    model: str
    model_id: str
    dimensions: int
    protocol: str

    def digest(self) -> str: ...
    def embed(self, texts: Sequence[str], *, task: str = "document") -> np.ndarray: ...


class CohereEmbedder:
    """Task-aware remote embeddings for document and query retrieval."""

    protocol = EMBEDDING_PROTOCOL

    def __init__(self, model: str, model_id: str, dimensions: int, endpoint: str,
                 api_key: str, expected_digest: str | None = None,
                 max_attempts: int = 3):
        if not model or not model_id or dimensions < 1 or not api_key or not 1 <= max_attempts <= 20:
            raise ValueError("Embedding model, ID, dimensions and API key are required")
        self.model = model
        self.model_id = model_id
        self.dimensions = dimensions
        self.endpoint = endpoint
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self.expected_digest = expected_digest
        self.max_attempts = max_attempts

    def digest(self) -> str:
        # The provider does not expose a weight digest. Pin the versioned model
        # name and task protocol as a configuration fingerprint instead.
        contract = f"cohere|{self.endpoint}|{self.model}|{self.dimensions}|{self.protocol}"
        return hashlib.sha256(contract.encode("utf-8")).hexdigest()

    def embed(self, texts: Sequence[str], *, task: str = "document") -> np.ndarray:
        if not texts:
            raise ValueError("At least one text is required")
        if task not in {"document", "query"}:
            raise ValueError("Embedding task must be document or query")
        if self.expected_digest and self.digest() != self.expected_digest:
            raise ValueError("Embedding configuration differs from PostgreSQL; use a new model ID")
        if len(texts) > 96:
            return np.vstack([self.embed(texts[index:index + 96], task=task)
                              for index in range(0, len(texts), 96)])
        payload = {
            "model": self.model, "texts": list(texts),
            "input_type": "search_document" if task == "document" else "search_query",
            "output_dimension": self.dimensions, "embedding_types": ["float"],
        }
        for attempt in range(self.max_attempts):
            try:
                response = requests.post(self.endpoint, json=payload, headers=self._headers,
                                         timeout=120)
            except requests.RequestException:
                if attempt == self.max_attempts - 1:
                    raise
                time.sleep(min(30, 2 ** attempt))
                continue
            if response.status_code == 429 or response.status_code in {502, 503, 504}:
                if attempt == self.max_attempts - 1:
                    detail = response.json().get("message", "") if "json" in response.headers.get("content-type", "") else ""
                    raise RuntimeError(f"Embedding API unavailable (HTTP {response.status_code}): {str(detail)[:160]}")
                retry_after = response.headers.get("Retry-After", "")
                delay = float(retry_after) if retry_after.isdigit() else 2 ** attempt
                time.sleep(min(60, delay))
                continue
            if not response.ok:
                raise RuntimeError(f"Embedding API rejected the request (HTTP {response.status_code})")
            result = response.json()
            break
        vectors = np.asarray(result["embeddings"]["float"], dtype=np.float32)
        if vectors.shape != (len(texts), self.dimensions) or not np.isfinite(vectors).all():
            raise ValueError("Embedding provider returned invalid vectors")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if np.any(norms == 0):
            raise ValueError("Embedding provider returned zero vectors")
        return vectors / norms


def embedder_from_config(cfg: Mapping[str, Any],
                         expected_digest: str | None = None,
                         bulk: bool = False) -> EmbeddingClient:
    model_cfg = resolve_model_config(cfg, "embedding")
    if model_cfg.get("api_style") == "nomic_onnx":
        provider = str(model_cfg.get("provider", ""))
        provider_cfg = cfg.get("providers", {}).get(provider, {})
        path_env = str(provider_cfg.get("model_dir_env", ""))
        model_dir = os.environ.get(path_env, "") if path_env else ""
        if not model_dir:
            raise ValueError(f"Nomic embedding requires {path_env or 'model_dir_env'}")
        from pathlib import Path
        from ai.rag_pipeline.nomic import NomicOnnxEmbedder
        return NomicOnnxEmbedder(
            model_dir=Path(model_dir), model=str(model_cfg["model"]),
            model_id=str(model_cfg["model_id"]), dimensions=int(model_cfg["dimensions"]),
            revision=str(model_cfg["revision"]),
            weights_sha256=str(model_cfg["weights_sha256"]),
            tokenizer_sha256=str(model_cfg["tokenizer_sha256"]),
            max_sequence_tokens=int(model_cfg.get("max_sequence_tokens", 4096)),
            batch_tokens=int(model_cfg.get("batch_tokens", 8192)),
            device=str(model_cfg.get("device", "cuda")),
            expected_digest=expected_digest)
    connection = resolve_model_connection(cfg, "embedding")
    if model_cfg.get("api_style") != "cohere_v2":
        raise ValueError("The configured embedding provider must support task-aware search")
    provider_cfg = cfg["providers"][connection["provider"]]
    endpoint = str(provider_cfg.get("embedding_url", "")).strip()
    if not endpoint.startswith(("https://", "http://")):
        raise ValueError("Embedding provider requires embedding_url")
    return CohereEmbedder(
        model=str(model_cfg["model"]), model_id=str(model_cfg["model_id"]),
        dimensions=int(model_cfg["dimensions"]), endpoint=endpoint,
        api_key=connection["api_key"], expected_digest=expected_digest,
        max_attempts=12 if bulk else 3)


class FaissProjection:
    """Rebuildable, in-memory semantic index. No FAISS files are read or written."""

    engine = "faiss"

    def __init__(self, repo: KnowledgeRepository, model_id: str,
                 embedder: EmbeddingClient | None):
        self.repo = repo
        self.model_id = model_id
        self.embedder = embedder
        self.dimensions = repo.embedding_dimensions(model_id)
        protocol = repo.embedding_protocol(model_id)
        if not protocol:
            raise ValueError("PostgreSQL embedding protocol is not pinned")
        if embedder is not None and (
            protocol != embedder.protocol or repo.model_digest(model_id) != embedder.digest()
        ):
            raise ValueError("PostgreSQL embeddings do not match the configured provider")
        self.index = faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimensions))
        self.kind_indexes = {kind: faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimensions))
                             for kind in ("tool_doc", "mitre_cwe", "scan", "evidence")}
        self.runtime_index = faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimensions))
        corpus_digest = hashlib.sha256()
        source_counts: dict[str, int] = {}
        for batch in repo.iter_embedding_batches(model_id):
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
        if self.embedder is None:
            raise RuntimeError("Semantic query encoder is not configured")
        vector = self.embedder.embed([query], task="query")
        if vector.shape[1] != self.dimensions:
            raise ValueError(f"Embedding model dimension changed from {self.dimensions} to {vector.shape[1]}")
        return self.search_vector(vector[0], **kwargs)


class PgvectorProjection:
    """Semantic fallback when the in-memory FAISS projection cannot be built."""

    engine = "pgvector"

    def __init__(self, repo: KnowledgeRepository, model_id: str,
                 embedder: EmbeddingClient):
        self.repo = repo
        self.model_id = model_id
        self.embedder = embedder
        self.dimensions = repo.embedding_dimensions(model_id)
        if (repo.embedding_protocol(model_id) != embedder.protocol
                or repo.model_digest(model_id) != embedder.digest()):
            raise ValueError("PostgreSQL embeddings do not match the configured provider")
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
