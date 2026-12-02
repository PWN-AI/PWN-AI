"""Opt-in full model/runner smoke test against the local PostgreSQL corpus.

The execution adapter is a fixture, so this test never probes the URL.
Run with PWN_AI_RUN_LIVE_MODEL_TEST=1 and a local Ollama server.
"""

import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from ai.config.env_loader import load_project_env
from ai.rag_pipeline.repository import KnowledgeRepository
from ai.tests.test_planner_adaptive import Approver, Runner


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
                    reason="opt-in real Ollama model test")
def test_live_autonomous_runner_retrieves_database_tool_parameters(tmp_path, monkeypatch,
                                                                   local_target):
    import ai.orchestration.session_controller as controller

    class RollbackFixture(Exception):
        pass

    load_project_env(Path(__file__).resolve().parents[2])
    runner = Runner({"stdout": "Fixture result: SQL injection was not observed.",
                     "success": False, "returncode": 1})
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
                    assert any("sql_injection" in step.get("retrieved_tools", [])
                               for iteration in state.get("head_iterations", [])
                               for step in iteration.get("implementor_steps", []))
                    assert state.get("report_path")
                    raise RollbackFixture()
        finally:
            repo.close = original_close
