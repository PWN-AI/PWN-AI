"""Opt-in live model, PostgreSQL retrieval and real local tool execution test.

Run with PWN_AI_RUN_LIVE_MODEL_TEST=1 and configured API credentials.
Only the temporary server created here is probed.
"""

import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from ai.config.env_loader import load_project_env
from ai.execution.run_manager import RunManager
from ai.llm.openai_client import load_model_config
from ai.rag_pipeline.repository import KnowledgeRepository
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
        embedder = embedder_from_config(cfg, expected_digest=repo.model_digest(model_id))
        projection = FaissProjection(repo, model_id, embedder)
        tool_hits = projection.search("sqlmap flag to select the id parameter",
                                      source_kinds=["tool_doc"], top_k=3)
        cwe_hits = projection.search("cross-site scripting when untrusted data is rendered as HTML",
                                     source_kinds=["mitre_cwe"], top_k=3)
        assert tool_hits[0].document_id == "tool:sql_injection:detection_flags"
        assert any(hit.source_id in {"CWE-79", "CWE-80"} for hit in cwe_hits)
        assert repo.exact_search("CVE-2021-44228")[0].source_id == "CVE-2021-44228"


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
