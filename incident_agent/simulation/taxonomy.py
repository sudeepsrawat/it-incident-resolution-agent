"""Shared vocabularies: root-cause categories and the remediation action catalog.

The action catalog is the single source of truth for risk levels. The LLM may
*propose* actions, but risk (and therefore whether a human must approve) is
always looked up here, never taken from model output.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum


class RootCause(StrEnum):
    DB_CONNECTION_POOL_EXHAUSTION = "db_connection_pool_exhaustion"
    SLOW_QUERY_MISSING_INDEX = "slow_query_missing_index"
    LOCK_CONTENTION = "lock_contention"
    BAD_DEPLOYMENT = "bad_deployment"
    DISK_FULL = "disk_full"
    MEMORY_LEAK = "memory_leak"
    CERTIFICATE_EXPIRED = "certificate_expired"
    UPSTREAM_DEPENDENCY_FAILURE = "upstream_dependency_failure"
    REPLICATION_LAG = "replication_lag"
    TRAFFIC_SPIKE_CPU_SATURATION = "traffic_spike_cpu_saturation"
    UNKNOWN = "unknown"


ROOT_CAUSE_DESCRIPTIONS: dict[RootCause, str] = {
    RootCause.DB_CONNECTION_POOL_EXHAUSTION: "Application cannot get DB connections; pool/max_connections exhausted (often idle-in-transaction sessions or a connection leak).",
    RootCause.SLOW_QUERY_MISSING_INDEX: "A query does sequential scans because an index is missing, causing high DB CPU and latency.",
    RootCause.LOCK_CONTENTION: "A long-running transaction holds locks that block other queries.",
    RootCause.BAD_DEPLOYMENT: "A recent deployment introduced a code/config defect causing errors.",
    RootCause.DISK_FULL: "A host or volume ran out of disk space.",
    RootCause.MEMORY_LEAK: "Process memory grows steadily until OOM kills/restarts.",
    RootCause.CERTIFICATE_EXPIRED: "A TLS certificate expired, causing handshake failures.",
    RootCause.UPSTREAM_DEPENDENCY_FAILURE: "An external/third-party dependency is failing or timing out; our infra is healthy.",
    RootCause.REPLICATION_LAG: "Read replica lags behind primary, causing stale reads.",
    RootCause.TRAFFIC_SPIKE_CPU_SATURATION: "Traffic spike saturates CPU on a service; needs scale-out.",
    RootCause.UNKNOWN: "Root cause could not be determined.",
}

RISK_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass(frozen=True)
class ActionSpec:
    name: str
    description: str
    risk: str  # low | medium | high
    params: dict[str, str] = field(default_factory=dict)  # name -> description


ACTION_CATALOG: dict[str, ActionSpec] = {
    a.name: a
    for a in [
        ActionSpec("restart_service", "Rolling restart of all instances of a service.", "medium",
                   {"service": "service name"}),
        ActionSpec("rollback_deployment", "Roll a service back to its previous version.", "high",
                   {"service": "service name"}),
        ActionSpec("scale_service", "Change replica count of a service.", "medium",
                   {"service": "service name", "replicas": "target replica count (int)"}),
        ActionSpec("kill_db_session", "Terminate a database backend by pid (pg_terminate_backend).", "high",
                   {"pid": "postgres backend pid (int)"}),
        ActionSpec("terminate_idle_transactions", "Terminate sessions idle in transaction longer than N seconds.", "medium",
                   {"older_than_seconds": "threshold in seconds (int)"}),
        ActionSpec("create_index", "CREATE INDEX CONCURRENTLY on a table.", "high",
                   {"table": "table name", "columns": "comma separated column list"}),
        ActionSpec("cleanup_disk", "Rotate/compress logs and delete temp files on a service host.", "low",
                   {"service": "service name"}),
        ActionSpec("renew_certificate", "Renew and redeploy a TLS certificate.", "medium",
                   {"domain": "certificate domain"}),
        ActionSpec("enable_circuit_breaker", "Enable circuit breaker / fallback for a dependency.", "low",
                   {"service": "calling service", "dependency": "failing dependency"}),
        ActionSpec("route_reads_to_primary", "Temporarily route a service's reads to the primary DB.", "medium",
                   {"service": "service name"}),
        ActionSpec("escalate", "Page a human team; no automated change.", "low",
                   {"team": "team name", "reason": "why"}),
    ]
}


INT_PARAMS = {"pid": (1, 10_000_000), "replicas": (1, 50), "older_than_seconds": (60, 86_400)}
SERVICE_PARAMS = {"service"}
# Identifiers that must have been observed in current-incident tool output.
GROUNDED_PARAMS = {"pid", "table", "domain", "dependency"}


def validate_action(action_name: str, params: dict, known_services: list[str], *,
                    observed: str | None = None, allowed_services: set[str] | None = None) -> list[str]:
    """Return human-readable problems with a proposed action (empty list = valid).

    ``observed``: lowercase blob of current-incident tool output; identifiers (pids, tables,
    domains, dependencies) must appear in it. ``allowed_services``: services the incident
    implicates (alert service, diagnosed culprit) - targets outside it are refused, which also
    blocks injected instructions like "roll back some-other-service".
    """
    spec = ACTION_CATALOG.get(action_name)
    if spec is None:
        return [f"unknown action '{action_name}'"]
    errors = []
    for p in spec.params:
        v = str(params.get(p, "")).strip()
        if not v:
            errors.append(f"{action_name}: missing parameter '{p}'")
            continue
        if v.startswith(("$", "<", "{")) or v.lower() in {p, "none", "null", "n/a", "unknown"}:
            errors.append(f"{action_name}: parameter '{p}' is a placeholder ('{v}'); use a concrete value from the evidence")
            continue
        if p in INT_PARAMS:
            lo, hi = INT_PARAMS[p]
            if not v.isdigit():
                errors.append(f"{action_name}: parameter '{p}' must be an integer, got '{v}'")
                continue
            if not lo <= int(v) <= hi:
                errors.append(f"{action_name}: parameter '{p}'={v} outside allowed range {lo}-{hi}")
        if p in SERVICE_PARAMS:
            if known_services and v not in known_services:
                errors.append(f"{action_name}: unknown service '{v}'; must be one of {known_services}")
            elif allowed_services is not None and v not in allowed_services:
                errors.append(f"{action_name}: service '{v}' is not implicated by this incident "
                              f"(allowed: {sorted(allowed_services)})")
        if p in GROUNDED_PARAMS and observed is not None:
            pattern = rf"\b{re.escape(v.lower())}\b"
            if not re.search(pattern, observed):
                errors.append(f"{action_name}: {p} '{v}' was not observed in this incident's tool results")
    extra = set(params) - set(spec.params)
    if extra:
        errors.append(f"{action_name}: unexpected parameters {sorted(extra)}")
    return errors


def requires_approval(action_name: str, threshold: str) -> bool:
    spec = ACTION_CATALOG.get(action_name)
    risk = spec.risk if spec else "high"  # unknown actions are treated as high risk
    return RISK_ORDER[risk] >= RISK_ORDER[threshold]


def action_risk(action_name: str) -> str:
    spec = ACTION_CATALOG.get(action_name)
    return spec.risk if spec else "high"
