"""Execution policy: the single boundary through which every remediation action runs.

No caller is trusted - not the graph, not the API, not an MCP client, not the model.
Every execution must reference a persisted approval, and the policy re-checks it:

* the approval belongs to this incident and is the incident's latest one (not stale/superseded),
* it was decided (approved / partial / auto_approved) and not yet consumed,
* the stored plan still hashes to the approved ``plan_hash`` (plan not modified after approval),
* the requested ``action`` and ``params`` are exactly the approved plan item at ``action_index``,
  and that index was approved,
* ``auto_approved`` (policy) approvals only cover actions below the approval risk threshold,
* the action exists in the catalog (unknown actions fail closed),
* the action is *eligible*: it addresses a confirmed cause and its operational prerequisite is
  present in the evidence stored with the approval (``incident_agent.policy``).

The approval check and the reservation of the execution are atomic per incident, so a
concurrent re-plan cannot supersede an approval between the check and the side effect.

Executions are idempotent: each (incident, plan, index) has a stable ``execution_id`` with a
unique constraint. A retry after a crash re-uses the recorded outcome instead of repeating the
side effect. An attempt still ``started`` within its lease is *in progress* (another executor is
running it); one whose lease expired without an outcome is ``unknown`` and is never blindly re-run
(it needs reconciliation by a human).

Remediation is never exposed over MCP (the MCP server is investigation-only).
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

from incident_agent.config import Settings
from incident_agent.persistence.repository import Repository
from incident_agent.policy import eligibility
from incident_agent.signals import signals_from
from incident_agent.simulation.environment import load_scenario
from incident_agent.simulation.taxonomy import ACTION_CATALOG, action_risk, requires_approval

log = logging.getLogger(__name__)

EXECUTABLE_STATUSES = {"approved", "partial", "auto_approved"}


class AuthorizationError(Exception):
    """The requested execution is not covered by a valid approval. Nothing was executed."""


def canonical_plan(plan: list[dict]) -> list[dict]:
    return [{"action": a["action"], "params": {str(k): str(v) for k, v in sorted((a.get("params") or {}).items())}}
            for a in plan]


def plan_hash(plan: list[dict]) -> str:
    blob = json.dumps(canonical_plan(plan), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def execution_id(incident_id: str, phash: str, index: int) -> str:
    return f"{incident_id}:{phash[:16]}:{index}"


class RemediationExecutor:
    def __init__(self, repo: Repository, settings: Settings, effect: Any | None = None):
        self.repo = repo
        self.settings = settings
        # The side effect itself. Simulated by default; injectable for fault-injection tests.
        self.effect = effect or apply_simulated_action

    async def _reject(self, incident_id: str, reason: str, detail: dict) -> None:
        try:
            await self.repo.add_event(incident_id, "execution_policy", "rejected", {"reason": reason, **detail})
        except Exception:  # noqa: BLE001 - incident may not exist; rejection still stands
            log.warning("could not audit rejection for %s: %s", incident_id, reason)
        raise AuthorizationError(reason)

    async def execute(self, *, incident_id: str, approval_id: int | None, action_index: int, action: str,
                      params: dict) -> dict:
        detail = {"approval_id": approval_id, "action_index": action_index, "action": action, "params": params}
        incident = await self.repo.get_incident(incident_id)
        if incident is None:
            raise AuthorizationError(f"unknown incident {incident_id}")
        if action not in ACTION_CATALOG:
            await self._reject(incident_id, f"unknown action '{action}' (fail closed)", detail)
        if approval_id is None:
            await self._reject(incident_id, "no approval referenced", detail)
        appr = await self.repo.get_approval(approval_id)
        if appr is None or str(appr["incident_id"]) != str(incident_id):
            await self._reject(incident_id, "approval not found for this incident", detail)
        plan = appr["requested_actions"]
        phash = appr["plan_hash"]
        if not phash or plan_hash(plan) != phash:
            await self._reject(incident_id, "stored plan does not match approved plan hash", detail)
        if not (0 <= action_index < len(plan)):
            await self._reject(incident_id, "action index out of range", detail)
        approved_item = canonical_plan([plan[action_index]])[0]
        requested_item = canonical_plan([{"action": action, "params": params}])[0]
        if approved_item != requested_item:
            await self._reject(incident_id, "requested action/params differ from the approved plan item", detail)

        eid = execution_id(incident_id, phash, action_index)
        # Idempotency first: a recorded outcome for this exact execution is returned, never repeated.
        # (This is what lets a crashed run resume safely even after the approval was consumed.)
        existing = [a for a in await self.repo.list_actions(incident_id=incident_id)
                    if a.get("execution_id") == eid]
        if existing:
            return await self._replay(existing[0])

        latest = await self.repo.get_latest_approval(incident_id)
        if latest is None or latest["id"] != appr["id"]:
            await self._reject(incident_id, "approval is stale (superseded by a newer plan)", detail)
        if appr["status"] not in EXECUTABLE_STATUSES:
            await self._reject(incident_id, f"approval status is '{appr['status']}'", detail)
        if action_index not in (appr.get("approved_indices") or []):
            await self._reject(incident_id, "action index was not approved", detail)
        if appr["status"] == "auto_approved" and requires_approval(action, self.settings.approval_risk_threshold):
            await self._reject(incident_id, "policy auto-approval cannot cover a risky action", detail)
        if self.settings.remediation_policy_enabled and action != "escalate":
            ctx = appr.get("context") or {}
            v = eligibility(action, params, {c["category"] for c in ctx.get("confirmed_causes") or []},
                            signals_from(ctx.get("evidence") or []))
            if not v.ok:
                await self._reject(incident_id, f"action not eligible under the remediation policy: {v.reason}", detail)

        row, created = await self.repo.begin_execution(
            execution_id=eid, incident_id=incident_id, environment_id=incident["environment_id"],
            approval_id=appr["id"], action_index=action_index, action=action, params=params,
            risk=action_risk(action), lease_s=self.settings.execution_lease_s)
        if row is None:  # superseded/consumed between the checks above and the reservation
            await self._reject(incident_id, "approval is no longer current (changed during execution)", detail)
        if not created:  # lost a race with a concurrent executor
            return await self._replay(row)
        try:
            result = await self.effect(incident["environment_id"], action, params)
        except Exception as e:  # noqa: BLE001 - effect failed: record it as failed, do not retry blindly
            result = {"status": "failed", "error": f"{type(e).__name__}: {e}"}
        status = result.get("status", "failed")
        await self.repo.finish_execution(eid, status, result)
        await self.repo.add_event(incident_id, "execution_policy", "executed",
                                  {**detail, "execution_id": eid, "status": status})
        return {**result, "execution_id": eid, "approval_id": appr["id"], "approval_status": appr["status"]}

    async def _replay(self, row: dict) -> dict:
        eid = row["execution_id"]
        lease = row.get("lease_expires_at")
        if isinstance(lease, str):
            lease = datetime.fromisoformat(lease)
        if row["status"] == "started" and lease is not None and lease > datetime.now(timezone.utc):
            # Another executor is running it right now: report progress, do not mark it unknown.
            return {"status": "in_progress", "execution_id": eid, "idempotent_replay": True,
                    "note": "another executor is running this action"}
        if row["status"] == "started":
            # Lease expired without an outcome (crash between effect and bookkeeping). Do not repeat it.
            await self.repo.finish_execution(eid, "unknown", {"status": "unknown",
                                                              "error": "outcome unknown; needs reconciliation"})
            return {"status": "unknown", "execution_id": eid, "idempotent_replay": True,
                    "error": "previous attempt's outcome is unknown; not re-executed - needs manual reconciliation"}
        return {**(row.get("result") or {}), "status": row["status"], "execution_id": eid,
                "approval_id": row.get("approval_id"), "idempotent_replay": True}

    async def consume(self, approval_id: int) -> None:
        await self.repo.consume_approval(approval_id)


async def apply_simulated_action(environment_id: str, action: str, params: dict) -> dict:
    """Simulated side effect. Fails when the scenario says the action cannot be applied (e.g. a
    certificate renewal blocked by DNS). Whether it *helps* is only visible via the health check."""
    sc = load_scenario(environment_id)
    for f in sc.get("action_failures", []):
        if f["action"] == action:
            return {"status": "failed", "error": f["error"], "executed_at": sc["alert"]["fired_at"]}
    return {"status": "succeeded", "message": f"{action} executed with {params}",
            "executed_at": sc["alert"]["fired_at"]}
