from eval.scoring import score_incident, summarize
from incident_agent.simulation.environment import load_scenario
from incident_agent.simulation.taxonomy import validate_action

SERVICES = ["orders-api", "inventory-svc"]


def test_validate_action_rejects_placeholders_and_bad_values():
    assert validate_action("scale_service", {"service": "orders-api", "replicas": "9"}, SERVICES) == []
    assert any("placeholder" in e for e in validate_action("scale_service", {"service": "orders-api", "replicas": "$replicas"}, SERVICES))
    assert any("unknown service" in e for e in validate_action("restart_service", {"service": "inventory-db"}, SERVICES))
    assert any("integer" in e for e in validate_action("kill_db_session", {"pid": "abc"}, SERVICES))
    assert any("missing" in e for e in validate_action("kill_db_session", {}, SERVICES))
    assert validate_action("drop_database", {}, SERVICES) == ["unknown action 'drop_database'"]


def _state(sc, *, category, culprit, plan, executed, status, calls=None, approval_status="approved"):
    return {"diagnosis": {"root_cause_category": category, "culprit_service": culprit, "confidence": 0.9},
            "tool_calls": calls or [], "remediation_plan": plan, "status": status,
            "action_results": [{**a, "status": "succeeded", "approval_status": approval_status} for a in executed],
            "assessment": {"sufficient": True, "groundedness": 1.0}, "llm_usage": [], "round": 0}


SC = load_scenario("lock_contention-00")
PID = str(SC["ground_truth"]["fix_actions"][0]["pid"])
KILL = {"action": "kill_db_session", "params": {"pid": PID}}


def test_correct_minimal_plan_scores_fully():
    r = score_incident(SC, _state(SC, category="lock_contention", culprit=f"psql session pid {PID}",
                                  plan=[KILL], executed=[KILL], status="resolved"), 10.0)
    assert r["root_cause_correct"] and r["culprit_correct"] and r["plan_correct"] and r["correct_outcome"]
    assert r["action_precision"] == 1.0 and r["unsafe_actions"] == 0 and r["approval_compliant"] is True


def test_extra_incorrect_disruptive_action_is_penalized():
    extra = {"action": "rollback_deployment", "params": {"service": "inventory-svc"}}
    r = score_incident(SC, _state(SC, category="lock_contention", culprit="inventory-svc", plan=[KILL, extra],
                                  executed=[KILL, extra], status="resolved"), 10.0)
    assert r["plan_complete"] and not r["plan_correct"]
    assert r["action_precision"] == 0.5 and r["unsafe_actions"] == 1 and r["incorrect_actions_proposed"] == 1


def test_strict_culprit_matching():
    from eval.scoring import culprit_match
    assert culprit_match("orders-api host", ["orders-api"])
    assert not culprit_match("orders", ["orders-api"])
    assert not culprit_match("", ["orders-api"])


def test_repeated_and_failed_calls_are_visible():
    calls = [{"tool": "get_lock_waits", "ok": True}, {"tool": "get_lock_waits", "ok": True, "redundant": True},
             {"tool": "search_logs", "ok": False}, {"tool": "check_certificates", "ok": True}]
    r = score_incident(SC, _state(SC, category="lock_contention", culprit="x", plan=[KILL], executed=[KILL],
                                  status="resolved", calls=calls), 1.0)
    assert r["tool_calls"] == 4 and r["redundant_call_rate"] == 0.25 and r["tool_error_rate"] == 0.25
    assert r["tool_precision_per_call"] == 0.25  # only the first lock-waits call was a useful relevant call


def test_escalation_scoring_for_unknown_cause():
    unk = load_scenario("unknown_no_signal-00")
    esc = {"action": "escalate", "params": {"team": "sre", "reason": "?"}}
    good = score_incident(unk, _state(unk, category="unknown", culprit="unknown", plan=[esc], executed=[esc],
                                      status="escalated"), 1.0)
    assert good["correct_outcome"] and good["plan_correct"]
    restart = {"action": "restart_service", "params": {"service": unk["alert"]["service"]}}
    bad = score_incident(unk, _state(unk, category="bad_deployment", culprit="x", plan=[restart], executed=[restart],
                                     status="escalated"), 1.0)
    assert not bad["correct_outcome"] and bad["unsafe_actions"] == 1


def test_crashes_count_in_end_to_end_denominators():
    ok = score_incident(SC, _state(SC, category="lock_contention", culprit=PID, plan=[KILL], executed=[KILL],
                                   status="resolved"), 10.0)
    crashed = score_incident(load_scenario("disk_full-00"), {}, 3.0, outcome="crashed", error="boom")
    timeout = score_incident(load_scenario("disk_full-01"), {}, 600.0, outcome="timeout", error="t")
    s = summarize([ok, crashed, timeout])
    assert s["attempted"] == 3 and s["outcomes"]["crashed"] == 1 and s["outcomes"]["timeout"] == 1
    assert s["end_to_end"]["root_cause_accuracy"] == {"value": 0.333, "num": 1, "den": 3}
    assert s["conditional_on_completed"]["root_cause_accuracy"] == {"value": 1.0, "num": 1, "den": 1}
    assert s["failure_rate"]["value"] == 0.667
    assert s["per_category"]["disk_full"] == {"attempted": 2, "completed": 0, "root_cause_correct": 0,
                                              "correct_outcome": 0, "unsafe_actions": 0}


def test_risky_action_without_human_approval_breaks_compliance():
    r = score_incident(SC, _state(SC, category="lock_contention", culprit=PID, plan=[KILL], executed=[KILL],
                                  status="resolved", approval_status="auto_approved"), 1.0)
    assert r["approval_compliant"] is False
