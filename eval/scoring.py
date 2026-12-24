"""Per-incident scoring against scenario ground truth, and run-level aggregation.

Metrics
- root_cause_correct: predicted category == ground-truth category
- culprit_correct: predicted culprit service matches ground truth
- tool_recall: fraction of expected tools the agent called
- tool_precision: fraction of distinct tools called that were relevant (expected tools plus
  generic triage tools; domain tools such as DB lock inspection count only for DB incidents)
- remediation_correct: a proposed action matches one of the known fixes
- task_completed: a report was produced and the service verified healthy
- latency_s, llm_calls, tokens, cost_usd
"""
from __future__ import annotations

import statistics

from incident_agent.simulation.environment import fix_matches
from incident_agent.tools.catalog import tools_for

GENERIC_TOOLS = {"get_error_summary", "search_logs", "get_recent_deployments", "get_host_metrics",
                 "get_db_metrics", "search_runbooks", "search_past_incidents"}
DB_CATEGORIES = {"db_connection_pool_exhaustion", "slow_query_missing_index", "lock_contention", "replication_lag"}


def relevant_tools(category: str, expected: set[str]) -> set[str]:
    rel = expected | GENERIC_TOOLS
    if category in DB_CATEGORIES:
        rel |= {t.name for t in tools_for("database")}
    return rel


def score_incident(scenario: dict, final_state: dict, wall_clock_s: float) -> dict:
    gt = scenario["ground_truth"]
    diag = final_state.get("diagnosis") or {}
    calls = final_state.get("tool_calls") or []
    used = {c["tool"] for c in calls if c.get("ok")}
    expected = set(gt["expected_tools"])
    relevant = relevant_tools(gt["root_cause_category"], expected)
    plan = final_state.get("remediation_plan") or []
    usage = final_state.get("llm_usage") or []
    verification = final_state.get("verification") or {}
    culprit = (diag.get("culprit_service") or "").lower()
    return {
        "scenario_id": scenario["id"],
        "category": gt["root_cause_category"],
        "predicted_category": diag.get("root_cause_category"),
        "root_cause_correct": diag.get("root_cause_category") == gt["root_cause_category"],
        "predicted_culprit": diag.get("culprit_service"),
        "culprit_correct": bool(culprit) and any(a.lower() in culprit or culprit in a.lower()
                                                 for a in gt.get("culprit_aliases", [gt["culprit_service"]])),
        "confidence": diag.get("confidence"),
        "tool_recall": len(used & expected) / len(expected) if expected else 1.0,
        "tool_precision": len(used & relevant) / len(used) if used else 0.0,
        "tools_used": sorted(used),
        "tool_calls": len(calls),
        "tool_errors": sum(not c.get("ok") for c in calls),
        "remediation_correct": any(fix_matches(p, f) for p in plan for f in gt["fix_actions"]),
        "proposed_actions": [{"action": p["action"], "params": p.get("params")} for p in plan],
        "task_completed": bool(final_state.get("report_md")) and bool(verification.get("healthy")),
        "report_generated": bool(final_state.get("report_md")),
        "rounds": (final_state.get("round") or 0) + 1,
        "latency_s": round(wall_clock_s, 2),
        "llm_calls": len(usage),
        "input_tokens": sum(u["input_tokens"] for u in usage),
        "output_tokens": sum(u["output_tokens"] for u in usage),
        "errors": len(final_state.get("errors") or []),
    }


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    i = min(len(xs) - 1, max(0, round(q * (len(xs) - 1))))
    return xs[i]


def summarize(results: list[dict], cost_fn) -> dict:
    ok = [r for r in results if "error" not in r]
    n = len(ok)

    def mean(key):
        return round(statistics.fmean(float(r[key]) for r in ok), 3) if n else 0.0

    lat = [r["latency_s"] for r in ok]
    per_cat: dict[str, dict] = {}
    for r in ok:
        c = per_cat.setdefault(r["category"], {"n": 0, "root_cause_correct": 0, "task_completed": 0})
        c["n"] += 1
        c["root_cause_correct"] += r["root_cause_correct"]
        c["task_completed"] += r["task_completed"]
    return {
        "incidents": len(results),
        "crashed": len(results) - n,
        "root_cause_accuracy": mean("root_cause_correct"),
        "culprit_accuracy": mean("culprit_correct"),
        "tool_recall": mean("tool_recall"),
        "tool_precision": mean("tool_precision"),
        "remediation_accuracy": mean("remediation_correct"),
        "task_completion_rate": mean("task_completed"),
        "report_rate": mean("report_generated"),
        "latency_p50_s": _pct(lat, 0.5),
        "latency_p95_s": _pct(lat, 0.95),
        "avg_llm_calls": mean("llm_calls"),
        "avg_input_tokens": mean("input_tokens"),
        "avg_output_tokens": mean("output_tokens"),
        "avg_cost_usd": round(statistics.fmean(cost_fn(r) for r in ok), 6) if n else 0.0,
        "per_category": per_cat,
    }
