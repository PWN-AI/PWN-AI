"""Opt-in live model, PostgreSQL retrieval and real local tool execution test.

Run with PWN_AI_RUN_LIVE_MODEL_TEST=1 and configured API credentials.
Only the temporary server created here is probed.
"""

import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
import numpy as np

from ai.config.env_loader import load_project_env
from ai.execution.run_manager import RunManager
from ai.llm.openai_client import load_model_config
from ai.rag_pipeline.repository import KnowledgeRepository
from ai.rag_pipeline.retriever import ToolRetriever
from ai.rag_pipeline.semantic import FaissProjection, embedder_from_config
from ai.tests.test_planner_adaptive import Approver


@pytest.fixture
def local_target():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><body>Local SQL injection fixture: item id=1</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/item?id=1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.skipif(os.environ.get("PWN_AI_RUN_LIVE_MODEL_TEST") != "1",
                    reason="opt-in real API model test")
def test_live_semantic_tool_and_cwe_search():
    load_project_env(Path(__file__).resolve().parents[2])
    cfg = load_model_config(Path(__file__).resolve().parents[1] / "config/models.yaml")
    model_id = cfg["models"]["embedding"]["model_id"]
    with KnowledgeRepository() as repo:
        assert repo.embedded_count(model_id, "nvd_cve") == repo.document_count("nvd_cve")
        embedder = embedder_from_config(cfg, expected_digest=repo.model_digest(model_id))
        projection = FaissProjection(repo, model_id, embedder)
        tool_hits = projection.search("sqlmap flag to select the id parameter",
                                      source_kinds=["tool_doc"], top_k=3)
        cwe_hits = projection.search("cross-site scripting when untrusted data is rendered as HTML",
                                     source_kinds=["mitre_cwe"], top_k=3)
        cve_hits = projection.search("Apache Log4j2 JNDI lookup remote code execution vulnerability",
                                     source_kinds=["nvd_cve"], top_k=10)
        assert any(hit.document_id == "tool:sql_injection:targeting_flags"
                   for hit in tool_hits)
        assert cwe_hits[0].source_id == "CWE-79"
        assert any(hit.source_id == "CVE-2021-44228" for hit in cve_hits)
        assert repo.exact_search("CVE-2021-44228")[0].source_id == "CVE-2021-44228"

        class RollbackFixture(Exception):
            pass

        scope = "https://local-retrieval-fixture.invalid:443"
        with pytest.raises(RollbackFixture):
            with repo.conn.transaction():
                for kind in ("scan", "evidence"):
                    body = f"Observed SQLSTATE syntax error in id parameter ({kind})"
                    document_id = repo.add_runtime_document(
                        kind=kind, session_id="nomic-live-fixture", target_scope=scope,
                        task_id=kind, title=f"{kind} fixture", body=body,
                        source_ref=f"pwnai://fixture/{kind}")
                    vector = embedder.embed([body], task="document")[0]
                    row_id = repo.upsert_embedding(document_id, model_id, vector)
                    projection.add_vector(row_id, vector, source_kind=kind)
                    hits = projection.search("SQLSTATE error in the id parameter",
                                             source_kinds=[kind], target_scope=scope, top_k=1)
                    assert hits[0].document_id == document_id
                    assert not projection.search_vector(vector, source_kinds=[kind],
                                                        target_scope="https://other.invalid:443", top_k=1)
                    retrieved = ToolRetriever(repo, projection, target_scope=scope).retrieve_knowledge_result(
                        "SQLSTATE error in the id parameter", source_kinds=[kind])
                    assert body in retrieved.text and retrieved.tools == ()
                raise RollbackFixture()


@pytest.mark.skipif(os.environ.get("PWN_AI_RUN_LIVE_MODEL_TEST") != "1",
                    reason="opt-in local Nomic model test")
def test_live_nomic_encoder_handles_long_odd_length_input():
    load_project_env(Path(__file__).resolve().parents[2])
    cfg = load_model_config(Path(__file__).resolve().parents[1] / "config/models.yaml")
    embedder = embedder_from_config(cfg)
    words = ["injection"] * 2100
    while True:
        text = " ".join(words)
        token_count = len(embedder.tokenizer.encode("search_query: " + text).ids)
        if token_count > 2048 and token_count % 2:
            break
        words.append("injection")
    vector = embedder.embed([text], task="query")
    assert vector.shape == (1, 768)
    assert np.isfinite(vector).all()
    assert np.isclose(np.linalg.norm(vector[0]), 1)


@pytest.mark.skipif(os.environ.get("PWN_AI_RUN_LIVE_MODEL_TEST") != "1",
                    reason="opt-in real API model test")
def test_live_autonomous_runner_retrieves_database_tool_parameters(tmp_path, monkeypatch,
                                                                   local_target):
    import ai.orchestration.session_controller as controller

    class RollbackFixture(Exception):
        pass

    load_project_env(Path(__file__).resolve().parents[2])
    real_runner = RunManager(Path(__file__).resolve().parents[2])
    class RecordingRunner:
        def __init__(self):
            self.requests = []
            self.results = []
        def execute(self, request, *, timeout_seconds=None):
            self.requests.append(request)
            result = real_runner.execute(request, timeout_seconds=min(timeout_seconds or 90, 90))
            self.results.append(result)
            return result
    runner = RecordingRunner()
    monkeypatch.setattr(controller, "RunManager", lambda **kwargs: runner)
    monkeypatch.setattr(controller, "ActionFilter", lambda **kwargs: Approver())

    with KnowledgeRepository() as repo:
        monkeypatch.setattr(controller, "KnowledgeRepository", lambda: repo)
        original_close = repo.close
        repo.close = lambda: None
        try:
            args = controller._build_parser().parse_args([
                "--goal", "Perform one documented SQL injection check for the id parameter "
                          "and report only the observed result.",
                "--target-url", local_target,
                "--max-tasks", "1", "--max-replans", "0",
                "--max-actions-per-objective", "1", "--auto-approve",
                "--output-dir", str(tmp_path),
            ])
            with pytest.raises(RollbackFixture):
                with repo.conn.transaction():
                    state = controller.run_session(args)
                    assert runner.requests, "Live model did not produce a documented tool action"
                    assert runner.requests[0].tool_name == "sql_injection"
                    assert runner.requests[0].target.url == local_target
                    options = runner.requests[0].args.get("options")
                    assert isinstance(options, dict) and options
                    docs = "\n".join(hit.body for hit in repo.tool_documents("sql_injection"))
                    assert all(flag in docs for flag in options)
                    assert options.get("-p", "id") == "id"  # the URL has only id
                    assert runner.results and runner.results[0].returncode == 0
                    assert runner.results[0].success
                    assert "sqlmap" in str(runner.results[0].raw_output).lower()
                    context = state.get("knowledgebase_context", "")
                    assert "CVE-" in context or "CWE-" in context
                    assert any("sql_injection" in step.get("retrieved_tools", [])
                               for iteration in state.get("head_iterations", [])
                               for step in iteration.get("implementor_steps", []))
                    assert state["objective_feedback"]
                    assert "feedback unavailable" not in state["objective_feedback"][0]["summary"].lower()
                    assert all(item["source"] == "model" for item in state["attempt_reflections"])
                    assert state["session_reflection"]["source"] == "model"
                    assert state.get("report_path")
                    raise RollbackFixture()
        finally:
            repo.close = original_close
