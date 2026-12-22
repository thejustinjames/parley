"""Gemini adapter (official `google-genai` SDK)."""

from __future__ import annotations

from ..config import AgentSpec
from ..models import AdapterError, ModelReply, ModelRequest
from .base import Stopwatch, require_key


class GeminiAdapter:
    provider = "gemini"

    def __init__(self, spec: AgentSpec):
        from google import genai

        self.spec = spec
        self._genai = genai
        from google.genai import types

        # The agent's timeout, in milliseconds, or the SDK's default would hold a hung call indefinitely.
        self.client = genai.Client(api_key=require_key(spec, "GEMINI_API_KEY"),
                                   http_options=types.HttpOptions(timeout=int(spec.request_timeout_s * 1000)))

    async def generate(self, request: ModelRequest) -> ModelReply:
        from google.genai import errors, types

        contents = [
            types.Content(role="model" if m["role"] == "assistant" else "user",
                          parts=[types.Part(text=m["content"])])
            for m in request.messages
        ]
        cfg: dict = {"max_output_tokens": request.max_output_tokens}
        sampling: dict = {}
        if request.system:
            cfg["system_instruction"] = request.system
        if request.temperature is not None:
            cfg["temperature"] = request.temperature
            sampling["temperature"] = request.temperature
        else:
            sampling["temperature"] = "unsupported"
        if request.seed is not None:
            cfg["seed"] = request.seed
            sampling["seed"] = request.seed  # honoured best-effort; not a determinism guarantee
        else:
            sampling["seed"] = "unsupported"
        if request.json_schema and self.spec.structured_output:
            cfg["response_mime_type"] = "application/json"

        try:
            with Stopwatch() as sw:
                resp = await self.client.aio.models.generate_content(
                    model=request.model_id, contents=contents, config=types.GenerateContentConfig(**cfg)
                )
        except errors.APIError as exc:
            code = getattr(exc, "code", None)
            kind = ("rate_limited" if code == 429 else "unavailable" if code in (500, 502, 503, 504)
                    else "auth" if code in (401, 403) else "bad_request")
            raise AdapterError(f"Gemini API error {code}: {exc}", status=code, kind=kind) from exc
        except (TimeoutError, OSError) as exc:
            raise AdapterError(f"Gemini: {type(exc).__name__}: {exc}", kind="timeout"
                               if isinstance(exc, TimeoutError) else "unavailable") from exc
        except Exception as exc:  # noqa: BLE001 - the SDK's HTTP library raises its own transport errors
            name = type(exc).__name__
            if "Timeout" in name:
                raise AdapterError(f"Gemini: {name}: {exc}", kind="timeout") from exc
            if any(k in name for k in ("Connect", "Network", "Transport", "Protocol", "RemoteDisconnected")):
                raise AdapterError(f"Gemini: {name}: {exc}", kind="unavailable") from exc
            raise

        um = resp.usage_metadata
        usage = um.model_dump(mode="json", exclude_none=True) if um else {}
        finish = None
        if resp.candidates:
            fr = resp.candidates[0].finish_reason
            finish = getattr(fr, "value", str(fr)) if fr is not None else None
        return ModelReply(
            text=resp.text or "",
            provider_response_id=getattr(resp, "response_id", None),
            actual_model_id=getattr(resp, "model_version", None) or request.model_id,
            input_tokens=getattr(um, "prompt_token_count", None) if um else None,
            # Thinking tokens are billed as output, and the budgets and costs must count them.
            output_tokens=(None if not um or um.candidates_token_count is None else
                           um.candidates_token_count + (getattr(um, "thoughts_token_count", None) or 0)),
            latency_ms=sw.ms,
            finish_reason=finish,
            raw_usage=usage,
            sampling_applied=sampling,
            raw_response=resp.model_dump(mode="json", exclude_none=True),
        )
