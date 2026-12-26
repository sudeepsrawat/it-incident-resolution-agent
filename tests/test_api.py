import pytest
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

        bind = {"approval_id": req["approval_id"], "plan_hash": req["plan_hash"]}
        r = client.post(f"/incidents/{iid}/approval", json={"decision": "approve", "approver": "alice", **bind})
        assert r.status_code == 202
        inc = wait_for(client, iid, {"resolved", "unresolved"})
        assert inc["status"] == "resolved"
        assert "Incident Report" in client.get(f"/incidents/{iid}/report").text
        events = client.get(f"/incidents/{iid}/events").json()
        assert {"approval_requested", "decided", "tool_call"} <= {e["event_type"] for e in events}
        # a duplicate of the same decision is refused and has no further effect
        n_actions = len(svc.repo.actions)
        assert n_actions >= 1
        assert client.post(f"/incidents/{iid}/approval",
                           json={"decision": "approve", "approver": "x", **bind}).status_code == 409
        assert len(svc.repo.actions) == n_actions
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
        req = client.get(f"/incidents/{iid}/approval").json()
        base = {"approver": "alice", "approval_id": req["approval_id"], "plan_hash": req["plan_hash"]}
        post = lambda body: client.post(f"/incidents/{iid}/approval", json=body).status_code  # noqa: E731
        assert post({**base, "decision": "partial", "approved_indices": [0, 0]}) == 422
        assert post({**base, "decision": "partial", "approved_indices": [5]}) == 422
        # binding is mandatory and exact
        assert post({"approver": "alice", "decision": "approve"}) == 422                          # missing both
        assert post({**base, "decision": "approve", "plan_hash": None}) == 422                   # missing hash
        assert post({**base, "decision": "approve", "plan_hash": "stale"}) == 422                # malformed
        assert post({**base, "decision": "approve", "plan_hash": "0" * 64}) == 409               # other plan
        assert post({**base, "decision": "approve", "approval_id": req["approval_id"] + 1}) == 409  # other approval
        assert client.get(f"/incidents/{iid}").json()["status"] == "awaiting_approval"
        r = client.post(f"/incidents/{iid}/approval", json={**base, "decision": "approve"})
        assert r.status_code == 202
        wait_for(client, iid, {"resolved", "unresolved"})


def test_console_and_recorded_benchmarks_are_served():
    models, _ = oracle_models("disk_full-00")
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=Settings(_env_file=None))
    with TestClient(create_app(svc)) as client:
        page = client.get("/console")
        assert page.status_code == 200 and "Incident console" in page.text
        assert "const esc" in page.text  # every API string is escaped before rendering
        runs = client.get("/benchmarks").json()
        v2 = next(r for r in runs if r["file"] == "v2/test-split-3-arch.json")
        assert v2["summaries"]["multi_agent"]["correct_outcome"] == {"value": 0.9, "num": 27, "den": 30}
        files = [r["file"] for r in runs]
        assert files.index("v3/test-v3-5-arch-2-repeats-merged.json") < files.index("v2/test-split-3-arch.json")
        assert "v3/test-v3-5-arch-2-repeats.json" not in files            # superseded by the merged result
        assert "v3/rerun-sleep-interrupted-single_agent.json" not in files  # supporting file, not a result


def test_console_keeps_polling_after_an_approval_decision():
    """Runs the console's real script in Node with a fake DOM/API (tests/js/console_polling.mjs)."""
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run([node, str(root / "tests/js/console_polling.mjs"), str(root / "incident_agent/api/console.html")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
