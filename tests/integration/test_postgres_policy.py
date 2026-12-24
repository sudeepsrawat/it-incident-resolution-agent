"""Runs the execution policy against the real PostgreSQL repository (skipped when unreachable)."""
import asyncio
import os

import pytest

from incident_agent.config import Settings, get_settings
from incident_agent.persistence.repository import PostgresRepository
from incident_agent.remediation import AuthorizationError, RemediationExecutor, plan_hash
from incident_agent.simulation.environment import load_scenario

pytestmark = pytest.mark.integration
SC = "lock_contention-00"
PID = str(load_scenario(SC)["ground_truth"]["fix_actions"][0]["pid"])
PLAN = [{"action": "kill_db_session", "params": {"pid": PID}, "rationale": "blocker"}]
CONTEXT = {"confirmed_causes": [{"category": "lock_contention", "culprit": PID}],
           "evidence": [{"id": "D0.1", "specialist": "database", "ok": True, "tool": "get_lock_waits",
                         "result": {"lock_waits": [{"blocked_pid": 1, "blocking_pid": int(PID)}],
                                    "blocking_pids": [{"pid": int(PID), "blocked_sessions": 3}]}}]}


@pytest.fixture
async def repo():
    try:
        r = await asyncio.wait_for(PostgresRepository.connect(get_settings().database_url), 10)
    except Exception as e:  # noqa: BLE001
        if os.environ.get("REQUIRE_POSTGRES") == "1":  # CI: a skip must not look like a pass
            pytest.fail(f"PostgreSQL required but not reachable: {e}")
        pytest.skip(f"PostgreSQL not reachable: {e}")
    yield r
    await r.close()


async def test_postgres_policy_roundtrip(repo):
    inc = await repo.create_incident(environment_id=f"{SC}@itest", alert={"title": "integration test"})
    iid = inc["id"]
    try:
        ex = RemediationExecutor(repo, Settings(_env_file=None))
        a = await repo.create_approval(iid, PLAN, plan_hash(PLAN), context=CONTEXT)
        with pytest.raises(AuthorizationError):  # still pending
            await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                             params={"pid": PID})
        d1 = await repo.decide_approval(a["id"], status="approved", approved_indices=[0], approver="a", comment=None)
        d2 = await repo.decide_approval(a["id"], status="rejected", approved_indices=[], approver="b", comment=None)
        assert d1 and d2 is None  # atomic: second decision loses
        r1 = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                              params={"pid": PID})
        r2 = await ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                              params={"pid": PID})
        assert r1["status"] == "succeeded" and r2["idempotent_replay"]
        rows = await repo.list_actions(incident_id=iid)
        assert len(rows) == 1 and rows[0]["status"] == "succeeded"
        # unique constraint holds at the DB level too
        _, created = await repo.begin_execution(execution_id=rows[0]["execution_id"], incident_id=iid,
                                                environment_id=f"{SC}@itest", approval_id=a["id"], action_index=0,
                                                action="kill_db_session", params={"pid": PID}, risk="high")
        assert created is False
        # replan supersedes
        await repo.create_approval(iid, PLAN + PLAN, plan_hash(PLAN + PLAN), context=CONTEXT)
        assert (await repo.get_approval(a["id"]))["status"] == "superseded"
    finally:
        async with repo.pool.connection() as conn:
            await conn.execute("DELETE FROM remediation_actions WHERE incident_id=%s", (iid,))
            await conn.execute("DELETE FROM incidents WHERE id=%s", (iid,))


async def test_concurrent_decisions_and_executions_have_one_winner(repo):
    inc = await repo.create_incident(environment_id=f"{SC}@iconc", alert={"title": "integration test"})
    iid = inc["id"]
    try:
        ex = RemediationExecutor(repo, Settings(_env_file=None))
        a = await repo.create_approval(iid, PLAN, plan_hash(PLAN), context=CONTEXT)
        decisions = await asyncio.gather(*[
            repo.decide_approval(a["id"], status="approved", approved_indices=[0], approver=f"user{i}", comment=None)
            for i in range(8)])
        winners = [d for d in decisions if d]
        assert len(winners) == 1  # one approver recorded; the others see "already decided"
        assert (await repo.get_approval(a["id"]))["approver"] == winners[0]["approver"]
        runs = await asyncio.gather(*[
            ex.execute(incident_id=iid, approval_id=a["id"], action_index=0, action="kill_db_session",
                       params={"pid": PID}) for _ in range(6)], return_exceptions=True)
        assert not [r for r in runs if isinstance(r, BaseException)]
        rows = await repo.list_actions(incident_id=iid)
        assert len(rows) == 1 and rows[0]["status"] == "succeeded"  # one effect, the rest replays
        assert sum(not r.get("idempotent_replay") for r in runs) == 1
        # losers saw either the live attempt (in_progress) or its recorded result - never 'unknown'
        assert {r["status"] for r in runs} <= {"succeeded", "in_progress"}
    finally:
        async with repo.pool.connection() as conn:
            await conn.execute("DELETE FROM remediation_actions WHERE incident_id=%s", (iid,))
            await conn.execute("DELETE FROM incidents WHERE id=%s", (iid,))


async def test_reservation_refuses_a_superseded_approval(repo):
    inc = await repo.create_incident(environment_id=f"{SC}@isup", alert={"title": "integration test"})
    iid = inc["id"]
    try:
        a = await repo.create_approval(iid, PLAN, plan_hash(PLAN), context=CONTEXT)
        await repo.decide_approval(a["id"], status="approved", approved_indices=[0], approver="a", comment=None)
        await repo.create_approval(iid, PLAN + PLAN, plan_hash(PLAN + PLAN), context=CONTEXT)  # re-plan
        row, created = await repo.begin_execution(execution_id=f"{iid}:x:0", incident_id=iid,
                                                  environment_id=f"{SC}@isup", approval_id=a["id"], action_index=0,
                                                  action="kill_db_session", params={"pid": PID}, risk="high")
        assert row is None and created is False
        assert await repo.list_actions(incident_id=iid) == []
        stored = await repo.get_approval(a["id"])
        assert stored["status"] == "superseded" and stored["context"]["confirmed_causes"]
    finally:
        async with repo.pool.connection() as conn:
            await conn.execute("DELETE FROM remediation_actions WHERE incident_id=%s", (iid,))
            await conn.execute("DELETE FROM incidents WHERE id=%s", (iid,))
