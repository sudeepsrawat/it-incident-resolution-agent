"""Baseline architectures for the benchmark, sharing everything except the investigation strategy.

* ``alert_only``   - one LLM diagnosis from the alert text alone (no tools).
* ``single_agent`` - one tool-calling agent with all investigation tools and the same total call
                     budget as the three specialists combined, then one diagnosis call.
* ``multi_agent``  - the full LangGraph graph (run by the evaluator via IncidentService).

All three share the same remediation planner + deterministic validation (``propose_plan``), the
same execution policy, the same simulated health check and the same scoring. The baselines have
no evidence gate or extra rounds: those are part of what the multi-agent architecture adds.
"""
from __future__ import annotations

import time

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from incident_agent.evidence import bound_json, tool_message
from incident_agent.graph import prompts as P
from incident_agent.graph.nodes import propose_plan
from incident_agent.graph.state import DiagnosisOutput, as_dict
from incident_agent.llm import ainvoke_with_retry, structured_call, usage_record
from incident_agent.remediation import AuthorizationError, plan_hash
from incident_agent.service import IncidentService
from incident_agent.tools.catalog import INVESTIGATION_TOOLS, TOOLS_BY_NAME, openai_schema
from incident_agent.tools.executor import ToolError

SINGLE_AGENT_SYSTEM = """You are a senior SRE investigating a production incident on your own.
You have log, infrastructure, database and runbook tools. Gather evidence with the tools, then stop calling
tools and summarise what you found. Every claim must come from a tool result.""" + P.UNTRUSTED_NOTE

ALERT_ONLY_NOTE = "No investigation tools are available. Diagnose from the alert alone; cite no evidence ids."


async def _diagnose(deps, msgs: list, node: str):
    out, usage = await structured_call(deps.models.synthesis, DiagnosisOutput, msgs, node=node)
    return as_dict(out), usage


async def _remediate(svc: IncidentService, deps, iid: str, env: str, alert: dict, diagnosis: dict,
                     findings: list[dict], evidence: list[dict]) -> dict:
    """Plan -> (simulated human approves everything, as for the graph) -> policy-checked execution -> verify."""
    plan, usage, errors = await propose_plan(deps, incident_id=iid, environment_id=env, alert=alert,
                                             diagnosis=diagnosis, findings=findings, evidence=evidence)
    appr = await svc.repo.create_approval(iid, plan, plan_hash(plan))
    appr = await svc.repo.decide_approval(appr["id"], status="approved", approved_indices=list(range(len(plan))),
                                          approver="eval-bot", comment="simulated approver")
    results = []
    for i, a in enumerate(plan):
        try:
            r = await svc.remediation.execute(incident_id=iid, approval_id=appr["id"], action_index=i,
                                              action=a["action"], params=a.get("params", {}))
        except AuthorizationError as e:
            r = {"status": "rejected", "error": str(e)}
        results.append({"index": i, "action": a["action"], "params": a.get("params", {}), "risk": a["risk"], **r})
    await svc.remediation.consume(appr["id"])
    technical = [r for r in results if r.get("status") == "succeeded" and r["action"] != "escalate"]
    service = alert.get("service", "")
    verification = (await svc.tools.check_health(service, environment_id=env, incident_id=iid) if technical
                    else {"healthy": False, "note": "no technical remediation executed"})
    status = "resolved" if verification.get("healthy") else "escalated"
    return {"remediation_plan": plan, "action_results": results, "verification": verification, "status": status,
            "llm_usage": usage, "errors": errors, "approval": {"decision": "approved"}}


async def run_alert_only(svc: IncidentService, iid: str) -> dict:
    inc = await svc.repo.get_incident(iid)
    deps = svc._deps(inc["environment_id"])
    msgs = [SystemMessage(P.SYNTHESIS_SYSTEM.format(categories=P.categories_block())),
            HumanMessage(f"Alert:\n{P.alert_block(inc['alert'])}\n\n{ALERT_ONLY_NOTE}")]
    diag, usage = await _diagnose(deps, msgs, "alert_only")
    out = await _remediate(svc, deps, iid, inc["environment_id"], inc["alert"], diag, [], [])
    return {**out, "diagnosis": diag, "llm_usage": usage + out["llm_usage"], "tool_calls": [], "round": 0}


async def run_single_agent(svc: IncidentService, iid: str) -> dict:
    inc = await svc.repo.get_incident(iid)
    env = inc["environment_id"]
    deps = svc._deps(env)
    budget = svc.settings.max_tool_calls_per_specialist * 3  # same total as the three specialists
    llm = deps.models.agent.bind_tools([openai_schema(t) for t in INVESTIGATION_TOOLS])
    allowed = {t.name for t in INVESTIGATION_TOOLS}
    msgs = [SystemMessage(SINGLE_AGENT_SYSTEM),
            HumanMessage(f"Incident alert:\n{P.alert_block(inc['alert'])}\nKnown services: "
                         f"{', '.join(deps.known_services)}\nInvestigate now using your tools.")]
    usage, calls, evidence, seen, executed = [], [], [], {}, 0
    for _ in range(budget + 1):
        t0 = time.perf_counter()
        ai: AIMessage = await ainvoke_with_retry(llm, msgs)
        usage.append(usage_record("single_agent", ai, time.perf_counter() - t0))
        msgs.append(ai)
        if not ai.tool_calls:
            break
        for tc in ai.tool_calls:
            name, args = tc.get("name"), tc.get("args")
            rec = {"specialist": "single", "round": 0, "tool": name, "args": args if isinstance(args, dict) else {}}
            if executed >= budget:
                rec.update(ok=False, error="tool call budget exhausted", error_type="budget_exceeded")
                calls.append(rec)
                msgs.append(ToolMessage("Tool budget exhausted; not executed.", tool_call_id=tc["id"]))
                continue
            key = f"{name}:{sorted(rec['args'].items())}"
            executed += 1
            if key in seen:
                rec.update(ok=True, redundant=True, evidence_id=seen[key])
                calls.append(rec)
                msgs.append(ToolMessage(f"Duplicate of evidence_id={seen[key]}.", tool_call_id=tc["id"]))
                continue
            eid = f"S0.{executed}"
            result = None
            try:
                result = bound_json(await deps.tools.call(name, args or {}, environment_id=env, incident_id=iid,
                                                          allowed=allowed))
                content, rec["ok"] = tool_message(eid, result), True
            except ToolError as e:
                content = f"[evidence_id={eid}] ERROR ({e.kind}): {e}"
                rec.update(ok=False, error=str(e), error_type=e.kind)
            rec["evidence_id"] = eid
            seen[key] = eid
            calls.append(rec)
            group = TOOLS_BY_NAME[name].group if name in TOOLS_BY_NAME else "logs"
            evidence.append({"id": eid, "specialist": group, "round": 0, "tool": name, "args": rec["args"],
                             "ok": rec["ok"], "result": result, "error": rec.get("error")})
            msgs.append(ToolMessage(content, tool_call_id=tc["id"], name=name if isinstance(name, str) else ""))
        if executed >= budget:
            break
    msgs.append(HumanMessage("Now give your final diagnosis. Cite evidence_ids from the tool results above.\n"
                             f"Root-cause categories:\n{P.categories_block()}"))
    diag, u = await _diagnose(deps, msgs, "single_agent")
    findings = [{"specialist": "logs", "status": "ok", "summary": diag["root_cause"], "evidence": diag["evidence"],
                 "suspected_root_causes": [diag["root_cause_category"]]}]
    out = await _remediate(svc, deps, iid, env, inc["alert"], diag, findings, evidence)
    return {**out, "diagnosis": diag, "llm_usage": usage + u + out["llm_usage"], "tool_calls": calls,
            "evidence": evidence, "round": 0}
