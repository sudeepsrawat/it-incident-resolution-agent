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


def test_scoring_against_ground_truth():
    sc = load_scenario("lock_contention-00")
    pid = sc["ground_truth"]["fix_actions"][0]["pid"]
    state = {
        "diagnosis": {"root_cause_category": "lock_contention", "culprit_service": f"psql session pid {pid}",
                      "confidence": 0.9},
        "tool_calls": [{"tool": "get_lock_waits", "ok": True}, {"tool": "get_active_queries", "ok": True},
                       {"tool": "check_certificates", "ok": True}, {"tool": "search_logs", "ok": False}],
        "remediation_plan": [{"action": "kill_db_session", "params": {"pid": str(pid)}}],
        "verification": {"healthy": True}, "report_md": "# r", "llm_usage": [],
    }
    r = score_incident(sc, state, 12.0)
    assert r["root_cause_correct"] and r["culprit_correct"] and r["remediation_correct"] and r["task_completed"]
    assert r["tool_recall"] == 0.5            # search_logs failed, search_runbooks not called
    assert r["tool_precision"] == 2 / 3        # check_certificates irrelevant to lock contention
    s = summarize([r, {"scenario_id": "x", "category": "disk_full", "error": "boom"}], lambda r: 0.0)
    assert s["crashed"] == 1 and s["root_cause_accuracy"] == 1.0
