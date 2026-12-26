"""Evidence-driven remediation eligibility policy.

An action is eligible only if
1. it addresses one of the *confirmed* causes (confirmed by the evidence gate from structured
   signals, see ``incident_agent.signals``), and
2. its operational prerequisite is observed in this incident's tool results, for the exact target
   in its parameters (e.g. scaling needs measured CPU saturation *and* a load increase on that
   service; killing a session needs that pid to be a blocker in ``get_lock_waits``).

The plan is then minimised: at most one disruptive (medium/high risk) action per confirmed cause,
in the order the planner proposed; further steps wait for the post-remediation health check (a
partial recovery triggers a bounded re-investigation with a fresh approval). Actions that already
ran successfully in this incident are not repeated. Nothing eligible -> escalate.

The rules come from the runbooks' remediation sections; they never read scenario labels. The same
check runs again at the execution boundary (``RemediationExecutor``) against the evidence stored
with the approval.
"""
from __future__ import annotations

from dataclasses import dataclass

from incident_agent.signals import Signal, has
from incident_agent.simulation.taxonomy import RISK_ORDER, action_risk

DISRUPTIVE = RISK_ORDER["medium"]

# Which confirmed causes each action can address (runbook remediation sections).
ACTION_CAUSES: dict[str, set[str]] = {
    "scale_service": {"traffic_spike_cpu_saturation"},
    "kill_db_session": {"lock_contention"},
    "terminate_idle_transactions": {"lock_contention", "db_connection_pool_exhaustion"},
    "create_index": {"slow_query_missing_index"},
    "rollback_deployment": {"bad_deployment", "db_connection_pool_exhaustion", "memory_leak"},
    "restart_service": {"memory_leak", "db_connection_pool_exhaustion"},
    "cleanup_disk": {"disk_full"},
    "renew_certificate": {"certificate_expired"},
    "enable_circuit_breaker": {"upstream_dependency_failure"},
    "route_reads_to_primary": {"replication_lag"},
}


@dataclass
class Verdict:
    ok: bool
    reason: str
    signals: list[Signal]
    cause: str | None = None


def _prerequisite(action: str, p: dict, causes: set[str], sig: list[Signal]) -> tuple[list[Signal], str]:
    """(supporting signals, explanation when missing)."""
    svc = str(p.get("service", ""))
    if action == "scale_service":
        cpu, load = has(sig, "cpu_saturation", svc), has(sig, "load_increase", svc)
        if not (cpu and load):
            return [], f"needs observed CPU saturation and a load increase on {svc}"
        current = [s for s in has(sig, "replicas", svc) if s.value is not None]
        if not current:
            return [], f"the current replica count of {svc} was not observed"
        try:
            target = int(p.get("replicas"))
        except (TypeError, ValueError):
            return [], "replicas must be an integer"
        now = int(max(s.value for s in current))
        if target <= now:
            return [], f"scaling {svc} to {target} replicas does not add capacity (currently {now})"
        return cpu + load + current, ""
    if action == "kill_db_session":
        return has(sig, "blocker", str(p.get("pid", ""))), f"pid {p.get('pid')} is not an observed lock blocker"
    if action == "terminate_idle_transactions":
        return has(sig, "idle_in_transaction") or has(sig, "blocker"), "no observed idle-in-transaction sessions"
    if action == "create_index":
        return has(sig, "seq_scan", str(p.get("table", ""))), f"no observed sequential scan on {p.get('table')}"
    if action == "rollback_deployment":
        return has(sig, "recent_deploy", svc), f"no observed recent deployment of {svc}"
    if action == "restart_service":
        found = has(sig, "memory_pressure", svc)
        if not found and "db_connection_pool_exhaustion" in causes:
            found = has(sig, "pool_saturated") or has(sig, "idle_in_transaction")
        return found, f"no observed memory pressure (or pool saturation) for {svc}"
    if action == "cleanup_disk":
        return has(sig, "disk_full", svc), f"no observed full disk on {svc}"
    if action == "renew_certificate":
        return has(sig, "cert_expired", str(p.get("domain", ""))), f"certificate {p.get('domain')} is not expired"
    if action == "enable_circuit_breaker":
        dep = str(p.get("dependency", ""))
        return has(sig, "dependency_degraded", dep), f"dependency {dep!r} is not observed as degraded"
    if action == "route_reads_to_primary":
        return has(sig, "replication_lag"), "no observed replication lag"
    return [], f"no eligibility rule for {action}"


def eligibility(action: str, params: dict, causes: set[str], signals: list[Signal]) -> Verdict:
    if action == "escalate":
        return Verdict(True, "escalation is always allowed", [])
    addressed = ACTION_CAUSES.get(action, set()) & causes
    if not addressed:
        return Verdict(False, f"{action} does not address a confirmed cause ({', '.join(sorted(causes)) or 'none'})",
                       [])
    found, why = _prerequisite(action, params or {}, causes, signals)
    if not found:
        return Verdict(False, why, [])
    return Verdict(True, "; ".join(s.detail for s in found), found, cause=sorted(addressed)[0])


def _same(a: dict, b: dict) -> bool:
    return a["action"] == b["action"] and {k: str(v) for k, v in (a.get("params") or {}).items()} == \
        {k: str(v) for k, v in (b.get("params") or {}).items()}


def apply_policy(proposed: list[dict], confirmed_causes: list[dict], signals: list[Signal],
                 already_applied: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """Return (kept actions with a policy ``justification``, rejected actions with a ``reason``)."""
    causes = {c["category"] for c in confirmed_causes}
    kept, rejected, disruptive_for = [], [], set()
    for a in proposed:
        if a["action"] == "escalate":
            if not any(k["action"] == "escalate" for k in kept):
                kept.append({**a, "justification": {"rule": "escalation is always allowed"}})
            continue
        if any(_same(a, x) for x in already_applied or []):
            rejected.append({**a, "reason": "already executed successfully in this incident"})
            continue
        v = eligibility(a["action"], a.get("params") or {}, causes, signals)
        if not v.ok:
            rejected.append({**a, "reason": v.reason})
            continue
        if RISK_ORDER[action_risk(a["action"])] >= DISRUPTIVE:
            open_causes = sorted((ACTION_CAUSES[a["action"]] & causes) - disruptive_for)
            if not open_causes:
                rejected.append({**a, "reason": "a disruptive action for this cause is already planned; "
                                                "further steps wait for the health check"})
                continue
            disruptive_for.add(open_causes[0])
            cause = open_causes[0]
        else:
            cause = v.cause
        kept.append({**a, "justification": {"cause": cause, "evidence_ids": sorted({s.evidence_id for s in v.signals}),
                                            "observed": v.reason}})
    return kept, rejected
