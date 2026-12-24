"""Graph state and the structured-output schemas the LLM nodes produce."""
from __future__ import annotations

import operator
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

from incident_agent.config import Settings
from incident_agent.llm import Models
from incident_agent.persistence.repository import Repository
from incident_agent.remediation import RemediationExecutor
from incident_agent.simulation.taxonomy import ACTION_CATALOG, RootCause
from incident_agent.tools.executor import ToolExecutor

Specialist = Literal["logs", "database", "knowledge"]
SPECIALISTS: tuple[str, ...] = ("logs", "database", "knowledge")


# --------------------------------------------------------------------------- state
class IncidentState(TypedDict, total=False):
    incident_id: str
    environment_id: str
    alert: dict
    status: str
    round: int
    triage: dict
    findings: Annotated[list[dict], operator.add]
    tool_calls: Annotated[list[dict], operator.add]
    evidence: Annotated[list[dict], operator.add]  # one record per executed tool call, id-addressable
    llm_usage: Annotated[list[dict], operator.add]
    errors: Annotated[list[dict], operator.add]
    diagnosis: dict
    assessment: dict          # deterministic evidence check of the diagnosis
    outcome_path: str         # "remediation" | "escalation"
    remediation_plan: list[dict]
    policy_rejections: list[dict]  # proposed actions the eligibility policy refused, with reasons
    plan_history: Annotated[list[dict], operator.add]  # every plan item proposed, across recovery cycles
    recovery_cycles: int           # re-investigations after an incomplete recovery
    approval: dict
    action_results: Annotated[list[dict], operator.add]
    verification: dict
    report_md: str


class SpecialistInput(TypedDict):
    """Payload sent (via ``Send``) to one specialist for one investigation round."""
    incident_id: str
    environment_id: str
    alert: dict
    triage: dict
    specialist: str
    round: int
    focus: str
    prior_findings: list[dict]


@dataclass
class AgentDeps:
    """Runtime dependencies (LangGraph ``context``); never checkpointed."""
    settings: Settings
    repo: Repository
    tools: ToolExecutor
    models: Models
    remediation: RemediationExecutor
    known_services: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- LLM output schemas
class TriageOutput(BaseModel):
    summary: str = Field(description="One or two sentence restatement of the incident.")
    severity: Literal["low", "medium", "high", "critical"]
    suspected_categories: list[RootCause] = Field(description="Up to 3 plausible root-cause categories.",
                                                  max_length=3)
    specialists: list[Specialist] = Field(description="Which specialists to run.")
    logs_focus: str = Field(description="What the log/infra specialist should look for.")
    database_focus: str = Field(description="What the database specialist should look for ('' if not needed).")
    knowledge_focus: str = Field(description="Search query for runbooks / past incidents.")


class EvidenceItem(BaseModel):
    evidence_id: str = Field(description="The evidence_id of the tool result this observation comes from, e.g. 'D0.2'.")
    observation: str = Field(description="The concrete observation (metric value, log message, pid, version). "
                                         "Numbers must be copied exactly from the tool result.")
    field: str | None = Field(None, description="Optional path of the value in the tool result, e.g. "
                                                "'cpu_pct.last' or 'blocking_pids[0].pid'.")
    value: str | None = Field(None, description="Optional exact value found at `field`.")


class FindingOutput(BaseModel):
    summary: str = Field(description="What you found, in 2-4 sentences. Cite concrete numbers/log lines.")
    evidence: list[EvidenceItem] = Field(description="Observations, each citing the evidence_id it came from.")
    suspected_root_causes: list[RootCause] = Field(description="Categories consistent with your evidence.",
                                                   max_length=3)
    ruled_out: list[str] = Field(default_factory=list, description="Things you checked that look healthy.")
    confidence: float = Field(ge=0, le=1)


class FollowUp(BaseModel):
    specialist: Specialist
    question: str


class Alternative(BaseModel):
    category: RootCause
    why_less_likely: str


class CauseClaim(BaseModel):
    category: RootCause
    culprit: str = Field(description="The specific faulty component (service, pid, table, domain, dependency).")
    evidence_ids: list[str] = Field(description="evidence_ids of tool results showing this cause.")


class DiagnosisOutput(BaseModel):
    root_cause_category: RootCause
    root_cause: str = Field(description="Specific root cause: what failed, where, and why.")
    culprit_service: str = Field(description=(
        "The most specific component at fault, as precise as the evidence allows: the alerting service only if "
        "the fault is inside it; otherwise the actual culprit, e.g. an external dependency name, a database "
        "replica, or a blocking DB session ('pid 4242'). Use 'unknown' when the root cause is unknown."))
    evidence: list[EvidenceItem] = Field(description="Supporting observations, each citing an evidence_id shown "
                                                     "in the findings.")
    additional_causes: list[CauseClaim] = Field(
        default_factory=list, max_length=2,
        description="Other INDEPENDENT faults that are also active now, each with its own evidence. "
                    "Leave empty unless the evidence shows a second, separate problem.")
    confidence: float = Field(ge=0, le=1)
    alternative_hypotheses: list[Alternative] = Field(default_factory=list, max_length=3)
    needs_more_investigation: bool
    follow_ups: list[FollowUp] = Field(default_factory=list, max_length=3)


ActionName = Literal[tuple(ACTION_CATALOG)]  # type: ignore[valid-type]


class ProposedAction(BaseModel):
    action: ActionName  # type: ignore[valid-type]
    params: dict[str, str] = Field(description="Action parameters as strings, keyed by parameter name.")
    rationale: str


class RemediationOutput(BaseModel):
    actions: list[ProposedAction] = Field(max_length=4, description="Ordered remediation steps (most targeted first).")


def as_dict(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")
