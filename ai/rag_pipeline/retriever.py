"""Agentic exact, BM25 and FAISS retrieval with tool identity gating."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from ai.rag_pipeline.repository import KnowledgeHit, KnowledgeRepository
from ai.rag_pipeline.semantic import FaissProjection, PgvectorProjection


@dataclass(frozen=True)
class RetrievedDocumentation:
    text: str
    tools: tuple[str, ...]


class ToolRetriever:
    def __init__(self, store: KnowledgeRepository | Any,
                 semantic: FaissProjection | PgvectorProjection | None = None,
                 target_scope: str | None = None):
        self.store = store
        self.semantic = semantic
        self.target_scope = target_scope
        self._semantic_warning_emitted = False
        self._incomplete_nvd = (
            isinstance(store, KnowledgeRepository) and semantic is not None
            and store.embedded_count(semantic.model_id, "nvd_cve")
            < store.document_count("nvd_cve")
        )

    def _record(self, query: str, mode: str, hits: list[KnowledgeHit],
                source_kinds: Sequence[str], started: float) -> None:
        if isinstance(self.store, KnowledgeRepository):
            engine = next(("pgvector" if hit.score_type == "pgvector_cosine" else "faiss"
                           for hit in hits if hit.score_type in {"pgvector_cosine", "faiss_cosine"}), None)
            self.store.record_retrieval(
                query, mode=mode, source_kinds=source_kinds,
                target_scope=self.target_scope, hits=hits, semantic_engine=engine,
                latency_ms=(time.perf_counter() - started) * 1000)

    def _semantic_search(self, query: str, **kwargs: Any) -> list[KnowledgeHit]:
        if self.semantic is None:
            return []
        if self._incomplete_nvd:
            kinds = kwargs.get("source_kinds")
            allowed = ("tool_doc", "mitre_cwe", "scan", "evidence") if kinds is None else tuple(
                kind for kind in kinds if kind != "nvd_cve")
            if not allowed:
                return []
            kwargs["source_kinds"] = allowed
        try:
            return self.semantic.search(query, **kwargs)
        except (OSError, ValueError, KeyError, TimeoutError, RuntimeError) as exc:
            if getattr(self.semantic, "engine", "faiss") == "pgvector":
                if not self._semantic_warning_emitted:
                    print(f"[RAG] pgvector retrieval unavailable: {exc}", flush=True)
                    self._semantic_warning_emitted = True
                return []
            if not self._semantic_warning_emitted:
                print(f"[RAG] FAISS retrieval unavailable; trying pgvector: {exc}", flush=True)
                self._semantic_warning_emitted = True
            if isinstance(self.store, KnowledgeRepository):
                try:
                    vector = self.semantic.embedder.embed([query], task="query")[0]
                    return self.store.vector_search(self.semantic.model_id, vector,
                                                    target_scope=kwargs.get("target_scope"),
                                                    source_kinds=kwargs.get("source_kinds"),
                                                    limit=kwargs.get("top_k", 10))
                except (OSError, ValueError, KeyError, TimeoutError, RuntimeError) as fallback_exc:
                    print(f"[RAG] pgvector retrieval unavailable: {fallback_exc}", flush=True)
            return []

    def _ensure_ready(self) -> None:
        if isinstance(self.store, KnowledgeRepository):
            self.store.require_ready()
        elif not self.store.is_ready:
            raise RuntimeError("RAG knowledge base not initialized.")

    def _bm25(self, query: str, *, source_kinds: Sequence[str] | None = None,
              tool_filter: str | None = None, top_k: int = 10) -> list[KnowledgeHit]:
        candidates, df, n, avgdl = self.store.lexical_candidates(
            query, target_scope=self.target_scope, source_kinds=source_kinds,
            tool_filter=tool_filter)
        if not candidates:
            return []
        k1, b = 1.2, 0.75
        ranked = []
        for hit, counts in candidates:
            length = sum(counts.values())
            score = 0.0
            for term, document_frequency in df.items():
                tf = counts.get(term, 0)
                if tf:
                    idf = math.log(1.0 + (n - document_frequency + 0.5) /
                                   (document_frequency + 0.5))
                    score += idf * tf * (k1 + 1.0) / (
                        tf + k1 * (1.0 - b + b * length / max(avgdl, 1.0)))
            if score > 0:
                ranked.append(KnowledgeHit(**{**hit.__dict__, "score": score,
                                              "score_type": "bm25"}))
        return sorted(ranked, key=lambda hit: (-hit.score, hit.document_id))[:top_k]

    @staticmethod
    def _format_tool(hits: list[KnowledgeHit]) -> RetrievedDocumentation:
        parts = [f"=== Retrieved Tool Documentation ({len(hits)} results) ==="]
        for position, hit in enumerate(hits, 1):
            content = hit.body.split("\n", 1)[1] if hit.body.startswith("[") and "\n" in hit.body else hit.body
            parts.extend((f"\n--- Result {position} (relevance: {hit.score:.3f}) ---",
                          f"Tool: {hit.tool_name} | Category: {hit.category}", content))
        parts.append("\n=== End Retrieved Documentation ===")
        return RetrievedDocumentation("\n".join(parts),
                                      tuple(sorted({hit.tool_name for hit in hits if hit.tool_name})))

    @staticmethod
    def _merge_hits(exact: list[KnowledgeHit], lexical: list[KnowledgeHit],
                    semantic: list[KnowledgeHit], top_k: int) -> list[KnowledgeHit]:
        if exact and exact[0].score_type == "exact_id":
            return exact[:top_k]
        merged: list[KnowledgeHit] = []
        seen: set[str] = set()
        streams = (exact[:1], lexical, semantic, exact[1:])
        for rank in range(max(map(len, streams), default=0)):
            for stream in streams:
                if rank < len(stream) and stream[rank].document_id not in seen:
                    merged.append(stream[rank])
                    seen.add(stream[rank].document_id)
                    if len(merged) == top_k:
                        return merged
        return merged

    def retrieve_result(self, query: str, top_k: int = 4,
                        tool_filter: Optional[str] = None) -> RetrievedDocumentation:
        started = time.perf_counter()
        self._ensure_ready()
        if not isinstance(self.store, KnowledgeRepository):
            results = self.store.search(query, top_k=top_k, tool_filter=tool_filter)
            if not results:
                raise LookupError(f"No relevant documentation found for: {query}")
            hits = [KnowledgeHit("fixture", i, "tool_doc", doc["tool"], "", doc["content"], "",
                                 score, "fixture", doc["tool"], doc["category"])
                    for i, (doc, score) in enumerate(results)]
            return self._format_tool(hits)
        if tool_filter:
            ranked = self._bm25(query, source_kinds=["tool_doc"],
                                tool_filter=tool_filter, top_k=top_k)
            hits = (ranked or self.store.tool_documents(tool_filter))[:top_k]
        else:
            exact = self.store.exact_search(query, source_kinds=["tool_doc"], limit=top_k)
            lexical = self._bm25(query, source_kinds=["tool_doc"], top_k=top_k)
            semantic = self._semantic_search(query, source_kinds=["tool_doc"], top_k=top_k)
            hits = self._merge_hits(exact, lexical, semantic, top_k)
        self._record(query, "tool", hits, ["tool_doc"], started)
        if not hits:
            raise LookupError(f"No relevant documentation found for: {query}")
        return self._format_tool(hits)

    def retrieve(self, query: str, top_k: int = 4, tool_filter: Optional[str] = None) -> str:
        return self.retrieve_result(query, top_k, tool_filter).text

    def retrieve_for_tool_result(self, tool_name: str, query: str,
                                 top_k: int = 3) -> RetrievedDocumentation:
        return self.retrieve_result(query, top_k=top_k, tool_filter=tool_name)

    def retrieve_for_tool(self, tool_name: str, query: str, top_k: int = 3) -> str:
        return self.retrieve_for_tool_result(tool_name, query, top_k).text

    def retrieve_all_for_tool_result(self, tool_name: str) -> RetrievedDocumentation:
        started = time.perf_counter()
        self._ensure_ready()
        if isinstance(self.store, KnowledgeRepository):
            hits = self.store.tool_documents(tool_name)
            self._record(tool_name, "tool_all", hits, ["tool_doc"], started)
            if not hits:
                raise LookupError(f"No documentation found for tool: {tool_name}")
            parts = [f"=== Complete Documentation for {tool_name} ==="]
            for hit in hits:
                parts.extend((f"\n--- {hit.category} ---", hit.body.split("\n", 1)[-1]))
            parts.append(f"\n=== End {tool_name} Documentation ===")
            return RetrievedDocumentation("\n".join(parts), (tool_name,))
        docs = [doc for doc in self.store._documents if doc["tool"] == tool_name]
        if not docs:
            raise LookupError(f"No documentation found for tool: {tool_name}")
        parts = [f"=== Complete Documentation for {tool_name} ==="]
        for doc in docs:
            parts.extend((f"\n--- {doc['category']} ---", doc["content"]))
        parts.append(f"\n=== End {tool_name} Documentation ===")
        return RetrievedDocumentation("\n".join(parts), (tool_name,))

    def retrieve_all_for_tool(self, tool_name: str) -> str:
        return self.retrieve_all_for_tool_result(tool_name).text

    def retrieve_knowledge_result(self, query: str, *, top_k: int = 5,
                                  exact_only: bool = False,
                                  source_kinds: Sequence[str] | None = None) -> RetrievedDocumentation:
        started = time.perf_counter()
        self._ensure_ready()
        if not isinstance(self.store, KnowledgeRepository):
            raise RuntimeError("General knowledge requires a PostgreSQL repository")
        exact = self.store.exact_search(query, target_scope=self.target_scope,
                                        source_kinds=source_kinds, limit=top_k)
        lexical = [] if exact_only else self._bm25(query, source_kinds=source_kinds, top_k=top_k)
        semantic = [] if exact_only else self._semantic_search(
            query, top_k=top_k, target_scope=self.target_scope, source_kinds=source_kinds)
        hits = self._merge_hits(exact, lexical, semantic, top_k)
        self._record(query, "knowledge", hits, source_kinds or (), started)
        if not hits:
            raise LookupError(f"No knowledgebase match for: {query}")
        parts = [f"=== Knowledgebase Results ({len(hits)}) ===",
                 "Reference matches are background; target applicability needs observed evidence."]
        for i, hit in enumerate(hits, 1):
            status = hit.metadata.get("status")
            version = hit.metadata.get("version") or ("NVD JSON 2.0" if hit.source_kind == "nvd_cve" else None)
            provenance = " | ".join(part for part in (
                f"ID: {hit.source_id}", f"Source: {hit.source_url}",
                f"Version: {version}" if version else "",
                f"Status: {status}" if status else "", f"Match: {hit.score_type}") if part)
            parts.extend((f"\n--- Result {i}: {hit.title} [{hit.source_kind}] ---",
                          provenance,
                          hit.body[:6000]))
        parts.append("\n=== End Knowledgebase Results ===")
        # Background sources must never authorize a tool action.
        return RetrievedDocumentation("\n".join(parts), ())
