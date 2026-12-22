"""Anthropic Messages API adapter (official `anthropic` SDK).

Notes for reproducibility:
- Current Claude models reject sampling parameters (temperature, top_p, top_k), and
  the 2026-10-21 API version rejects them on every model. Temperature is sent only
  when the agent spec sets one explicitly; otherwise it is logged as unsupported.
- Seeds are not supported by the Messages API and are logged as unsupported.
- Server-side refusal fallbacks are deliberately NOT enabled: a fallback silently
  answers with a different model, which the protocol forbids. A refusal is recorded
  as a refusal.
"""

from __future__ import annotations

from ..config import AgentSpec
from ..models import AdapterError, ModelReply, ModelRequest
from .base import Stopwatch, require_key


class AnthropicAdapter:
    provider = "anthropic"

    def __init__(self, spec: AgentSpec):
        import anthropic

        self.spec = spec
        self._anthropic = anthropic
        self.client = anthropic.AsyncAnthropic(
            api_key=require_key(spec, "ANTHROPIC_API_KEY"),
            timeout=spec.request_timeout_s,
            max_retries=0,  # retries are the orchestrator's job, so each one is logged
        )

    async def generate(self, request: ModelRequest) -> ModelReply:
        kwargs: dict = {
            "model": request.model_id,
            "max_tokens": request.max_output_tokens,
            "messages": request.messages,
        }
        if request.system:
            kwargs["system"] = request.system
        output_config: dict = {}
        if self.spec.effort:
            output_config["effort"] = self.spec.effort
        if request.json_schema and self.spec.structured_output:
            output_config["format"] = {"type": "json_schema", "schema": request.json_schema}
        if output_config:
            kwargs["output_config"] = output_config
        sampling = {"seed": "unsupported"}
        if request.temperature is not None and self.spec.temperature is not None:
            kwargs["temperature"] = request.temperature
            sampling["temperature"] = request.temperature
        else:
            sampling["temperature"] = "unsupported"

        a = self._anthropic
        try:
            with Stopwatch() as sw:
                resp = await self.client.messages.create(**kwargs)
        except a.RateLimitError as exc:
            raise AdapterError(f"rate limited: {exc}", status=429, kind="rate_limited",
                               retry_after=_retry_after(exc)) from exc
        except a.APIStatusError as exc:
            raise AdapterError(f"HTTP {exc.status_code}: {exc}", status=exc.status_code,
                               kind="unavailable" if exc.status_code >= 500 else
                               "auth" if exc.status_code in (401, 403) else "bad_request") from exc
        except a.APIConnectionError as exc:
            raise AdapterError(f"connection error: {exc}", kind="unavailable") from exc

        text = "".join(block.text for block in resp.content if getattr(block, "type", None) == "text")
        usage = resp.usage.model_dump() if resp.usage else {}
        raw = resp.model_dump(mode="json")
        return ModelReply(
            text=text,
            provider_response_id=resp.id,
            actual_model_id=resp.model,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            latency_ms=sw.ms,
            finish_reason=resp.stop_reason,
            raw_usage=usage,
            sampling_applied=sampling,
            raw_response=raw,
        )


def _retry_after(exc) -> float | None:
    try:
        return float(exc.response.headers.get("retry-after"))
    except (AttributeError, TypeError, ValueError):
        return None
