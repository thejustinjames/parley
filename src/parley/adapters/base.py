"""Adapter registry and shared helpers."""

from __future__ import annotations

import os
import time

from ..config import AgentSpec
from ..models import AdapterError, ModelAdapter


def api_key(spec: AgentSpec, default_env: str) -> str | None:
    """Read the key from the environment. Keys never enter configs, prompts or events."""
    env = spec.api_key_env or default_env
    return os.environ.get(env)


def require_key(spec: AgentSpec, default_env: str) -> str:
    key = api_key(spec, default_env)
    if not key:
        raise AdapterError(f"{spec.agent_id}: environment variable {spec.api_key_env or default_env} is not set")
    return key


class Stopwatch:
    def __enter__(self) -> "Stopwatch":
        self.t0 = time.monotonic()
        return self

    def __exit__(self, *exc) -> None:
        self.ms = int((time.monotonic() - self.t0) * 1000)


def build_adapter(spec: AgentSpec, endpoint=None) -> ModelAdapter:
    if spec.provider == "anthropic":
        from .anthropic import AnthropicAdapter

        return AnthropicAdapter(spec)
    if spec.provider == "openai":
        from .openai import OpenAIAdapter

        return OpenAIAdapter(spec)
    if spec.provider == "gemini":
        from .gemini import GeminiAdapter

        return GeminiAdapter(spec)
    if spec.provider == "local":
        from .local import LocalAdapter

        return LocalAdapter(spec, endpoint)
    if spec.provider == "claude-cli":
        from .harness import ClaudeCliAdapter

        return ClaudeCliAdapter(spec, endpoint)
    if spec.provider == "codex-cli":
        from .harness import CodexCliAdapter

        return CodexCliAdapter(spec, endpoint)
    if spec.provider == "mcp":
        from .harness import McpAdapter

        return McpAdapter(spec, endpoint)
    if spec.provider == "mock":
        from .mock import MockAdapter

        return MockAdapter(spec)
    raise AdapterError(f"unknown provider {spec.provider!r}")


def model_matches(pinned: str, actual: str | None) -> bool:
    """True when the provider reports the pinned model (or a dated snapshot of it).

    Providers may echo an alias as a dated snapshot (e.g. "x" -> "x-2026-01-01").
    Anything else is a substitution and is handled per `on_model_mismatch`.
    """
    if not actual:
        return False
    if actual == pinned:
        return True
    if actual.startswith(pinned + "-") or actual.startswith(pinned + "@"):
        return True
    # Some APIs prefix the resource path, e.g. "models/gemini-x".
    return actual.removeprefix("models/") == pinned.removeprefix("models/")
