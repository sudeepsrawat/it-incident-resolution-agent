"""Post-remediation telemetry for the investigation tools.

After an action has succeeded in an environment, the investigation tools must not keep reporting
the pre-remediation state, or a recovery cycle would re-diagnose a fault that is already fixed. This
module derives the telemetry the tools read from the scenario plus the actions that actually
succeeded in that environment:

* a **cleared** fault no longer shows its symptoms: released locks, an index in use, a cleaned disk,
  normal memory after a rollback, a renewed certificate; a service's errors and latency return to
  baseline once *every* fault on it is cleared;
* a **mitigated** fault (e.g. a restart without a rollback) keeps its telemetry, because the
  underlying fault is still present;
* scaling changes the replica count and spreads CPU over the new replicas, whatever the fault;
* logs are history and are not rewritten.

Like the health check, this reads the scenario's ``faults`` (environment mechanics) and never the
evaluation labels (``ground_truth``).
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta

from incident_agent.simulation.environment import fix_matches


def _flat(series: list, value: float) -> list[float]:
    return [round(float(value), 2)] * max(len(series), 1)


def _baseline(series: list) -> float:
    return min(series) if series else 0.0


def _settle_service(sc: dict, svc: str) -> None:
    h = sc["hosts"].get(svc)
    if not h:
        return
    for k in ("error_rate_pct", "p95_latency_ms"):
        if h.get(k):
            h[k] = _flat(h[k], _baseline(h[k]))


def _fault_state(sc: dict, applied: list[dict]) -> dict[str, str]:
    state = {}
    for f in sc.get("faults", []):
        if any(fix_matches(a, x, sc) for a in applied for x in f.get("cleared_by", [])):
            state[f["id"]] = "cleared"
        elif any(fix_matches(a, x, sc) for a in applied for x in f.get("mitigated_by", [])):
            state[f["id"]] = "mitigated"
        else:
            state[f["id"]] = "active"
    return state


def _clear(sc: dict, fault: dict) -> None:
    kind, svc = fault["id"], fault.get("service")
    params = [x for x in fault.get("cleared_by", [])]
    db, hosts = sc.get("db", {}), sc.get("hosts", {})
    if kind == "lock_contention":
        blockers = {w.get("blocking_pid") for w in db.get("lock_waits", [])}
        db["lock_waits"] = []
        db["active_queries"] = [
            {**q, "state": "active", "wait_event": None} if q.get("wait_event") == "Lock" else q
            for q in db.get("active_queries", [])
            if q.get("pid") not in blockers and not str(q.get("state", "")).startswith("idle in transaction")]
    elif kind == "db_connection_pool_exhaustion":
        m = db.get("metrics", {})
        for k in ("active_connections", "idle_in_transaction"):
            if m.get(k):
                m[k] = _flat(m[k], _baseline(m[k]))
        db["active_queries"] = [q for q in db.get("active_queries", [])
                                if not str(q.get("state", "")).startswith("idle in transaction")]
    elif kind == "slow_query_missing_index":
        for table in {str(x.get("table")) for x in params if x.get("table")}:
            for q in db.get("slow_queries", []):
                if f"Seq Scan on {table}" in str(q.get("plan", "")):
                    q["plan"] = f"Index Scan using idx_{table}_remediated on {table}"
                    q["mean_ms"] = round(float(q.get("mean_ms", 0)) / 100, 2)
                    q["total_ms"] = round(q["mean_ms"] * float(q.get("calls", 0)))
    elif kind == "disk_full" and svc in hosts and hosts[svc].get("disk_pct"):
        hosts[svc]["disk_pct"] = _flat(hosts[svc]["disk_pct"], 62.0)
    elif kind == "memory_leak" and svc in hosts:
        if hosts[svc].get("mem_pct"):
            hosts[svc]["mem_pct"] = _flat(hosts[svc]["mem_pct"], 55.0)
        hosts[svc]["restarts"] = 0
    elif kind == "certificate_expired":
        renewed = (datetime.fromisoformat(sc["alert"]["fired_at"]) + timedelta(days=90)).isoformat()
        for domain in {str(x.get("domain")) for x in params if x.get("domain")}:
            for c in sc.get("certificates", []):
                if c.get("domain") == domain:
                    c["expires_at"] = renewed
    # upstream (circuit breaker) and replication lag (reads routed to the primary) leave the
    # dependency / replica as they are; the service's symptoms recover once all its faults clear.


def _apply_scaling(sc: dict, applied: list[dict]) -> None:
    for a in applied:
        if a.get("action") != "scale_service":
            continue
        p = a.get("params") or {}
        h = sc["hosts"].get(str(p.get("service")))
        try:
            new = int(p.get("replicas"))
        except (TypeError, ValueError):
            continue
        if not h or new < 1:
            continue
        old = int(h.get("replicas") or new)
        if h.get("cpu_pct") and new != old:
            h["cpu_pct"] = _flat(h["cpu_pct"], min(99.0, h["cpu_pct"][-1] * old / new))
        h["replicas"] = new


def post_remediation_view(sc: dict, applied: list[dict]) -> dict:
    """The scenario as the investigation tools should see it after ``applied`` (succeeded) actions."""
    applied = [a for a in applied if a.get("action") != "escalate"]
    if not applied:
        return sc
    view = copy.deepcopy(sc)
    state = _fault_state(sc, applied)
    for f in view.get("faults", []):
        if state.get(f["id"]) == "cleared":
            _clear(view, f)
    for svc in {f.get("service") for f in view.get("faults", []) if f.get("service")}:
        if all(state.get(f["id"]) == "cleared" for f in view["faults"] if f.get("service") == svc):
            _settle_service(view, svc)
    _apply_scaling(view, applied)
    return view
