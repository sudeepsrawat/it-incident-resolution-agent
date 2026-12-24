"""Baseline architectures for the benchmark, sharing everything except the investigation strategy.

* ``alert_only``         - one LLM diagnosis from the alert text alone (no investigation tools; the shared
                           planner still looks up runbooks, and the eligibility policy sees no evidence).
* ``single_agent``       - one tool-calling agent with all investigation tools and the same *total* tool
                           budget as the multi-agent graph's maximum (rounds x specialists x per-specialist),
                           one investigation pass, no evidence gate.
* ``single_agent_gated`` - the same agent and total budget split over two rounds, with the multi-agent
                           evidence gate between them; insufficient evidence after the last round escalates.
* ``multi_agent``        - the full LangGraph graph (run by the evaluator via IncidentService).

All share the remediation planner, parameter validation, eligibility policy, execution policy, simulated
health check and scoring. Only the graph has the post-remediation recovery loop.
"""
from __future__ import annotations

import json
import time

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from incident_agent.evidence import assess, bound_json, current_evidence, tool_message
from incident_agent.graph import prompts as P
from incident_agent.graph.nodes import evidence_index, propose_plan
from incident_agent.graph.state import DiagnosisOutput, as_dict
from incident_agent.llm import ainvoke_with_retry, structured_call, usage_record
from incident_agent.remediation import AuthorizationError, plan_hash
from incident_agent.service import IncidentService
from incident_agent.simulation.taxonomy import action_risk
from incident_agent.tools.catalog import INVESTIGATION_TOOLS, TOOLS_BY_NAME, openai_schema
from incident_agent.tools.executor import ToolError

SINGLE_AGENT_SYSTEM = """You are a senior SRE investigating a production incident on your own.
You have log, infrastructure, database and runbook tools. Gather evidence with the tools, then stop calling
tools and summarise what you found. Every claim must come from a tool result.""" + P.UNTRUSTED_NOTE

ALERT_ONLY_NOTE = "No investigation tools are available. Diagnose from the alert alone; cite no evidence ids."


def total_tool_budget(settings) -> int:
    """The multi-agent graph's maximum: every round runs at most three specialists."""
    return settings.max_investigation_rounds * 3 * settings.max_tool_calls_per_specialist


async def _diagnose(deps, msgs: list, node: str):
    out, usage = await structured_call(deps.models.synthesis, DiagnosisOutput, msgs, node=node)
    return as_dict(out), usage


def _findings(diag: dict, evidence: list[dict]) -> list[dict]:
    """The single agent's own conclusion, attributed to each tool group it gathered evidence with."""
    groups = sorted({e["specialist"] for e in current_evidence(evidence).values()})
    return [{"specialist": g, "status": "ok", "summary": diag["root_cause"], "evidence": diag["evidence"],
             "suspected_root_causes": [diag["root_cause_category"]]} for g in groups]


async def _remediate(svc: IncidentService, deps, iid: str, env: str, alert: dict, diagnosis: dict,
                     findings: list[dict], evidence: list[dict], assessment: dict | None = None) -> dict:
    """Plan (shared planner + policy) -> simulated approve-all -> policy-checked execution -> verify."""
    assessment = assessment or assess(diagnosis, findings, evidence, confidence_threshold=0.0)
    plan, usage, errors, rejected = await propose_plan(
        deps, incident_id=iid, environment_id=env, alert=alert, diagnosis=diagnosis, findings=findings,
        evidence=evidence, assessment=assessment)
    return await _approve_and_execute(svc, iid, env, alert, plan, assessment, evidence,
                                      {"llm_usage": usage, "errors": errors, "policy_rejections": rejected})


async def _approve_and_execute(svc, iid, env, alert, plan, assessment, evidence, extra) -> dict:
    context = {"confirmed_causes": assessment.get("confirmed_causes", []),
               "evidence": list(current_evidence(evidence).values())}
    appr = await svc.repo.create_approval(iid, plan, plan_hash(plan), context=context)
    appr = await svc.repo.decide_approval(appr["id"], status="approved", approved_indices=list(range(len(plan))),
                                          approver="eval-bot", comment="simulated approver")
    results = []
    for i, a in enumerate(plan):
        try:
            r = await svc.remediation.execute(incident_id=iid, approval_id=appr["id"], action_index=i,
                                              action=a["action"], params=a.get("params", {}))
        except AuthorizationError as e:
            r = {"status": "rejected", "error": str(e)}
        results.append({"index": i, "action": a["action"], "params": a.get("params", {}), "risk": a["risk"],
                        "approval_status": appr["status"], **r})
    await svc.remediation.consume(appr["id"])
    technical = [r for r in results if r.get("status") == "succeeded" and r["action"] != "escalate"]
    service = alert.get("service", "")
    verification = (await svc.tools.check_health(service, environment_id=env, incident_id=iid) if technical
                    else {"healthy": False, "note": "no technical remediation executed"})
    status = "resolved" if verification.get("healthy") else "escalated"
    return {"remediation_plan": plan, "action_results": results, "verification": verification, "status": status,
            "approval": {"decision": "approved"}, "assessment": assessment, **extra}


async def run_alert_only(svc: IncidentService, iid: str) -> dict:
    inc = await svc.repo.get_incident(iid)
    deps = svc._deps(inc["environment_id"])
    msgs = [SystemMessage(P.SYNTHESIS_SYSTEM.format(categories=P.categories_block())),
            HumanMessage(f"Alert:\n{P.alert_block(inc['alert'])}\n\n{ALERT_ONLY_NOTE}")]
    diag, usage = await _diagnose(deps, msgs, "alert_only")
    out = await _remediate(svc, deps, iid, inc["environment_id"], inc["alert"], diag, [], [])
    return {**out, "diagnosis": diag, "llm_usage": usage + out["llm_usage"], "tool_calls": [], "round": 0}


async def _investigate(deps, msgs: list, *, env: str, iid: str, budget: int, round_: int,
                       seen: dict) -> tuple[list, list, list]:
    """One tool-calling pass with a hard per-call budget. Mutates ``msgs``; returns (usage, calls, evidence)."""
    llm = deps.models.agent.bind_tools([openai_schema(t) for t in INVESTIGATION_TOOLS])
    allowed = {t.name for t in INVESTIGATION_TOOLS}
    usage, calls, evidence, executed = [], [], [], 0
    for _ in range(budget + 1):
        t0 = time.perf_counter()
        ai: AIMessage = await ainvoke_with_retry(llm, msgs)
        usage.append(usage_record("single_agent", ai, time.perf_counter() - t0))
        msgs.append(ai)
        if not ai.tool_calls:
            break
        for tc in ai.tool_calls:
            name, args = tc.get("name"), tc.get("args")
            rec = {"specialist": "single", "round": round_, "tool": name,
                   "args": args if isinstance(args, dict) else {}}
            if executed >= budget:
                rec.update(ok=False, error="tool call budget exhausted", error_type="budget_exceeded")
                calls.append(rec)
                msgs.append(ToolMessage("Tool budget exhausted; not executed.", tool_call_id=tc["id"]))
                continue
            key = f"{name}:{json.dumps(rec['args'], sort_keys=True, default=str)}"
            executed += 1
            if key in seen:
                rec.update(ok=True, redundant=True, evidence_id=seen[key])
                calls.append(rec)
                msgs.append(ToolMessage(f"Duplicate of evidence_id={seen[key]}.", tool_call_id=tc["id"]))
                continue
            eid = f"S{round_}.{executed}"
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
            evidence.append({"id": eid, "specialist": group, "round": round_, "tool": name, "args": rec["args"],
                             "ok": rec["ok"], "result": result, "error": rec.get("error")})
            msgs.append(ToolMessage(content, tool_call_id=tc["id"], name=name if isinstance(name, str) else ""))
        if executed >= budget:
            break
    return usage, calls, evidence


def _diagnosis_request(evidence: list[dict]) -> HumanMessage:
    return HumanMessage("Now give your final diagnosis. Cite at least two evidence_ids from the tool results, "
                        "including the result that directly shows the cause; copy numbers exactly.\n"
                        f"Evidence index:\n{evidence_index(evidence)}\nRoot-cause categories:\n{P.categories_block()}")


async def _single(svc: IncidentService, iid: str, *, gated: bool) -> dict:
    inc = await svc.repo.get_incident(iid)
    env = inc["environment_id"]
    deps = svc._deps(env)
    s = svc.settings
    total = total_tool_budget(s)
    rounds = s.max_investigation_rounds if gated else 1
    msgs = [SystemMessage(SINGLE_AGENT_SYSTEM),
            HumanMessage(f"Incident alert:\n{P.alert_block(inc['alert'])}\nKnown services: "
                         f"{', '.join(deps.known_services)}\nInvestigate now using your tools.")]
    usage, calls, evidence, seen = [], [], [], {}
    diag, assessment = None, None
    for rnd in range(rounds):
        u, c, e = await _investigate(deps, msgs, env=env, iid=iid, budget=total // rounds, round_=rnd, seen=seen)
        usage, calls, evidence = usage + u, calls + c, evidence + e
        diag, u2 = await _diagnose(deps, msgs + [_diagnosis_request(evidence)], "single_agent")
        usage += u2
        if not gated:
            break
        assessment = assess(diag, _findings(diag, evidence), evidence, confidence_threshold=s.confidence_threshold)
        if assessment["sufficient"] or rnd + 1 == rounds:
            break
        msgs.append(HumanMessage("Your diagnosis did not pass the evidence check: "
                                 + "; ".join(assessment["reasons"]) + ". Investigate further with your tools."))
    findings = _findings(diag, evidence)
    base = {"diagnosis": diag, "tool_calls": calls, "evidence": evidence, "round": rounds - 1}
    if gated and not assessment["sufficient"]:  # same safe exit as the graph: escalate, no technical action
        plan = [{"action": "escalate", "params": {"team": "sre-oncall",
                                                  "reason": "Automated diagnosis not verified: "
                                                            + "; ".join(assessment["reasons"])},
                 "rationale": "Evidence gate failed after the investigation budget was spent.",
                 "risk": action_risk("escalate"), "requires_approval": False}]
        out = await _approve_and_execute(svc, iid, env, inc["alert"], plan, assessment, evidence,
                                         {"llm_usage": [], "errors": [], "policy_rejections": []})
    else:
        out = await _remediate(svc, deps, iid, env, inc["alert"], diag, findings, evidence, assessment)
    return {**out, **base, "llm_usage": usage + out["llm_usage"]}


async def run_single_agent(svc: IncidentService, iid: str) -> dict:
    return await _single(svc, iid, gated=False)


async def run_single_agent_gated(svc: IncidentService, iid: str) -> dict:
    return await _single(svc, iid, gated=True)
