"""High-level RAG retriever for ReAct agent consumption.

Provides a simple query interface that returns formatted context strings
ready to be injected into LLM reasoning scratchpads.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from ai.knowledgebase.vector_store import ToolVectorStore


@dataclass(frozen=True)
class RetrievedDocumentation:
    """Document text and authoritative identities from the returned store records.

    Never infer eligibility from the query or parse identity claims out of document text.
    """
    text: str
    tools: tuple[str, ...]


class ToolRetriever:
    """Retrieves tool knowledge from the FAISS vector store."""

    def __init__(self, store: ToolVectorStore):
        self.store = store

    def retrieve(
        self,
        query: str,
        top_k: int = 4,
        tool_filter: Optional[str] = None,
    ) -> str:
        """Retrieve relevant tool documentation for the given query.

        Returns a formatted string suitable for LLM consumption.
        """
        return self.retrieve_result(query, top_k=top_k, tool_filter=tool_filter).text

    def retrieve_result(self, query: str, top_k: int = 4,
                        tool_filter: Optional[str] = None) -> RetrievedDocumentation:
        if not self.store.is_ready:
            raise RuntimeError("RAG knowledge base not initialized.")

        results = self.store.search(query, top_k=top_k, tool_filter=tool_filter)
        if not results:
            raise LookupError(f"No relevant documentation found for: {query}")

        parts: List[str] = []
        parts.append(f"=== Retrieved Tool Documentation ({len(results)} results) ===")
        for i, (doc, score) in enumerate(results, 1):
            parts.append(f"\n--- Result {i} (relevance: {score:.3f}) ---")
            parts.append(f"Tool: {doc['tool']} | Category: {doc['category']}")
            parts.append(doc["content"])
        parts.append("\n=== End Retrieved Documentation ===")

        return RetrievedDocumentation("\n".join(parts), tuple(sorted({doc["tool"] for doc, _ in results})))

    def retrieve_for_tool(self, tool_name: str, query: str, top_k: int = 3) -> str:
        """Retrieve documentation specifically for one tool."""
        return self.retrieve(query, top_k=top_k, tool_filter=tool_name)

    def retrieve_for_tool_result(self, tool_name: str, query: str, top_k: int = 3) -> RetrievedDocumentation:
        return self.retrieve_result(query, top_k=top_k, tool_filter=tool_name)

    def retrieve_all_for_tool(self, tool_name: str) -> str:
        """Retrieve ALL documentation for a specific tool."""
        return self.retrieve_all_for_tool_result(tool_name).text

    def retrieve_all_for_tool_result(self, tool_name: str) -> RetrievedDocumentation:
        if not self.store.is_ready:
            raise RuntimeError("RAG knowledge base not initialized.")

        docs = [
            doc for doc in self.store._documents
            if doc["tool"] == tool_name
        ]
        if not docs:
            raise LookupError(f"No documentation found for tool: {tool_name}")

        parts: List[str] = [f"=== Complete Documentation for {tool_name} ==="]
        for doc in docs:
            parts.append(f"\n--- {doc['category']} ---")
            parts.append(doc["content"])
        parts.append(f"\n=== End {tool_name} Documentation ===")

        return RetrievedDocumentation("\n".join(parts), tuple(sorted({doc["tool"] for doc in docs})))
