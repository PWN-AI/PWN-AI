"""Shared ReAct parsing and runtime-owned retrieval for the implementor."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, List

from ai.rag_pipeline.retriever import RetrievedDocumentation, ToolRetriever


@dataclass
class ReActStep:
    """One step in the ReAct loop."""
    assessment: str = ""
    action: str = ""
    action_input: str = ""
    observation: str = ""


RETRIEVAL_ACTIONS = {"retrieve_tool_info", "retrieve_args", "retrieve_all_tool_docs",
                     "retrieve_knowledge", "retrieve_exact"}


def _extract_message_text(content: Any) -> str:
    """Extract text from various LLM response formats."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: List[str] = []
        for item in content:
            if isinstance(item, dict) and "text" in item:
                chunks.append(str(item["text"]))
            else:
                chunks.append(str(item))
        return "\n".join(chunks)
    return str(content)


def _parse_react_output(text: str) -> ReActStep:
    """Read the first action only, discarding model-invented continuations."""
    action = re.search(r"(?im)^Action:\s*([\w_]+)\s*$", text)
    if not action:
        return ReActStep()
    assessment = re.search(r"(?is)^Observation:\s*(.+)", text[:action.start()].strip())
    after_action = text[action.end():]
    action_input = re.search(
        r"(?ims)^Action Input:\s*(.*?)(?=^Observation:|^Thought:|^Action:|\Z)", after_action)
    return ReActStep(
        assessment=assessment.group(1).strip() if assessment else "",
        action=action.group(1).lower(),
        action_input=action_input.group(1).strip() if action_input else "",
    )


def _execute_retrieval(step: ReActStep, retriever: ToolRetriever, label: str) -> RetrievedDocumentation:
    """Execute a retrieval action and return the observation."""
    raw = step.action_input.strip()
    fields = None
    if raw.startswith("{"):
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, dict) and any(key in decoded for key in ("query", "tool_name", "literal")):
                fields = decoded
        except json.JSONDecodeError:
            pass

    def field(name: str) -> str:
        value = fields.get(name) if fields is not None else raw
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Retrieval action requires a nonempty {name} string")
        return value.strip()

    if step.action == "retrieve_tool_info":
        query = field("query")
        print(f"[{label}] Retrieving: {query}...")
        return retriever.retrieve_result(query, top_k=4)

    elif step.action == "retrieve_args":
        if fields is not None and "tool_name" in fields:
            tool_name, query = field("tool_name"), field("query")
            print(f"[{label}] Retrieving args for {tool_name}: {query}...")
            return retriever.retrieve_for_tool_result(tool_name, query, top_k=3)
        query_input = field("query")
        parts = query_input.split(":", 1)
        if len(parts) == 2:
            tool_name = parts[0].strip()
            query = parts[1].strip()
            print(f"[{label}] Retrieving args for {tool_name}: {query}...")
            return retriever.retrieve_for_tool_result(tool_name, query, top_k=3)
        return retriever.retrieve_result(query_input, top_k=3)

    elif step.action == "retrieve_all_tool_docs":
        tool_name = field("tool_name")
        print(f"[{label}] Retrieving all docs for: {tool_name}")
        return retriever.retrieve_all_for_tool_result(tool_name)

    elif step.action == "retrieve_knowledge":
        return retriever.retrieve_knowledge_result(field("query"))

    elif step.action == "retrieve_exact":
        query = field("literal") if fields is not None and "literal" in fields else field("query")
        return retriever.retrieve_knowledge_result(query, exact_only=True)

    raise ValueError("Unsupported retrieval action.")
