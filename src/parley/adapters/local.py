"""Local inference adapter for OpenAI-compatible servers you run.

Written for gateways as they actually behave:
- A LiteLLM gateway in front of vLLM or llama.cpp may cap requests in flight per key and
  answer 429 at once over the cap rather than queue. A server that serves one model at a
  time fails every call while it is busy with something else.
- A llama-server router behind a reverse proxy (self-signed TLS, IP allowlist, bearer key)
  has one slot per model, and a memory guard in front of it may refuse a load that would not
  fit with HTTP 503 naming `memguard`.

Plain HTTP over httpx, since these runners implement the chat-completions dialect rather
than a vendor SDK. Reasoning text (`reasoning_content`) is kept in the raw response and
never mixed into the answer.
"""

from __future__ import annotations

import os
import ssl

import httpx

from ..config import AgentSpec, EndpointSpec
from ..limits import endpoint_slot
from ..models import AdapterError, ModelReply, ModelRequest, classify_http_error
from .base import Stopwatch


def _verify(ep: EndpointSpec) -> ssl.SSLContext | bool:
    if ep.insecure_skip_verify:
        return False
    if ep.ca_bundle:
        path = os.path.expanduser(ep.ca_bundle)
        if not os.path.exists(path):
            raise AdapterError(f"ca_bundle {path} not found", kind="auth", retryable=False)
        ctx = ssl.create_default_context(cafile=path)
        # Lab gateways present an IP-address certificate; hostname checks still apply to it.
        return ctx
    return True


class LocalAdapter:
    provider = "local"

    def __init__(self, spec: AgentSpec, endpoint: tuple[str, EndpointSpec] | None = None, *,
                 transport: httpx.AsyncBaseTransport | None = None):
        if endpoint is None:
            if not spec.base_url:
                raise AdapterError(f"{spec.agent_id}: local agents need an endpoint or base_url", retryable=False)
            endpoint = (f"{spec.agent_id}-direct", EndpointSpec(base_url=spec.base_url, api_key_env=spec.api_key_env))
        self.spec = spec
        self.endpoint_name, self.ep = endpoint
        headers = {}
        key_env = spec.api_key_env or self.ep.api_key_env or "LOCAL_INFERENCE_API_KEY"
        key = os.environ.get(key_env)
        if self.ep.api_key_env and not key:
            raise AdapterError(f"{spec.agent_id}: environment variable {key_env} is not set", kind="auth",
                               retryable=False)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        self.client = httpx.AsyncClient(
            base_url=self.ep.base_url.rstrip("/"), headers=headers, verify=_verify(self.ep),
            timeout=httpx.Timeout(spec.request_timeout_s, connect=self.ep.connect_timeout_s),
            transport=transport,  # tests inject a fake gateway here
        )

    async def generate(self, request: ModelRequest) -> ModelReply:
        messages = ([{"role": "system", "content": request.system}] if request.system else []) + request.messages
        body: dict = {"model": request.model_id, "messages": messages, "max_tokens": request.max_output_tokens}
        sampling: dict = {}
        if request.temperature is not None:
            body["temperature"] = request.temperature
            sampling["temperature"] = request.temperature
        else:
            sampling["temperature"] = "unsupported"
        if request.seed is not None:
            body["seed"] = request.seed
            sampling["seed"] = request.seed  # honoured by vLLM and llama.cpp; not a determinism guarantee
        else:
            sampling["seed"] = "unsupported"
        if self.spec.effort:
            body["reasoning_effort"] = self.spec.effort
            sampling["reasoning_effort"] = self.spec.effort
        if request.json_schema and self.spec.structured_output:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "agent_output", "schema": request.json_schema}}
        if self.ep.insecure_skip_verify:
            sampling["tls"] = "UNVERIFIED"

        async with endpoint_slot(self.endpoint_name, self.ep.max_concurrency, request.model_id,
                                 self.ep.max_concurrency_per_model):
            try:
                with Stopwatch() as sw:
                    resp = await self.client.post("/chat/completions", json=body)
            except httpx.TimeoutException as exc:
                raise AdapterError(f"{self.endpoint_name}: timed out ({type(exc).__name__})", kind="timeout") from exc
            except httpx.TransportError as exc:
                raise AdapterError(f"{self.endpoint_name} unreachable: {exc}", kind="unavailable") from exc
        if resp.status_code >= 400:
            raise classify_http_error(resp.status_code, resp.text, resp.headers.get("retry-after"))
        try:
            data = resp.json()
        except ValueError as exc:
            raise AdapterError(f"{self.endpoint_name}: response was not JSON", kind="unavailable") from exc
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        usage = data.get("usage") or {}
        out_tokens = usage.get("completion_tokens")
        tps = round(out_tokens / (sw.ms / 1000), 2) if out_tokens and sw.ms else None
        return ModelReply(
            text=msg.get("content") or "",
            provider_response_id=data.get("id"),
            actual_model_id=data.get("model") or "",
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=out_tokens,
            latency_ms=sw.ms,
            finish_reason=choice.get("finish_reason"),
            raw_usage={**usage, "tokens_per_s": tps, "endpoint": self.endpoint_name,
                       "reasoning_chars": len(msg.get("reasoning_content") or "")},
            sampling_applied=sampling,
            raw_response=data,
        )
