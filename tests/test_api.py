import time

from fastapi.testclient import TestClient

from incident_agent.api.app import create_app
from incident_agent.config import Settings
from incident_agent.rag import HashEmbedder
from incident_agent.service import IncidentService
from tests.fakes import oracle_models


def wait_for(client: TestClient, iid: str, statuses: set[str], timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        inc = client.get(f"/incidents/{iid}").json()
        if inc["status"] in statuses and not inc["running"]:
            return inc
        time.sleep(0.05)
    raise AssertionError(f"timed out; last status {inc['status']}")


def test_api_approval_flow():
    models, _ = oracle_models("lock_contention-02")
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=Settings(_env_file=None))
    with TestClient(create_app(svc)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        iid = client.post("/incidents/simulate/lock_contention-02").json()["incident_id"]
        wait_for(client, iid, {"awaiting_approval"})

        req = client.get(f"/incidents/{iid}/approval").json()
        assert req["plan"][0]["action"] == "kill_db_session"
        assert client.get(f"/incidents/{iid}/report").status_code == 404

        r = client.post(f"/incidents/{iid}/approval", json={"decision": "approve", "approver": "alice"})
        assert r.status_code == 202
        inc = wait_for(client, iid, {"resolved", "unresolved"})
        assert inc["status"] == "resolved"
        assert "Incident Report" in client.get(f"/incidents/{iid}/report").text
        events = client.get(f"/incidents/{iid}/events").json()
        assert {"approval_requested", "decided", "tool_call"} <= {e["event_type"] for e in events}
        # second decision is refused
        assert client.post(f"/incidents/{iid}/approval", json={"decision": "approve", "approver": "x"}).status_code == 409
        assert client.get("/incidents").json()[0]["id"] == iid


def test_api_unknown_scenario():
    models, _ = oracle_models("disk_full-00")
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=Settings(_env_file=None))
    with TestClient(create_app(svc)) as client:
        assert client.post("/incidents/simulate/nope-00").status_code == 404


def test_api_rejects_bad_approvals_and_unisolated_environments():
    models, _ = oracle_models("lock_contention-02")
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=Settings(_env_file=None))
    with TestClient(create_app(svc)) as client:
        bad_env = {"title": "t", "service": "s", "environment_id": "lock_contention-02@someone-else"}
        assert client.post("/incidents", json=bad_env).status_code == 422
        iid = client.post("/incidents/simulate/lock_contention-02").json()["incident_id"]
        wait_for(client, iid, {"awaiting_approval"})
        inc = client.get(f"/incidents/{iid}").json()
        assert inc["environment_id"].startswith("lock_contention-02@")
        base = {"approver": "alice"}
        assert client.post(f"/incidents/{iid}/approval",
                           json={**base, "decision": "partial", "approved_indices": [0, 0]}).status_code == 422
        assert client.post(f"/incidents/{iid}/approval",
                           json={**base, "decision": "partial", "approved_indices": [5]}).status_code == 422
        assert client.post(f"/incidents/{iid}/approval",
                           json={**base, "decision": "approve", "plan_hash": "stale"}).status_code == 409
        req = client.get(f"/incidents/{iid}/approval").json()
        r = client.post(f"/incidents/{iid}/approval", json={**base, "decision": "approve", "plan_hash": req["plan_hash"]})
        assert r.status_code == 202
        wait_for(client, iid, {"resolved", "unresolved"})
