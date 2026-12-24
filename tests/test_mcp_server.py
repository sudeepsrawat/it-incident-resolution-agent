from mcp.shared.memory import create_connected_server_and_client_session

import mcp_server.server as srv
from incident_agent.persistence.repository import MemoryRepository
from incident_agent.rag import HashEmbedder
from incident_agent.simulation.environment import load_scenario
from incident_agent.tools.catalog import TOOLS_BY_NAME
from incident_agent.tools.executor import parse_tool_result


async def test_mcp_server_exposes_tools_and_executes():
    srv._state.update(repo=MemoryRepository(), embedder=HashEmbedder())
    try:
        async with create_connected_server_and_client_session(srv.mcp._mcp_server) as s:
            names = {t.name for t in (await s.list_tools()).tools}
            assert set(TOOLS_BY_NAME) | {"execute_action", "check_service_health"} == names

            r = await s.call_tool("get_lock_waits", {"environment_id": "lock_contention-00"})
            pid = load_scenario("lock_contention-00")["ground_truth"]["fix_actions"][0]["pid"]
            assert parse_tool_result("get_lock_waits", r)["blocking_pids"][0]["pid"] == pid

            env = "lock_contention-00@mcp"
            await s.call_tool("execute_action", {"environment_id": env, "action": "kill_db_session",
                                                 "params": {"pid": str(pid)}})
            h = await s.call_tool("check_service_health", {"environment_id": env, "service": "inventory-svc"})
            assert parse_tool_result("check_service_health", h)["healthy"] is True
    finally:
        srv._state.clear()
