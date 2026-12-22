"""Models reached through a harness on this machine: Claude Code, Codex, or an MCP tool.

These use the operator's logged-in sessions (subscriptions) rather than API keys, which
is why they are useful in the lab. They are also a different experimental condition:

- Claude Code (`claude -p`): run with no tools, no MCP servers, no setting sources, our
  system prompt replacing Claude Code's, no session persistence, in an empty directory.
  Checked on 22 November 2026: it then reports no inherited instructions, and its JSON
  output names the model that answered (`modelUsage`).
- Codex (`codex exec`): its own base instructions (about 18,700 characters), a bundled
  skills catalogue, a multi-agent role and an environment block cannot be switched off.
  It reads ~/.codex/AGENTS.md and ~/.agents/skills unless CODEX_HOME and HOME point
  elsewhere, so both are isolated: the home holds only a link to the login. Read-only
  sandbox, empty working directory, our system prompt inside the message. Its session
  record is read after each call (everything it actually sent, and the model it used),
  stored by hash, then deleted.
- MCP: whatever the server's tool does. Its reported model is checked if it gives one.
- MCP job queue (a coding-agents gateway): submit a job naming the worker
  (Claude Code or Codex) and the pinned model, poll it, fetch the answer. The worker's
  harness keeps its own system prompt, so ours goes inside the message. A fallback model is
  never sent (the config refuses one), a prompt over the gateway's limit fails before it is
  submitted rather than being cut, and when the result does not name the model that
  answered, the reply says so (`model_reported: no`).

Every reply records `harness` in sampling_applied so analysis never mixes these with API
runs of the same model. Temperature and seed are not controllable through any of them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import shutil
import tempfile
from pathlib import Path

from ..config import AgentSpec, EndpointSpec
from ..limits import endpoint_slot
from ..models import AdapterError, ModelReply, ModelRequest
from .base import Stopwatch


def render_prompt(request: ModelRequest, include_system: bool) -> str:
    """Flatten the conversation into one prompt (harnesses take a single message)."""
    parts = []
    if include_system and request.system:
        parts += ["# Instructions", request.system, ""]
    msgs = request.messages
    if len(msgs) == 1:
        parts.append(msgs[0]["content"])
    else:
        for m in msgs:
            parts += [f"## {m['role']}", m["content"], ""]
    return "\n".join(parts)


async def _run(cmd: list[str], stdin: str, *, cwd: str, env: dict, timeout: float) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError as exc:
        raise AdapterError(f"{cmd[0]} not found on this machine", kind="unavailable", retryable=False) from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode()), timeout=timeout)
    except asyncio.TimeoutError as exc:
        await _reap(proc)
        raise AdapterError(f"{Path(cmd[0]).name} timed out after {timeout:.0f}s", kind="timeout") from exc
    except asyncio.CancelledError:
        # A cancelled run must not leave the CLI working on, using the subscription.
        await asyncio.shield(_reap(proc))
        raise
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def _reap(proc) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass


# What a CLI child may inherit. An allow-list: the parent holds every vendor's key and, under
# compose, database passwords, and Codex can run commands even in its read-only sandbox.
_CHILD_ENV = {"PATH", "LANG", "LANGUAGE", "TERM", "TMPDIR", "TZ", "USER", "LOGNAME", "SHELL",
              "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
              "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"}


def child_env(*, allow_prefixes: tuple[str, ...] = ()) -> dict:
    return {k: v for k, v in os.environ.items()
            if k in _CHILD_ENV or k.startswith("LC_") or (allow_prefixes and k.startswith(allow_prefixes))}


_RATE = re.compile(r"\b(?:429|rate[ _-]?limit(?:ed)?|too many requests)\b")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _redacted_argv(cmd: list[str], system: str | None) -> list[str]:
    """The exact command line, with our system prompt replaced by its hash (it is in the context snapshot)."""
    return [f"<system prompt sha256:{_sha(system)[:16]}>" if system and a == system else a for a in cmd]


CLAUDE_INIT_KEYS = ("claude_code_version", "model", "tools", "mcp_servers", "skills", "slash_commands", "plugins",
                    "agents", "permissionMode", "apiKeySource", "output_style", "memory_paths", "cwd")


def _endpoint(spec: AgentSpec, endpoint, default_kind: str) -> tuple[str, EndpointSpec]:
    if endpoint:
        return endpoint
    return default_kind, EndpointSpec(base_url=f"cli://{default_kind}", kind=default_kind, max_concurrency=2)


class ClaudeCliAdapter:
    provider = "claude-cli"

    def __init__(self, spec: AgentSpec, endpoint=None):
        self.spec = spec
        self.endpoint_name, self.ep = _endpoint(spec, endpoint, "claude-cli")
        self.bin = self.ep.command or shutil.which("claude") or "claude"
        self.workdir = tempfile.mkdtemp(prefix="parley-claude-")

    async def generate(self, request: ModelRequest) -> ModelReply:
        cmd = [self.bin, "-p", "--output-format", "stream-json", "--verbose", "--model", request.model_id, "--tools", "",
               "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
               "--disable-slash-commands", "--system-prompt", request.system or "You are a research participant."]
        env = child_env(allow_prefixes=("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDE_CONFIG_DIR"))
        if "HOME" in os.environ:
            env["HOME"] = os.environ["HOME"]  # its login lives there
        auth = "api_key" if env.get("ANTHROPIC_API_KEY") else "subscription"
        async with endpoint_slot(self.endpoint_name, self.ep.max_concurrency, request.model_id, None):
            with Stopwatch() as sw:
                code, out, err = await _run(cmd, render_prompt(request, include_system=False), cwd=self.workdir,
                                            env=env, timeout=self.spec.request_timeout_s)
        data, init = None, {}
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                init = {k: ev.get(k) for k in CLAUDE_INIT_KEYS if k in ev}
            elif ev.get("type") == "result":
                data = ev
        if data is None:
            raise AdapterError(f"claude-cli: no result (exit {code}): {(err or out)[:400]}", kind="unavailable")
        if data.get("is_error"):
            status = data.get("api_error_status")
            kind = "rate_limited" if status == 429 else "auth" if status in (401, 403) else "unavailable"
            raise AdapterError(f"claude-cli error: {str(data.get('result'))[:400]}", status=status, kind=kind)
        usage = data.get("usage") or {}
        models = list((data.get("modelUsage") or {}).keys())
        actual = models[0] if len(models) == 1 else (request.model_id if request.model_id in models else ",".join(models))
        return ModelReply(
            text=data.get("result") or "",
            provider_response_id=data.get("session_id"),
            actual_model_id=actual,
            input_tokens=(usage.get("input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
            + (usage.get("cache_creation_input_tokens") or 0),
            output_tokens=usage.get("output_tokens"),
            latency_ms=sw.ms,
            finish_reason=data.get("stop_reason"),
            raw_usage={**usage, "total_cost_usd": data.get("total_cost_usd"), "num_turns": data.get("num_turns")},
            sampling_applied={"temperature": "unsupported", "seed": "unsupported", "harness": "claude-code",
                              "auth": auth, "tools": "none"},
            raw_response={**data, "harness_context": {
                "harness": "claude-code",
                "version": init.get("claude_code_version"),
                "invocation": _redacted_argv(cmd, request.system),
                "workdir": self.workdir,
                "system_prompt": "ours (replaces Claude Code's)",
                "system_prompt_sha256": _sha(request.system or ""),
                "init": init,
                "auth": auth,
            }},
        )


class CodexCliAdapter:
    provider = "codex-cli"

    def __init__(self, spec: AgentSpec, endpoint=None):
        self.spec = spec
        self.endpoint_name, self.ep = _endpoint(spec, endpoint, "codex-cli")
        self.bin = self.ep.command or shutil.which("codex") or "codex"
        self.workdir = tempfile.mkdtemp(prefix="parley-codex-")
        # Isolated home: only the login is shared (a symlink, so token refreshes write through);
        # no AGENTS.md, memories, skills or config from the operator's own Codex.
        real = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        self.home = Path(tempfile.mkdtemp(prefix="parley-codex-home-"))
        os.chmod(self.home, 0o700)
        if (real / "auth.json").exists():
            (self.home / "auth.json").symlink_to(real / "auth.json")
        (self.home / "home").mkdir(mode=0o700, exist_ok=True)
        lines = [f'model = "{spec.model_id}"']
        if spec.effort:
            lines.append(f'model_reasoning_effort = "{spec.effort}"')
        (self.home / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    async def generate(self, request: ModelRequest) -> ModelReply:
        # Not --ephemeral: the session record (rollout) is the only place Codex shows what it sent.
        # It lives in our isolated home, is read straight after the call, and is then deleted.
        cmd = [self.bin, "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only",
               "-C", self.workdir, "-m", request.model_id, "-"]
        env = child_env()  # no keys at all: Codex signs in through the auth.json in its own home
        env["CODEX_HOME"] = str(self.home)
        # HOME too: Codex also discovers skills under ~/.agents/skills (22 Nov 2026: 23 of the
        # operator's AWS skills arrived in every prompt until HOME was isolated).
        env["HOME"] = str(self.home / "home")
        prompt = render_prompt(request, include_system=True) + "\n\nDo not run any commands or use any tools."
        async with endpoint_slot(self.endpoint_name, self.ep.max_concurrency, request.model_id, None):
            with Stopwatch() as sw:
                code, out, err = await _run(cmd, prompt, cwd=self.workdir, env=env, timeout=self.spec.request_timeout_s)
        text, usage, thread, commands, failure = "", {}, None, 0, None
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            item = ev.get("item") or {}
            if ev.get("type") == "thread.started":
                thread = ev.get("thread_id")
            elif item.get("type") == "agent_message":
                text = item.get("text") or ""
            elif item.get("type") == "command_execution":
                commands += 1
            elif ev.get("type") == "turn.completed":
                usage = ev.get("usage") or {}
            elif ev.get("type") in ("turn.failed", "error"):
                failure = json.dumps(ev)[:400]
        ctx = self._read_rollout(thread)
        if failure or (code != 0 and not text):
            low = (failure or err).lower()
            kind = "rate_limited" if _RATE.search(low) else "auth" if "login" in low or "401" in low else "unavailable"
            raise AdapterError(f"codex-cli failed (exit {code}): {failure or err[:400]}", kind=kind)
        reported = (ctx.get("turn_context") or {}).get("model")
        return ModelReply(
            text=text,
            provider_response_id=thread,
            actual_model_id=reported or request.model_id,  # from the session record when available
            input_tokens=usage.get("input_tokens"),
            output_tokens=(usage.get("output_tokens") or 0) + (usage.get("reasoning_output_tokens") or 0),
            latency_ms=sw.ms,
            finish_reason="completed",
            raw_usage={**usage, "commands_executed": commands},
            sampling_applied={"temperature": "unsupported", "seed": "unsupported", "harness": "codex",
                              "model_reported": "yes (session record)" if reported else
                              "no (pinned with -m; no session record found)",
                              "effort": (ctx.get("turn_context") or {}).get("effort"),
                              "harness_system_prompt": "codex default (not replaceable; recorded)",
                              "commands_executed": commands},
            raw_response={"events": out.splitlines()[-50:], "harness_context": {
                "harness": "codex",
                "version": ctx.get("cli_version"),
                "invocation": cmd,
                "workdir": self.workdir,
                "codex_home": str(self.home),
                "config_toml": (self.home / "config.toml").read_text(encoding="utf-8"),
                **{k: v for k, v in ctx.items() if k != "cli_version"},
            }},
        )

    def _read_rollout(self, thread: str | None) -> dict:
        """What Codex actually sent: base instructions, injected developer and context messages, turn settings."""
        files = sorted((self.home / "sessions").rglob("*.jsonl")) if (self.home / "sessions").exists() else []
        if thread:
            files = [f for f in files if thread in f.name] or files
        if not files:
            return {}
        f = files[-1]
        ctx: dict = {"injected_messages": []}
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                p = ev.get("payload") or {}
                if ev.get("type") == "session_meta":
                    bi = p.get("base_instructions")
                    ctx["base_instructions"] = bi.get("text") if isinstance(bi, dict) else bi
                    ctx["cli_version"] = p.get("cli_version")
                    ctx["model_provider"] = p.get("model_provider")
                elif ev.get("type") == "turn_context" and "turn_context" not in ctx:
                    ctx["turn_context"] = {k: p.get(k) for k in ("model", "effort", "approval_policy", "sandbox_policy",
                                                                 "collaboration_mode", "summary") if k in p}
                elif ev.get("type") == "response_item" and p.get("type") == "message" and p.get("role") in ("developer", "system"):
                    text = "".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
                    if text.startswith("<skills_instructions>"):
                        import re as _re

                        ctx["skills_injected"] = _re.findall(r"^- ([\w:./-]+):", text, _re.M)
                    ctx["injected_messages"].append({"role": p["role"], "text": "".join(
                        c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))})
                elif (ev.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "user"
                      and "<environment_context>" in json.dumps(p.get("content"))):
                    ctx["injected_messages"].append({"role": "user (environment)", "text": "".join(
                        c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))})
        finally:
            f.unlink(missing_ok=True)  # nothing of a run stays behind in the harness home
        return ctx


def mcp_url(cfg) -> str | None:
    return (os.environ.get(cfg.url_env) if cfg.url_env else None) or cfg.url


def tool_payload(result) -> dict | list | str:
    """A tool result as data: structured content, else its text blocks parsed as JSON, else the text."""
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if structured:
        if set(structured) == {"result"} and isinstance(structured["result"], str):
            try:  # a tool typed as returning str: the SDK wraps it as {"result": "<json>"}
                return json.loads(structured["result"])
            except ValueError:
                return structured["result"]
        return structured
    blocks = [getattr(c, "text", "") for c in (getattr(result, "content", None) or [])]
    plain = "".join(blocks)
    try:
        return json.loads(plain)
    except ValueError:
        if len(blocks) > 1:  # a list comes back as one block per item
            return blocks
        return plain


async def mcp_session(cfg, timeout_s: float):
    """An initialised MCP client session (async context manager) for stdio or streamable HTTP."""
    from contextlib import asynccontextmanager

    from mcp import ClientSession

    @asynccontextmanager
    async def session():
        if cfg.transport == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            env = {k: os.environ[k] for k in cfg.env_passthrough if k in os.environ}
            env.setdefault("PATH", os.environ.get("PATH", ""))
            async with stdio_client(StdioServerParameters(command=cfg.command, args=cfg.args, env=env)) as st:
                async with ClientSession(st[0], st[1]) as s:
                    await s.initialize()
                    yield s
            return
        from mcp.client.streamable_http import streamable_http_client

        headers = {h: os.environ[e] for h, e in cfg.headers_env.items() if e in os.environ}
        client = None
        if headers:
            import httpx2  # the MCP SDK's HTTP client

            client = httpx2.AsyncClient(headers=headers, timeout=timeout_s)
        async with streamable_http_client(mcp_url(cfg), http_client=client) as st:
            async with ClientSession(st[0], st[1]) as s:
                await s.initialize()
                yield s

    return session()


def adapter_error_in(exc: BaseException) -> AdapterError | None:
    """The AdapterError inside an anyio exception group, if there is one."""
    if isinstance(exc, AdapterError):
        return exc
    for sub in getattr(exc, "exceptions", ()) or ():
        found = adapter_error_in(sub)
        if found:
            return found
    return None


def unwrap_harness_result(value) -> tuple[str, dict]:
    """A worker's result: plain text (Claude Code answer jobs), or Claude Code's JSON result
    shape (task jobs, and Codex jobs translated to it). Returns (text, the JSON or {})."""
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            return value, {}
        if isinstance(data, dict) and "result" in data:
            return str(data.get("result") or ""), data
        return value, {}
    if isinstance(value, dict) and "result" in value:
        return str(value.get("result") or ""), value
    return ("" if value is None else str(value)), {}


# A queue gateway's per-project prompt limits, read from its health tool and kept for a minute so
# that a limit tuned on the gateway applies to the next run.
_LIMITS: dict[str, tuple[float, dict | None]] = {}
LIMITS_TTL_S = 60.0


def gateway_prompt_limits(health: dict, project: str | None) -> dict | None:
    """The limits a gateway reports for one answer project: chars, bytes (when reported) and the
    delivery mode. 0.11 reports answer_projects; 0.9 and 0.10 only answer_prompt_limits (chars)."""
    if not isinstance(health, dict) or not project:
        return None
    full = (health.get("answer_projects") or {}).get(project)
    if isinstance(full, dict) and isinstance(full.get("max_prompt_chars"), int):
        return {"chars": full["max_prompt_chars"], "bytes": full.get("max_prompt_bytes"),
                "delivery": full.get("prompt_delivery") or "argv", "reported_by": "answer_projects"}
    chars = (health.get("answer_prompt_limits") or {}).get(project)
    if isinstance(chars, int):
        return {"chars": chars, "bytes": None, "delivery": "argv", "reported_by": "answer_prompt_limits"}
    return None


class McpAdapter:
    provider = "mcp"

    def __init__(self, spec: AgentSpec, endpoint=None):
        if not endpoint or not endpoint[1].mcp:
            raise AdapterError(f"{spec.agent_id}: mcp agents need an endpoint with an mcp section", retryable=False)
        self.spec = spec
        self.endpoint_name, self.ep = endpoint
        self.cfg = self.ep.mcp
        if self.cfg.reject_models and spec.model_id in self.cfg.reject_models:
            raise AdapterError(f"{spec.agent_id}: {spec.model_id!r} is an alias for whichever model is newest; "
                               "pin a full model id", kind="bad_request", retryable=False)

    def _prompt(self, request: ModelRequest) -> str:
        return render_prompt(request, include_system=self.cfg.include_system_in_prompt)

    def _arguments(self, request: ModelRequest) -> dict:
        values = {"{model}": request.model_id, "{prompt}": self._prompt(request),
                  "{system}": request.system or "", "{max_tokens}": request.max_output_tokens,
                  "{temperature}": request.temperature, "{messages}": request.messages}

        def fill(v):
            if isinstance(v, str) and v in values:
                return values[v]
            if isinstance(v, dict):
                return {k: fill(x) for k, x in v.items()}
            if isinstance(v, list):
                return [fill(x) for x in v]
            return v

        return fill({**self.cfg.arguments, **self.spec.mcp_arguments})

    async def _call(self, args: dict):
        from mcp import ClientSession

        if self.cfg.transport == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            env = {k: os.environ[k] for k in self.cfg.env_passthrough if k in os.environ}
            env.setdefault("PATH", os.environ.get("PATH", ""))
            params = StdioServerParameters(command=self.cfg.command, args=self.cfg.args, env=env)
            async with stdio_client(params) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    return await session.call_tool(self.cfg.tool, args, read_timeout_seconds=self.spec.request_timeout_s)
        from mcp.client.streamable_http import streamable_http_client

        headers = {h: os.environ[e] for h, e in self.cfg.headers_env.items() if e in os.environ}
        client = None
        if headers:
            import httpx2  # the MCP SDK's HTTP client

            client = httpx2.AsyncClient(headers=headers, timeout=self.spec.request_timeout_s)
        async with streamable_http_client(mcp_url(self.cfg), http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                return await session.call_tool(self.cfg.tool, args, read_timeout_seconds=self.spec.request_timeout_s)

    async def generate(self, request: ModelRequest) -> ModelReply:
        if self.cfg.mode == "queue":
            return await self._generate_queued(request)
        args = self._arguments(request)
        async with endpoint_slot(self.endpoint_name, self.ep.max_concurrency, request.model_id, None):
            with Stopwatch() as sw:
                try:
                    result = await self._call(args)
                except AdapterError:
                    raise
                except Exception as exc:  # noqa: BLE001 - transport and protocol errors from the SDK
                    raise AdapterError(f"mcp {self.endpoint_name}: {exc}", kind="unavailable") from exc
        if getattr(result, "is_error", None) or getattr(result, "isError", False):
            raise AdapterError(f"mcp tool {self.cfg.tool} returned an error: {result.content}"[:500], kind="other",
                               retryable=False)
        structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None) or {}
        plain = "".join(getattr(c, "text", "") for c in (getattr(result, "content", None) or []))
        if not structured and self.cfg.result_text_field:
            try:  # some servers return their structured result as a JSON text block
                parsed = json.loads(plain)
                structured = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                structured = {}
        text = structured.get(self.cfg.result_text_field) if self.cfg.result_text_field else None
        if text is None:
            text = plain
        reported = structured.get(self.cfg.result_model_field) if self.cfg.result_model_field else None
        return ModelReply(
            text=text or "",
            provider_response_id=None,
            actual_model_id=reported or request.model_id,
            input_tokens=structured.get("input_tokens"),
            output_tokens=structured.get("output_tokens"),
            latency_ms=sw.ms,
            finish_reason=structured.get("finish_reason"),
            raw_usage={k: structured.get(k) for k in ("input_tokens", "output_tokens") if k in structured},
            sampling_applied={"temperature": "unsupported" if "{temperature}" not in json.dumps(self.cfg.arguments)
                              else request.temperature, "seed": "unsupported", "harness": f"mcp:{self.cfg.tool}",
                              "model_reported": "yes" if reported else "no"},
            raw_response={"structured": structured},
        )

    async def prompt_limits(self, project: str | None) -> dict:
        """The limits this prompt must fit: the gateway's for the project when it reports them, else
        the registry's. Read from the health tool at most once a minute per endpoint and project."""
        cfg = self.cfg
        key = f"{self.endpoint_name}:{mcp_url(cfg) if cfg.transport == 'http' else cfg.command}:{' '.join(cfg.args)}:{project}"
        hit = _LIMITS.get(key)
        if hit is None or time.time() - hit[0] > LIMITS_TTL_S:
            reported = None
            if cfg.health_tool and project:
                try:
                    async with await mcp_session(cfg, 20) as session:
                        reported = gateway_prompt_limits(tool_payload(await session.call_tool(cfg.health_tool, {})), project)
                except Exception:  # noqa: BLE001 - fall back to the registry's figures, and say so
                    reported = None
            _LIMITS[key] = hit = (time.time(), reported)
        reported = hit[1]
        if reported:
            return {**reported, "bytes": reported["bytes"] if reported["bytes"] is not None else cfg.max_prompt_bytes}
        return {"chars": cfg.max_prompt_chars, "bytes": cfg.max_prompt_bytes, "delivery": None, "reported_by": "registry"}

    async def _cancel_job(self, job_id: str) -> None:
        try:
            async with await mcp_session(self.cfg, 20) as session:
                await session.call_tool(self.cfg.cancel_tool, {self.cfg.job_id_field: job_id}, read_timeout_seconds=20)
        except Exception:  # noqa: BLE001 - best effort; the cancellation is what is reported
            pass

    async def _generate_queued(self, request: ModelRequest) -> ModelReply:
        cfg = self.cfg
        args = self._arguments(request)
        prompt = self._prompt(request)
        limits = await self.prompt_limits(args.get("project"))
        if limits["chars"] and len(prompt) > limits["chars"]:
            # Never cut a prompt to fit: the agent would answer a different question.
            raise AdapterError(f"mcp {self.endpoint_name}: prompt is {len(prompt):,} characters; the gateway takes "
                               f"at most {limits['chars']:,} ({limits['reported_by']})", kind="bad_request", retryable=False)
        if limits["bytes"] and len(prompt.encode("utf-8")) > limits["bytes"]:
            raise AdapterError(f"mcp {self.endpoint_name}: prompt is {len(prompt.encode('utf-8')):,} bytes as UTF-8; "
                               f"the gateway takes at most {limits['bytes']:,} ({limits['reported_by']})",
                               kind="bad_request", retryable=False)
        timeout = self.spec.request_timeout_s
        job_id, final, polls = None, None, 0
        async with endpoint_slot(self.endpoint_name, self.ep.max_concurrency, request.model_id, None):
            with Stopwatch() as sw:
                try:
                    async with await mcp_session(cfg, timeout) as session:
                        submitted = tool_payload(await session.call_tool(cfg.tool, args, read_timeout_seconds=60))
                        if not isinstance(submitted, dict) or submitted.get("error") or not submitted.get(cfg.job_id_field):
                            err = submitted.get("error") if isinstance(submitted, dict) else submitted
                            low = str(err).lower()
                            kind = ("unavailable" if "draining" in low or "unavailable" in low else
                                    "rate_limited" if _RATE.search(low) or "busy" in low else "bad_request")
                            raise AdapterError(f"mcp {self.endpoint_name}: submit refused: {err}"[:400], kind=kind)
                        job_id = submitted[cfg.job_id_field]
                        loop = asyncio.get_running_loop()
                        deadline = loop.time() + timeout
                        while True:
                            status = tool_payload(await session.call_tool(cfg.status_tool, {cfg.job_id_field: job_id},
                                                                          read_timeout_seconds=60))
                            polls += 1
                            state = status.get("status") if isinstance(status, dict) else None
                            if state in ("completed", "failed", "cancelled"):
                                break
                            if isinstance(status, dict) and status.get("error"):
                                raise AdapterError(f"mcp {self.endpoint_name}: status: {status['error']}"[:400],
                                                   kind="unavailable")
                            if loop.time() > deadline:
                                if cfg.cancel_tool:
                                    try:
                                        await session.call_tool(cfg.cancel_tool, {cfg.job_id_field: job_id})
                                    except Exception:  # noqa: BLE001 - best effort; the timeout is what we report
                                        pass
                                raise AdapterError(f"mcp {self.endpoint_name}: job {job_id} did not finish in "
                                                   f"{timeout:.0f}s (cancelled)", kind="timeout")
                            await asyncio.sleep(cfg.poll_interval_s)
                        final = tool_payload(await session.call_tool(cfg.result_tool, {cfg.job_id_field: job_id},
                                                                     read_timeout_seconds=120))
                except asyncio.CancelledError:
                    # The run was cancelled or the worker stopped: do not leave the job running on the gateway.
                    if job_id and cfg.cancel_tool:
                        await asyncio.shield(self._cancel_job(job_id))
                    raise
                except AdapterError:
                    raise
                except Exception as exc:  # noqa: BLE001 - transport and protocol errors from the SDK
                    inner = adapter_error_in(exc)
                    if inner:
                        raise inner from None
                    raise AdapterError(f"mcp {self.endpoint_name}: {exc}"[:400], kind="unavailable") from exc
        if not isinstance(final, dict):
            raise AdapterError(f"mcp {self.endpoint_name}: unreadable result for job {job_id}", kind="other",
                               retryable=False)
        if final.get("status") != "completed":
            err = str(final.get("error") or final.get("status"))
            low = err.lower()
            # A gateway may start an authentication failure "auth: "; older gateways need the guess.
            kind = ("auth" if low.startswith("auth:") else
                    "rate_limited" if _RATE.search(low) else
                    "auth" if "login" in low or "401" in low or "auth" in low else
                    "timeout" if "timed out" in low or "timeout" in low else "unavailable")
            raise AdapterError(f"mcp {self.endpoint_name}: job {job_id} {final.get('status')}: {err}"[:400], kind=kind)
        text, data = unwrap_harness_result(final.get("result"))
        requested_worker = args.get("agent")
        if requested_worker and final.get("agent") and final["agent"] != requested_worker:
            raise AdapterError(f"mcp {self.endpoint_name}: job ran on worker {final['agent']!r}, not "
                               f"{requested_worker!r}", kind="other", retryable=False)
        if data.get("is_error"):
            raise AdapterError(f"mcp {self.endpoint_name}: the worker reported an error: {text[:300]}", kind="unavailable")
        models = list((data.get("modelUsage") or {}).keys())
        reported = models[0] if len(models) == 1 else (request.model_id if request.model_id in models
                                                        else ",".join(models) or None)
        usage = data.get("usage") or {}
        return ModelReply(
            text=text,
            provider_response_id=job_id,
            actual_model_id=reported or request.model_id,
            input_tokens=((usage.get("input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
                          + (usage.get("cache_creation_input_tokens") or 0)) if usage else None,
            output_tokens=usage.get("output_tokens") if usage else None,
            latency_ms=sw.ms,
            finish_reason=data.get("stop_reason") or "completed",
            raw_usage={**usage, "total_cost_usd": data.get("total_cost_usd"), "num_turns": data.get("num_turns"),
                       "polls": polls} if usage else {"polls": polls},
            sampling_applied={"temperature": "unsupported", "seed": "unsupported",
                              "harness": f"mcp-queue:{requested_worker or cfg.tool}",
                              "gateway": cfg.gateway or self.ep.host,
                              "model_reported": "yes" if reported else "no (the gateway's result does not name it)",
                              "system_prompt": "ours inside the message; the worker's harness keeps its own"
                              if cfg.include_system_in_prompt else "sent as an argument",
                              "prompt_limit": limits},
            raw_response={"job": {k: v for k, v in final.items() if k != "result"}, "result": data or None,
                          "harness_context": {
                              "harness": f"mcp-queue:{requested_worker or cfg.tool}",
                              "gateway": cfg.gateway or self.ep.host,
                              "endpoint": self.endpoint_name,
                              "url": mcp_url(cfg),
                              "submit_tool": cfg.tool,
                              "submit_arguments": {k: (f"<prompt sha256:{_sha(prompt)[:16]}, {len(prompt)} chars>"
                                                       if v == prompt else v) for k, v in args.items()},
                              "job_id": job_id,
                              "worker": final.get("agent") or requested_worker,
                              "mode": final.get("mode"),
                              "project": final.get("project"),
                              "system_prompt_sha256": _sha(request.system or ""),
                              "notes": self.ep.notes,
                          }},
        )
