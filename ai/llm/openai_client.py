"""OpenAI-compatible chat clients shared by the runner and API."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml
from openai import OpenAI


def load_model_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as handle:
        cfg = yaml.safe_load(handle) or {}
    if not isinstance(cfg.get("providers"), dict) or not isinstance(cfg.get("models"), dict):
        raise ValueError(f"Missing providers or models mapping in {config_path}")
    for role in ("head", "implementor", "embedding"):
        if not isinstance(cfg["models"].get(role), dict):
            raise ValueError(f"Missing models.{role} in {config_path}")
    return cfg


def resolve_model_config(cfg: Mapping[str, Any], role: str) -> dict[str, Any]:
    """Feedback inherits head settings unless explicitly overridden."""
    models = cfg.get("models", {})
    inherited = dict(models.get("head", {})) if role == "feedback" else {}
    role_cfg = models.get(role, {})
    if not isinstance(role_cfg, dict):
        raise ValueError(f"models.{role} must be a mapping")
    return {**inherited, **role_cfg}


def resolve_model_connection(cfg: Mapping[str, Any], role: str) -> dict[str, str]:
    role_cfg = resolve_model_config(cfg, role)
    provider = str(role_cfg.get("provider", "")).strip()
    providers = cfg.get("providers", {})
    provider_cfg = providers.get(provider) if isinstance(providers, dict) else None
    if not provider or not isinstance(provider_cfg, dict):
        raise ValueError(f"models.{role} must select a configured API provider")
    base_url = str(provider_cfg.get("base_url", "")).strip()
    api_key_env = str(provider_cfg.get("api_key_env", "")).strip()
    if not base_url.startswith(("https://", "http://")) or not api_key_env:
        raise ValueError(f"Provider {provider!r} needs base_url and api_key_env")
    api_key = os.environ.get(api_key_env, "").strip()
    if not api_key:
        raise ValueError(f"Provider {provider!r} requires {api_key_env} in the environment")
    return {
        "provider": provider,
        "base_url": base_url.rstrip("/"),
        "api_key_env": api_key_env,
        "api_key": api_key,
    }


@dataclass(frozen=True)
class TextResponse:
    content: str


def _openai_messages(messages: Sequence[Any]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    roles = {"system": "system", "human": "user", "ai": "assistant", "user": "user",
             "assistant": "assistant"}
    for message in messages:
        if isinstance(message, dict):
            role = str(message.get("role", ""))
            content = message.get("content", "")
        else:
            role = str(getattr(message, "type", ""))
            content = getattr(message, "content", "")
        if role not in roles or not isinstance(content, str):
            raise ValueError(f"Unsupported chat message role or content: {role!r}")
        converted.append({"role": roles[role], "content": content})
    return converted


class OpenAIChatClient:
    """Small role client with the invoke/stream interface used by the agents."""

    def __init__(self, *, model: str, base_url: str, api_key: str,
                 temperature: float, max_tokens: int, timeout: float = 120,
                 reasoning_effort: str | None = None):
        if not model or max_tokens < 1:
            raise ValueError("Chat model and positive max_tokens are required")
        if reasoning_effort is not None and reasoning_effort not in {"none", "low", "high", "max"}:
            raise ValueError("Unsupported reasoning_effort")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort
        self.client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout,
                             max_retries=2)

    def _request(self, messages: Sequence[Any], *, stream: bool) -> Any:
        kwargs: dict[str, Any] = {}
        if self.reasoning_effort is not None:
            kwargs["reasoning_effort"] = self.reasoning_effort
        return self.client.chat.completions.create(
            model=self.model, messages=_openai_messages(messages),
            temperature=self.temperature, max_tokens=self.max_tokens, stream=stream,
            **kwargs)

    def invoke(self, messages: Sequence[Any], **_: Any) -> TextResponse:
        response = self._request(messages, stream=False)
        content = response.choices[0].message.content
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError(f"Chat model {self.model!r} returned no text")
        return TextResponse(content)

    def stream(self, messages: Sequence[Any], **_: Any):
        for chunk in self._request(messages, stream=True):
            content = chunk.choices[0].delta.content if chunk.choices else None
            if content:
                yield TextResponse(content)


class StreamingChatClient:
    """Show head and feedback output while preserving the agent invoke interface."""

    def __init__(self, llm: OpenAIChatClient, label: str = "LLM"):
        self._llm = llm
        self._label = label

    def invoke(self, messages: Sequence[Any], **kwargs: Any) -> TextResponse:
        print(f"\n{'=' * 60}\n[{self._label}] Thinking...\n{'=' * 60}")
        pieces: list[str] = []
        try:
            for chunk in self._llm.stream(messages, **kwargs):
                pieces.append(chunk.content)
                sys.stdout.write(chunk.content)
                sys.stdout.flush()
        except Exception:
            if pieces:
                raise
            response = self._llm.invoke(messages, **kwargs)
            print(response.content)
            print("=" * 60)
            return response
        print(f"\n{'=' * 60}")
        if not pieces:
            raise RuntimeError(f"{self._label} returned no text")
        return TextResponse("".join(pieces))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._llm, name)


def _build_model_client(cfg: Mapping[str, Any], role: str) -> OpenAIChatClient:
    model_cfg = resolve_model_config(cfg, role)
    connection = resolve_model_connection(cfg, role)
    return OpenAIChatClient(
        model=str(model_cfg["model"]), base_url=connection["base_url"],
        api_key=connection["api_key"],
        temperature=float(model_cfg.get("temperature", 0.2)),
        max_tokens=int(model_cfg.get("max_tokens", 4096)),
        timeout=float(model_cfg.get("timeout_seconds", 120)),
        reasoning_effort=model_cfg.get("reasoning_effort"),
    )


def build_chat_clients(config_path: Path) -> tuple[StreamingChatClient, OpenAIChatClient, dict[str, Any]]:
    cfg = load_model_config(config_path)
    return (StreamingChatClient(_build_model_client(cfg, "head"), "Head LLM"),
            _build_model_client(cfg, "implementor"), cfg)


def build_feedback_client(cfg: Mapping[str, Any]) -> StreamingChatClient:
    return StreamingChatClient(_build_model_client(cfg, "feedback"), "Feedback LLM")
