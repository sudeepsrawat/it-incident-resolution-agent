"""Typed operational signals extracted from structured tool results.

Shared by the evidence gate (does the cited evidence support the diagnosed category?) and the
remediation policy (is each proposed action justified by observed telemetry?).

Signals are read only from *structured fields* of investigation tools (metrics, session and lock
tables, query plans, certificate and dependency status, deployment times), never from log text:
log lines are free text, can be attacker-controlled (prompt injection) and vary in phrasing, so
they may guide the model but cannot by themselves justify a diagnosis or an action.

Thresholds are conventional operational ones, kept here in one place so they are reviewable.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

CPU_SATURATED_PCT = 85.0
CPU_NORMAL_PCT = 70.0
LOAD_INCREASE_RATIO = 1.5
MEM_PRESSURE_PCT = 90.0
MEM_OK_PCT = 80.0
DISK_FULL_PCT = 95.0
DISK_OK_PCT = 85.0
POOL_SATURATED_RATIO = 0.9
IDLE_IN_TX_HIGH = 20
IDLE_IN_TX_SESSION_S = 300
REPLICATION_LAG_S = 30.0
REPLICATION_OK_S = 5.0
SEQ_SCAN_MEAN_MS = 100.0
RECENT_DEPLOY_MIN = 180
SERVICE_ERROR_PCT = 5.0

INVESTIGATING = ("logs", "database")


@dataclass(frozen=True)
class Signal:
    kind: str          # e.g. "cpu_saturation"
    subject: str       # service, pid, table, domain, dependency, or "db"
    evidence_id: str
    detail: str
    value: float | None = None  # the measured quantity, where an action needs it (e.g. current replicas)


def _last(summary) -> float | None:
    if isinstance(summary, dict) and isinstance(summary.get("last"), (int, float)):
        return float(summary["last"])
    return None


def _first(summary) -> float | None:
    if isinstance(summary, dict) and isinstance(summary.get("first"), (int, float)):
        return float(summary["first"])
    return None


def _max(summary) -> float | None:
    if isinstance(summary, dict) and isinstance(summary.get("max"), (int, float)):
        return float(summary["max"])
    return None


_SEQ_SCAN = re.compile(r"Seq Scan on (\w+)")


def _host(eid: str, r: dict) -> list[Signal]:
    svc = r.get("service")
    if not isinstance(svc, str) or "error" in r:
        return []
    out = []
    if isinstance(r.get("replicas"), int) and not isinstance(r.get("replicas"), bool):
        out.append(Signal("replicas", svc, eid, f"replicas={r['replicas']}", value=float(r["replicas"])))
    cpu, rps = _last(r.get("cpu_pct")), r.get("rps")
    if cpu is not None:
        if cpu >= CPU_SATURATED_PCT:
            out.append(Signal("cpu_saturation", svc, eid, f"cpu_pct.last={cpu:g}"))
        elif cpu < CPU_NORMAL_PCT:
            out.append(Signal("cpu_normal", svc, eid, f"cpu_pct.last={cpu:g}"))
    if _last(rps) is not None and _first(rps):
        ratio = _last(rps) / _first(rps)
        if ratio >= LOAD_INCREASE_RATIO:
            out.append(Signal("load_increase", svc, eid, f"rps {_first(rps):g}->{_last(rps):g} (x{ratio:.1f})"))
    mem, restarts = _max(r.get("mem_pct")), r.get("restarts_last_hour") or 0
    if mem is not None:
        if mem >= MEM_PRESSURE_PCT or restarts >= 2:
            out.append(Signal("memory_pressure", svc, eid, f"mem_pct.max={mem:g}, restarts={restarts}"))
        elif mem < MEM_OK_PCT and restarts == 0:
            out.append(Signal("memory_ok", svc, eid, f"mem_pct.max={mem:g}"))
    disk = _last(r.get("disk_pct"))
    if disk is not None:
        if disk >= DISK_FULL_PCT:
            out.append(Signal("disk_full", svc, eid, f"disk_pct.last={disk:g}"))
        elif disk < DISK_OK_PCT:
            out.append(Signal("disk_ok", svc, eid, f"disk_pct.last={disk:g}"))
    err = r.get("error_rate_pct")
    if _last(err) is not None and _last(err) >= SERVICE_ERROR_PCT and _last(err) >= 3 * max(_first(err) or 0, 0.5):
        out.append(Signal("service_errors", svc, eid, f"error_rate_pct {_first(err):g}->{_last(err):g}"))
    return out


def _db_metrics(eid: str, r: dict) -> list[Signal]:
    m, out = r.get("metrics") or {}, []
    max_conn = r.get("max_connections")
    active, idle = _last(m.get("active_connections")), _last(m.get("idle_in_transaction"))
    if active is not None and isinstance(max_conn, (int, float)) and max_conn > 0:
        if active >= POOL_SATURATED_RATIO * max_conn:
            out.append(Signal("pool_saturated", "db", eid, f"active_connections={active:g}/{max_conn}"))
        elif active < 0.6 * max_conn and (idle or 0) < 10:
            out.append(Signal("pool_ok", "db", eid, f"active_connections={active:g}/{max_conn}"))
    if idle is not None and idle >= IDLE_IN_TX_HIGH:
        out.append(Signal("idle_in_transaction", "db", eid, f"idle_in_transaction={idle:g}"))
    lag = _last(m.get("replication_lag_s"))
    if lag is not None:
        if lag >= REPLICATION_LAG_S:
            out.append(Signal("replication_lag", "db", eid, f"replication_lag_s={lag:g}"))
        elif lag < REPLICATION_OK_S:
            out.append(Signal("replication_ok", "db", eid, f"replication_lag_s={lag:g}"))
    return out


def _active_queries(eid: str, r: dict) -> list[Signal]:
    out = []
    for q in r.get("sessions") or []:
        if isinstance(q, dict) and q.get("state") == "idle in transaction" \
                and (q.get("duration_s") or 0) >= IDLE_IN_TX_SESSION_S and q.get("pid") is not None:
            out.append(Signal("idle_in_transaction_session", str(q["pid"]), eid,
                              f"pid {q['pid']} idle in transaction {q.get('duration_s')}s"))
    if out:
        out.append(Signal("idle_in_transaction", "db", eid, f"{len(out)} long idle-in-transaction session(s)"))
    return out


def _lock_waits(eid: str, r: dict) -> list[Signal]:
    blockers = [b for b in r.get("blocking_pids") or [] if isinstance(b, dict) and b.get("pid") is not None]
    if not blockers and not r.get("lock_waits"):
        return [Signal("no_lock_waits", "db", eid, "no lock waits")]
    return [Signal("blocker", str(b["pid"]), eid, f"pid {b['pid']} blocks {b.get('blocked_sessions')} session(s)")
            for b in blockers]


def _slow_queries(eid: str, r: dict) -> list[Signal]:
    out = []
    for q in r.get("queries") or []:
        if not isinstance(q, dict):
            continue
        m = _SEQ_SCAN.search(str(q.get("plan", "")))
        if m and (q.get("mean_ms") or 0) >= SEQ_SCAN_MEAN_MS:
            out.append(Signal("seq_scan", m.group(1), eid, f"Seq Scan on {m.group(1)}, mean {q.get('mean_ms')}ms"))
    return out


def _certificates(eid: str, r: dict) -> list[Signal]:
    certs = [c for c in r.get("certificates") or [] if isinstance(c, dict)]
    expired = [Signal("cert_expired", c["domain"], eid, f"{c['domain']} expired ({c.get('days_remaining')} days)")
               for c in certs if c.get("status") == "EXPIRED" and c.get("domain")]
    return expired or ([Signal("certs_ok", "*", eid, "no expired certificates")] if certs else [])


def _dependencies(eid: str, r: dict) -> list[Signal]:
    deps = r.get("dependencies") or {}
    bad = [Signal("dependency_degraded", name, eid, f"{name} status={d.get('status')}")
           for name, d in deps.items() if isinstance(d, dict) and d.get("status") not in (None, "healthy")]
    return bad or ([Signal("dependencies_ok", "*", eid, "all dependencies healthy")] if deps else [])


def _deployments(eid: str, r: dict) -> list[Signal]:
    return [Signal("recent_deploy", d["service"], eid,
                   f"{d['service']} {d.get('version')} deployed {d['minutes_before_alert']} min before alert")
            for d in r.get("deployments") or []
            if isinstance(d, dict) and d.get("service") and isinstance(d.get("minutes_before_alert"), (int, float))
            and 0 <= d["minutes_before_alert"] <= RECENT_DEPLOY_MIN]


EXTRACTORS = {
    "get_host_metrics": _host, "get_db_metrics": _db_metrics, "get_active_queries": _active_queries,
    "get_lock_waits": _lock_waits, "get_slow_queries": _slow_queries, "check_certificates": _certificates,
    "get_dependency_status": _dependencies, "get_recent_deployments": _deployments,
}


def signals_from(records: list[dict]) -> list[Signal]:
    """Signals from successful current-incident tool results of investigating specialists."""
    out: list[Signal] = []
    for e in records:
        fn = EXTRACTORS.get(e.get("tool"))
        if fn and e.get("ok") and e.get("specialist") in INVESTIGATING and isinstance(e.get("result"), dict):
            out.extend(fn(e["id"], e["result"]))
    return out


def has(signals: list[Signal], kind: str, subject: str | None = None) -> list[Signal]:
    return [s for s in signals if s.kind == kind and (subject is None or s.subject == subject)]


# --------------------------------------------------------------------------- category support
# A category is supported when ALL signal kinds of at least one alternative are present.
CATEGORY_SUPPORT: dict[str, list[tuple[str, ...]]] = {
    "db_connection_pool_exhaustion": [("pool_saturated",), ("idle_in_transaction",)],
    "slow_query_missing_index": [("seq_scan",)],
    "lock_contention": [("blocker",)],
    "bad_deployment": [("recent_deploy", "service_errors")],
    "disk_full": [("disk_full",)],
    "memory_leak": [("memory_pressure",)],
    "certificate_expired": [("cert_expired",)],
    "upstream_dependency_failure": [("dependency_degraded",)],
    "replication_lag": [("replication_lag",)],
    "traffic_spike_cpu_saturation": [("cpu_saturation", "load_increase")],
}
# Observed signals that contradict a category when none of its supporting signals exist anywhere.
CATEGORY_CONTRADICTIONS: dict[str, tuple[str, ...]] = {
    "db_connection_pool_exhaustion": ("pool_ok",),
    "lock_contention": ("no_lock_waits",),
    "disk_full": ("disk_ok",),
    "memory_leak": ("memory_ok",),
    "certificate_expired": ("certs_ok",),
    "upstream_dependency_failure": ("dependencies_ok",),
    "replication_lag": ("replication_ok",),
    "traffic_spike_cpu_saturation": ("cpu_normal",),
}


def category_support(category: str, signals: list[Signal]) -> list[Signal]:
    """The signals that satisfy one complete alternative for ``category`` (empty if unsupported).

    An alternative with several signal kinds must be satisfied on the *same* component: CPU
    saturation on service A and a load increase on service B do not make a traffic spike, and a
    recent deploy of A with errors on B does not make a bad deployment."""
    for alt in CATEGORY_SUPPORT.get(category, []):
        if len(alt) == 1:
            if found := has(signals, alt[0]):
                return found
            continue
        for subject in dict.fromkeys(s.subject for s in has(signals, alt[0])):
            found = [has(signals, k, subject) for k in alt]
            if all(found):
                return [s for group in found for s in group]
    return []


def category_contradicted(category: str, all_signals: list[Signal]) -> list[Signal]:
    if category_support(category, all_signals):
        return []
    return [s for k in CATEGORY_CONTRADICTIONS.get(category, ()) for s in has(all_signals, k)]
