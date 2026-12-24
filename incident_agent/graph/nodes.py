"""Graph nodes.

Flow: intake -> triage -> [specialists in parallel via Send] -> synthesize
      -> (loop back to specialists if low confidence) -> plan_remediation
      -> approval_gate (interrupt for risky actions) -> execute_remediation -> verify -> report
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.runtime import Runtime
from langgraph.types import Command, Send, interrupt

from incident_agent.evidence import assess, bound_json, current_evidence, evidence_id, observed_text, tool_message
from incident_agent.policy import apply_policy
from incident_agent.signals import signals_from
from incident_agent.graph import prompts as P
from incident_agent.graph.state import (
    SPECIALISTS, AgentDeps, DiagnosisOutput, FindingOutput, IncidentState, RemediationOutput, SpecialistInput,
    TriageOutput, as_dict,
)
from incident_agent.llm import ainvoke_with_retry, cost_usd, structured_call, usage_record
from incident_agent.remediation import AuthorizationError, plan_hash
from incident_agent.simulation.taxonomy import (
    RISK_ORDER, RootCause, action_risk, requires_approval, validate_action,
)
from incident_agent.tools.catalog import openai_schema, tools_for
from incident_agent.tools.executor import ToolError

log = logging.getLogger(__name__)
SPECIALIST_NODE = {s: f"{s}_agent" for s in SPECIALISTS}


async def _emit(deps: AgentDeps, incident_id: str, node: str, event_type: str, payload: dict | None = None) -> None:
    """Write a trace event; tracing must never break the investigation."""
    try:
        await deps.repo.add_event(incident_id, node, event_type, payload or {})
    except Exception:  # noqa: BLE001
        log.exception("failed to record event %s/%s", node, event_type)


# ============================================================================ intake / triage
async def intake(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    deps = runtime.context
    await deps.repo.update_incident(state["incident_id"], status="investigating")
    await _emit(deps, state["incident_id"], "intake", "started", {"alert": state["alert"]})
    return {"status": "investigating", "round": 0}


async def triage(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    deps = runtime.context
    msgs = [SystemMessage(P.TRIAGE_SYSTEM.format(categories=P.categories_block())),
            HumanMessage(P.TRIAGE_USER.format(alert=P.alert_block(state["alert"]),
                                              services=", ".join(deps.known_services)))]
    try:
        out, usage = await structured_call(deps.models.fast, TriageOutput, msgs, node="triage")
        tri = as_dict(out)
    except Exception as e:  # noqa: BLE001 - degrade to "run everyone"
        log.warning("triage failed, falling back to all specialists: %s", e)
        usage = []
        tri = {"summary": state["alert"].get("title", ""), "severity": state["alert"].get("severity", "high"),
               "suspected_categories": [], "specialists": list(SPECIALISTS),
               "logs_focus": "errors and changes around the alert time",
               "database_focus": "connection, query and lock health", "knowledge_focus": state["alert"].get("title", "")}
        state_err = [{"node": "triage", "error": str(e)}]
    else:
        state_err = []
    # Guardrails: logs + knowledge always run (cheap and almost always relevant).
    chosen = [s for s in SPECIALISTS if s in set(tri["specialists"]) | {"logs", "knowledge"}]
    tri["specialists"] = chosen
    await _emit(deps, state["incident_id"], "triage", "completed", tri)
    return {"triage": tri, "llm_usage": usage, "errors": state_err}


def _specialist_sends(state: IncidentState, specialists: list[str], focus: dict[str, str], round_: int) -> list[Send]:
    prior = [{"specialist": f["specialist"], "summary": f["summary"]} for f in state.get("findings", [])]
    return [Send(SPECIALIST_NODE[s], SpecialistInput(
        incident_id=state["incident_id"], environment_id=state["environment_id"], alert=state["alert"],
        triage=state["triage"], specialist=s, round=round_, focus=focus.get(s) or "", prior_findings=prior))
        for s in specialists]


def dispatch_specialists(state: IncidentState) -> list[Send]:
    tri = state["triage"]
    focus = {"logs": tri.get("logs_focus"), "database": tri.get("database_focus"),
             "knowledge": tri.get("knowledge_focus")}
    return _specialist_sends(state, tri["specialists"], focus, round_=0)


# ============================================================================ specialists
def make_specialist(name: str):
    specs = tools_for(name)
    tool_schemas = [openai_schema(t) for t in specs]
    allowed = {t.name for t in specs}  # enforced by the executor, not just by what the model is shown

    async def specialist(payload: SpecialistInput, runtime: Runtime[AgentDeps]) -> dict:
        deps = runtime.context
        s = deps.settings
        iid, rnd = payload["incident_id"], payload["round"]
        node = SPECIALIST_NODE[name]
        await _emit(deps, iid, node, "started", {"round": rnd, "focus": payload["focus"]})
        prior = ""
        if payload["prior_findings"]:
            prior = "Findings so far from other specialists:\n" + "\n".join(
                f"- [{f['specialist']}] {f['summary']}" for f in payload["prior_findings"])
        msgs = [SystemMessage(P.SPECIALIST_SYSTEM[name] + P.UNTRUSTED_NOTE),
                HumanMessage(P.SPECIALIST_USER.format(alert=P.alert_block(payload["alert"]),
                                                      triage_summary=payload["triage"].get("summary", ""),
                                                      focus=payload["focus"] or "general investigation",
                                                      services=", ".join(deps.known_services), prior=prior))]
        usage: list[dict] = []
        calls: list[dict] = []
        evidence: list[dict] = []
        seen: dict[str, str] = {}  # (tool,args) -> evidence id, to detect redundant repeats
        executed = 0
        llm = deps.models.agent.bind_tools(tool_schemas)
        try:
            for _step in range(s.max_tool_calls_per_specialist + 1):
                t0 = time.perf_counter()
                ai: AIMessage = await ainvoke_with_retry(llm, msgs)
                usage.append(usage_record(node, ai, time.perf_counter() - t0))
                msgs.append(ai)
                if not ai.tool_calls:
                    break
                for tc in ai.tool_calls:
                    name_, args = tc.get("name"), tc.get("args")
                    rec = {"specialist": name, "round": rnd, "tool": name_, "args": args if isinstance(args, dict) else {}}
                    if executed >= s.max_tool_calls_per_specialist:
                        # Budget is enforced per individual call, including inside one batch.
                        rec.update(ok=False, error="tool call budget exhausted", error_type="budget_exceeded")
                        calls.append(rec)
                        msgs.append(ToolMessage("Tool budget exhausted; this call was NOT executed. Conclude now.",
                                                tool_call_id=tc["id"]))
                        continue
                    key = f"{name_}:{json.dumps(rec['args'], sort_keys=True, default=str)}"
                    if key in seen:
                        executed += 1
                        rec.update(ok=True, redundant=True, evidence_id=seen[key])
                        calls.append(rec)
                        msgs.append(ToolMessage(f"Duplicate call: identical to evidence_id={seen[key]}; reuse that "
                                                f"result.", tool_call_id=tc["id"], name=name_))
                        continue
                    executed += 1
                    eid = evidence_id(name, rnd, executed)
                    t1 = time.perf_counter()
                    result = None
                    try:
                        raw = await deps.tools.call(name_, args or {}, environment_id=payload["environment_id"],
                                                    incident_id=iid, allowed=allowed)
                        result = bound_json(raw)
                        content = tool_message(eid, result)
                        rec.update(ok=True)
                    except ToolError as e:  # bad args/unknown/not-allowed tool -> let the model self-correct
                        content = f"[evidence_id={eid}] ERROR ({e.kind}): {e}"
                        rec.update(ok=False, error=str(e), error_type=e.kind)
                    except Exception as e:  # noqa: BLE001 - tool backend failure
                        content = f"[evidence_id={eid}] ERROR (backend_error): {type(e).__name__}: {e}"
                        rec.update(ok=False, error=str(e), error_type="backend_error")
                    rec.update(evidence_id=eid, latency_ms=round((time.perf_counter() - t1) * 1000))
                    seen[key] = eid
                    calls.append(rec)
                    evidence.append({"id": eid, "specialist": name, "round": rnd, "tool": name_,
                                     "args": rec["args"], "ok": rec["ok"], "result": result,
                                     "error": rec.get("error")})
                    msgs.append(ToolMessage(content, tool_call_id=tc["id"], name=name_ if isinstance(name_, str) else ""))
                    await _emit(deps, iid, node, "tool_call", rec)
                if executed >= s.max_tool_calls_per_specialist:
                    break

            msgs.append(HumanMessage(P.FINDING_INSTRUCTION.format(categories=P.categories_block())))
            finding_out, u = await structured_call(deps.models.agent, FindingOutput, msgs, node=node)
            usage += u
            finding = {"specialist": name, "round": rnd, "status": "ok", **as_dict(finding_out)}
            errors: list[dict] = []
        except Exception as e:  # noqa: BLE001 - never let one specialist sink the incident
            log.exception("%s failed", node)
            finding = {"specialist": name, "round": rnd, "status": "failed", "summary": f"{name} specialist failed: {e}",
                       "evidence": [], "suspected_root_causes": [], "ruled_out": [], "confidence": 0.0}
            errors = [{"node": node, "round": rnd, "error": f"{type(e).__name__}: {e}"}]
        await _emit(deps, iid, node, "completed", {"round": rnd, "finding": finding, "tool_calls": len(calls)})
        return {"findings": [finding], "tool_calls": calls, "evidence": evidence, "llm_usage": usage,
                "errors": errors}

    specialist.__name__ = SPECIALIST_NODE[name]
    return specialist


# ============================================================================ synthesis
async def synthesize(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    deps = runtime.context
    rnd = state.get("round", 0)
    findings_txt = "\n\n".join(
        f"[{f['specialist']}{' - REFERENCE ONLY, not evidence' if f['specialist'] == 'knowledge' else ''}"
        f" | round {f['round']} | confidence {f.get('confidence', 0):.2f} | {f['status']}]\n"
        f"Summary: {f['summary']}\nEvidence:\n" + "\n".join(_fmt_evidence(e) for e in f.get("evidence", [])) +
        (f"\nRuled out: {', '.join(f.get('ruled_out', []))}" if f.get("ruled_out") else "") +
        f"\nSuspects: {', '.join(f.get('suspected_root_causes', []))}"
        for f in state.get("findings", []))
    msgs = [SystemMessage(P.SYNTHESIS_SYSTEM.format(categories=P.categories_block())),
            HumanMessage(P.SYNTHESIS_USER.format(alert=P.alert_block(state["alert"]), round=rnd,
                                                 findings=findings_txt or "(no findings)",
                                                 evidence_index=evidence_index(state.get("evidence", [])),
                                                 gate_feedback=gate_feedback(state),
                                                 remediation_so_far=remediation_so_far(state)))]
    try:
        out, usage = await structured_call(deps.models.synthesis, DiagnosisOutput, msgs, node="synthesize")
        diag, errors = as_dict(out), []
    except Exception as e:  # noqa: BLE001
        usage, errors = [], [{"node": "synthesize", "error": str(e)}]
        diag = {"root_cause_category": RootCause.UNKNOWN.value, "root_cause": "Synthesis failed",
                "culprit_service": state["alert"].get("service", ""), "evidence": [], "confidence": 0.0,
                "alternative_hypotheses": [], "needs_more_investigation": False, "follow_ups": []}
    assessment = assess(diag, state.get("findings", []), state.get("evidence", []),
                        confidence_threshold=deps.settings.confidence_threshold)
    goto = route_after_synthesis(diag, assessment, rnd, deps)
    await _emit(deps, state["incident_id"], "synthesize", "completed",
                {"round": rnd, "diagnosis": diag, "assessment": assessment, "next": goto})
    return Command(update={"diagnosis": diag, "assessment": assessment, "llm_usage": usage, "errors": errors},
                   goto=goto)


def evidence_index(evidence: list[dict]) -> str:
    """Citable tool results (current incident, investigating specialists), one line each."""
    rows = [f"- {e['id']}: {e['tool']}({json.dumps(e.get('args') or {}, default=str)}) [{e['specialist']}]"
            for e in current_evidence(evidence).values()]
    return "\n".join(rows) or "(none)"


def gate_feedback(state: IncidentState) -> str:
    """Why the previous diagnosis was refused by the evidence gate (same feedback the gated baseline gets)."""
    a = state.get("assessment") or {}
    if not a or a.get("sufficient") or not a.get("reasons"):
        return ""
    return ("\nYour previous diagnosis was refused by the evidence gate: " + "; ".join(a["reasons"]) +
            ".\nFix this: cite records that directly show the cause, and copy values exactly as the tool "
            "returned them (do not put derived ratios or rounded figures in `value`).\n")


def remediation_so_far(state: IncidentState) -> str:
    done = [r for r in state.get("action_results", []) if r.get("status") in ("succeeded", "failed", "unknown")]
    if not done:
        return ""
    v = state.get("verification") or {}
    acts = "; ".join(f"{r['action']}({json.dumps(r.get('params') or {})}) -> {r['status']}" for r in done)
    return (f"\nRemediation already executed: {acts}.\nHealth check afterwards: state={v.get('state')}, "
            f"error_rate_pct={v.get('error_rate_pct')}, note={v.get('note')}.\nSymptoms persist: identify any "
            f"remaining, independent cause with new evidence. Do not repeat actions that already succeeded.")


def _fmt_evidence(e) -> str:
    if isinstance(e, dict):
        return f"  - [{e.get('evidence_id')}] {e.get('observation')}"
    return f"  - {e}"


def route_after_synthesis(diag: dict, assessment: dict, rnd: int, deps: AgentDeps) -> str:
    """Deterministic decision gate (never 'out of rounds, so remediate anyway'):

    * evidence sufficient                       -> plan_remediation (unless the model asks for more and budget remains)
    * evidence insufficient and rounds remain   -> next_round
    * evidence insufficient and budget exhausted -> escalate (no automated remediation)
    """
    rounds_left = rnd + 1 < deps.settings.max_investigation_rounds
    if assessment["sufficient"]:
        wants_more = diag.get("needs_more_investigation") and any(
            f["specialist"] in SPECIALIST_NODE for f in diag.get("follow_ups", []))
        return "next_round" if (wants_more and rounds_left) else "plan_remediation"
    return "next_round" if rounds_left else "escalate"


async def next_round(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    await _emit(runtime.context, state["incident_id"], "next_round", "started",
                {"round": state.get("round", 0) + 1, "follow_ups": state["diagnosis"].get("follow_ups", [])})
    return {"round": state.get("round", 0) + 1}


def dispatch_follow_ups(state: IncidentState) -> list[Send]:
    focus: dict[str, str] = {}
    for f in state["diagnosis"].get("follow_ups", []):
        if f["specialist"] in SPECIALIST_NODE:
            focus[f["specialist"]] = (focus.get(f["specialist"], "") + " " + f["question"]).strip()
    if not focus:  # gate wants more evidence but the model gave no questions: ask the investigators
        d = state["diagnosis"]
        gaps = "; ".join((state.get("assessment") or {}).get("reasons", []))
        q = (f"Find concrete tool evidence that confirms or rules out '{d['root_cause_category']}' "
             f"({d['root_cause']}). Gaps: {gaps}")
        focus = {"logs": q, "database": q}
    return _specialist_sends(state, list(focus), focus, round_=state["round"])


# ============================================================================ escalation
async def escalate(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    """Safe exit when evidence is insufficient: page a human, take no technical action."""
    deps = runtime.context
    a = state.get("assessment") or {}
    reason = "; ".join(a.get("reasons", [])) or "insufficient verified evidence"
    plan = [{"action": "escalate",
             "params": {"team": "sre-oncall", "reason": f"Automated diagnosis not verified: {reason}"},
             "rationale": "Evidence gate failed after the investigation budget was spent; no disruptive action.",
             "risk": action_risk("escalate"), "requires_approval": False}]
    await _emit(deps, state["incident_id"], "escalate", "escalated", {"reasons": a.get("reasons", [])})
    return {"remediation_plan": plan, "plan_history": plan, "outcome_path": "escalation"}


# ============================================================================ remediation
async def _runbook_remediation(deps: AgentDeps, environment_id: str, incident_id: str, d: dict) -> str:
    """Deterministic retrieval of runbook remediation guidance for the diagnosed category."""
    if d["root_cause_category"] == RootCause.UNKNOWN.value:
        return "(none)"
    query = f"{d['root_cause_category'].replace('_', ' ')} remediation {d['root_cause']}"
    try:
        res = await deps.tools.call("search_runbooks", {"query": query, "k": 4},
                                    environment_id=environment_id, incident_id=incident_id)
    except Exception as e:  # noqa: BLE001 - guidance is optional
        log.warning("runbook lookup failed: %s", e)
        return "(unavailable)"
    hits = [h for h in res.get("results", []) if h["section"].lower() in ("remediation", "diagnosis")]
    return "\n\n".join(f"### {h['title']} - {h['section']}\n{h['content']}" for h in hits[:2]) or "(none)"


async def propose_plan(deps: AgentDeps, *, incident_id: str, environment_id: str, alert: dict, diagnosis: dict,
                       findings: list[dict], evidence: list[dict], assessment: dict | None = None,
                       already_applied: list[dict] | None = None
                       ) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """LLM proposes actions; deterministic validation (catalog, ranges, grounding in observed tool
    output, implicated services) and the evidence-driven eligibility policy, with one repair round;
    risk always from the catalog. Shared by the graph and the benchmark baselines.
    Returns (plan, usage, errors, policy_rejections)."""
    d = diagnosis
    use_policy = deps.settings.remediation_policy_enabled
    confirmed = (assessment or {}).get("confirmed_causes") or []
    signals = signals_from(list(current_evidence(evidence).values()))
    if use_policy and confirmed:  # every confirmed cause's service may be targeted, not only the primary
        d = {**d, "confirmed_causes": [{"category": c["category"], "culprit": c.get("culprit"),
                                        "observed": c.get("signals")} for c in confirmed]}
    knowledge = "\n".join(f["summary"] for f in findings if f["specialist"] == "knowledge") or "(none)"
    ev_txt = "\n".join(f"- [{f['specialist']}]{_fmt_evidence(e)[3:]}" for f in findings
                       if f["specialist"] != "knowledge" for e in f.get("evidence", [])) or "(none)"
    observed = observed_text(evidence)
    allowed_services = {x for x in (alert.get("service"), d.get("culprit_service"),
                                    *(c.get("culprit") for c in confirmed)) if x in deps.known_services}
    runbook = await _runbook_remediation(deps, environment_id, incident_id, d)
    msgs = [SystemMessage(P.REMEDIATION_SYSTEM.format(actions=P.actions_block())),
            HumanMessage(P.REMEDIATION_USER.format(diagnosis=json.dumps(d, indent=1), knowledge=knowledge,
                                                   runbook=runbook, evidence=ev_txt,
                                                   services=", ".join(deps.known_services)))]
    errors: list[dict] = []
    usage: list[dict] = []
    proposed: list[dict] = []
    rejected: list[dict] = []
    try:
        for attempt in range(2):  # one repair round for invalid or ineligible actions
            out, u = await structured_call(deps.models.agent, RemediationOutput, msgs, node="plan_remediation")
            usage += u
            proposed = [as_dict(a) for a in out.actions]
            problems = {i: validate_action(a["action"], a["params"], deps.known_services, observed=observed,
                                           allowed_services=allowed_services)
                        for i, a in enumerate(proposed)}
            problems = {i: p for i, p in problems.items() if p}
            if use_policy and attempt == 0:
                _, rej = apply_policy([a for i, a in enumerate(proposed) if i not in problems], confirmed, signals,
                                      already_applied)
                for r in rej:
                    if "already planned" in r["reason"]:
                        continue  # extra steps are simply dropped; not a reason to re-plan
                    i = next(i for i, a in enumerate(proposed) if a["action"] == r["action"]
                             and a.get("params") == r.get("params"))
                    problems.setdefault(i, []).append(f"{r['action']} not eligible: {r['reason']}")
            if not problems:
                break
            await _emit(deps, incident_id, "plan_remediation", "invalid_plan", {"attempt": attempt, "problems": problems})
            if attempt == 0:
                msgs += [AIMessage(out.model_dump_json()),
                         HumanMessage("Fix these problems and return the full corrected plan:\n" +
                                      "\n".join(f"- {e}" for p in problems.values() for e in p))]
            else:  # still invalid: drop the bad actions rather than execute something malformed
                errors.append({"node": "plan_remediation", "error": f"dropped invalid actions: {problems}"})
                proposed = [a for i, a in enumerate(proposed) if i not in problems]
    except Exception as e:  # noqa: BLE001
        proposed = []
        errors.append({"node": "plan_remediation", "error": str(e)})
    if use_policy:
        proposed, rejected = apply_policy(proposed, confirmed, signals, already_applied)
        if rejected:
            await _emit(deps, incident_id, "plan_remediation", "policy_rejected", {"rejected": rejected})
    if not any(a["action"] != "escalate" for a in proposed):
        why = "; ".join(f"{r['action']}: {r['reason']}" for r in rejected) or d.get("root_cause", "")
        proposed = [a for a in proposed if a["action"] == "escalate"] or [
            {"action": "escalate", "params": {"team": "sre-oncall", "reason": f"No eligible automated remediation. {why}"},
             "rationale": "No safe automated remediation identified.",
             "justification": {"rule": "escalation is always allowed"}}]
    threshold = deps.settings.approval_risk_threshold
    plan = [{**a, "risk": action_risk(a["action"]), "requires_approval": requires_approval(a["action"], threshold)}
            for a in proposed]
    return plan, usage, errors, rejected


async def plan_remediation(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    deps = runtime.context
    applied = [r for r in state.get("action_results", []) if r.get("status") == "succeeded"]
    plan, usage, errors, rejected = await propose_plan(
        deps, incident_id=state["incident_id"], environment_id=state["environment_id"], alert=state["alert"],
        diagnosis=state["diagnosis"], findings=state.get("findings", []), evidence=state.get("evidence", []),
        assessment=state.get("assessment"), already_applied=applied)
    await _emit(deps, state["incident_id"], "plan_remediation", "completed", {"plan": plan, "rejected": rejected})
    only_escalation = all(a["action"] == "escalate" for a in plan)
    return {"remediation_plan": plan, "plan_history": plan, "policy_rejections": rejected,
            "outcome_path": "escalation" if only_escalation else "remediation", "llm_usage": usage, "errors": errors}


async def approval_gate(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    """Human-in-the-loop, persisted and bound to the exact plan (``plan_hash``).

    LangGraph re-runs this node from the top on resume (and after a crash), so everything is
    idempotent: an existing approval for the same plan hash is reused, and the pending->decided
    transition is atomic in the repository."""
    deps = runtime.context
    iid = state["incident_id"]
    plan = state["remediation_plan"]
    phash = plan_hash(plan)
    latest = await deps.repo.get_latest_approval(iid)
    same_plan = latest is not None and latest.get("plan_hash") == phash and latest["status"] != "superseded"

    context = approval_context(state)
    if not any(a["requires_approval"] for a in plan):
        appr = latest if same_plan else await deps.repo.create_approval(
            iid, plan, phash, status="auto_approved", approver="policy", approved_indices=list(range(len(plan))),
            comment="all actions below approval risk threshold", context=context)
        decision = _approval_view(appr)
        await _emit(deps, iid, "approval_gate", "auto_approved", decision)
        return {"approval": decision}

    if same_plan:
        appr = latest
    else:
        appr = await deps.repo.create_approval(iid, plan, phash, context=context)
        await deps.repo.update_incident(iid, status="awaiting_approval", remediation_plan=plan,
                                        root_cause_category=state["diagnosis"]["root_cause_category"],
                                        root_cause=state["diagnosis"]["root_cause"],
                                        confidence=state["diagnosis"]["confidence"])
        await _emit(deps, iid, "approval_gate", "approval_requested", {"plan": plan, "approval_id": appr["id"]})

    if appr["status"] == "pending":
        response = interrupt({
            "type": "approval_request", "incident_id": iid, "approval_id": appr["id"], "plan_hash": phash,
            "diagnosis": state["diagnosis"], "assessment": state.get("assessment"), "plan": plan,
            "instructions": "Resume with {'decision': 'approve'|'reject'|'partial', 'approved_indices': [...], "
                            "'approver': str, 'comment': str, 'approval_id': int, 'plan_hash': str}",
        })
        status, idx = normalize_decision(response, len(plan), plan_hash=phash, approval_id=appr["id"])
        decided = await deps.repo.decide_approval(
            appr["id"], status=status, approved_indices=idx,
            approver=str((response or {}).get("approver") or "unknown"), comment=(response or {}).get("comment"))
        appr = decided or await deps.repo.get_approval(appr["id"])  # None => decided concurrently/earlier
        await deps.repo.update_incident(iid, status="remediating")
        await _emit(deps, iid, "approval_gate", "decided", _approval_view(appr))
    return {"approval": _approval_view(appr)}


def approval_context(state: IncidentState) -> dict:
    """What the execution boundary needs to re-check eligibility: confirmed causes + current evidence."""
    return {"confirmed_causes": (state.get("assessment") or {}).get("confirmed_causes", []),
            "evidence": list(current_evidence(state.get("evidence", [])).values())}


def normalize_decision(response: dict | None, n_actions: int, *, plan_hash: str | None = None,
                       approval_id: int | None = None) -> tuple[str, list[int]]:
    """Fail closed: anything malformed is a rejection. Indices are de-duplicated and range-checked.
    When the expected binding is given, a decision for another approval/plan is a rejection."""
    response = response or {}
    if plan_hash is not None and response.get("plan_hash") != plan_hash:
        return "rejected", []
    if approval_id is not None and response.get("approval_id") != approval_id:
        return "rejected", []
    decision = response.get("decision")
    if decision == "approve":
        return "approved", list(range(n_actions))
    if decision == "partial":
        raw = response.get("approved_indices") or []
        idx = sorted({i for i in raw if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < n_actions})
        if not idx or len(idx) != len(raw):  # duplicates / out-of-range / non-int => reject the whole decision
            return "rejected", []
        return "partial", idx
    return "rejected", []


def _approval_view(appr: dict) -> dict:
    return {"approval_id": appr["id"], "plan_hash": appr["plan_hash"], "decision": appr["status"],
            "approver": appr.get("approver"), "comment": appr.get("comment"),
            "approved_indices": list(appr.get("approved_indices") or [])}


async def execute_remediation(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    """Runs approved actions through the execution policy, which re-validates the stored approval."""
    deps = runtime.context
    iid = state["incident_id"]
    plan = state["remediation_plan"]
    appr = state["approval"]
    results = []
    for i in sorted(set(appr["approved_indices"])):
        a = plan[i]
        try:
            r = await deps.remediation.execute(incident_id=iid, approval_id=appr["approval_id"], action_index=i,
                                               action=a["action"], params=a.get("params", {}))
        except AuthorizationError as e:
            r = {"status": "rejected", "error": str(e)}
        results.append({"index": i, "action": a["action"], "params": a.get("params", {}), "risk": a["risk"], **r})
        await _emit(deps, iid, "execute_remediation", "action_executed", results[-1])
        if r.get("status") != "succeeded" and RISK_ORDER[a["risk"]] >= RISK_ORDER["medium"]:
            break  # stop the sequence after a failed disruptive step
    if appr["decision"] in ("approved", "partial", "auto_approved"):
        await deps.remediation.consume(appr["approval_id"])
    return {"action_results": results}


async def verify(state: IncidentState, runtime: Runtime[AgentDeps]) -> Command:
    deps = runtime.context
    executed = [r for r in state.get("action_results", []) if r.get("status") == "succeeded"
                and r["action"] != "escalate"]
    service = state["alert"].get("service") or state["diagnosis"].get("culprit_service", "")
    if not executed:
        note = ("escalated to humans; no technical remediation" if state.get("outcome_path") == "escalation"
                else "no remediation executed")
        v = {"healthy": False, "service": service, "note": note}
    else:
        try:
            v = await deps.tools.check_health(service, environment_id=state["environment_id"],
                                              incident_id=state["incident_id"])
        except Exception as e:  # noqa: BLE001
            v = {"healthy": False, "service": service, "note": f"health check failed: {e}"}
    goto = "report"
    if (executed and not v.get("healthy") and state.get("recovery_cycles", 0) < deps.settings.max_recovery_cycles
            and v.get("state") in ("partially_recovered", "degraded")):
        goto = "recover"  # bounded: re-investigate, then gate + policy + a fresh approval, else escalate
    await _emit(deps, state["incident_id"], "verify", "completed", {**v, "next": goto})
    return Command(update={"verification": v}, goto=goto)


async def recover(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    cycles = state.get("recovery_cycles", 0) + 1
    await _emit(runtime.context, state["incident_id"], "recover", "started",
                {"cycle": cycles, "verification": state.get("verification")})
    return {"recovery_cycles": cycles, "round": state.get("round", 0) + 1}


def dispatch_recovery(state: IncidentState) -> list[Send]:
    v = state.get("verification") or {}
    done = ", ".join(r["action"] for r in state.get("action_results", []) if r.get("status") == "succeeded")
    q = (f"Remediation ({done}) was executed but the service is still {v.get('state')} "
         f"(error_rate_pct={v.get('error_rate_pct')}). Look for a remaining, independent cause; check signals "
         f"you have not checked yet.")
    return _specialist_sends(state, ["logs", "database"], {"logs": q, "database": q}, round_=state["round"])


# ============================================================================ report
def final_status(state: IncidentState) -> str:
    """resolved: verified healthy. unresolved: a human rejected the plan (manual handling).
    escalated: anything else - insufficient evidence, failed/partial remediation. Escalation
    is a hand-off to humans, never counted as technical recovery."""
    if (state.get("verification") or {}).get("healthy"):
        return "resolved"
    if (state.get("approval") or {}).get("decision") == "rejected":
        return "unresolved"
    return "escalated"


def _evidence_line(e, records: dict[str, dict]) -> str:
    if not isinstance(e, dict):
        return f"- {e}"
    rec = records.get(e.get("evidence_id"))
    src = (f"`{rec['tool']}({json.dumps(rec['args'], default=str)})`" if rec else "**unverified reference**")
    return f"- [{e.get('evidence_id')}] {e.get('observation')} - {src}"


def _render_report(state: IncidentState, summary: str, metrics: dict) -> str:
    d, a, v = state["diagnosis"], state.get("approval", {}), state.get("verification", {})
    records = {r["id"]: r for r in state.get("evidence", [])}
    asm = state.get("assessment") or {}
    lines = [f"# Incident Report: {state['alert'].get('title')}", "",
             f"**Status:** {final_status(state).upper()}  ",
             f"**Severity:** {state.get('triage', {}).get('severity', state['alert'].get('severity'))}  ",
             f"**Service:** {state['alert'].get('service')}  ",
             f"**Incident ID:** {state['incident_id']}", "",
             "## Executive summary", summary, "",
             "## Root cause",
             f"**Category:** `{d['root_cause_category']}` (confidence {d['confidence']:.0%})  ",
             f"**Culprit:** {d.get('culprit_service')}", "", d["root_cause"], "",
             "### Evidence (cited tool results)", *[_evidence_line(e, records) for e in d.get("evidence", [])], "",
             "### Evidence gate",
             f"Sufficient: **{asm.get('sufficient')}**; verified references: {', '.join(asm.get('verified_evidence', [])) or 'none'}"
             f"; citation validity {asm.get('groundedness', 0):.0%} (consistency of cited values, not proof of truth)",
             *[f"- {r}" for r in asm.get("reasons", [])],
             *[f"- observed signal {x}" for x in asm.get("support_signals", [])], ""]
    if asm.get("confirmed_causes"):
        lines += ["### Confirmed causes",
                  *[f"- `{c['category']}` ({c.get('culprit')}): {'; '.join(c.get('signals', []))} "
                    f"[{', '.join(c.get('evidence_ids', []))}]" for c in asm["confirmed_causes"]], ""]
    if d.get("alternative_hypotheses"):
        lines += ["### Alternatives considered",
                  *[f"- `{h['category']}`: {h['why_less_likely']}" for h in d["alternative_hypotheses"]], ""]
    lines += ["## Investigation"]
    for f in state.get("findings", []):
        lines.append(f"- **{f['specialist']}** (round {f['round']}, {f['status']}): {f['summary']}")
    lines += ["", "## Remediation",
              f"Approval: **{a.get('decision', 'n/a')}** by {a.get('approver', 'n/a')}"
              + (f" - _{a['comment']}_" if a.get("comment") else ""), "",
              "### Planned actions (all cycles) and policy justification",
              "| Action | Params | Risk | Justified by |", "|---|---|---|---|"]
    for p in state.get("plan_history") or state.get("remediation_plan", []):
        j = p.get("justification") or {}
        lines.append(f"| `{p['action']}` | `{json.dumps(p.get('params', {}))}` | {p['risk']} | "
                     f"{j.get('observed') or j.get('rule') or '-'} {j.get('evidence_ids') or ''} |")
    lines += ["", "### Executed", "| Action | Params | Result |", "|---|---|---|"]
    for r in state.get("action_results", []):
        lines.append(f"| `{r['action']}` | `{json.dumps(r.get('params', {}))}` | {r.get('status')} |")
    if state.get("policy_rejections"):
        lines += ["", "### Refused by the remediation policy",
                  *[f"- `{r['action']}` {json.dumps(r.get('params', {}))}: {r['reason']}"
                    for r in state["policy_rejections"]]]
    lines += ["", "## Verification", f"Healthy: **{v.get('healthy')}** ({v.get('state', 'n/a')}) - {v.get('note', '')}",
              *([f"- adverse effect: {x}" for x in v.get("adverse_effects") or []]),
              f"Recovery cycles: {state.get('recovery_cycles', 0)}", "",
              "## Agent metrics",
              f"- Tool calls: {metrics['tool_calls']} ({metrics['tool_errors']} errors)",
              f"- LLM calls: {metrics['llm_calls']}, tokens in/out: {metrics['input_tokens']}/{metrics['output_tokens']}",
              f"- Investigation rounds: {metrics['rounds']}",
              f"- Estimated cost: ${metrics['cost_usd']}"]
    if state.get("errors"):
        lines += ["", "## Errors during run", *[f"- {e['node']}: {e['error']}" for e in state["errors"]]]
    return "\n".join(lines)


async def report(state: IncidentState, runtime: Runtime[AgentDeps]) -> dict:
    deps = runtime.context
    iid = state["incident_id"]
    d = state["diagnosis"]
    report_usage: list[dict] = []
    try:
        t0 = time.perf_counter()
        ai = await ainvoke_with_retry(deps.models.fast, [
            SystemMessage(P.REPORT_SUMMARY_SYSTEM),
            HumanMessage(json.dumps({"alert": state["alert"], "diagnosis": d, "actions": state.get("action_results", []),
                                     "verification": state.get("verification")}, default=str))])
        report_usage.append(usage_record("report", ai, time.perf_counter() - t0))
        summary = ai.content if isinstance(ai.content, str) else str(ai.content)
    except Exception as e:  # noqa: BLE001 - report must always be produced
        summary = f"{d['root_cause']} (summary generation failed: {e})"
    usage = list(state.get("llm_usage", [])) + report_usage
    calls = state.get("tool_calls", [])
    incident = await deps.repo.get_incident(iid)
    created = incident["created_at"] if incident else datetime.now(timezone.utc)
    metrics = {
        "tool_calls": len(calls), "tool_errors": sum(not c.get("ok") for c in calls),
        "tools_used": sorted({c["tool"] for c in calls}),
        "llm_calls": len(usage), "input_tokens": sum(u["input_tokens"] for u in usage),
        "output_tokens": sum(u["output_tokens"] for u in usage),
        "llm_latency_ms": sum(u["latency_ms"] for u in usage),
        "rounds": state.get("round", 0) + 1, "cost_usd": cost_usd(usage, deps.settings),
        "wall_clock_s": round((datetime.now(timezone.utc) - created).total_seconds(), 1),
        "errors": len(state.get("errors", [])),
    }
    md = _render_report(state, summary.strip(), metrics)
    status = final_status(state)
    healthy = status == "resolved"
    await deps.repo.update_incident(
        iid, status=status, triage=state.get("triage"),
        findings=state.get("findings"), root_cause_category=d["root_cause_category"], root_cause=d["root_cause"],
        confidence=d["confidence"], remediation_plan=state.get("remediation_plan"),
        verification=state.get("verification"), report_md=md, metrics=metrics,
        resolved_at=datetime.now(timezone.utc) if healthy else None)
    await _emit(deps, iid, "report", "completed", {"metrics": metrics})
    return {"report_md": md, "status": status, "llm_usage": report_usage}
