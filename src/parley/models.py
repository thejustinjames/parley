"""Typed envelopes shared across the lab.

`ModelRequest`, `ModelReply` and `ModelAdapter` follow section 6 of the protocol.
`AgentOutput` is the output contract every agent must satisfy (section 5).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError


# --------------------------------------------------------------------------- gateway


@dataclass(frozen=True)
class ModelRequest:
    model_id: str
    messages: list[dict]
    max_output_tokens: int
    temperature: float | None
    seed: int | None
    metadata: dict = field(default_factory=dict)
    system: str | None = None
    json_schema: dict | None = None


@dataclass
class ModelReply:
    text: str
    provider_response_id: str | None
    actual_model_id: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    finish_reason: str | None
    raw_usage: dict
    # What the adapter actually applied, so nothing implies reproducibility it lacks.
    # Values are the applied value, or the string "unsupported".
    sampling_applied: dict = field(default_factory=dict)
    raw_response: dict | None = None


class ModelAdapter(Protocol):
    provider: str

    async def generate(self, request: ModelRequest) -> ModelReply: ...


class AdapterError(RuntimeError):
    """A provider call failed.

    `kind` classifies it: rate_limited (429), load_refused (a memory guard's 503),
    unavailable (5xx, connection refused, a server busy with other work), timeout,
    auth (401/403, including a gateway's IP allowlist), bad_request (400/404/422), other.
    `retry_after` is the server's Retry-After in seconds, when it sent one.
    """

    RETRYABLE_KINDS = frozenset({"rate_limited", "load_refused", "unavailable", "timeout"})

    def __init__(self, message: str, *, retryable: bool | None = None, status: int | None = None,
                 kind: str = "other", retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.retryable = kind in self.RETRYABLE_KINDS if retryable is None else retryable
        self.status = status
        self.retry_after = retry_after


def classify_http_error(status: int, body: str, retry_after: str | None) -> AdapterError:
    """Map an HTTP failure from an OpenAI-compatible server to an AdapterError."""
    ra = None
    if retry_after:
        try:
            ra = max(0.0, float(retry_after))
        except ValueError:
            ra = None
    text = body[:500]
    if status == 429:
        kind = "rate_limited"
    elif status == 503 and "memguard" in body.lower():
        kind = "load_refused"
    elif status in (401, 403):
        kind = "auth"
        if status == 403:
            text = "HTTP 403 (a gateway IP allowlist refuses this host, or the key lacks this model): " + text
    elif status in (400, 404, 413, 422):
        kind = "bad_request"
    elif status >= 500 or status == 408:
        kind = "unavailable"
    else:
        kind = "other"
    return AdapterError(f"HTTP {status}: {text}", status=status, kind=kind, retry_after=ra)


# --------------------------------------------------------------------------- output contract


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim: str
    evidence_refs: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)


class AgentOutput(BaseModel):
    """Strict output contract. Unknown keys are a validation failure, not ignored."""

    model_config = ConfigDict(extra="forbid")

    answer: str
    claims: list[Claim] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    disagreements: list[str] = Field(default_factory=list)
    corrections_of_prior_claims: list[str] = Field(default_factory=list)
    abstain: bool = False

    def answer_confidence(self) -> float | None:
        """Mean claim confidence, used for calibration scoring. None when no claims."""
        if not self.claims:
            return None
        return sum(c.confidence for c in self.claims) / len(self.claims)


def agent_output_json_schema() -> dict:
    """JSON Schema for provider structured-output features.

    Every property is required and additionalProperties is false so the schema is
    accepted by strict structured-output modes. Our own validator is still the
    authority; provider enforcement is a convenience.
    """
    claim = {
        "type": "object",
        "properties": {
            "claim": {"type": "string"},
            "evidence_refs": {"type": "array", "items": {"type": "string"}},
            "confidence": {"type": "number"},
        },
        "required": ["claim", "evidence_refs", "confidence"],
        "additionalProperties": False,
    }
    str_list = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "properties": {
            "answer": {"type": "string"},
            "claims": {"type": "array", "items": claim},
            "uncertainties": str_list,
            "disagreements": str_list,
            "corrections_of_prior_claims": str_list,
            "abstain": {"type": "boolean"},
        },
        "required": [
            "answer",
            "claims",
            "uncertainties",
            "disagreements",
            "corrections_of_prior_claims",
            "abstain",
        ],
        "additionalProperties": False,
    }


class OutputParseError(ValueError):
    pass


class Subtask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    rationale: str = ""


class SwarmPlan(BaseModel):
    """The swarm coordinator's output: the task split into parts that can be worked separately."""

    model_config = ConfigDict(extra="forbid")

    subtasks: list[Subtask] = Field(min_length=1, max_length=6)
    notes: str = ""


def swarm_plan_json_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "subtasks": {"type": "array", "items": {
                "type": "object",
                "properties": {"question": {"type": "string"}, "rationale": {"type": "string"}},
                "required": ["question", "rationale"], "additionalProperties": False}},
            "notes": {"type": "string"},
        },
        "required": ["subtasks", "notes"],
        "additionalProperties": False,
    }


def _load_json_object(text: str) -> dict:
    import json

    candidate = text.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            candidate = "\n".join(lines[1:-1]).strip()
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise OutputParseError(f"not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise OutputParseError("top-level JSON value is not an object")
    return data


def parse_swarm_plan(text: str) -> SwarmPlan:
    data = _load_json_object(text)
    try:
        return SwarmPlan.model_validate(data)
    except ValidationError as exc:
        raise OutputParseError(f"schema violation: {exc.errors(include_url=False)}") from exc


def parse_agent_output(text: str) -> AgentOutput:
    """Parse and validate model text against the output contract.

    Accepts a bare JSON object or one wrapped in a single Markdown code fence.
    Anything else raises OutputParseError; the caller logs it and applies the
    recorded retry policy. Nothing is silently coerced into a success.
    """
    import json

    candidate = text.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            candidate = "\n".join(lines[1:-1]).strip()
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise OutputParseError(f"not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise OutputParseError("top-level JSON value is not an object")
    try:
        return AgentOutput.model_validate(data)
    except ValidationError as exc:
        raise OutputParseError(f"schema violation: {exc.errors(include_url=False)}") from exc


# --------------------------------------------------------------------------- enums


class Arm(StrEnum):
    SOLO = "solo"  # A
    SOLO_MEMORY = "solo_memory"  # B
    ENSEMBLE = "ensemble"  # C
    DEBATE = "debate"  # D
    DEBATE_MEMORY = "debate_memory"  # E
    ENSEMBLE_MEMORY = "ensemble_memory"  # F, memory-only control
    SWARM = "swarm"  # G, decomposition and parallel work (protocol extension, 22 Dec 2026)

    @property
    def letter(self) -> str:
        return {
            "solo": "A",
            "solo_memory": "B",
            "ensemble": "C",
            "debate": "D",
            "debate_memory": "E",
            "ensemble_memory": "F",
            "swarm": "G",
        }[self.value]

    @property
    def multi_agent(self) -> bool:
        return self not in (Arm.SOLO, Arm.SOLO_MEMORY)

    @property
    def debate(self) -> bool:
        return self in (Arm.DEBATE, Arm.DEBATE_MEMORY)

    @property
    def swarm(self) -> bool:
        return self is Arm.SWARM

    @property
    def rounds(self) -> bool:
        """Arms with interaction after the blind first answers (where withheld material is shown)."""
        return self.debate or self.swarm

    @property
    def memory(self) -> bool:
        return self in (Arm.SOLO_MEMORY, Arm.DEBATE_MEMORY, Arm.ENSEMBLE_MEMORY)


class Phase(StrEnum):
    INITIAL = "initial"  # phase 0
    EXCHANGE = "exchange"  # phase 1
    CRITIQUE = "critique"  # phase 2
    REVISION = "revision"  # phase 3
    DECOMPOSITION = "decomposition"  # swarm: the coordinator splits the task
    WORK = "work"  # swarm: one part worked by one agent
    SYNTHESIS = "synthesis"  # phase 4
    EVALUATION = "evaluation"  # phase 5
    MEMORY_WRITE = "memory_write"  # phase 6


class Namespace(StrEnum):
    CANONICAL_SOURCE = "canonical_source"
    AGENT_MEMORY = "agent_memory"
    EVALUATION_PRIVATE = "evaluation_private"
    OPERATOR_NOTES = "operator_notes"


# Namespaces an answering agent may ever see.
AGENT_VISIBLE_NAMESPACES = frozenset({Namespace.CANONICAL_SOURCE, Namespace.AGENT_MEMORY})


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Actor:
    kind: str  # "model" | "orchestrator" | "evaluator" | "human" | "importer"
    provider: str | None = None
    model_id: str | None = None
    agent_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


ORCHESTRATOR = Actor(kind="orchestrator")
