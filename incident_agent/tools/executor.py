"""Tool transports for read-only investigation/verification tools: in-process or via the MCP server.

Remediation is deliberately NOT available here; see ``incident_agent.remediation``.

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
    """A tool failed in a way the agent should see. ``kind`` classifies it for traces/metrics:
    unknown_tool | not_allowed | invalid_args | tool_error | backend_error."""

    def __init__(self, message: str, kind: str = "tool_error"):
        super().__init__(message)
        self.kind = kind


def _check_request(name: str, args, allowed: set[str] | None) -> None:
    if not isinstance(name, str) or name not in TOOLS_BY_NAME:
        raise ToolError(f"unknown tool '{name}'", "unknown_tool")
    if allowed is not None and name not in allowed:
        raise ToolError(f"tool '{name}' is not permitted for this specialist (allowed: {sorted(allowed)})",
                        "not_allowed")
    if args is not None and not isinstance(args, dict):
        raise ToolError(f"arguments for {name} must be an object", "invalid_args")


def _normalize(name: str, result) -> dict:
    """Tools may report failure as an ``{"error": ...}`` payload; surface it as a ToolError."""
    if not isinstance(result, dict):
        raise ToolError(f"{name} returned a non-object result", "tool_error")
    if "error" in result:
        detail = {k: v for k, v in result.items() if k != "error"}
        raise ToolError(f"{name}: {result['error']}" + (f" {detail}" if detail else ""), "tool_error")
    return result


class ToolExecutor(Protocol):
    async def call(self, name: str, args: dict, *, environment_id: str, incident_id: str | None,
                   allowed: set[str] | None = None) -> dict: ...
    async def check_health(self, service: str, *, environment_id: str, incident_id: str | None) -> dict: ...


class LocalToolExecutor:
    def __init__(self, repo: Repository, embedder: Embedder, history_enabled: bool = True):
        self.repo, self.embedder, self.history_enabled = repo, embedder, history_enabled

    def _ctx(self, environment_id: str, incident_id: str | None) -> ToolContext:
        return ToolContext(environment_id=environment_id, repo=self.repo, embedder=self.embedder,
                           incident_id=incident_id, history_enabled=self.history_enabled)

    async def call(self, name: str, args: dict, *, environment_id: str, incident_id: str | None,
                   allowed: set[str] | None = None) -> dict:
        _check_request(name, args, allowed)
        spec = TOOLS_BY_NAME[name]
        try:
            parsed = spec.args_schema.model_validate(args or {})
        except ValidationError as e:
            raise ToolError(f"invalid arguments for {name}: {e.errors(include_url=False)}", "invalid_args") from e
        return _normalize(name, await spec.fn(self._ctx(environment_id, incident_id), **parsed.model_dump()))

    async def check_health(self, service: str, *, environment_id: str, incident_id: str | None) -> dict:
        return await catalog.check_service_health(self._ctx(environment_id, incident_id), service)


def parse_tool_result(name: str, res) -> dict:
    """Decode an MCP CallToolResult (structured content or JSON text) into a dict."""
    if res.isError:
        text = " ".join(getattr(c, "text", "") for c in res.content)
        raise ToolError(text or f"MCP tool {name} failed", "tool_error")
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

    async def call(self, name: str, args: dict, *, environment_id: str, incident_id: str | None,
                   allowed: set[str] | None = None) -> dict:
        _check_request(name, args, allowed)
        try:
            TOOLS_BY_NAME[name].args_schema.model_validate(args or {})
        except ValidationError as e:
            raise ToolError(f"invalid arguments for {name}: {e.errors(include_url=False)}", "invalid_args") from e
        return _normalize(name, await self._call(name, {**(args or {}), "environment_id": environment_id,
                                                        "incident_id": incident_id}))

    async def check_health(self, service: str, *, environment_id: str, incident_id: str | None) -> dict:
        return await self._call("check_service_health", {"service": service, "environment_id": environment_id,
                                                         "incident_id": incident_id})
