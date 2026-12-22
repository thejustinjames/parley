"""Configuration models for model registries and experiment runs.

Everything a run depends on is captured in its config, and the resolved config is
stored on the run row and hashed, so a run can be attributed and replayed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import Arm


class Pricing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_per_mtok_usd: float = 0.0
    output_per_mtok_usd: float = 0.0
    source: str = "unverified"  # where and when the rate was checked
    checked_on: str | None = None


class McpSpec(BaseModel):
    """A model reached through a tool on an MCP server (stdio command or streamable HTTP URL).

    `arguments` is the tool's argument object; string values that are exactly one of the
    placeholders {model} {prompt} {system} {max_tokens} {temperature} {messages} are replaced
    with typed values. The reply text is the tool's text content, or `result_text_field` of
    its structured content; `result_model_field` names where the server reports the model.
    """

    model_config = ConfigDict(extra="forbid")

    transport: Literal["stdio", "http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list)  # env var names handed to a stdio server
    url: str | None = None
    headers_env: dict[str, str] = Field(default_factory=dict)  # header -> env var holding its value
    tool: str
    arguments: dict = Field(default_factory=lambda: {"model": "{model}", "prompt": "{prompt}",
                                                     "system": "{system}", "max_tokens": "{max_tokens}"})
    result_text_field: str | None = None
    result_model_field: str | None = None
    # A queue server (mode "queue"), such as a coding-agents gateway: `tool` submits
    # a job and returns its id, `status_tool` is polled until the job finishes, `result_tool`
    # fetches the answer, and `cancel_tool` withdraws a job the harness gave up on.
    mode: Literal["call", "queue"] = "call"
    url_env: str | None = None  # env var that, when set, replaces `url` (an SSH forward, a tunnel)
    status_tool: str | None = None
    result_tool: str | None = None
    cancel_tool: str | None = None
    health_tool: str | None = None  # preflight reads it: is the gateway up, which models each worker offers
    job_id_field: str = "job_id"
    poll_interval_s: float = 3.0
    # The server's prompt limit when it does not report one (a queue gateway from 0.9 reports each
    # project's limit in health; 0.11 adds bytes and the delivery mode, and those are used instead).
    # A longer prompt fails before it is sent; it is never cut.
    max_prompt_chars: int | None = None
    max_prompt_bytes: int | None = None
    include_system_in_prompt: bool = False  # the harness keeps its own system prompt: ours goes in the message
    reject_models: list[str] = Field(default_factory=list)  # aliases that resolve to "the newest", never pinnable
    gateway: str | None = None  # the machine the route runs through, as the records and the map name it

    @model_validator(mode="after")
    def _check(self) -> "McpSpec":
        if "fallback_model" in self.arguments:
            raise ValueError("mcp arguments may not set fallback_model: a substitute model is never allowed")
        if self.mode == "queue" and not (self.status_tool and self.result_tool):
            raise ValueError("mcp mode queue needs status_tool and result_tool")
        return self


class EndpointSpec(BaseModel):
    """A model server you run (or a vendor API), shared by the agents that name it.

    Concurrency caps here are what keeps the harness inside a gateway key's limit and inside
    what a single-slot llama-server model can take. Exceeding them earns 429s or
    memory-guard refusals.
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str
    kind: Literal["litellm", "vllm", "llama-server", "ollama", "openai-compatible", "vendor-api",
                  "claude-cli", "codex-cli", "mcp"] = "openai-compatible"
    host: str | None = None  # e.g. "gpu-01"
    api_key_env: str | None = None
    ca_bundle: str | None = None  # PEM to trust for a self-signed gateway (pins it); "~" expanded
    insecure_skip_verify: bool = False  # never for real runs; logged on every reply when true
    max_concurrency: int = 2  # requests in flight to this endpoint, across all its models
    max_concurrency_per_model: int | None = None  # llama-server router: one slot per model
    connect_timeout_s: float = 10.0
    retry_max_wait_s: float = 600.0  # total back-off allowed per call for 429 / 503 / unreachable
    topology_url: str | None = None  # a monitor's topology URL, if the server has one; recorded per run
    single_model: bool = False  # serves one model at a time: one agent per population
    command: str | None = None  # claude-cli / codex-cli: the executable (default: found on PATH)
    mcp: McpSpec | None = None  # kind mcp
    notes: str | None = None


class AgentSpec(BaseModel):
    """One logical agent: a pinned model behind a provider adapter."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str
    # claude-cli and codex-cli run a model through a logged-in Claude Code or Codex session on
    # this machine (subscription auth); mcp calls a model-serving tool on an MCP server. These
    # wrap the model in a harness, which is a different condition from the API: see docs.
    provider: Literal["openai", "anthropic", "gemini", "local", "mock", "claude-cli", "codex-cli", "mcp"]
    model_id: str
    family: str  # weight family / vendor; used for judge exclusion and diversity checks
    snapshot: str | None = None
    # The model's own limits, from the vendor's documentation (limits_source): the context window
    # in tokens, and the most output tokens one reply may have. A prompt whose estimated size plus
    # the reply's allowance exceeds the window fails before it is sent. max_output_tokens is sent
    # to API providers when the experiment sets no per-round output budget.
    context_length: int | None = None
    max_output_tokens: int | None = None
    limits_source: str | None = None
    base_url: str | None = None  # local / OpenAI-compatible endpoints (or name an endpoint)
    endpoint: str | None = None  # key into the registry's endpoints
    api_key_env: str | None = None  # name of the env var, never the key itself
    quantization: str | None = None
    runtime: str | None = None  # e.g. vllm-0.x, llama.cpp build, ollama
    hardware: str | None = None
    temperature: float | None = None  # None: do not send (some providers reject sampling params)
    effort: str | None = None  # provider-specific reasoning effort, if any
    structured_output: bool = True
    pricing: Pricing = Field(default_factory=Pricing)
    on_model_mismatch: Literal["fail", "flag"] = "fail"
    request_timeout_s: float = 600.0
    min_tokens_per_s: float | None = None  # below this a reply is flagged (e.g. GPU fell back to CPU)
    mock_script: str | None = None  # only for provider == "mock"
    mcp_arguments: dict = Field(default_factory=dict)  # merged into the endpoint's mcp arguments (e.g. agent: codex)
    harness: str | None = None  # what wraps the model on this route, e.g. "Claude Code"; derived when unset
    vendor: str | None = None  # who serves the weights, e.g. "Anthropic"; derived when unset

    @model_validator(mode="after")
    def _no_fallback(self) -> "AgentSpec":
        if "fallback_model" in self.mcp_arguments:
            raise ValueError(f"{self.agent_id}: mcp_arguments may not set fallback_model")
        return self


class ModelRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoints: dict[str, EndpointSpec] = Field(default_factory=dict)
    populations: dict[str, list[AgentSpec]]
    judges: list[AgentSpec] = Field(default_factory=list)

    def endpoint_for(self, spec: AgentSpec) -> tuple[str, EndpointSpec] | None:
        if spec.endpoint:
            return spec.endpoint, self.endpoints[spec.endpoint]
        if spec.provider in ("claude-cli", "codex-cli"):
            return spec.provider, EndpointSpec(base_url=f"cli://{spec.provider}", kind=spec.provider, host="this machine")
        if spec.base_url:
            return f"{spec.agent_id}-direct", EndpointSpec(base_url=spec.base_url, api_key_env=spec.api_key_env)
        return None

    def agents(self, population: str) -> list[AgentSpec]:
        if population not in self.populations:
            raise KeyError(f"unknown population {population!r}")
        return self.populations[population]

    def find(self, agent_id: str) -> AgentSpec:
        for specs in [*self.populations.values(), self.judges]:
            for spec in specs:
                if spec.agent_id == agent_id:
                    return spec
        raise KeyError(f"unknown agent {agent_id!r}")

    @model_validator(mode="after")
    def _unique_ids(self) -> "ModelRegistry":
        seen: set[str] = set()
        for specs in [*self.populations.values(), self.judges]:
            for spec in specs:
                if spec.agent_id in seen:
                    raise ValueError(f"duplicate agent_id {spec.agent_id!r}")
                seen.add(spec.agent_id)
                if spec.endpoint and spec.endpoint not in self.endpoints:
                    raise ValueError(f"{spec.agent_id}: unknown endpoint {spec.endpoint!r}")
                if spec.provider == "local" and not (spec.endpoint or spec.base_url):
                    raise ValueError(f"{spec.agent_id}: local agents need an endpoint or base_url")
                if spec.provider == "mcp" and not (spec.endpoint and self.endpoints[spec.endpoint].mcp):
                    raise ValueError(f"{spec.agent_id}: mcp agents need an endpoint with an mcp section")
        return self


class Sampling(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temperature: float | None = 0.2  # default unless an agent spec overrides it
    seed: int | None = 42


class Budgets(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transport_backoff_s: float = 2.0

    # null means no cap, recorded as such: every arm gets the same (none), and each call then
    # allows the agent's own max_output_tokens. Usage a route does not report is estimated from
    # the text (marked as estimated) and counts against these budgets like reported usage.
    max_output_tokens_per_agent_round: int | None = 1500
    # Output tokens across every call in the run (the protocol equalises output budgets).
    # Checked before each call: a run may overshoot by at most one call's output.
    max_total_tokens_per_run: int | None = 18000
    max_input_tokens_per_run: int | None = 600000
    max_usd_per_run: float = 2.00
    max_wall_seconds_per_run: float = 1800.0


class MemoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["event_sourced"] = "event_sourced"
    handover: Literal["full", "summary", "none"] = "full"
    max_context_tokens: int = 4000
    write_after_score: bool = True
    provenance_required: bool = True
    # Whether a memory item may carry the evaluator's verdict (correct/incorrect).
    # Off by default: that is feedback, and turning it on is a separate condition.
    include_score_feedback: bool = False
    # When true, phase 6 writes a memory candidate that a human must approve in the console.
    require_human_approval: bool = False


class FacilitationConfig(BaseModel):
    """How far the human operator may step into a run. Every intervention is logged and
    the run is flagged, so analysis can separate facilitated runs from clean ones."""

    model_config = ConfigDict(extra="forbid")

    allow_facilitator_messages: bool = True
    pause_after_each_round: bool = False  # step-through mode: wait for "continue" after each debate round
    agent_visible_annotations: bool = False  # human annotations marked agent-visible enter contexts


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    no_tool_actions_without_human_approval: bool = True
    do_not_modify_source: bool = True
    preserve_disagreement: bool = True
    blind_initial_answers: bool = True


class ParsePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_parse_retries: int = 1
    max_transport_retries: int = 6  # bounded further by the endpoint's retry_max_wait_s
    max_consecutive_failed_runs: int = 3  # the worker stops rather than burn through the queue


class EvaluationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_code_execution: bool = False  # executing model-written code needs an explicit opt-in
    code_timeout_s: float = 10.0
    judge_ids: list[str] = Field(default_factory=list)


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    title: str = "Parley pilot"
    # A consultation is a question asked by an outside caller (the swarm tool): recorded like a
    # study, never scored, never written to memory, and kept out of study results.
    kind: Literal["study", "consultation"] = "study"
    source: str | None = None  # URI of the canonical source object
    source_sha256: str
    task_bank: str  # directory holding tasks.jsonl and a freeze manifest
    task_bank_sha256: str | None = None  # must match the frozen manifest when set
    arms: list[Arm]
    populations: list[str]
    replicates: int = 3
    rounds_max: int = 3
    solo_agent: dict[str, str] = Field(default_factory=dict)  # population -> agent_id
    synthesis_agent_rotation: bool = True
    sampling: Sampling = Field(default_factory=Sampling)
    budgets: Budgets = Field(default_factory=Budgets)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    rules: Rules = Field(default_factory=Rules)
    parsing: ParsePolicy = Field(default_factory=ParsePolicy)
    evaluation: EvaluationConfig = Field(default_factory=EvaluationConfig)
    facilitation: FacilitationConfig = Field(default_factory=FacilitationConfig)

    @model_validator(mode="after")
    def _checks(self) -> "ExperimentConfig":
        if self.rounds_max < 1 or self.rounds_max > 10:
            raise ValueError("rounds_max must be between 1 and 10")
        if self.replicates < 1:
            raise ValueError("replicates must be >= 1")
        if not self.rules.do_not_modify_source:
            raise ValueError("rules.do_not_modify_source cannot be disabled")
        if self.kind == "consultation" and any(a.memory for a in self.arms):
            raise ValueError("a consultation cannot use a memory arm")
        return self


def load_yaml(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping at top level")
    return data


def load_registry(path: str | Path) -> ModelRegistry:
    return ModelRegistry.model_validate(load_yaml(path))


def load_experiment(path: str | Path) -> ExperimentConfig:
    return ExperimentConfig.model_validate(load_yaml(path))
