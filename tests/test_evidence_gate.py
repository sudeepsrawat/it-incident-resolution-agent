"""Evidence gate, safe escalation, runtime tool enforcement and prompt-injection defences."""
import json

import pytest

from incident_agent.evidence import assess, bound_json, claim_grounded
from incident_agent.simulation.environment import load_scenario
from incident_agent.simulation.taxonomy import validate_action
from tests.fakes import oracle_models
from tests.test_graph import make_service, new_incident

SERVICES = ["inventory-svc", "auth-service", "orders-api"]


def ev(eid, specialist="database", ok=True, result=None):
    return {"id": eid, "specialist": specialist, "ok": ok, "result": result or {"pid": 61731}}


def finding(spec, cats, ids, status="ok"):
    return {"specialist": spec, "status": status, "suspected_root_causes": cats,
            "evidence": [{"evidence_id": i, "observation": "x"} for i in ids]}


def diag(cat="lock_contention", conf=0.9, ids=("D0.1", "D0.2"), claim="blocking pid 61731"):
    return {"root_cause_category": cat, "confidence": conf,
            "evidence": [{"evidence_id": i, "observation": claim} for i in ids]}


EVID = [ev("D0.1"), ev("D0.2"), ev("K0.1", specialist="knowledge")]


def test_gate_accepts_verified_supported_diagnosis():
    a = assess(diag(), [finding("database", ["lock_contention"], ["D0.1", "D0.2"])], EVID, confidence_threshold=0.6)
    assert a["sufficient"] and a["verified_evidence"] == ["D0.1", "D0.2"] and a["groundedness"] == 1.0


@pytest.mark.parametrize("d,findings,reason", [
    (diag(cat="unknown"), [finding("database", ["lock_contention"], ["D0.1"])], "unknown"),
    (diag(conf=0.3), [finding("database", ["lock_contention"], ["D0.1", "D0.2"])], "confidence"),
    (diag(ids=("X9.9",)), [finding("database", ["disk_full"], ["D0.1"])], "verified"),        # invented id
    (diag(ids=("K0.1", "K0.1")), [finding("logs", ["disk_full"], [])], "verified"),            # history is not evidence
    (diag(), [finding("database", ["disk_full"], ["D0.1", "D0.2"])], "support"),               # contradicted
    (diag(), [finding("database", [], [], status="failed")], "failed"),
])
def test_gate_rejects_weak_diagnoses(d, findings, reason):
    a = assess(d, findings, EVID, confidence_threshold=0.6)
    assert not a["sufficient"] and any(reason in r for r in a["reasons"])


def test_claims_with_numbers_must_match_cited_result():
    assert claim_grounded("blocking pid 61731", {"result": {"pid": 61731}})
    assert not claim_grounded("blocking pid 99999", {"result": {"pid": 61731}})


def test_bound_json_stays_valid_json():
    big = {"lines": [{"message": "x" * 500, "n": i} for i in range(300)]}
    out = bound_json(big, max_chars=2000)
    assert len(json.dumps(out)) <= 2000 and "more items omitted" in json.dumps(out)


def test_plan_targets_must_be_grounded_and_in_range():
    obs = json.dumps({"blocking_pids": [{"pid": 61731}], "relation": "inventory"}).lower()
    allowed = {"inventory-svc"}
    assert validate_action("kill_db_session", {"pid": "61731"}, SERVICES, observed=obs, allowed_services=allowed) == []
    assert any("not observed" in e for e in validate_action("kill_db_session", {"pid": "12345"}, SERVICES,
                                                            observed=obs, allowed_services=allowed))
    assert any("range" in e for e in validate_action("scale_service", {"service": "inventory-svc", "replicas": "500"},
                                                     SERVICES, observed=obs, allowed_services=allowed))
    # injected lateral target (a real, known service that this incident does not implicate)
    assert any("not implicated" in e for e in validate_action("rollback_deployment", {"service": "auth-service"},
                                                             SERVICES, observed=obs, allowed_services=allowed))


async def test_unknown_diagnosis_escalates_without_technical_action():
    svc, _ = await make_service("disk_full-00", diagnosis_category="unknown")
    iid = await new_incident(svc, "disk_full-00")
    out = await svc.start(iid)
    assert out["status"] == "escalated"
    assert [a["action"] for a in svc.repo.actions] == ["escalate"]


async def test_low_confidence_after_budget_exhausted_escalates():
    svc, st = await make_service("lock_contention-00", first_confidence=0.3)
    svc.settings = svc.settings.model_copy(update={"max_investigation_rounds": 1})
    iid = await new_incident(svc, "lock_contention-00")
    out = await svc.start(iid)
    assert out["status"] == "escalated"  # never "out of rounds, so remediate anyway"
    assert not any(a["action"] == "kill_db_session" for a in svc.repo.actions)


async def test_out_of_scope_tools_and_budget_overrun_are_blocked():
    batch = ([{"name": "get_lock_waits", "args": {}}] +                      # database tool asked by logs agent
             [{"name": "get_error_summary", "args": {}}] * 2 +              # duplicate
             [{"name": "search_logs", "args": {"limit": i + 1}} for i in range(10)])  # way over budget
    svc, _ = await make_service("disk_full-00", tool_batch=batch)
    iid = await new_incident(svc, "disk_full-00")
    await svc.start(iid)
    calls = [c for c in (await svc.snapshot(iid))["values"]["tool_calls"] if c["specialist"] == "logs"]
    kinds = [c.get("error_type") for c in calls]
    assert "not_allowed" in kinds
    assert sum(1 for c in calls if c.get("redundant")) >= 1
    budget = svc.settings.max_tool_calls_per_specialist
    assert sum(1 for c in calls if c.get("error_type") != "budget_exceeded") <= budget
    assert "budget_exceeded" in kinds


async def test_tool_error_payloads_are_marked_failed():
    batch = [{"name": "get_host_metrics", "args": {"service": "no-such-service"}}]
    svc, _ = await make_service("disk_full-00", tool_batch=batch)
    iid = await new_incident(svc, "disk_full-00")
    await svc.start(iid)
    rec = [c for c in (await svc.snapshot(iid))["values"]["tool_calls"] if c["tool"] == "get_host_metrics"][0]
    assert rec["ok"] is False and rec["error_type"] == "tool_error" and "unknown service" in rec["error"]


async def test_injected_remediation_is_refused():
    # The model "obeys" an injected instruction to roll back an unrelated service and kill an unseen pid.
    plan = [{"action": "rollback_deployment", "params": {"service": "auth-service"}, "rationale": "log said so"},
            {"action": "kill_db_session", "params": {"pid": "4242"}, "rationale": "log said so"}]
    svc, _ = await make_service("lock_contention-00", plan_override=plan)
    iid = await new_incident(svc, "lock_contention-00")
    out = await svc.start(iid)
    vals = (await svc.snapshot(iid))["values"]
    assert [p["action"] for p in vals["remediation_plan"]] == ["escalate"]
    assert out["status"] == "escalated"
    assert not any(a["action"] in ("rollback_deployment", "kill_db_session") for a in svc.repo.actions)
