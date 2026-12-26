"""Investigation and remediation tools.

Every tool is an async function ``fn(ctx, **args) -> dict``. ``ToolSpec`` holds the
LLM-facing schema (without ``environment_id``, which the runtime injects from graph
state so the model can't address the wrong environment).

The same functions are exposed over MCP by ``mcp_server/server.py``. All tools here are read-only;
remediation goes exclusively through ``incident_agent.remediation.RemediationExecutor``.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field

from incident_agent.persistence.repository import Repository
from incident_agent.rag import Embedder, hybrid_search
from incident_agent.simulation.environment import fix_matches, load_scenario
from incident_agent.simulation.remediated import post_remediation_view
from incident_agent.simulation.taxonomy import action_risk


@dataclass
class ToolContext:
    environment_id: str
    repo: Repository
    embedder: Embedder
    incident_id: str | None = None
    history_enabled: bool = True


def _series_summary(values: list[float]) -> dict:
    if not values:
        return {}
    first, last = values[0], values[-1]
    lo, hi = min(values), max(values)
    base = sum(values[:4]) / min(4, len(values))
    if last > base * 1.5 and last - base > 1:
        trend = "rising sharply"
    elif last > base * 1.15:
        trend = "rising"
    elif last < base * 0.6:
        trend = "falling sharply"
    elif last < base * 0.85:
        trend = "falling"
    else:
        trend = "stable"
    if hi > base * 1.5 and last < hi * 0.7:
        trend += " (spiked then dropped)"
    return {"first": first, "last": last, "min": lo, "max": hi, "trend": trend, "series_5min": values}


def _now(sc: dict) -> datetime:
    return datetime.fromisoformat(sc["alert"]["fired_at"])


async def _observed(ctx: ToolContext) -> dict:
    """Telemetry after the actions that succeeded in this environment (see simulation.remediated)."""
    sc = load_scenario(ctx.environment_id)
    applied = [a for a in await ctx.repo.list_actions(environment_id=ctx.environment_id)
               if a["status"] == "succeeded"]
    return post_remediation_view(sc, applied)


_SIG_RE = re.compile(r"\b\d+(\.\d+)?\b|0x[0-9a-f]+", re.I)


def _signature(msg: str) -> str:
    return _SIG_RE.sub("N", msg)[:160]


# ------------------------------------------------------------------ log / infra
class SearchLogsArgs(BaseModel):
    service: str | None = Field(None, description="Service name to filter on, e.g. 'checkout-api'. Omit for all.")
    level: Literal["ERROR", "WARN", "INFO", "DEBUG"] | None = Field(None, description="Minimum level filter.")
    contains: str | None = Field(None, description="Case-insensitive substring to search for.")
    limit: int = Field(20, ge=1, le=50)


async def search_logs(ctx: ToolContext, service=None, level=None, contains=None, limit=20) -> dict:
    sc = load_scenario(ctx.environment_id)
    order = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3}
    rows = sc["logs"]
    if service:
        rows = [r for r in rows if r["service"] == service]
    if level:
        rows = [r for r in rows if order[r["level"]] >= order[level]]
    if contains:
        rows = [r for r in rows if contains.lower() in r["message"].lower()]
    latest = rows[-limit:]
    return {"total_matches": len(rows), "returned": len(latest), "lines": latest}


class ErrorSummaryArgs(BaseModel):
    service: str | None = Field(None, description="Restrict to one service. Omit for all services.")


async def get_error_summary(ctx: ToolContext, service=None) -> dict:
    sc = load_scenario(ctx.environment_id)
    groups: dict[tuple, dict] = {}
    for r in sc["logs"]:
        if r["level"] not in ("ERROR", "WARN") or (service and r["service"] != service):
            continue
        key = (r["service"], r["level"], _signature(r["message"]))
        g = groups.setdefault(key, {"service": r["service"], "level": r["level"], "example": r["message"],
                                    "count": 0, "first_seen": r["ts"], "last_seen": r["ts"]})
        g["count"] += 1
        g["last_seen"] = r["ts"]
    top = sorted(groups.values(), key=lambda g: -g["count"])[:12]
    text = " ".join(g["example"].lower() for g in top)
    hints = [tool for keys, tool in _NEXT_TOOL_HINTS if any(k in text for k in keys)]
    return {"error_groups": top, "window": "last 60 minutes before alert",
            "suggested_next_tools": sorted(set(hints))}


# Signature keywords -> the tool that confirms/refutes that hypothesis.
_NEXT_TOOL_HINTS = [
    (("ssl", "certificate", "handshake", "tls"), "check_certificates"),
    (("timed out calling", "readtimeout", "upstream", "retry"), "get_dependency_status"),
    (("no space left", "oomkilled", "gc overhead", "queue depth"), "get_host_metrics"),
    (("exception", "keyerror", "attributeerror", "nullpointer"), "get_recent_deployments"),
    (("too many clients", "connection is not available", "lock timeout", "slow query", "not found immediately"),
     "get_db_metrics"),
]


class DeploymentsArgs(BaseModel):
    hours: int = Field(24, ge=1, le=168, description="Look-back window in hours.")
    service: str | None = None


async def get_recent_deployments(ctx: ToolContext, hours=24, service=None) -> dict:
    sc = await _observed(ctx)
    now = _now(sc)
    out = []
    for d in sc["deployments"]:
        t = datetime.fromisoformat(d["deployed_at"])
        if now - timedelta(hours=hours) <= t <= now and (not service or d["service"] == service):
            out.append({**d, "minutes_before_alert": round((now - t).total_seconds() / 60)})
    return {"deployments": out}


class HostMetricsArgs(BaseModel):
    service: str = Field(..., description="Service name, e.g. 'orders-api'.")


async def get_host_metrics(ctx: ToolContext, service: str) -> dict:
    sc = await _observed(ctx)
    h = sc["hosts"].get(service)
    if h is None:
        return {"error": f"unknown service '{service}'", "known_services": list(sc["hosts"])}
    out: dict[str, Any] = {"service": service, "restarts_last_hour": h["restarts"], "replicas": h["replicas"]}
    for k in ("cpu_pct", "mem_pct", "disk_pct", "p95_latency_ms", "error_rate_pct", "rps"):
        if k in h:
            out[k] = _series_summary(h[k])
    return out


class NoArgs(BaseModel):
    pass


async def check_certificates(ctx: ToolContext) -> dict:
    sc = await _observed(ctx)
    now = _now(sc)
    out = []
    for c in sc["certificates"]:
        exp = datetime.fromisoformat(c["expires_at"])
        days = (exp - now).total_seconds() / 86400
        out.append({"domain": c["domain"], "expires_at": c["expires_at"], "days_remaining": round(days, 2),
                    "status": "EXPIRED" if days < 0 else ("expiring_soon" if days < 14 else "ok")})
    return {"certificates": out}


class DependencyArgs(BaseModel):
    dependency: str | None = Field(None, description="Dependency name. Omit to list all external dependencies.")


async def get_dependency_status(ctx: ToolContext, dependency=None) -> dict:
    sc = await _observed(ctx)
    deps = sc.get("dependencies") or {}
    base = {"stripe-gateway": "healthy", "shipping-partner-api": "healthy", "sms-provider": "healthy",
            "internal-auth": "healthy"}
    out = {}
    for name in set(base) | set(deps):
        if dependency and name != dependency:
            continue
        d = deps.get(name)
        if d:
            out[name] = {"status": d["status"], "p95_ms": _series_summary(d["p95_ms"]),
                         "error_rate_pct": _series_summary(d["error_rate_pct"])}
        else:
            out[name] = {"status": "healthy", "p95_ms": {"last": 200}, "error_rate_pct": {"last": 0.1}}
    return {"dependencies": out}


# ------------------------------------------------------------------ database
async def get_db_metrics(ctx: ToolContext) -> dict:
    sc = await _observed(ctx)
    db = sc["db"]
    out: dict[str, Any] = {"max_connections": db["max_connections"],
                           "metrics": {k: _series_summary(v) for k, v in db["metrics"].items()}}
    if db.get("replica"):
        out["replica"] = db["replica"]
    return out


class ActiveQueriesArgs(BaseModel):
    state: Literal["active", "idle in transaction", "idle"] | None = Field(None, description="Filter by session state.")
    min_duration_s: int = Field(0, ge=0, description="Only sessions running at least this long.")


async def get_active_queries(ctx: ToolContext, state=None, min_duration_s=0) -> dict:
    sc = await _observed(ctx)
    rows = [q for q in sc["db"]["active_queries"]
            if (not state or q["state"] == state) and q["duration_s"] >= min_duration_s]
    by_state: dict[str, int] = defaultdict(int)
    for q in sc["db"]["active_queries"]:
        by_state[q["state"]] += 1
    rows = sorted(rows, key=lambda q: -q["duration_s"])[:15]
    return {"sessions_by_state": dict(by_state), "sessions": rows}


class SlowQueriesArgs(BaseModel):
    limit: int = Field(5, ge=1, le=20)


async def get_slow_queries(ctx: ToolContext, limit=5) -> dict:
    sc = await _observed(ctx)
    rows = sorted(sc["db"]["slow_queries"], key=lambda q: -q["mean_ms"])[:limit]
    return {"source": "pg_stat_statements (ordered by mean time)", "queries": rows}


async def get_lock_waits(ctx: ToolContext) -> dict:
    sc = await _observed(ctx)
    waits = sc["db"]["lock_waits"]
    blockers: dict[int, int] = defaultdict(int)
    for w in waits:
        blockers[w["blocking_pid"]] += 1
    return {"lock_waits": waits[:20], "blocking_pids": [{"pid": p, "blocked_sessions": n} for p, n in blockers.items()]}


# ------------------------------------------------------------------ knowledge
class SearchArgs(BaseModel):
    query: str = Field(..., description="Natural-language description of the symptom or suspected cause.")
    k: int = Field(3, ge=1, le=6)


async def search_runbooks(ctx: ToolContext, query: str, k: int = 3) -> dict:
    hits = await hybrid_search(ctx.repo, ctx.embedder, query, k=k)
    return {"results": [{**h, "content": h["content"][:1200]} for h in hits]}


async def search_past_incidents(ctx: ToolContext, query: str, k: int = 3) -> dict:
    if not ctx.history_enabled:
        return {"results": [], "note": "incident history is disabled for this run"}
    rows = await ctx.repo.search_past_incidents(query, k=k, exclude_id=ctx.incident_id)
    return {"results": [{"title": r["title"], "root_cause_category": r.get("root_cause_category"),
                         "root_cause": r.get("root_cause"), "status": r.get("status"),
                         "remediation": r.get("remediation_plan")} for r in rows]}


# ------------------------------------------------------------------ verification (read-only)
async def check_service_health(ctx: ToolContext, service: str) -> dict:
    """Post-remediation observation, derived from the simulated environment state only.

    The state is the scenario's *faults* (environment mechanics) plus the actions that actually
    succeeded in this isolated environment. Evaluation labels (``ground_truth``) are never read.
    """
    sc = load_scenario(ctx.environment_id)
    applied = [a for a in await ctx.repo.list_actions(environment_id=ctx.environment_id)
               if a["status"] == "succeeded" and a["action"] != "escalate"]
    faults = sc.get("faults", [])
    cleared, mitigated, active = [], [], []
    for f in faults:
        if any(fix_matches(a, x, sc) for a in applied for x in f.get("cleared_by", [])):
            cleared.append(f["id"])
        elif any(fix_matches(a, x, sc) for a in applied for x in f.get("mitigated_by", [])):
            mitigated.append(f["id"])
        else:
            active.append(f["id"])
    useful = [a for a in applied if any(fix_matches(a, x, sc) for f in faults
                                        for x in f.get("cleared_by", []) + f.get("mitigated_by", []))]
    adverse = [f"{a['action']}({a.get('params')}) caused disruption without improving symptoms"
               for a in applied if a not in useful and action_risk(a["action"]) != "low"]
    h = sc["hosts"].get(service, {})
    degraded = {"error_rate_pct": (h.get("error_rate_pct") or [None])[-1],
                "p95_latency_ms": (h.get("p95_latency_ms") or [None])[-1]}
    if faults and not active and not mitigated:
        if adverse:  # the fault is gone, but an unnecessary disruptive action left visible collateral
            return {"service": service, "healthy": True, "state": "recovered_with_side_effects",
                    "error_rate_pct": 0.9, "p95_latency_ms": 210, "adverse_effects": adverse,
                    "note": "fault cleared; collateral disruption from unnecessary actions still settling"}
        return {"service": service, "healthy": True, "state": "recovered", "error_rate_pct": 0.3,
                "p95_latency_ms": 140, "adverse_effects": [], "note": "metrics back to baseline"}
    if cleared or mitigated:
        return {"service": service, "healthy": False, "state": "partially_recovered", **degraded,
                "adverse_effects": adverse,
                "note": "symptoms reduced but not gone" + (" (relief may be temporary)" if mitigated else "")}
    return {"service": service, "healthy": False, "state": "degraded", **degraded, "adverse_effects": adverse,
            "note": "symptoms persist"}


# ------------------------------------------------------------------ registry
ToolFn = Callable[..., Awaitable[dict]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_schema: type[BaseModel]
    fn: ToolFn
    group: str  # logs | database | knowledge | remediation


INVESTIGATION_TOOLS: list[ToolSpec] = [
    ToolSpec("search_logs", "Search application logs from the last hour. Filter by service, minimum level and substring.",
             SearchLogsArgs, search_logs, "logs"),
    ToolSpec("get_error_summary", "Group ERROR/WARN log lines by signature with counts and first/last seen times. "
             "Best first step for log analysis.", ErrorSummaryArgs, get_error_summary, "logs"),
    ToolSpec("get_recent_deployments", "List deployments/changes in the look-back window with minutes before alert.",
             DeploymentsArgs, get_recent_deployments, "logs"),
    ToolSpec("get_host_metrics", "CPU, memory, disk, restarts, replicas, latency and error-rate trends for a service.",
             HostMetricsArgs, get_host_metrics, "logs"),
    ToolSpec("check_certificates", "List TLS certificates with expiry status.", NoArgs, check_certificates, "logs"),
    ToolSpec("get_dependency_status", "Health of external/third-party dependencies (latency, error rate).",
             DependencyArgs, get_dependency_status, "logs"),
    ToolSpec("get_db_metrics", "PostgreSQL metric trends: connections vs max_connections, idle in transaction, CPU, "
             "TPS, avg query time, replication lag, lock waits.", NoArgs, get_db_metrics, "database"),
    ToolSpec("get_active_queries", "Current DB sessions (pg_stat_activity) with state, duration, query, wait event.",
             ActiveQueriesArgs, get_active_queries, "database"),
    ToolSpec("get_slow_queries", "Top queries by mean execution time with plan summary (pg_stat_statements).",
             SlowQueriesArgs, get_slow_queries, "database"),
    ToolSpec("get_lock_waits", "Blocked sessions and the pids blocking them (pg_locks).", NoArgs, get_lock_waits,
             "database"),
    ToolSpec("search_runbooks", "Search troubleshooting runbooks for symptoms, diagnosis steps and remediations.",
             SearchArgs, search_runbooks, "knowledge"),
    ToolSpec("search_past_incidents", "Search resolved past incidents for similar symptoms and what fixed them.",
             SearchArgs, search_past_incidents, "knowledge"),
]
TOOLS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in INVESTIGATION_TOOLS}


def tools_for(group: str) -> list[ToolSpec]:
    return [t for t in INVESTIGATION_TOOLS if t.group == group]


def openai_schema(spec: ToolSpec) -> dict:
    """Tool definition in the function-calling format accepted by ChatOllama.bind_tools."""
    schema = spec.args_schema.model_json_schema()
    schema.pop("title", None)
    return {"type": "function",
            "function": {"name": spec.name, "description": spec.description, "parameters": schema}}
