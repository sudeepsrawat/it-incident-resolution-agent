"""Evidence-driven remediation eligibility (planner + execution boundary).

Evidence comes from the real investigation tools run against dev/v2 scenarios (never the v3 test set).
"""
import pytest

from incident_agent.persistence.repository import MemoryRepository
from incident_agent.policy import apply_policy, eligibility
from incident_agent.rag import HashEmbedder
from incident_agent.signals import signals_from
from incident_agent.simulation.environment import load_scenario
from incident_agent.tools.catalog import TOOLS_BY_NAME, ToolContext
from tests.test_graph import make_service, new_incident

DB_TOOLS = {"get_db_metrics", "get_active_queries", "get_slow_queries", "get_lock_waits"}


async def observe(scenario_id: str, calls: list[tuple[str, dict]]) -> list[dict]:
    ctx = ToolContext(f"{scenario_id}@p", MemoryRepository(), HashEmbedder())
    out = []
    for n, (tool, args) in enumerate(calls, 1):
        spec = "database" if tool in DB_TOOLS else "logs"
        out.append({"id": f"{spec[0].upper()}0.{n}", "specialist": spec, "ok": True, "tool": tool,
                    "result": await TOOLS_BY_NAME[tool].fn(ctx, **args)})
    return out


def svc_of(sid):
    return load_scenario(sid)["alert"]["service"]


def cause(cat):
    return [{"category": cat, "culprit": "x"}]


async def test_traffic_spike_with_observed_saturation_permits_scaling():
    sid = "traffic_spike_cpu_saturation-00"
    sig = signals_from(await observe(sid, [("get_host_metrics", {"service": svc_of(sid)})]))
    v = eligibility("scale_service", {"service": svc_of(sid), "replicas": "6"}, {"traffic_spike_cpu_saturation"}, sig)
    assert v.ok and "cpu_pct.last" in v.reason and "rps" in v.reason


@pytest.mark.parametrize("sid,cat,tools", [
    ("lock_contention-00", "lock_contention", [("get_lock_waits", {}), ("get_host_metrics", {"service": "inventory-svc"})]),
    ("slow_query_missing_index-00", "slow_query_missing_index", [("get_slow_queries", {}), ("get_db_metrics", {})]),
])
async def test_db_faults_alone_cannot_justify_scaling(sid, cat, tools):
    tools = tools + [("get_host_metrics", {"service": svc_of(sid)})]
    sig = signals_from(await observe(sid, tools))
    v = eligibility("scale_service", {"service": svc_of(sid), "replicas": "3"}, {cat}, sig)
    assert not v.ok and "does not address a confirmed cause" in v.reason
    # even if the diagnosis wrongly claimed a traffic spike, the telemetry does not show saturation
    v = eligibility("scale_service", {"service": svc_of(sid), "replicas": "3"}, {"traffic_spike_cpu_saturation"}, sig)
    assert not v.ok and "CPU saturation" in v.reason


async def test_targets_must_match_observed_prerequisites():
    sid = "lock_contention-00"
    pid = str(load_scenario(sid)["ground_truth"]["fix_actions"][0]["pid"])
    sig = signals_from(await observe(sid, [("get_lock_waits", {}), ("get_active_queries", {})]))
    assert eligibility("kill_db_session", {"pid": pid}, {"lock_contention"}, sig).ok
    assert not eligibility("kill_db_session", {"pid": "4242"}, {"lock_contention"}, sig).ok   # injected pid
    sig2 = signals_from(await observe("certificate_expired-00", [("check_certificates", {})]))
    assert eligibility("renew_certificate", {"domain": "payments.shop.example"}, {"certificate_expired"}, sig2).ok
    assert not eligibility("renew_certificate", {"domain": "api.shop.example"}, {"certificate_expired"}, sig2).ok


async def test_unknown_cause_cannot_trigger_disruptive_actions():
    sid = "unknown_contradictory-00"
    sig = signals_from(await observe(sid, [("get_recent_deployments", {}), ("get_db_metrics", {}),
                                           ("get_host_metrics", {"service": svc_of(sid)})]))
    plan = [{"action": "rollback_deployment", "params": {"service": svc_of(sid)}},
            {"action": "route_reads_to_primary", "params": {"service": svc_of(sid)}},
            {"action": "terminate_idle_transactions", "params": {"older_than_seconds": "300"}},
            {"action": "escalate", "params": {"team": "sre", "reason": "unclear"}}]
    kept, rejected = apply_policy(plan, [], sig)
    assert [a["action"] for a in kept] == ["escalate"] and len(rejected) == 3
    # the old deployment (6h before the alert) does not even count as recent
    assert not eligibility("rollback_deployment", {"service": svc_of(sid)}, {"bad_deployment"}, sig).ok


async def test_only_one_disruptive_step_per_cause_then_reassess():
    sid = "memory_leak-00"
    sig = signals_from(await observe(sid, [("get_host_metrics", {"service": svc_of(sid)}),
                                           ("get_recent_deployments", {})]))
    plan = [{"action": "rollback_deployment", "params": {"service": svc_of(sid)}},
            {"action": "restart_service", "params": {"service": svc_of(sid)}},
            {"action": "scale_service", "params": {"service": svc_of(sid), "replicas": "1"}}]
    kept, rejected = apply_policy(plan, cause("memory_leak"), sig)
    assert [a["action"] for a in kept] == ["rollback_deployment"]
    reasons = {r["action"]: r["reason"] for r in rejected}
    assert "health check" in reasons["restart_service"] and "confirmed cause" in reasons["scale_service"]
    assert kept[0]["justification"]["evidence_ids"]


async def test_independently_supported_combined_causes_are_both_allowed():
    """Missing index plus a genuine traffic spike on the same service: both fixes are justified."""
    idx = await observe("slow_query_missing_index-00", [("get_slow_queries", {})])
    host = {"id": "L0.9", "specialist": "logs", "ok": True, "tool": "get_host_metrics",
            "result": {"service": "orders-api", "restarts_last_hour": 0, "replicas": 3,
                       "cpu_pct": {"first": 35.2, "last": 99.1, "max": 99.6},
                       "rps": {"first": 410.0, "last": 2580.0, "max": 2620.0}}}
    sig = signals_from(idx + [host])
    table = load_scenario("slow_query_missing_index-00")["ground_truth"]["fix_actions"][0]["table"]
    plan = [{"action": "create_index", "params": {"table": table, "columns": "x"}},
            {"action": "scale_service", "params": {"service": "orders-api", "replicas": "6"}}]
    kept, rejected = apply_policy(plan, cause("slow_query_missing_index") + cause("traffic_spike_cpu_saturation"), sig)
    assert [a["action"] for a in kept] == ["create_index", "scale_service"] and not rejected


async def test_already_executed_action_is_not_repeated():
    sid = "disk_full-00"
    sig = signals_from(await observe(sid, [("get_host_metrics", {"service": svc_of(sid)})]))
    a = {"action": "cleanup_disk", "params": {"service": svc_of(sid)}}
    kept, rejected = apply_policy([a], cause("disk_full"), sig, already_applied=[a])
    assert kept == [] and "already executed" in rejected[0]["reason"]


async def test_planner_drops_extra_scale_step_end_to_end():
    """The planner proposes the right fix plus an unnecessary scale (the v2 failure mode)."""
    sid = "lock_contention-00"
    pid = str(load_scenario(sid)["ground_truth"]["fix_actions"][0]["pid"])
    plan = [{"action": "kill_db_session", "params": {"pid": pid}, "rationale": "blocker"},
            {"action": "scale_service", "params": {"service": "inventory-svc", "replicas": "3"}, "rationale": "load"}]
    svc, _ = await make_service(sid, plan_override=plan)
    iid = await new_incident(svc, sid)
    out = await svc.start(iid)
    assert [a["action"] for a in out["approval_request"]["plan"]] == ["kill_db_session"]
    vals = (await svc.snapshot(iid))["values"]
    assert [r["action"] for r in vals["policy_rejections"]] == ["scale_service"]
    out = await svc.decide(iid, "approve", approver="alice")
    assert out["status"] == "resolved"
    assert [a["action"] for a in svc.repo.actions] == ["kill_db_session"]
