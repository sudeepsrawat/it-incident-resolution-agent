"""Assembles the LangGraph state machine."""
from __future__ import annotations

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from incident_agent.graph import nodes as N
from incident_agent.graph.state import SPECIALISTS, AgentDeps, IncidentState, SpecialistInput
from incident_agent.llm import TRANSIENT_ERRORS

# Node-level retries cover failures that escape in-node handling (e.g. DB hiccups while persisting).
DB_RETRY = RetryPolicy(max_attempts=3, initial_interval=1.0, backoff_factor=2.0,
                       retry_on=(*TRANSIENT_ERRORS, OSError))
LLM_NODE_RETRY = RetryPolicy(max_attempts=2, initial_interval=2.0, retry_on=TRANSIENT_ERRORS)


def build_graph() -> StateGraph:
    g = StateGraph(IncidentState, context_schema=AgentDeps)

    g.add_node("intake", N.intake, retry_policy=DB_RETRY)
    g.add_node("triage", N.triage, retry_policy=LLM_NODE_RETRY)
    for s in SPECIALISTS:
        g.add_node(N.SPECIALIST_NODE[s], N.make_specialist(s), input_schema=SpecialistInput,
                   retry_policy=LLM_NODE_RETRY)
    g.add_node("synthesize", N.synthesize, retry_policy=LLM_NODE_RETRY,
               destinations=("next_round", "plan_remediation", "escalate"))
    g.add_node("next_round", N.next_round)
    g.add_node("plan_remediation", N.plan_remediation, retry_policy=LLM_NODE_RETRY)
    g.add_node("escalate", N.escalate)
    g.add_node("approval_gate", N.approval_gate, retry_policy=DB_RETRY)
    g.add_node("execute_remediation", N.execute_remediation, retry_policy=DB_RETRY)  # safe: idempotent
    g.add_node("verify", N.verify, destinations=("report", "recover"))
    g.add_node("recover", N.recover)
    g.add_node("report", N.report, retry_policy=DB_RETRY)

    g.add_edge(START, "intake")
    g.add_edge("intake", "triage")
    specialist_nodes = list(N.SPECIALIST_NODE.values())
    g.add_conditional_edges("triage", N.dispatch_specialists, specialist_nodes)
    for node in specialist_nodes:
        g.add_edge(node, "synthesize")
    # synthesize routes itself via Command(goto=...): next_round | plan_remediation | escalate
    g.add_conditional_edges("next_round", N.dispatch_follow_ups, specialist_nodes)
    g.add_edge("plan_remediation", "approval_gate")
    g.add_edge("escalate", "approval_gate")  # escalation-only plan: low risk, auto-approved by policy
    g.add_edge("approval_gate", "execute_remediation")
    g.add_edge("execute_remediation", "verify")
    # verify routes itself: report, or (incomplete recovery, budget left) recover -> re-investigate
    g.add_conditional_edges("recover", N.dispatch_recovery, specialist_nodes)
    g.add_edge("report", END)
    return g


def compile_graph(checkpointer=None):
    return build_graph().compile(checkpointer=checkpointer, name="incident-resolution-agent")
