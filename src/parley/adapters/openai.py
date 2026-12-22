"""OpenAI Responses API adapter (official `openai` SDK).

Seeds are not part of the Responses API and are logged as unsupported. Reasoning
models reject temperature; it is sent only when the agent spec sets one.
"""

from __future__ import annotations

from ..config import AgentSpec
from ..models import AdapterError, ModelReply, ModelRequest
from .base import Stopwatch, require_key


class OpenAIAdapter:
    provider = "openai"

    def __init__(self, spec: AgentSpec):
        import openai

        self.spec = spec
        self._openai = openai
        self.client = openai.AsyncOpenAI(
            api_key=require_key(spec, "OPENAI_API_KEY"),
            base_url=spec.base_url,
            timeout=spec.request_timeout_s,
            max_retries=0,
        )

    async def generate(self, request: ModelRequest) -> ModelReply:
        kwargs: dict = {
            "model": request.model_id,
            "input": request.messages,
            "max_output_tokens": request.max_output_tokens,
            "store": False,
        }
        if request.system:
            kwargs["instructions"] = request.system
        if self.spec.effort:
            kwargs["reasoning"] = {"effort": self.spec.effort}
        if request.json_schema and self.spec.structured_output:
            kwargs["text"] = {"format": {"type": "json_schema", "name": "agent_output",
                                         "schema": request.json_schema, "strict": True}}
        sampling = {"seed": "unsupported"}
        if request.temperature is not None and self.spec.temperature is not None:
            kwargs["temperature"] = request.temperature
            sampling["temperature"] = request.temperature
        else:
            sampling["temperature"] = "unsupported"

        o = self._openai
        try:
            with Stopwatch() as sw:
                resp = await self.client.responses.create(**kwargs)
        except o.RateLimitError as exc:
            raise AdapterError(f"rate limited: {exc}", status=429, kind="rate_limited",
                               retry_after=_retry_after(exc)) from exc
        except o.APIStatusError as exc:
            raise AdapterError(f"HTTP {exc.status_code}: {exc}", status=exc.status_code,
                               kind="unavailable" if exc.status_code >= 500 else
                               "auth" if exc.status_code in (401, 403) else "bad_request") from exc
        except o.APIConnectionError as exc:
            raise AdapterError(f"connection error: {exc}", kind="unavailable") from exc

        usage = resp.usage.model_dump() if resp.usage else {}
        finish = resp.status
        if resp.incomplete_details is not None:
            finish = f"incomplete:{resp.incomplete_details.reason}"
        return ModelReply(
            text=resp.output_text,
            provider_response_id=resp.id,
            actual_model_id=resp.model,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            latency_ms=sw.ms,
            finish_reason=finish,
            raw_usage=usage,
            sampling_applied=sampling,
            raw_response=resp.model_dump(mode="json"),
        )


def _retry_after(exc) -> float | None:
    try:
        return float(exc.response.headers.get("retry-after"))
    except (AttributeError, TypeError, ValueError):
        return None
