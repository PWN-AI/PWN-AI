"""Live PostgreSQL/pgvector checks; skip on machines without the local database."""

import os
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from ai.config.env_loader import load_project_env
from ai.contracts.schemas import Finding
from ai.orchestration.langgraph_flow import build_phase1_graph
from ai.rag_pipeline.repository import KnowledgeRepository, scope_from_target
from ai.rag_pipeline.retriever import ToolRetriever
from ai.rag_pipeline.semantic import FaissProjection, OllamaEmbedder
from ai.tests.test_planner_adaptive import (
    Analyzer, Approver, FeedbackLLM, HeadLLM, HeadProtocolFixture, LLM,
    RETRIEVE, Reporter, Runner,
    compiler, final, observation, planner, returned, reviewer, URL,
)


@pytest.fixture
def repo():
    load_project_env(Path(__file__).resolve().parents[2])
    if not os.environ.get("PWN_AI_KB_DSN"):
        pytest.skip("PWN_AI_KB_DSN is not configured")
    with KnowledgeRepository() as connection:
        yield connection


def test_postgres_exact_ids_tool_docs_bm25_and_faiss(repo):
    assert repo.require_ready() == 23
    assert repo.exact_search("CVE-2021-44228")[0].source_id == "CVE-2021-44228"
    assert repo.exact_search("CWE-79")[0].source_id == "CWE-79"
    retriever = ToolRetriever(repo)
    assert "Status: Analyzed" in retriever.retrieve_knowledge_result(
        "CVE-2021-44228", exact_only=True).text
    tool = retriever.retrieve_all_for_tool_result("nuclei_xss")
    assert tool.tools == ("nuclei_xss",) and "nuclei" in tool.text.lower()
    args = retriever.retrieve_for_tool_result("sql_injection", "--batch flag")
    assert args.tools == ("sql_injection",) and "--batch" in args.text
    assert retriever._bm25("SQL injection", source_kinds=["nvd_cve"])
    public = repo.conn.execute("""
        SELECT d.document_id, e.embedding::text AS embedding
        FROM kb.document_embeddings e JOIN kb.documents d USING(document_id)
        WHERE e.model_id = 'nomic-embed-text' AND d.source_kind = 'nvd_cve'
        LIMIT 1
    """).fetchone()
    projection = FaissProjection(repo, "nomic-embed-text", None)
    assert projection.count >= 23
    row = repo.conn.execute("""
        SELECT d.row_id, e.embedding::text FROM kb.document_embeddings e
        JOIN kb.documents d USING(document_id)
        WHERE e.model_id = 'nomic-embed-text' AND d.document_id = 'tool:sql_injection:detection_flags'
    """).fetchone()
    vector = [float(value) for value in row["embedding"].strip("[]").split(",")]
    hits = projection.search_vector(vector, source_kinds=["tool_doc"], top_k=1)
    assert hits[0].document_id == "tool:sql_injection:detection_flags"
    assert hits[0].score > 0.99
    embedder = OllamaEmbedder("nomic-embed-text",
                              os.environ.get("PWN_AI_EMBED_URL", "http://127.0.0.1:11435"),
                              expected_digest=repo.model_digest("nomic-embed-text"))
    projection.embedder = embedder
    semantic_hits = projection.search("Find SQL injection with sqlmap batch detection flags",
                                      source_kinds=["tool_doc"], top_k=3)
    assert semantic_hits[0].document_id.startswith("tool:sql_injection:")
    if public:
        public_vector = [float(value) for value in public["embedding"].strip("[]").split(",")]
        public_hits = projection.search_vector(public_vector, source_kinds=["nvd_cve"], top_k=1)
        assert public_hits[0].document_id == public["document_id"]


def test_full_agent_graph_uses_database_docs_and_captures_exact_evidence(repo, tmp_path):
    class RollbackFixture(Exception):
        pass

    scope = scope_from_target({"url": URL})
    retriever = ToolRetriever(repo, target_scope=scope)
    output = "FLAG{kb-integration} /admin/config.php SQLSTATE[23000] id=1' OR 1=1-- token_%x"
    runner = Runner({"stdout": output})
    class FindingAnalyzer:
        def analyze(self, request, result):
            return [Finding(finding_id="kb-integration", tool_name=request.tool_name,
                            title="Observed integration evidence", evidence="EVIDENCE_MARKER_123")]
    graph = build_phase1_graph(
        planner=planner(HeadLLM(observation())), feedback=reviewer(),
        implementor=compiler(LLM(RETRIEVE, final(), returned()), retriever),
        action_filter=Approver(), run_manager=runner, analyzer=FindingAnalyzer(),
        reporter=Reporter(), knowledge_repository=repo,
    ).compile()
    with pytest.raises(RollbackFixture):
        with repo.conn.transaction():
            state = graph.invoke({"session_id": "db-integration", "user_goal": "Check XSS",
                                  "target": {"url": URL}, "output_dir": str(tmp_path),
                                  "max_replans": 0}, config={"recursion_limit": 200})
            assert len(runner.requests) == 1
            assert state["head_iterations"][0]["implementor_steps"][0]["retrieved_tools"] == ["nuclei_xss"]
            for literal in ("FLAG{kb-integration}", "/admin/config.php",
                            "SQLSTATE[23000]", "id=1' OR 1=1--", "token_%x"):
                hits = repo.exact_search(literal, source_kinds=["scan"], target_scope=scope)
                assert len(hits) == 1 and hits[0].source_kind == "scan"
                assert not repo.exact_search(literal, source_kinds=["scan"],
                                             target_scope="https://other.invalid:443")
            assert not repo.exact_search("flag{kb-integration}", source_kinds=["scan"],
                                         target_scope=scope)
            background = retriever.retrieve_knowledge_result("FLAG{kb-integration}", exact_only=True)
            assert background.tools == () and "FLAG{kb-integration}" in background.text
            evidence = repo.exact_search("EVIDENCE_MARKER_123", source_kinds=["evidence"],
                                         target_scope=scope)
            assert len(evidence) == 1 and evidence[0].source_kind == "evidence"
            raise RollbackFixture()


def test_controller_boots_real_postgres_and_runs_scripted_session(repo, tmp_path, monkeypatch):
    import yaml
    import ai.orchestration.session_controller as controller

    class RollbackFixture(Exception):
        pass

    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] /
                          "config/models.local.yaml").read_text(encoding="utf-8"))
    head = HeadLLM(observation())
    impl = LLM(RETRIEVE, final(), returned())
    runner = Runner({"stdout": "controller database evidence FLAG{runner-kb}"})
    monkeypatch.setattr(controller, "build_ollama_clients",
                        lambda path: (HeadProtocolFixture(head), impl, cfg))
    monkeypatch.setattr(controller, "build_feedback_client", lambda config: FeedbackLLM())
    monkeypatch.setattr(controller, "RunManager", lambda **kwargs: runner)
    monkeypatch.setattr(controller, "ActionFilter", lambda **kwargs: Approver())
    monkeypatch.setattr(controller, "KnowledgeRepository", lambda: repo)
    original_close = repo.close
    repo.close = lambda: None
    try:
        args = controller._build_parser().parse_args([
            "--goal", "Check XSS", "--target-url", URL, "--max-replans", "0",
            "--output-dir", str(tmp_path), "--auto-approve",
        ])
        with pytest.raises(RollbackFixture):
            with repo.conn.transaction():
                state = controller.run_session(args)
                assert len(runner.requests) == 1
                assert "[tool_doc]" not in state.get("knowledgebase_context", "")
                assert state["head_iterations"][0]["implementor_steps"][0]["retrieved_tools"] == ["nuclei_xss"]
                hits = repo.exact_search("FLAG{runner-kb}", source_kinds=["scan"],
                                         target_scope=scope_from_target({"url": URL}))
                assert len(hits) == 1
                count = repo.conn.execute("""
                    SELECT count(*) AS n FROM kb.document_embeddings
                    WHERE document_id = %s AND model_id = 'nomic-embed-text'
                """, (hits[0].document_id,)).fetchone()["n"]
                assert count == 1
                raise RollbackFixture()
    finally:
        repo.close = original_close


def test_windows_runner_starts_dormant_wsl_database_once(monkeypatch):
    import ai.rag_pipeline.repository as module

    class Connection:
        def execute(self, statement):
            assert statement.startswith("SET statement_timeout")
        def close(self):
            pass

    attempts, launches = [], []
    def connect(*args, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise psycopg.OperationalError("connection refused")
        return Connection()

    monkeypatch.setenv("PWN_AI_KB_WSL_DISTRO", "Debian13-WSL1")
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(module, "subprocess", SimpleNamespace(
        CREATE_NO_WINDOW=0, DEVNULL=-1,
        Popen=lambda command, **kwargs: launches.append(command)))
    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(module.psycopg, "connect", connect)
    with module.KnowledgeRepository("dbname=pwnai_knowledgebase"):
        pass
    assert len(attempts) == 2
    assert launches == [["wsl.exe", "-d", "Debian13-WSL1", "--", "sleep", "infinity"]]
