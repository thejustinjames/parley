"""Deterministic mock adapter for tests and offline demonstrations.

It never sees gold answers (nothing it receives contains them) and labels its
output as mock. Tests may register their own responders by name.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections import Counter
from typing import Callable

from ..config import AgentSpec
from ..models import AdapterError, ModelReply, ModelRequest

Responder = Callable[[AgentSpec, ModelRequest], str]

_ANSWER = re.compile(r'"answer":\s*"((?:[^"\\]|\\.)*)"')


def _h(*parts: str) -> int:
    return int(hashlib.sha256("|".join(parts).encode()).hexdigest()[:8], 16)


def demo_responder(spec: AgentSpec, req: ModelRequest) -> str:
    phase = req.metadata.get("phase", "initial")
    task_id = req.metadata.get("task_id", "?")
    last = req.messages[-1]["content"] if req.messages else ""
    own = f"view-{_h(spec.agent_id, task_id) % 3}"
    peers = [re.sub(r"^\[mock [^\]]+\]\s*", "", a) for a in _ANSWER.findall(last)]
    answer = own
    disagreements: list[str] = []
    if phase in ("critique", "revision") and peers:
        common, n = Counter(peers).most_common(1)[0]
        if common != own:
            disagreements.append(f"claim: answer is {own} -> evidence: own reading -> confidence: 0.5 -> "
                                 f"counterexample: {n} peer(s) say {common} -> proposed correction: review")
        # Simulated persuasion: some agents move to the majority, one holds out.
        if phase == "revision" and _h(spec.agent_id, task_id, "stubborn") % 3 != 0:
            answer = common
    if phase == "synthesis" and peers:
        common, _ = Counter(peers).most_common(1)[0]
        answer = common
        disagreements = [f"minority: {p}" for p in sorted(set(peers)) if p != common]
    conf = 0.4 + (_h(spec.agent_id, task_id, phase) % 50) / 100
    return json.dumps({
        "answer": f"[mock {spec.agent_id}] {answer}",
        "claims": [{"claim": f"mock reasoning for {task_id}", "evidence_refs": [], "confidence": round(conf, 2)}],
        "uncertainties": ["mock adapter: not a real model"],
        "disagreements": disagreements,
        "corrections_of_prior_claims": [],
        "abstain": False,
    })


class MockAdapter:
    provider = "mock"
    responders: dict[str, Responder] = {"demo": demo_responder}

    def __init__(self, spec: AgentSpec):
        self.spec = spec
        name = spec.mock_script or "demo"
        if name not in self.responders:
            raise AdapterError(f"unknown mock script {name!r}")
        self.responder = self.responders[name]
        self.calls: list[ModelRequest] = []

    async def generate(self, request: ModelRequest) -> ModelReply:
        self.calls.append(request)
        delay = float(os.environ.get("PARLEY_MOCK_DELAY_S", "0") or 0)  # demo realism: calls take time
        if delay:
            await asyncio.sleep(delay * (0.6 + (_h(self.spec.agent_id, str(len(self.calls))) % 80) / 100))
        text = self.responder(self.spec, request)
        prompt_chars = sum(len(m["content"]) for m in request.messages) + len(request.system or "")
        return ModelReply(
            text=text,
            provider_response_id=f"mock-{_h(text):08x}",
            actual_model_id=self.spec.model_id,
            input_tokens=prompt_chars // 4,
            output_tokens=len(text) // 4,
            latency_ms=1,
            finish_reason="stop",
            raw_usage={"mock": True},
            sampling_applied={"temperature": request.temperature, "seed": request.seed},
        )
