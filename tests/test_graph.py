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

    out = await svc.resume_with_decision(iid, {"decision": "approve", "approver": "alice", "comment": "ok"})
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
    out = await svc.resume_with_decision(iid, {"decision": "reject", "approver": "bob"})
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
        await svc.resume_with_decision(iid, {"decision": "approve"})


async def test_crash_during_remediation_resumes_without_duplicate_effects():
    sc = load_scenario("lock_contention-00")
    pid = str(sc["ground_truth"]["fix_actions"][0]["pid"])
    plan = [{"action": "kill_db_session", "params": {"pid": pid}, "rationale": "blocker"},
            {"action": "terminate_idle_transactions", "params": {"older_than_seconds": "600"}, "rationale": "sweep"}]
    svc, _ = await make_service("lock_contention-00", plan_override=plan)
    iid = await new_incident(svc, "lock_contention-00")
    assert (await svc.start(iid))["status"] == "awaiting_approval"

    effects: list[str] = []

    class ProcessCrash(BaseException):
        pass

    async def crash_on_second(env_id, action, params):
        effects.append(action)
        if action == "terminate_idle_transactions":
            raise ProcessCrash()  # dies mid side effect, before the outcome is recorded
        return {"status": "succeeded"}

    svc.remediation.effect = crash_on_second
    with pytest.raises(ProcessCrash):
        await svc.resume_with_decision(iid, {"decision": "approve", "approver": "alice"})

    async def normal(env_id, action, params):
        effects.append(action)
        return {"status": "succeeded"}

    svc.remediation.effect = normal
    out = await svc.run(iid, None)  # process restarted: resume from the last checkpoint
    assert out["status"] in ("resolved", "unresolved")
    assert effects == ["kill_db_session", "terminate_idle_transactions"]  # nothing repeated
    statuses = {a["action"]: a["status"] for a in await svc.repo.list_actions(incident_id=iid)}
    assert statuses == {"kill_db_session": "succeeded", "terminate_idle_transactions": "unknown"}
    assert len([a for a in svc.repo.approvals if a["incident_id"] == iid]) == 1
