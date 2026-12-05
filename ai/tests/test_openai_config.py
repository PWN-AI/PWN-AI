from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
import numpy as np
from langchain_core.messages import HumanMessage, SystemMessage

from ai.llm.openai_client import (
    build_chat_clients, resolve_model_config, resolve_model_connection,
)
from ai.rag_pipeline.semantic import CohereEmbedder


def _config():
    return {
        "providers": {
            "cohere": {"base_url": "https://api.cohere.ai/compatibility/v1",
                       "api_key_env": "COHERE_API_KEY"},
            "z_ai": {"base_url": "https://api.z.ai/api/paas/v4/",
                     "api_key_env": "Z_AI_API_KEY"},
        },
        "models": {
            "head": {"provider": "cohere", "model": "command-a-03-2025"},
            "implementor": {"provider": "z_ai", "model": "glm-5.4"},
            "embedding": {"provider": "cohere", "model": "embed-v5.0-pro"},
        },
    }


def test_role_connections_and_feedback_inheritance(monkeypatch):
    monkeypatch.setenv("COHERE_API_KEY", "cohere-fixture")
    monkeypatch.setenv("Z_AI_API_KEY", "zai-fixture")
    cfg = _config()
    assert resolve_model_connection(cfg, "head")["base_url"].endswith("/compatibility/v1")
    assert resolve_model_connection(cfg, "implementor")["provider"] == "z_ai"
    assert resolve_model_connection(cfg, "feedback")["provider"] == "cohere"
    cfg["models"]["feedback"] = {"provider": "z_ai", "model": "glm-5.3"}
    assert resolve_model_config(cfg, "feedback")["model"] == "glm-5.3"
    assert resolve_model_connection(cfg, "feedback")["provider"] == "z_ai"


def test_missing_key_and_removed_local_provider_fail_closed(monkeypatch):
    monkeypatch.delenv("COHERE_API_KEY", raising=False)
    cfg = _config()
    with pytest.raises(ValueError, match="COHERE_API_KEY"):
        resolve_model_connection(cfg, "head")
    cfg["models"]["head"]["provider"] = "local"
    with pytest.raises(ValueError, match="configured API provider"):
        resolve_model_connection(cfg, "head")


def test_chat_roles_send_openai_compatible_messages(tmp_path: Path, monkeypatch):
    import ai.llm.openai_client as module

    cfg = _config()
    cfg["models"]["implementor"]["provider"] = "cohere"
    cfg["models"]["head"]["max_tokens"] = 123
    cfg["models"]["head"]["reasoning_effort"] = "none"
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("COHERE_API_KEY", "fixture-key")
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if kwargs["stream"]:
                return iter([SimpleNamespace(choices=[
                    SimpleNamespace(delta=SimpleNamespace(content="READY"))])])
            return SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content="READY"))])

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["api_key"] == "fixture-key"
            self.chat = SimpleNamespace(completions=Completions())

    monkeypatch.setattr(module, "OpenAI", Client)
    head, implementor, _ = build_chat_clients(path)
    messages = [SystemMessage(content="system"), HumanMessage(content="user")]
    assert head.invoke(messages).content == "READY"
    assert implementor.invoke(messages).content == "READY"
    assert calls[0]["messages"] == [
        {"role": "system", "content": "system"}, {"role": "user", "content": "user"}]
    assert calls[0]["max_tokens"] == 123
    assert calls[0]["reasoning_effort"] == "none"
    assert calls[1]["model"] == "glm-5.4"
    assert "reasoning_effort" not in calls[1]


def test_task_aware_embedding_contract_and_runtime_rate_limit(monkeypatch):
    import ai.rag_pipeline.semantic as semantic
    requests_seen = []
    class Response:
        status_code = 200
        ok = True
        headers = {"content-type": "application/json"}
        def json(self):
            return {"embeddings": {"float": [[1.0] * 768]}}
    def fake_post(url, *, json, headers, timeout):
        requests_seen.append((url, json, timeout))
        assert headers["Authorization"] == "Bearer fixture-key"
        return Response()
    monkeypatch.setattr(semantic.requests, "post", fake_post)
    embedder = CohereEmbedder("embed-v5.0-pro", "fixture-768", 768,
                             "https://fixture.invalid/v2/embed", "fixture-key",
                             max_attempts=1)
    assert np.isclose(np.linalg.norm(embedder.embed(["document"], task="document")[0]), 1)
    assert np.isclose(np.linalg.norm(embedder.embed(["query"], task="query")[0]), 1)
    assert [call[1]["input_type"] for call in requests_seen] == ["search_document", "search_query"]
    assert all(call[1]["output_dimension"] == 768 for call in requests_seen)
    class RateLimited(Response):
        status_code = 429
        ok = False
        def json(self):
            return {"message": "trial token rate limit exceeded"}
    monkeypatch.setattr(semantic.requests, "post", lambda *args, **kwargs: RateLimited())
    with pytest.raises(RuntimeError, match="HTTP 429"):
        embedder.embed(["query"], task="query")
