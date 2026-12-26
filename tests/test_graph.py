"""End-to-end graph tests with scripted models, in-memory repo and checkpointer."""
import pytest

from incident_agent.config import Settings
from incident_agent.rag import HashEmbedder, index_runbooks
from incident_agent.service import IncidentService
from incident_agent.simulation.environment import load_scenario
from tests.fakes import oracle_models


async def make_service(scenario_id: str, **kw) -> tuple[IncidentService, dict]:
    models, st = oracle_models(scenario_id, **kw)
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=Settings(_env_file=None))
    await index_runbooks(svc.repo, svc.embedder, svc.settings.runbooks_dir)
    return svc, st


async def new_incident(svc: IncidentService, scenario_id: str, suffix: str = "t") -> str:
    sc = load_scenario(scenario_id)
    row = await svc.create_incident(sc["alert"], f"{scenario_id}@{suffix}")
    return row["id"]


async def test_risky_action_waits_for_approval_then_resolves():
    svc, _ = await make_service("lock_contention-00")
    iid = await new_incident(svc, "lock_contention-00")
    out = await svc.start(iid)
    assert out["status"] == "awaiting_approval"
    assert out["approval_request"]["plan"][0]["action"] == "kill_db_session"
    assert (await svc.repo.get_incident(iid))["status"] == "awaiting_approval"
    assert await svc.repo.get_pending_approval(iid)

    out = await svc.decide(iid, "approve", approver="alice", comment="ok")
    assert out["status"] == "resolved"
    inc = await svc.repo.get_incident(iid)
    assert inc["status"] == "resolved"
    assert inc["root_cause_category"] == "lock_contention"
    assert "kill_db_session" in inc["report_md"]
    assert inc["metrics"]["tool_calls"] > 0
    assert await svc.repo.get_pending_approval(iid) is None
    # approval node ran twice (before/after interrupt) but only one approval record exists
    assert len(svc.repo.approvals) == 1


async def test_rejected_action_is_not_executed():
    svc, _ = await make_service("lock_contention-01")
    iid = await new_incident(svc, "lock_contention-01")
    await svc.start(iid)
    out = await svc.decide(iid, "reject", approver="bob")
    assert out["status"] == "unresolved"
    assert await svc.repo.list_actions(incident_id=iid) == []


async def test_low_risk_action_is_auto_approved():
    svc, _ = await make_service("disk_full-00")
    iid = await new_incident(svc, "disk_full-00")
    out = await svc.start(iid)
    assert out["status"] == "resolved"
    events = await svc.repo.list_events(iid)
    assert any(e["event_type"] == "auto_approved" for e in events)


async def test_low_confidence_triggers_second_round():
    svc, st = await make_service("disk_full-01", first_confidence=0.3)
    iid = await new_incident(svc, "disk_full-01")
    await svc.start(iid)
    snap = await svc.snapshot(iid)
    assert st["synth_calls"] == 2
    assert snap["values"]["round"] == 1
    assert any(f["round"] == 1 and f["specialist"] == "database" for f in snap["values"]["findings"])


async def test_all_tools_failing_escalates_instead_of_remediating():
    svc, _ = await make_service("disk_full-02", call_unknown_tool=True)
    iid = await new_incident(svc, "disk_full-02")
    out = await svc.start(iid)
    assert out["status"] == "escalated"
    vals = (await svc.snapshot(iid))["values"]
    assert vals["tool_calls"] and all(not c["ok"] for c in vals["tool_calls"])
    assert all(c["error_type"] == "unknown_tool" for c in vals["tool_calls"])
    assert vals["round"] == 1  # used the second round before giving up
    assert [p["action"] for p in vals["remediation_plan"]] == ["escalate"]
    assert not vals["assessment"]["sufficient"]
    assert [a["action"] for a in svc.repo.actions] == ["escalate"]


async def test_resume_without_pending_approval_is_rejected():
    svc, _ = await make_service("disk_full-00")
    iid = await new_incident(svc, "disk_full-00", "x")
    await svc.start(iid)
    with pytest.raises(ValueError):
        await svc.decide(iid, "approve", approver="a")


async def test_crash_during_remediation_resumes_without_duplicate_effects():
    sc = load_scenario("lock_contention-00")
    pid = str(sc["ground_truth"]["fix_actions"][0]["pid"])
    plan = [{"action": "kill_db_session", "params": {"pid": pid}, "rationale": "blocker"},
            {"action": "escalate", "params": {"team": "dba", "reason": "review analyst access"}, "rationale": "notify"}]
    svc, _ = await make_service("lock_contention-00", plan_override=plan)
    iid = await new_incident(svc, "lock_contention-00")
    assert (await svc.start(iid))["status"] == "awaiting_approval"

    effects: list[str] = []

    class ProcessCrash(BaseException):
        pass

    async def crash_on_second(env_id, action, params):
        effects.append(action)
        if action == "escalate":
            raise ProcessCrash()  # dies mid side effect, before the outcome is recorded
        return {"status": "succeeded"}

    svc.remediation.effect = crash_on_second
    with pytest.raises(ProcessCrash):
        await svc.decide(iid, "approve", approver="alice")

    async def normal(env_id, action, params):
        effects.append(action)
        return {"status": "succeeded"}

    svc.remediation.effect = normal
    for a in svc.repo.actions:  # process restarted after the crashed attempt's lease expired
        if a["status"] == "started":
            a["lease_expires_at"] = a["updated_at"]
    out = await svc.run(iid, None)  # resume from the last checkpoint
    assert out["status"] in ("resolved", "unresolved")
    assert effects == ["kill_db_session", "escalate"]  # nothing repeated
    statuses = {a["action"]: a["status"] for a in await svc.repo.list_actions(incident_id=iid)}
    assert statuses == {"kill_db_session": "succeeded", "escalate": "unknown"}
    assert len([a for a in svc.repo.approvals if a["incident_id"] == iid]) == 1


async def test_partial_recovery_reinvestigates_with_fresh_approval_then_resolves():
    """Two faults: fix one, observe partial recovery, re-investigate, approve a new plan, fix the other."""
    sid = "multi_cause-00"
    svc_name = load_scenario(sid)["alert"]["service"]
    plans = [[{"action": "rollback_deployment", "params": {"service": svc_name}, "rationale": "bad deploy"}],
             [{"action": "cleanup_disk", "params": {"service": svc_name}, "rationale": "disk full"}]]
    svc, st = await make_service(sid, diagnosis_sequence=["bad_deployment", "disk_full"], plan_sequence=plans)
    iid = await new_incident(svc, sid)
    out = await svc.start(iid)
    first = out["approval_request"]
    assert [a["action"] for a in first["plan"]] == ["rollback_deployment"]
    out = await svc.decide(iid, "approve", approver="alice")
    vals = (await svc.snapshot(iid))["values"]
    health = [(e["payload"]["state"], e["payload"]["next"]) for e in await svc.repo.list_events(iid)
              if e["node"] == "verify"]
    assert health == [("partially_recovered", "recover"), ("recovered", "report")]
    assert vals["recovery_cycles"] == 1
    # cleanup_disk is low risk: auto-approved under a NEW approval record, not the consumed first one
    assert out["status"] == "resolved", vals.get("assessment", {}).get("reasons")
    appr = [a for a in svc.repo.approvals if a["incident_id"] == iid]
    assert [a["status"] for a in appr] == ["consumed", "consumed"] and appr[0]["plan_hash"] != appr[1]["plan_hash"]
    assert [a["action"] for a in svc.repo.actions] == ["rollback_deployment", "cleanup_disk"]
    assert [p["action"] for p in vals["plan_history"]] == ["rollback_deployment", "cleanup_disk"]
    # the recovery cycle re-investigated post-rollback telemetry, where the remaining fault is still visible
    recovery_host = [e["result"] for e in vals["evidence"]
                     if e["tool"] == "get_host_metrics" and e.get("ok") and e["round"] == 1]
    assert recovery_host and recovery_host[0]["disk_pct"]["last"] >= 95


def _host_evidence(vals, rnd):
    return [e["result"] for e in vals["evidence"] if e["tool"] == "get_host_metrics" and e.get("ok")
            and e["round"] == rnd]


async def test_recovery_sees_the_cleared_fault_as_fixed_and_the_remaining_one_as_active():
    """Reverse order on multi_cause-00: clean the disk first. The recovery cycle must see a normal disk
    (post-remediation telemetry) while the bad deploy keeps the errors up, then roll back and resolve."""
    sid = "multi_cause-00"
    svc_name = load_scenario(sid)["alert"]["service"]
    plans = [[{"action": "cleanup_disk", "params": {"service": svc_name}, "rationale": "disk full"}],
             [{"action": "rollback_deployment", "params": {"service": svc_name}, "rationale": "bad deploy"}]]
    svc, _ = await make_service(sid, diagnosis_sequence=["disk_full", "bad_deployment"], plan_sequence=plans)
    iid = await new_incident(svc, sid)
    out = await svc.start(iid)
    if out["status"] == "awaiting_approval":
        out = await svc.decide(iid, "approve", approver="alice")
    if out["status"] == "awaiting_approval":
        out = await svc.decide(iid, "approve", approver="alice")
    vals = (await svc.snapshot(iid))["values"]
    before, during = _host_evidence(vals, 0)[0], _host_evidence(vals, 1)[0]
    assert before["disk_pct"]["last"] >= 95 and during["disk_pct"]["last"] < 85      # cleared fault looks fixed
    assert during["error_rate_pct"]["last"] == before["error_rate_pct"]["last"]      # remaining fault still active
    assert out["status"] == "resolved", vals.get("assessment", {}).get("reasons")
    assert [a["action"] for a in svc.repo.actions] == ["cleanup_disk", "rollback_deployment"]


async def test_recovery_is_bounded_and_escalates_when_nothing_new_is_eligible():
    sid = "multi_cause-00"
    svc_name = load_scenario(sid)["alert"]["service"]
    rollback = [{"action": "rollback_deployment", "params": {"service": svc_name}, "rationale": "bad deploy"}]
    svc, _ = await make_service(sid, diagnosis_sequence=["bad_deployment"], plan_sequence=[rollback, rollback])
    iid = await new_incident(svc, sid)
    await svc.start(iid)
    out = await svc.decide(iid, "approve", approver="alice")
    vals = (await svc.snapshot(iid))["values"]
    assert out["status"] == "escalated" and vals["recovery_cycles"] == 1
    assert [a["action"] for a in svc.repo.actions] == ["rollback_deployment", "escalate"]  # not repeated
    assert any("already executed" in r["reason"] for r in vals["policy_rejections"])


def test_refused_diagnosis_reasons_reach_the_next_synthesis():
    from incident_agent.graph.nodes import gate_feedback
    assert gate_feedback({}) == ""
    assert gate_feedback({"assessment": {"sufficient": True, "reasons": []}}) == ""
    fb = gate_feedback({"assessment": {"sufficient": False, "reasons": ["value 4.3 not in L0.2"]}})
    assert "refused by the evidence gate" in fb and "value 4.3 not in L0.2" in fb
