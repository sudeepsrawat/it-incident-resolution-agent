"""The execution boundary: no remediation without a valid, matching, persisted approval."""
import pytest

from incident_agent.config import Settings
from incident_agent.graph.nodes import normalize_decision
from incident_agent.persistence.repository import MemoryRepository
from incident_agent.remediation import AuthorizationError, RemediationExecutor, plan_hash
from incident_agent.simulation.environment import load_scenario
from incident_agent.tools.catalog import ToolContext, check_service_health
from incident_agent.rag import HashEmbedder

SC = "lock_contention-00"
PID = str(load_scenario(SC)["ground_truth"]["fix_actions"][0]["pid"])
PLAN = [{"action": "kill_db_session", "params": {"pid": PID}, "rationale": "blocker"},
        {"action": "escalate", "params": {"team": "dba", "reason": "follow up"}, "rationale": "notify"}]


@pytest.fixture
async def env():
    repo = MemoryRepository()
    inc = await repo.create_incident(environment_id=f"{SC}@t", alert={"title": "x", "service": "inventory-svc"})
    return repo, RemediationExecutor(repo, Settings(_env_file=None)), inc["id"]


# Evidence stored with the approval: the execution boundary re-checks eligibility against it.
CONTEXT = {"confirmed_causes": [{"category": "lock_contention", "culprit": PID, "evidence_ids": ["D0.1"]}],
           "evidence": [{"id": "D0.1", "specialist": "database", "ok": True, "tool": "get_lock_waits",
                         "result": {"lock_waits": [{"blocked_pid": 1, "blocking_pid": int(PID)}],
                                    "blocking_pids": [{"pid": int(PID), "blocked_sessions": 6}]}}]}


async def approve(repo, iid, plan=PLAN, status="approved", idx=None, context=CONTEXT):
    a = await repo.create_approval(iid, plan, plan_hash(plan), context=context)
    return await repo.decide_approval(a["id"], status=status, approved_indices=idx if idx is not None else
                                      list(range(len(plan))), approver="alice", comment=None)


def succeeded(repo):
    return [a for a in repo.actions if a["status"] == "succeeded"]


async def test_no_approval_is_rejected_and_writes_nothing(env):
    repo, ex, iid = env
    with pytest.raises(AuthorizationError):
        await ex.execute(incident_id=iid, approval_id=None, action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert repo.actions == []
    assert any(e["event_type"] == "rejected" for e in await repo.list_events(iid))


async def test_pending_or_rejected_approval_is_rejected(env):
    repo, ex, iid = env
    pending = await repo.create_approval(iid, PLAN, plan_hash(PLAN))
    with pytest.raises(AuthorizationError, match="status is 'pending'"):
        await ex.execute(incident_id=iid, approval_id=pending["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    await repo.decide_approval(pending["id"], status="rejected", approved_indices=[], approver="bob", comment=None)
    with pytest.raises(AuthorizationError):
        await ex.execute(incident_id=iid, approval_id=pending["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert repo.actions == []


async def test_modified_params_or_action_are_rejected(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    for action, params in [("kill_db_session", {"pid": "1"}), ("rollback_deployment", {"service": "x"}),
                           ("kill_db_session", {"pid": PID, "extra": "1"})]:
        with pytest.raises(AuthorizationError, match="differ"):
            await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action=action, params=params)
    assert repo.actions == []


async def test_approval_from_another_incident_is_rejected(env):
    repo, ex, iid = env
    other = await repo.create_incident(environment_id=f"{SC}@o", alert={"title": "y"})
    a = await approve(repo, other["id"])
    with pytest.raises(AuthorizationError, match="not found for this incident"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})


async def test_valid_approval_executes_exactly_once(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    r1 = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                          params={"pid": PID})
    assert r1["status"] == "succeeded" and not r1.get("idempotent_replay")
    r2 = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                          params={"pid": PID})
    assert r2["idempotent_replay"] and r2["execution_id"] == r1["execution_id"]
    assert len(succeeded(repo)) == 1


async def test_partial_approval_only_covers_selected_indices(env):
    repo, ex, iid = env
    a = await approve(repo, iid, status="partial", idx=[1])
    with pytest.raises(AuthorizationError, match="not approved"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    r = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=1, action="escalate",
                         params=PLAN[1]["params"])
    assert r["status"] == "succeeded"


async def test_consumed_approval_cannot_be_replayed_for_new_actions(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session", params={"pid": PID})
    await ex.consume(a["id"])
    with pytest.raises(AuthorizationError, match="consumed"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=1, action="escalate",
                         params=PLAN[1]["params"])
    assert len(succeeded(repo)) == 1


async def test_stale_approval_is_rejected_after_replan(env):
    repo, ex, iid = env
    old = await approve(repo, iid)
    new_plan = [{"action": "terminate_idle_transactions", "params": {"older_than_seconds": "600"}, "rationale": ""}]
    await approve(repo, iid, plan=new_plan)
    with pytest.raises(AuthorizationError):
        await ex.execute(incident_id=iid, approval_id=old["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert repo.actions == []


async def test_tampered_stored_plan_is_rejected(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    repo._approval(a["id"])["requested_actions"][0]["params"]["pid"] = "999"  # modified after approval
    with pytest.raises(AuthorizationError, match="hash"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": "999"})


async def test_policy_auto_approval_cannot_cover_risky_action(env):
    repo, ex, iid = env
    a = await repo.create_approval(iid, PLAN, plan_hash(PLAN), status="auto_approved", approver="policy",
                                   approved_indices=[0, 1])
    with pytest.raises(AuthorizationError, match="auto-approval"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})


async def test_unknown_action_fails_closed(env):
    repo, ex, iid = env
    plan = [{"action": "drop_database", "params": {}, "rationale": ""}]
    a = await approve(repo, iid, plan=plan)
    with pytest.raises(AuthorizationError, match="fail closed"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="drop_database", params={})


async def test_crash_between_effect_and_record_is_not_repeated(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    calls = []

    class ProcessCrash(BaseException):
        pass

    async def crashing_effect(env_id, action, params):
        calls.append(action)
        raise ProcessCrash()  # process dies after the side effect, before the result is recorded

    crashy = RemediationExecutor(repo, Settings(_env_file=None), effect=crashing_effect)
    with pytest.raises(ProcessCrash):
        await crashy.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                             params={"pid": PID})
    # Within the lease the attempt may still be running elsewhere: in progress, NOT re-executed.
    r = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert r["status"] == "in_progress"
    # After the lease expires with no outcome: unknown, needs reconciliation, still NOT re-executed.
    repo.actions[0]["lease_expires_at"] = repo.actions[0]["updated_at"]
    r = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert r["status"] == "unknown" and "reconciliation" in r["error"]
    assert calls == ["kill_db_session"]
    assert [x["status"] for x in repo.actions] == ["unknown"]


async def test_incidents_on_same_scenario_are_isolated(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session", params={"pid": PID})
    emb = HashEmbedder()
    healthy_here = await check_service_health(ToolContext(f"{SC}@t", repo, emb, iid), "inventory-svc")
    healthy_other = await check_service_health(ToolContext(f"{SC}@other", repo, emb, None), "inventory-svc")
    assert healthy_here["healthy"] and not healthy_other["healthy"]


@pytest.mark.parametrize("resp,expected", [
    ({"decision": "approve"}, ("approved", [0, 1, 2])),
    ({"decision": "partial", "approved_indices": [2, 0]}, ("partial", [0, 2])),
    ({"decision": "partial", "approved_indices": [0, 0]}, ("rejected", [])),     # duplicates
    ({"decision": "partial", "approved_indices": [0, 7]}, ("rejected", [])),     # out of range
    ({"decision": "partial", "approved_indices": [True]}, ("rejected", [])),     # not an int
    ({"decision": "partial", "approved_indices": []}, ("rejected", [])),
    ({"decision": "yolo"}, ("rejected", [])),
    (None, ("rejected", [])),
])
def test_decision_normalization_fails_closed(resp, expected):
    assert normalize_decision(resp, 3) == expected


# ---- V2.1: eligibility is enforced at the execution boundary, not only in the planner
async def test_boundary_rejects_action_without_evidence_context(env):
    repo, ex, iid = env
    a = await approve(repo, iid, context=None)
    with pytest.raises(AuthorizationError, match="not eligible"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert repo.actions == []


async def test_boundary_rejects_action_whose_prerequisite_is_not_observed(env):
    repo, ex, iid = env
    plan = [{"action": "scale_service", "params": {"service": "inventory-svc", "replicas": "6"}, "rationale": "more"}]
    a = await approve(repo, iid, plan=plan)  # lock contention confirmed, but no CPU saturation observed
    with pytest.raises(AuthorizationError, match="not eligible"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="scale_service",
                         params={"service": "inventory-svc", "replicas": "6"})
    assert repo.actions == []


async def test_in_flight_execution_is_in_progress_not_unknown(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    import asyncio
    gate = asyncio.Event()

    async def slow(env_id, action, params):
        await gate.wait()
        return {"status": "succeeded"}

    ex.effect = slow
    first = asyncio.create_task(ex.execute(incident_id=iid, approval_id=a["id"], action_index=0,
                                           action="kill_db_session", params={"pid": PID}))
    await asyncio.sleep(0)
    second = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                              params={"pid": PID})
    assert second["status"] == "in_progress"           # the live attempt is not declared abandoned
    gate.set()
    assert (await first)["status"] == "succeeded"
    assert [r["status"] for r in repo.actions] == ["succeeded"]


async def test_abandoned_execution_after_lease_is_unknown_and_not_rerun(env):
    repo, _, iid = env
    ex = RemediationExecutor(repo, Settings(_env_file=None, execution_lease_s=0))
    a = await approve(repo, iid)
    effects = []

    class Crash(BaseException):
        pass

    async def crash(env_id, action, params):
        effects.append(action)
        raise Crash()

    ex.effect = crash
    with pytest.raises(Crash):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    r = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert r["status"] == "unknown" and effects == ["kill_db_session"]


async def test_supersede_between_check_and_reservation_is_refused(env):
    repo, ex, iid = env
    a = await approve(repo, iid)
    real_begin = repo.begin_execution

    async def replan_then_begin(**kw):  # a re-plan lands after the executor's checks
        await repo.create_approval(iid, PLAN + PLAN, plan_hash(PLAN + PLAN), context=CONTEXT)
        return await real_begin(**kw)

    repo.begin_execution = replan_then_begin
    with pytest.raises(AuthorizationError, match="no longer current"):
        await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                         params={"pid": PID})
    assert repo.actions == []
