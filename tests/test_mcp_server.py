from mcp.shared.memory import create_connected_server_and_client_session

import mcp_server.server as srv
from incident_agent.persistence.repository import MemoryRepository
from incident_agent.rag import HashEmbedder
from incident_agent.simulation.environment import load_scenario
from incident_agent.tools.catalog import TOOLS_BY_NAME
from incident_agent.tools.executor import ToolError, parse_tool_result

import pytest


async def test_mcp_server_is_investigation_only():
    repo = MemoryRepository()
    srv._state.update(repo=repo, embedder=HashEmbedder())
    try:
        async with create_connected_server_and_client_session(srv.mcp._mcp_server) as s:
            names = {t.name for t in (await s.list_tools()).tools}
            assert names == set(TOOLS_BY_NAME) | {"check_service_health"}
            assert not any("execute" in n or "action" in n for n in names)

            r = await s.call_tool("get_lock_waits", {"environment_id": "lock_contention-00"})
            pid = load_scenario("lock_contention-00")["ground_truth"]["fix_actions"][0]["pid"]
            assert parse_tool_result("get_lock_waits", r)["blocking_pids"][0]["pid"] == pid

            # Direct remediation attempt over MCP is impossible and leaves no action record.
            r = await s.call_tool("execute_action", {"environment_id": "lock_contention-00@x",
                                                     "action": "kill_db_session", "params": {"pid": str(pid)}})
            with pytest.raises(ToolError):
                parse_tool_result("execute_action", r)
            assert repo.actions == []
            h = await s.call_tool("check_service_health", {"environment_id": "lock_contention-00@x",
                                                           "service": "inventory-svc"})
            assert parse_tool_result("check_service_health", h)["healthy"] is False
    finally:
        srv._state.clear()
