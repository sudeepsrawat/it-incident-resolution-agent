"""MCP server exposing the incident investigation + remediation tools.

Run:  python -m mcp_server.server            (streamable HTTP on :8765/mcp)
      python -m mcp_server.server --stdio    (for MCP desktop clients)

Every tool takes ``environment_id`` (which system/scenario to inspect). Other
MCP clients (desktop assistants, IDEs) can use these tools directly too.
"""
from __future__ import annotations

import argparse
import os
from contextlib import asynccontextmanager
from typing import Literal

from langchain_ollama import OllamaEmbeddings
from mcp.server.fastmcp import FastMCP

from incident_agent.config import get_settings
from incident_agent.persistence.repository import PostgresRepository
from incident_agent.tools import catalog
from incident_agent.tools.catalog import ToolContext

_state: dict = {}


@asynccontextmanager
async def lifespan(_server: FastMCP):
    if "repo" in _state:  # dependencies injected (tests / embedding in another process)
        yield {}
        return
    s = get_settings()
    _state["repo"] = await PostgresRepository.connect(s.database_url, migrate=False)
    _state["embedder"] = OllamaEmbeddings(model=s.embedding_model, base_url=s.ollama_base_url)
    try:
        yield {}
    finally:
        await _state.pop("repo").close()


mcp = FastMCP("incident-tools", host=os.getenv("MCP_HOST", "127.0.0.1"), port=int(os.getenv("MCP_PORT", "8765")),
              lifespan=lifespan, stateless_http=True, json_response=True)


def _ctx(environment_id: str, incident_id: str | None) -> ToolContext:
    return ToolContext(environment_id=environment_id, repo=_state["repo"], embedder=_state["embedder"],
                       incident_id=incident_id)


Level = Literal["ERROR", "WARN", "INFO", "DEBUG"]


@mcp.tool(description=catalog.TOOLS_BY_NAME["search_logs"].description)
async def search_logs(environment_id: str, service: str | None = None, level: Level | None = None,
                      contains: str | None = None, limit: int = 20, incident_id: str | None = None) -> dict:
    return await catalog.search_logs(_ctx(environment_id, incident_id), service, level, contains, min(limit, 50))


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_error_summary"].description)
async def get_error_summary(environment_id: str, service: str | None = None, incident_id: str | None = None) -> dict:
    return await catalog.get_error_summary(_ctx(environment_id, incident_id), service)


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_recent_deployments"].description)
async def get_recent_deployments(environment_id: str, hours: int = 24, service: str | None = None,
                                 incident_id: str | None = None) -> dict:
    return await catalog.get_recent_deployments(_ctx(environment_id, incident_id), hours, service)


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_host_metrics"].description)
async def get_host_metrics(environment_id: str, service: str, incident_id: str | None = None) -> dict:
    return await catalog.get_host_metrics(_ctx(environment_id, incident_id), service)


@mcp.tool(description=catalog.TOOLS_BY_NAME["check_certificates"].description)
async def check_certificates(environment_id: str, incident_id: str | None = None) -> dict:
    return await catalog.check_certificates(_ctx(environment_id, incident_id))


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_dependency_status"].description)
async def get_dependency_status(environment_id: str, dependency: str | None = None,
                                incident_id: str | None = None) -> dict:
    return await catalog.get_dependency_status(_ctx(environment_id, incident_id), dependency)


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_db_metrics"].description)
async def get_db_metrics(environment_id: str, incident_id: str | None = None) -> dict:
    return await catalog.get_db_metrics(_ctx(environment_id, incident_id))


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_active_queries"].description)
async def get_active_queries(environment_id: str, state: str | None = None, min_duration_s: int = 0,
                             incident_id: str | None = None) -> dict:
    return await catalog.get_active_queries(_ctx(environment_id, incident_id), state, min_duration_s)


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_slow_queries"].description)
async def get_slow_queries(environment_id: str, limit: int = 5, incident_id: str | None = None) -> dict:
    return await catalog.get_slow_queries(_ctx(environment_id, incident_id), limit)


@mcp.tool(description=catalog.TOOLS_BY_NAME["get_lock_waits"].description)
async def get_lock_waits(environment_id: str, incident_id: str | None = None) -> dict:
    return await catalog.get_lock_waits(_ctx(environment_id, incident_id))


@mcp.tool(description=catalog.TOOLS_BY_NAME["search_runbooks"].description)
async def search_runbooks(environment_id: str, query: str, k: int = 3, incident_id: str | None = None) -> dict:
    return await catalog.search_runbooks(_ctx(environment_id, incident_id), query, k)


@mcp.tool(description=catalog.TOOLS_BY_NAME["search_past_incidents"].description)
async def search_past_incidents(environment_id: str, query: str, k: int = 3, incident_id: str | None = None) -> dict:
    return await catalog.search_past_incidents(_ctx(environment_id, incident_id), query, k)


@mcp.tool(description="Execute a remediation action from the action catalog. Callers MUST obtain human approval "
                      "for medium/high risk actions before calling this.")
async def execute_action(environment_id: str, action: str, params: dict | None = None,
                         incident_id: str | None = None) -> dict:
    return await catalog.execute_action(_ctx(environment_id, incident_id), action, params or {})


@mcp.tool(description="Check whether a service is healthy (post-remediation verification).")
async def check_service_health(environment_id: str, service: str, incident_id: str | None = None) -> dict:
    return await catalog.check_service_health(_ctx(environment_id, incident_id), service)


if __name__ == "__main__":
    import asyncio
    import sys

    if sys.platform == "win32":  # psycopg async needs a selector event loop on Windows
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    ap = argparse.ArgumentParser()
    ap.add_argument("--stdio", action="store_true")
    mcp.run("stdio" if ap.parse_args().stdio else "streamable-http")
