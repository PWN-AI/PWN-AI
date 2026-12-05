"""Capture observed scans and findings for target-scoped cross-session retrieval."""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from ai.rag_pipeline.repository import KnowledgeRepository, scope_from_target
from ai.rag_pipeline.semantic import EmbeddingClient, FaissProjection, PgvectorProjection


_REDACT_KEYS = ("password", "passwd", "cookie", "authorization", "api_key", "token", "secret")


def _without_credentials(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): ("[redacted]" if any(word in str(key).lower() for word in _REDACT_KEYS)
                           else _without_credentials(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_credentials(item) for item in value]
    return value


def record_run(repo: KnowledgeRepository, state: Mapping[str, Any], run: Any,
               findings: Sequence[Any], embedder: EmbeddingClient | None = None,
               projection: FaissProjection | PgvectorProjection | None = None) -> None:
    request = run.request
    result = run.result
    session_id = state["session_id"]
    task_id = run.task.id
    scope = scope_from_target(state["target"])
    source = f"pwnai://attempt/{session_id}/{task_id}"
    body = json.dumps({
        "tool": request.tool_name, "action": request.action,
        "target": request.target.model_dump(exclude_none=True),
        "arguments": _without_credentials(request.args),
        "success": result.success, "returncode": result.returncode,
        "stdout": result.stdout[:30000], "stderr": result.stderr[:30000],
        "error": result.error, "raw_output": _without_credentials(result.raw_output),
    }, ensure_ascii=False, default=str)
    documents = []
    document_id = repo.add_runtime_document(kind="scan", session_id=session_id,
                              target_scope=scope, task_id=task_id,
                              title=f"{request.tool_name} {request.action} {task_id}",
                              body=body[:100000], source_ref=source,
                              details={"tool": request.tool_name, "success": result.success})
    documents.append((document_id, body[:100000], "scan"))
    for finding in findings:
        detail = finding.model_dump()
        evidence_body = json.dumps(_without_credentials(detail), ensure_ascii=False)
        document_id = repo.add_runtime_document(kind="evidence", session_id=session_id,
                                  target_scope=scope,
                                  task_id=f"{task_id}:{finding.finding_id}",
                                  title=finding.title,
                                  body=evidence_body,
                                  source_ref=source,
                                  details={"finding_id": finding.finding_id,
                                           "severity": finding.severity})
        documents.append((document_id, evidence_body, "evidence"))
    if embedder is not None:
        try:
            vectors = embedder.embed([body[:12000] for _, body, _ in documents])
            for (document_id, _, kind), vector in zip(documents, vectors):
                row_id = repo.upsert_embedding(document_id, embedder.model_id, vector)
                if projection is not None:
                    projection.add_vector(row_id, vector, source_kind=kind)
        except (OSError, ValueError, KeyError, TimeoutError, RuntimeError) as exc:
            print(f"[RAG] Runtime text saved; semantic embedding unavailable: {exc}", flush=True)
