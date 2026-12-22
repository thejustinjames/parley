"""`parley swarm-mcp`: Parley as a tool an agent swarm can call, over MCP (stdio).

A thin client of the lab's consultation routes (`/api/swarm/...`), which exist only when the
server runs with the swarm switch on (`PARLEY_SWARM_TOOL=1`). Point an agent at it with:

    PARLEY_URL=https://parley.example.org PARLEY_SWARM_TOKEN=... parley swarm-mcp

The swarm token reaches the consultation routes and nothing else in the console.

Tools:

- `deliberate`: put a question to a population of models. They answer blind, then debate (or
  work it as a swarm, or vote), and a synthesiser writes the joint answer with every dissent
  kept. Returns the answer when it is ready within `wait_s`, otherwise the consultation id.
- `get_deliberation`: the state or result of an earlier consultation.
- `swarm_status`: whether the lab is taking consultations, and with which populations and modes.

Every consultation is an ordinary run in the lab's event log, in its own experiment, marked as a
consultation and left out of the study's analysis.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_URL = "http://127.0.0.1:8600"
SERVER_MAX_WAIT_S = 120.0  # the server holds a request open at most this long
TERMINAL = ("completed", "failed", "cancelled", "paused")


class SwarmClient:
    def __init__(self, base_url: str | None = None, token: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = (base_url or os.environ.get("PARLEY_URL") or DEFAULT_URL).rstrip("/")
        token = token if token is not None else os.environ.get("PARLEY_SWARM_TOKEN")
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._transport = transport

    async def _call(self, method: str, path: str, *, json: dict | None = None,
                    params: dict | None = None, timeout: float = 30.0) -> dict:
        async with httpx.AsyncClient(base_url=self.base_url, headers=self._headers, timeout=timeout,
                                     transport=self._transport) as client:
            resp = await client.request(method, path, json=json, params=params)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text
            raise RuntimeError(f"Parley answered HTTP {resp.status_code}: {str(detail)[:500]}")
        return resp.json()

    async def deliberate(self, question: str, materials: list[dict] | None = None, mode: str = "debate",
                         population: str | None = None, rounds_max: int | None = None,
                         wait_s: float = 300.0, requester: str | None = None) -> dict:
        first = min(wait_s, SERVER_MAX_WAIT_S)
        body: dict[str, Any] = {"question": question, "materials": materials or [], "mode": mode,
                                "wait_s": first}
        if population:
            body["population"] = population
        if rounds_max:
            body["rounds_max"] = rounds_max
        if requester:
            body["requester"] = requester
        result = await self._call("POST", "/api/swarm/consultations", json=body, timeout=first + 30)
        return await self._until(result, wait_s - first)

    async def get(self, consultation_id: str, wait_s: float = 0.0) -> dict:
        step = min(wait_s, SERVER_MAX_WAIT_S)
        result = await self._call("GET", f"/api/swarm/consultations/{consultation_id}",
                                  params={"wait_s": step}, timeout=step + 30)
        return await self._until(result, wait_s - step)

    async def _until(self, result: dict, remaining: float) -> dict:
        """Keep asking, a server-sized wait at a time, until the consultation ends or time is up.
        A paused run is returned as it is: a guardrail held it and a human decides."""
        while remaining > 0 and result.get("status") not in TERMINAL:
            step = min(remaining, SERVER_MAX_WAIT_S)
            result = await self._call("GET", f"/api/swarm/consultations/{result['consultation_id']}",
                                      params={"wait_s": step}, timeout=step + 30)
            remaining -= step
        return result

    async def status(self) -> dict:
        return await self._call("GET", "/api/swarm/status")


def build_server(client: SwarmClient | None = None):
    from mcp.server.mcpserver import MCPServer

    client = client or SwarmClient()
    server = MCPServer(
        name="parley",
        instructions=("Parley puts a question to several language models from different families. They "
                      "answer independently, critique each other anonymously, and a synthesiser writes a "
                      "joint answer that keeps every dissent. Use it for a considered second opinion, not "
                      "for quick lookups: a deliberation takes minutes. Material you pass is shown to the "
                      "models as untrusted evidence."),
        version="1",
    )

    @server.tool(description=(
        "Put a question to a population of models and get a deliberated answer. mode: 'debate' (blind "
        "answers, critique and revision rounds, synthesis), 'swarm' (the question split into parts, "
        "the parts worked in parallel, then integrated), 'ensemble' (independent answers, majority vote) "
        "or 'solo'. materials: optional list of {label, text}. Returns the answer, claims, uncertainties "
        "and the dissent kept, or a consultation_id to poll if it is not ready within wait_s seconds."))
    async def deliberate(question: str, materials: list[dict] | None = None, mode: str = "debate",
                         population: str | None = None, rounds_max: int | None = None,
                         wait_s: float = 300.0) -> dict:
        return await client.deliberate(question, materials, mode, population, rounds_max, wait_s,
                                       requester=os.environ.get("PARLEY_SWARM_REQUESTER"))

    @server.tool(description="The state or result of an earlier consultation, waiting up to wait_s seconds for it.")
    async def get_deliberation(consultation_id: str, wait_s: float = 0.0) -> dict:
        return await client.get(consultation_id, wait_s)

    @server.tool(description="Whether Parley is taking consultations, and with which populations and modes.")
    async def swarm_status() -> dict:
        return await client.status()

    return server


def main() -> None:
    build_server().run("stdio")
