"""Live PostgreSQL/pgvector checks; skip on machines without the local database."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
import numpy as np

from ai.config.env_loader import load_project_env
from ai.contracts.schemas import Finding
from ai.orchestration.langgraph_flow import build_phase1_graph
from ai.rag_pipeline.repository import KnowledgeRepository, scope_from_target
from ai.rag_pipeline.retriever import ToolRetriever
from ai.rag_pipeline.semantic import FaissProjection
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


def test_postgres_exact_ids_tool_docs_bm25_faiss_and_pgvector(repo, monkeypatch):
    model_id = "nomic-embed-text-v1.5-fp16-768"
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
        WHERE e.model_id = %s AND d.source_kind = 'nvd_cve'
        LIMIT 1
    """, (model_id,)).fetchone()
    projection = FaissProjection(repo, model_id, None)
    assert projection.count >= 1500
    assert projection.kind_indexes["tool_doc"].ntotal == 23
    assert projection.kind_indexes["mitre_cwe"].ntotal == 1477
    build = repo.conn.execute("""
        SELECT vector_count, source_counts, corpus_sha256 FROM kb.vector_index_builds
        WHERE model_id = %s ORDER BY build_id DESC LIMIT 1
    """, (model_id,)).fetchone()
    assert build["vector_count"] == projection.count
    assert build["source_counts"]["tool_doc"] == 23
    assert len(build["corpus_sha256"].strip()) == 64
    row = repo.conn.execute("""
        SELECT d.row_id, e.embedding::text FROM kb.document_embeddings e
        JOIN kb.documents d USING(document_id)
        WHERE e.model_id = %s AND d.document_id = 'tool:sql_injection:detection_flags'
    """, (model_id,)).fetchone()
    vector = [float(value) for value in row["embedding"].strip("[]").split(",")]
    hits = projection.search_vector(vector, source_kinds=["tool_doc"], top_k=1)
    assert hits[0].document_id == "tool:sql_injection:detection_flags"
    assert hits[0].score > 0.99
    pg_hits = repo.vector_search(model_id, vector,
                                 source_kinds=["tool_doc"], limit=1)
    assert pg_hits[0].document_id == hits[0].document_id
    assert pg_hits[0].score_type == "pgvector_cosine"
    class FixtureEmbedder:
        model = "fixture"
        dimensions = 768
        protocol = repo.embedding_protocol(model_id)

        def digest(self):
            return repo.model_digest(model_id)

        def embed(self, texts, *, task="document"):
            return np.tile(np.asarray(vector, dtype=np.float32), (len(texts), 1))

    embedder = FixtureEmbedder()
    embedder.model_id = model_id
    projection.embedder = embedder
    semantic_hits = projection.search("Find SQL injection with sqlmap batch detection flags",
                                      source_kinds=["tool_doc"], top_k=3)
    assert semantic_hits[0].document_id.startswith("tool:sql_injection:")
    fallback = ToolRetriever(repo, projection)
    if repo.embedded_count(model_id, "nvd_cve") < repo.document_count("nvd_cve"):
        assert fallback._semantic_search("Log4Shell JNDI",
                                         source_kinds=["nvd_cve"], top_k=3) == []
    with monkeypatch.context() as forced:
        forced.setattr(projection, "search", lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("forced FAISS failure")))
        assert fallback._semantic_search("Find SQL injection with sqlmap batch detection flags",
                                         source_kinds=["tool_doc"], top_k=3)[0].document_id.startswith(
                                             "tool:sql_injection:")
    logged = repo.conn.execute("""
        SELECT query_length, retrieval_mode, result_document_ids FROM kb.retrieval_logs
        WHERE query_sha256 = %s ORDER BY retrieval_id DESC LIMIT 1
    """, (hashlib.sha256(b"nuclei_xss").hexdigest(),)).fetchone()
    assert logged["query_length"] == len("nuclei_xss")
    assert logged["retrieval_mode"] == "tool_all"
    assert len(logged["result_document_ids"]) > 0
    if public:
        public_vector = [float(value) for value in public["embedding"].strip("[]").split(",")]
        public_hits = projection.search_vector(public_vector, source_kinds=["nvd_cve"], top_k=1)
        assert public_hits[0].document_id == public["document_id"]

    class RollbackFixture(Exception):
        pass

    scope = scope_from_target({"url": URL})
    with pytest.raises(RollbackFixture):
        with repo.conn.transaction():
            texts = {
                "scan": "Observed SQLSTATE syntax error while checking the id parameter",
                "evidence": "Finding evidence: the id parameter produced SQLSTATE syntax error",
            }
            for kind, body in texts.items():
                document_id = repo.add_runtime_document(
                    kind=kind, session_id="semantic-fixture", target_scope=scope,
                    task_id=kind, title=f"{kind} fixture", body=body,
                    source_ref=f"pwnai://fixture/{kind}")
                embedding = embedder.embed([body], task="document")[0]
                row_id = repo.upsert_embedding(document_id, model_id, embedding)
                projection.add_vector(row_id, embedding, source_kind=kind)
                semantic = projection.search("SQLSTATE error in id parameter",
                                             source_kinds=[kind], target_scope=scope, top_k=1)
                assert semantic[0].document_id == document_id
                assert not projection.search_vector(embedding, source_kinds=[kind],
                                                    target_scope="https://other.invalid:443", top_k=1)
                assert repo.vector_search(model_id, embedding,
                                          source_kinds=[kind], target_scope=scope,
                                          limit=1)[0].document_id == document_id
                assert not repo.vector_search(model_id, embedding,
                                              source_kinds=[kind],
                                              target_scope="https://other.invalid:443", limit=1)
                current_session = ToolRetriever(repo, projection, target_scope=scope)
                retrieved = current_session.retrieve_knowledge_result(
                    "SQLSTATE error in id parameter", source_kinds=[kind])
                assert texts[kind] in retrieved.text and retrieved.tools == ()
                other_target = ToolRetriever(
                    repo, projection, target_scope="https://other.invalid:443")
                with pytest.raises(LookupError):
                    other_target.retrieve_knowledge_result(
                        "SQLSTATE error in id parameter", source_kinds=[kind])
            raise RollbackFixture()


def test_database_tool_docs_match_migration_seed_in_order(repo):
    seed = json.loads((Path(__file__).resolve().parents[1] /
                       "knowledgebase/migrations/tool_docs_v1.json").read_text(encoding="utf-8"))
    rows = repo.conn.execute("""
        SELECT d.document_id, d.body, t.tool_name, t.category, t.position
        FROM kb.documents d JOIN kb.tool_documents t USING (document_id)
    """).fetchall()
    actual = {(row["tool_name"], row["category"]): row for row in rows}
    positions = {}
    assert len(actual) == len(seed)
    for item in seed:
        tool, category = item["tool"], item["category"]
        expected_position = positions.get(tool, 0)
        positions[tool] = expected_position + 1
        row = actual[(tool, category)]
        assert row["document_id"] == f"tool:{tool}:{category}"
        assert row["body"] == f"[{tool}] [{category}]\n{item['content'].strip()}"
        assert row["position"] == expected_position


def test_public_source_manifest_matches_database_provenance(repo):
    manifest = json.loads((Path(__file__).resolve().parents[1] /
                           "knowledgebase/source-manifest.json").read_text(encoding="utf-8"))
    counts = manifest["counts"]
    actual = repo.conn.execute("""
        SELECT (SELECT count(*) FROM kb.cves) AS cves,
               (SELECT count(*) FROM kb.cwe_entries) AS cwe_entries,
               (SELECT count(*) FROM kb.documents
                WHERE source_kind IN ('nvd_cve', 'mitre_cwe')) AS public_documents
    """).fetchone()
    assert all(counts[key] == actual[key] for key in ("cves", "cwe_entries", "public_documents"))
    sources = repo.conn.execute("""
        SELECT source_key, source_kind, source_version, source_url,
               archive_sha256, content_sha256, record_count
        FROM kb.source_imports WHERE source_kind IN ('nvd_cve', 'mitre_cwe')
    """).fetchall()
    by_key = {row["source_key"]: row for row in sources}
    assert len(by_key) == len(manifest["sources"]) == 12
    for item in manifest["sources"]:
        row = by_key[item["key"]]
        assert (row["source_kind"], row["source_version"], row["source_url"],
                row["archive_sha256"].strip(), row["content_sha256"].strip(),
                row["record_count"]) == (item["kind"], item["version"], item["url"],
                                         item["archive_sha256"], item["content_sha256"],
                                         item["record_count"])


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


@pytest.mark.parametrize("force_faiss_failure", [False, True])
def test_controller_boots_real_postgres_and_runs_scripted_session(
        repo, tmp_path, monkeypatch, force_faiss_failure):
    import yaml
    import ai.orchestration.session_controller as controller

    class RollbackFixture(Exception):
        pass

    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] /
                          "config/models.yaml").read_text(encoding="utf-8"))
    head = HeadLLM(observation())
    impl = LLM(RETRIEVE, final(), returned())
    runner = Runner({"stdout": "controller database evidence FLAG{runner-kb}"})
    monkeypatch.setattr(controller, "build_chat_clients",
                        lambda path: (HeadProtocolFixture(head), impl, cfg))
    model_id = cfg["models"]["embedding"]["model_id"]
    class FixtureEmbedder:
        model = "fixture"
        dimensions = 768
        protocol = repo.embedding_protocol(model_id)
        def digest(self):
            return repo.model_digest(model_id)
        def embed(self, texts, *, task="document"):
            return np.tile(np.ones(768, dtype=np.float32) / np.sqrt(768),
                           (len(texts), 1))
    embedder = FixtureEmbedder()
    embedder.model_id = model_id
    monkeypatch.setattr(controller, "embedder_from_config", lambda *args, **kwargs: embedder)
    monkeypatch.setattr(controller, "build_feedback_client", lambda config: FeedbackLLM())
    monkeypatch.setattr(controller, "RunManager", lambda **kwargs: runner)
    monkeypatch.setattr(controller, "ActionFilter", lambda **kwargs: Approver())
    monkeypatch.setattr(controller, "KnowledgeRepository", lambda: repo)
    if force_faiss_failure:
        def unavailable(*args):
            raise RuntimeError("FAISS unavailable in fixture")
        monkeypatch.setattr(controller, "FaissProjection", unavailable)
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
                    WHERE document_id = %s AND model_id = %s
                """, (hits[0].document_id, model_id)).fetchone()["n"]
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
