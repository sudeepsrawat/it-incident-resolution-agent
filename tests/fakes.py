"""Scripted chat model for deterministic graph tests (no Ollama needed)."""
from __future__ import annotations

import itertools
import json
import re
from typing import Any, Callable

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, PrivateAttr

from incident_agent.graph.state import (
    DiagnosisOutput, FindingOutput, RemediationOutput, TriageOutput,
)
from incident_agent.simulation.environment import load_scenario
from incident_agent.tools.catalog import TOOLS_BY_NAME

_ids = itertools.count()


class FakeChatModel(BaseChatModel):
    """``tool_policy(messages, tool_names) -> AIMessage``; ``structured(schema, messages) -> BaseModel``."""

    tool_policy: Callable[[list[BaseMessage], list[str]], AIMessage]
    structured: Callable[[type[BaseModel], list[BaseMessage]], BaseModel]
    _bound: list[str] = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake"

    def bind_tools(self, tools, **kwargs):  # type: ignore[override]
        clone = self.model_copy()
        clone._bound = [t["function"]["name"] for t in tools]
        return clone

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        msg = self.tool_policy(messages, self._bound)
        msg.usage_metadata = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def with_structured_output(self, schema, *, method="json_schema", include_raw=False, **kwargs):  # type: ignore[override]
        def run(messages):
            parsed = self.structured(schema, messages)
            raw = AIMessage(content=parsed.model_dump_json(),
                            usage_metadata={"input_tokens": 200, "output_tokens": 50, "total_tokens": 250})
            return {"raw": raw, "parsed": parsed, "parsing_error": None} if include_raw else parsed

        return RunnableLambda(run)


def _tool_evidence_ids(messages) -> list[str]:
    ids = []
    for m in messages:
        if isinstance(m, ToolMessage) and "ERROR" not in m.content:
            ids += re.findall(r"\[evidence_id=([A-Z]\d+\.\d+)\]", m.content)
    return ids


def _cited_ids(messages) -> list[str]:
    text = " ".join(m.content for m in messages if isinstance(m.content, str))
    return sorted(set(re.findall(r"\[([LD]\d+\.\d+)\]", text)))


def oracle_models(scenario_id: str, *, first_confidence: float = 0.9, failing_tool: str | None = None,
                  call_unknown_tool: bool = False, plan_override: list[dict] | None = None,
                  diagnosis_category: str | None = None, tool_batch: list[dict] | None = None,
                  diagnosis_sequence: list[str] | None = None, plan_sequence: list[list[dict]] | None = None):
    """Fake models that 'know' the ground truth of a scenario: they test the plumbing, not intelligence."""
    from incident_agent.llm import Models

    sc = load_scenario(scenario_id)
    gt = sc["ground_truth"]
    state = {"synth_calls": 0, "plan_calls": 0}

    def tool_policy(messages: list[BaseMessage], bound: list[str]) -> AIMessage:
        n_tool_msgs = sum(isinstance(m, ToolMessage) for m in messages)
        if not bound:
            return AIMessage(content="Summary: the incident was handled.")
        if n_tool_msgs == 0:
            if tool_batch is not None:
                return AIMessage(content="", tool_calls=[{**c, "id": f"c{next(_ids)}"} for c in tool_batch])
            if call_unknown_tool:
                return AIMessage(content="", tool_calls=[{"name": "nonexistent_tool", "args": {}, "id": f"c{next(_ids)}"}])
            wanted = [t for t in gt["expected_tools"] if t in bound] or bound[:1]
            calls = []
            for t in wanted[:2]:
                args: dict[str, Any] = {}
                fields = TOOLS_BY_NAME[t].args_schema.model_fields
                if "service" in fields and fields["service"].is_required():
                    args["service"] = sc["alert"]["service"]
                if "query" in fields:
                    args["query"] = sc["alert"]["title"]
                if failing_tool == t:
                    args["service"] = 12345  # invalid type -> ToolError
                calls.append({"name": t, "args": args, "id": f"c{next(_ids)}"})
            return AIMessage(content="", tool_calls=calls)
        return AIMessage(content="I have gathered the evidence.")

    def structured(schema, messages):
        if schema is TriageOutput:
            return TriageOutput(summary=sc["alert"]["title"], severity="high",
                                suspected_categories=[gt["root_cause_category"]],
                                specialists=["logs", "database", "knowledge"], logs_focus="errors",
                                database_focus="db health", knowledge_focus=sc["alert"]["title"])
        if schema is FindingOutput:
            ids = _tool_evidence_ids(messages)
            return FindingOutput(summary="observed symptoms",
                                 evidence=[{"evidence_id": i, "observation": "observed in tool output"} for i in ids],
                                 suspected_root_causes=gt["accepted_categories"][:3] if ids else [],
                                 confidence=0.8 if ids else 0.2)
        if schema is DiagnosisOutput:
            state["synth_calls"] += 1
            conf = first_confidence if state["synth_calls"] == 1 else 0.9
            cat = diagnosis_category or gt["root_cause_category"]
            if diagnosis_sequence:
                cat = diagnosis_sequence[min(state["synth_calls"], len(diagnosis_sequence)) - 1]
            return DiagnosisOutput(
                root_cause_category=cat, root_cause=gt["root_cause"],
                culprit_service=gt["culprit_service"],
                evidence=[{"evidence_id": i, "observation": "cited"} for i in _cited_ids(messages)], confidence=conf,
                needs_more_investigation=conf < 0.6,
                follow_ups=[{"specialist": "database", "question": "check locks"}] if conf < 0.6 else [])
        if schema is RemediationOutput:
            state["plan_calls"] += 1
            if plan_sequence:
                return RemediationOutput(actions=plan_sequence[min(state["plan_calls"], len(plan_sequence)) - 1])
            if plan_override is not None:
                return RemediationOutput(actions=plan_override)
            fix = gt["fix_actions"][0]
            params = {k: str(v) for k, v in fix.items() if k != "action"}
            from incident_agent.simulation.taxonomy import ACTION_CATALOG
            for p in ACTION_CATALOG[fix["action"]].params:
                params.setdefault(p, sc["alert"]["service"] if p == "service" else "300")
            return RemediationOutput(actions=[{"action": fix["action"], "params": params, "rationale": "runbook"}])
        raise AssertionError(f"unexpected schema {schema}")

    m = FakeChatModel(tool_policy=tool_policy, structured=structured)
    return Models(agent=m, fast=m, synthesis=m), state
