"""Tool transports: call tools in-process, or through the MCP server.

Both transports receive the same (name, args) from the agent and inject the
``environment_id`` / ``incident_id`` from graph state.
"""
from __future__ import annotations

import json
from typing import Protocol

from pydantic import ValidationError

from incident_agent.persistence.repository import Repository
from incident_agent.rag import Embedder
from incident_agent.tools import catalog
from incident_agent.tools.catalog import TOOLS_BY_NAME, ToolContext


class ToolError(Exception):
    """A tool failed in a way the agent should see (bad args, unknown service...)."""


class ToolExecutor(Protocol):
    async def call(self, name: str, args: dict, *, environment_id: str, incident_id: str | None) -> dict: ...
    async def execute_action(self, action: str, params: dict, *, environment_id: str,
                             incident_id: str | None) -> dict: ...
    async def check_health(self, service: str, *, environment_id: str, incident_id: str | None) -> dict: ...


class LocalToolExecutor:
    def __init__(self, repo: Repository, embedder: Embedder):
        self.repo, self.embedder = repo, embedder

    def _ctx(self, environment_id: str, incident_id: str | None) -> ToolContext:
        return ToolContext(environment_id=environment_id, repo=self.repo, embedder=self.embedder,
                           incident_id=incident_id)

    async def call(self, name: str, args: dict, *, environment_id: str, incident_id: str | None) -> dict:
        spec = TOOLS_BY_NAME.get(name)
        if spec is None:
            raise ToolError(f"unknown tool '{name}'. Available: {sorted(TOOLS_BY_NAME)}")
        try:
            parsed = spec.args_schema.model_validate(args or {})
        except ValidationError as e:
            raise ToolError(f"invalid arguments for {name}: {e.errors(include_url=False)}") from e
        return await spec.fn(self._ctx(environment_id, incident_id), **parsed.model_dump())

    async def execute_action(self, action: str, params: dict, *, environment_id: str,
                             incident_id: str | None) -> dict:
        return await catalog.execute_action(self._ctx(environment_id, incident_id), action, params)

    async def check_health(self, service: str, *, environment_id: str, incident_id: str | None) -> dict:
        return await catalog.check_service_health(self._ctx(environment_id, incident_id), service)


def parse_tool_result(name: str, res) -> dict:
    """Decode an MCP CallToolResult (structured content or JSON text) into a dict."""
    if res.isError:
        text = " ".join(getattr(c, "text", "") for c in res.content)
        raise ToolError(text or f"MCP tool {name} failed")
    if res.structuredContent is not None:
        sc = res.structuredContent
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    text = "".join(getattr(c, "text", "") for c in res.content)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"text": text}


class MCPToolExecutor:
    """Calls the tools exposed by ``mcp_server/server.py`` over streamable HTTP."""

    def __init__(self, url: str):
        from langchain_mcp_adapters.client import MultiServerMCPClient

        self.client = MultiServerMCPClient({"incident": {"transport": "streamable_http", "url": url}})

    async def _call(self, name: str, arguments: dict) -> dict:
        async with self.client.session("incident") as session:
            res = await session.call_tool(name, arguments)
        return parse_tool_result(name, res)

    async def call(self, name: str, args: dict, *, environment_id: str, incident_id: str | None) -> dict:
        if name not in TOOLS_BY_NAME:
            raise ToolError(f"unknown tool '{name}'. Available: {sorted(TOOLS_BY_NAME)}")
        return await self._call(name, {**(args or {}), "environment_id": environment_id,
                                       "incident_id": incident_id})

    async def execute_action(self, action: str, params: dict, *, environment_id: str,
                             incident_id: str | None) -> dict:
        return await self._call("execute_action", {"action": action, "params": params,
                                                   "environment_id": environment_id, "incident_id": incident_id})

    async def check_health(self, service: str, *, environment_id: str, incident_id: str | None) -> dict:
        return await self._call("check_service_health", {"service": service, "environment_id": environment_id,
                                                         "incident_id": incident_id})
