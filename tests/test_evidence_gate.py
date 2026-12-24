"""Evidence gate, safe escalation, runtime tool enforcement and prompt-injection defences."""
import json

import pytest

from incident_agent.evidence import assess, bound_json, claim_grounded
from incident_agent.simulation.environment import load_scenario
from incident_agent.simulation.taxonomy import validate_action
from tests.fakes import oracle_models
from tests.test_graph import make_service, new_incident

SERVICES = ["inventory-svc", "auth-service", "orders-api"]


LOCKS = {"lock_waits": [{"blocked_pid": 62001, "blocking_pid": 61731, "relation": "inventory", "waiting_s": 120}],
         "blocking_pids": [{"pid": 61731, "blocked_sessions": 6}]}
SESSIONS = {"sessions_by_state": {"idle in transaction": 1, "active": 6},
            "sessions": [{"pid": 61731, "user": "analyst", "state": "idle in transaction", "duration_s": 2400}]}
HOST_OK = {"service": "inventory-svc", "restarts_last_hour": 0, "replicas": 3,
           "cpu_pct": {"first": 33.1, "last": 7, "max": 39.0}, "disk_pct": {"first": 48, "last": 48.4, "max": 49},
           "mem_pct": {"first": 55, "last": 56, "max": 58}}


def ev(eid, specialist="database", ok=True, result=None, tool="get_lock_waits"):
    return {"id": eid, "specialist": specialist, "ok": ok, "tool": tool,
            "result": LOCKS if result is None else result}


def finding(spec, cats, ids, status="ok"):
    return {"specialist": spec, "status": status, "suspected_root_causes": cats,
            "evidence": [{"evidence_id": i, "observation": "x"} for i in ids]}


def diag(cat="lock_contention", conf=0.9, ids=("D0.1", "D0.2"), claim="blocking pid 61731", **extra):
    return {"root_cause_category": cat, "confidence": conf,
            "evidence": [{"evidence_id": i, "observation": claim} for i in ids], **extra}


EVID = [ev("D0.1"), ev("D0.2", tool="get_active_queries", result=SESSIONS),
        ev("L0.1", specialist="logs", tool="get_host_metrics", result=HOST_OK),
        ev("K0.1", specialist="knowledge", tool="search_runbooks", result={"results": [{"content": "pid 61731"}]})]
DB_FINDING = [finding("database", ["lock_contention"], ["D0.1", "D0.2"])]


def gate(d, findings=DB_FINDING, evidence=EVID):
    return assess(d, findings, evidence, confidence_threshold=0.6)


def test_gate_accepts_verified_supported_diagnosis():
    a = gate(diag())
    assert a["sufficient"], a["reasons"]
    assert a["verified_evidence"] == ["D0.1", "D0.2"] and a["groundedness"] == 1.0
    assert a["confirmed_causes"][0]["category"] == "lock_contention"
    assert any("61731" in s for s in a["support_signals"])


@pytest.mark.parametrize("d,findings,reason", [
    (diag(cat="unknown"), DB_FINDING, "unknown"),
    (diag(conf=0.3), DB_FINDING, "confidence"),
    (diag(ids=("X9.9",)), DB_FINDING, "verified"),                                    # invented id
    (diag(ids=("K0.1", "K0.1")), DB_FINDING, "not current-incident"),                  # history is not evidence
    (diag(), [finding("database", ["disk_full"], ["D0.1", "D0.2"])], "own findings"),  # specialists disagree
    (diag(), [finding("database", [], [], status="failed")], "failed"),
])
def test_gate_rejects_weak_diagnoses(d, findings, reason):
    a = gate(d, findings)
    assert not a["sufficient"] and any(reason in r for r in a["reasons"]), a["reasons"]


# ---- reviewer-reported holes (follow-up review), each must fail closed
def test_zero_diagnosis_citations_cannot_borrow_specialist_references():
    a = gate(diag(ids=()))
    assert not a["sufficient"] and a["cited"] == 0
    assert any("cites 0 verified" in r for r in a["reasons"])


def test_fabricated_two_digit_percentage_is_rejected():
    d = diag(cat="traffic_spike_cpu_saturation", ids=("L0.1", "D0.1"), claim="CPU is 99 percent")
    a = gate(d, [finding("logs", ["traffic_spike_cpu_saturation"], ["L0.1"])])
    assert not a["sufficient"]
    assert any("value 99 not in L0.1" in str(r) for r in a["reasons"])
    assert any("contradict" in r for r in a["reasons"])  # observed cpu 7% contradicts saturation


def test_reviewer_repro_false_claim_without_matching_numbers():
    r1 = {"id": "L0.1", "specialist": "logs", "ok": True, "result": {"message": "Everything healthy", "cpu_percent": 7}}
    assert not claim_grounded("CPU is 99 percent and database is down", r1)


def test_decimals_and_exact_numbers_vs_substrings():
    rec = {"id": "D0.1", "result": {"replication_lag_s": 340.21, "pid": 61731}}
    assert claim_grounded("lag 340.21 s", rec) and claim_grounded("lag 340 s", rec)
    assert not claim_grounded("lag 34.0 s", rec)          # decimal must match
    assert not claim_grounded("pid 6173", rec)            # substring of 61731 is not a match
    assert not claim_grounded("pid 617310", rec)
    assert claim_grounded("p95 latency rose 6x", rec)     # 'p95' and '6x' are not stated values


def test_typed_field_reference_is_checked():
    rec = {"id": "D0.1", "result": LOCKS}
    from incident_agent.evidence import check_claim
    assert check_claim({"observation": "blocker", "field": "blocking_pids[0].pid", "value": "61731"}, rec) == []
    assert check_claim({"observation": "blocker", "field": "blocking_pids.0.pid", "value": "4242"}, rec)
    assert check_claim({"observation": "blocker", "field": "no.such.path"}, rec)


def test_citations_to_irrelevant_records_do_not_support_the_category():
    d = diag(ids=("L0.1", "D0.2"), claim="locks everywhere")  # host metrics + sessions, no lock-wait record
    a = gate(d)
    assert not a["sufficient"] and any("lacks the observable signal" in r for r in a["reasons"])


def test_false_text_claim_without_numbers_is_not_enough():
    d = diag(cat="disk_full", ids=("L0.1", "D0.1"), claim="the disk is completely full")
    a = gate(d, [finding("logs", ["disk_full"], ["L0.1"])])
    assert not a["sufficient"]
    assert any("lacks the observable signal" in r for r in a["reasons"])
    assert any("contradict" in r for r in a["reasons"])   # disk 48% observed


def test_repeated_evidence_ids_count_once():
    a = gate(diag(ids=("D0.1", "D0.1", "D0.1")))
    assert not a["sufficient"] and a["repeated_citations"] == 2
    assert any("cites 1 verified" in r for r in a["reasons"])


def test_conflicting_findings_need_signal_support():
    findings = [finding("database", ["lock_contention"], ["D0.1"]), finding("logs", ["bad_deployment"], ["L0.1"])]
    wrong = gate(diag(cat="bad_deployment", ids=("L0.1", "D0.2"), claim="new version broke it"), findings)
    assert not wrong["sufficient"] and wrong["specialist_disagreement"]
    right = gate(diag(), findings)
    assert right["sufficient"], right["reasons"]


def test_independent_additional_cause_is_confirmed_only_with_its_own_signal():
    disk_full_host = {**HOST_OK, "disk_pct": {"first": 80, "last": 100.0, "max": 100.0}}
    evid = EVID + [ev("L0.2", specialist="logs", tool="get_host_metrics", result=disk_full_host)]
    d = diag(additional_causes=[{"category": "disk_full", "culprit": "inventory-svc", "evidence_ids": ["L0.2"]},
                                {"category": "memory_leak", "culprit": "inventory-svc", "evidence_ids": ["L0.1"]}])
    a = gate(d, evidence=evid)
    assert a["sufficient"], a["reasons"]
    assert [c["category"] for c in a["confirmed_causes"]] == ["lock_contention", "disk_full"]
    assert a["unconfirmed_causes"] == ["memory_leak"]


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
    calls = [c for c in (await svc.snapshot(iid))["values"]["tool_calls"]
             if c["specialist"] == "logs" and c["round"] == 0]  # the budget is per specialist per round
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


def test_negative_values_match_by_magnitude():
    """An expired certificate has a negative days_remaining; '-0.02' and 'expired 0.02 days ago' are faithful."""
    from incident_agent.evidence import check_claim
    rec = {"id": "L0.1", "result": {"certificates": [{"domain": "api.shop.example", "days_remaining": -0.02,
                                                      "status": "EXPIRED"}]}}
    assert check_claim({"observation": "api.shop.example expired 0.02 days ago"}, rec) == []
    assert check_claim({"observation": "days_remaining is -0.02",
                        "field": "certificates[0].days_remaining", "value": "-0.02"}, rec) == []
    assert check_claim({"observation": "expired 0.5 days ago"}, rec)  # a different magnitude is still refused
