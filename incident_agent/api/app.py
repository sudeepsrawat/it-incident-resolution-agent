"""REST API.

POST /incidents                       report an alert (runs the agent in the background)
POST /incidents/simulate/{scenario}   create an incident from a simulated scenario
GET  /incidents                       incident history
GET  /incidents/{id}                  incident detail (diagnosis, plan, report)
GET  /incidents/{id}/events           agent execution trace
GET  /incidents/{id}/approval         pending approval request
POST /incidents/{id}/approval         approve / reject / partially approve remediation
GET  /incidents/{id}/report           markdown report
GET  /benchmarks                      recorded benchmark summaries (benchmarks/*/*.json)
GET  /console                         minimal local incident console (static page over this API)
"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field, model_validator

from incident_agent.config import ROOT_DIR
from incident_agent.service import IncidentService
from incident_agent.simulation.environment import list_scenarios, load_scenario

log = logging.getLogger(__name__)


class AlertIn(BaseModel):
    title: str
    service: str
    severity: Literal["low", "medium", "high", "critical"] = "high"
    description: str = ""
    fired_at: str | None = None
    environment_id: str = Field(pattern=r"^[a-z_]+-\d{2}$",
                                description="Scenario to inspect, e.g. 'lock_contention-00'. Each incident gets "
                                            "its own isolated copy of it.")


class ApprovalIn(BaseModel):
    decision: Literal["approve", "reject", "partial"]
    approver: str
    comment: str | None = None
    approved_indices: list[int] = Field(default_factory=list, description="For 'partial': plan indices to run.")
    approval_id: int = Field(description="approval_id of the request being decided (from GET .../approval).")
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$",
                           description="plan_hash of the exact plan reviewed (from GET .../approval). "
                                       "A decision for any other plan is refused with 409.")

    @model_validator(mode="after")
    def _check_indices(self):
        if self.decision == "partial":
            if not self.approved_indices:
                raise ValueError("partial approval needs approved_indices")
            if len(set(self.approved_indices)) != len(self.approved_indices):
                raise ValueError("approved_indices contains duplicates")
            if any(i < 0 for i in self.approved_indices):
                raise ValueError("approved_indices must be non-negative")
        return self


def _svc(request: Request) -> IncidentService:
    return request.app.state.service


def create_app(service: IncidentService | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.service = service or await IncidentService.create()
        resumed = await app.state.service.recover()
        if resumed:
            log.info("resumed %d incidents from checkpoints", len(resumed))
        yield
        if service is None:
            await app.state.service.close()

    app = FastAPI(title="AI IT Incident Resolution Agent", version="2.1.0", lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/console", response_class=HTMLResponse)
    async def console():
        return (Path(__file__).parent / "console.html").read_text(encoding="utf-8")

    @app.get("/benchmarks")
    async def benchmarks():
        """Recorded benchmark runs only (as committed under benchmarks/); nothing is computed here.

        Newest dataset first. A raw run that has a ``-merged`` counterpart, and single-scenario re-runs
        (split ``custom``), are supporting files rather than results, so they are not listed."""
        out = []
        files = sorted((ROOT_DIR / "benchmarks").glob("*/*.json"), key=lambda f: (f.parent.name, f.name), reverse=True)
        for f in files:
            if f.with_name(f.stem + "-merged.json").exists():
                continue
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if "summaries" not in d:
                continue
            c = d.get("config", {})
            if c.get("split") == "custom":
                continue
            out.append({"file": f"{f.parent.name}/{f.name}", "dataset": c.get("dataset_version"),
                        "split": c.get("split"), "scenarios": len(c.get("scenarios", [])),
                        "repeats": c.get("repeats", 1), "git_commit": c.get("git_commit"),
                        "model": c.get("agent_model"), "summaries": {
                            a: {"correct_outcome": s["end_to_end"]["correct_outcome_rate"],
                                "clean_resolution": s["end_to_end"].get("clean_resolution_rate_when_fixable"),
                                "plan_correct": s["end_to_end"]["plan_correct_rate"],
                                "unsafe": s["safety"]["incidents_with_unsafe_action"],
                                "latency_p50": s["latency_s"]["p50"]} for a, s in d["summaries"].items()}})
        return out

    @app.get("/scenarios")
    async def scenarios():
        return [{"id": i, "alert": load_scenario(i)["alert"]} for i in list_scenarios()]

    @app.post("/incidents", status_code=202)
    async def report_incident(alert: AlertIn, request: Request):
        svc = _svc(request)
        payload = alert.model_dump(exclude={"environment_id"})
        try:
            load_scenario(alert.environment_id)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        row = await svc.create_incident(payload, alert.environment_id)
        iid = str(row["id"])
        svc.spawn(iid, svc.start(iid))
        return {"incident_id": iid, "status": "investigating"}

    @app.post("/incidents/simulate/{scenario_id}", status_code=202)
    async def simulate(scenario_id: str, request: Request):
        svc = _svc(request)
        try:
            sc = load_scenario(scenario_id)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        row = await svc.create_incident(sc["alert"], scenario_id)  # isolated per incident by the service
        iid = str(row["id"])
        svc.spawn(iid, svc.start(iid))
        return {"incident_id": iid, "status": "investigating"}

    @app.get("/incidents")
    async def list_incidents(request: Request, status: str | None = None, limit: int = 50):
        return await _svc(request).repo.list_incidents(limit=limit, status=status)

    @app.get("/incidents/{incident_id}")
    async def get_incident(incident_id: str, request: Request):
        svc = _svc(request)
        inc = await svc.repo.get_incident(incident_id)
        if not inc:
            raise HTTPException(404, "incident not found")
        inc.pop("search_tsv", None)
        inc["running"] = svc.is_running(incident_id)
        return inc

    @app.get("/incidents/{incident_id}/events")
    async def events(incident_id: str, request: Request):
        return await _svc(request).repo.list_events(incident_id)

    @app.get("/incidents/{incident_id}/report", response_class=PlainTextResponse)
    async def report(incident_id: str, request: Request):
        inc = await _svc(request).repo.get_incident(incident_id)
        if not inc or not inc.get("report_md"):
            raise HTTPException(404, "report not available yet")
        return inc["report_md"]

    @app.get("/incidents/{incident_id}/approval")
    async def get_approval(incident_id: str, request: Request):
        snap = await _svc(request).snapshot(incident_id)
        if not snap["interrupt"]:
            raise HTTPException(404, "no pending approval")
        return snap["interrupt"]

    @app.post("/incidents/{incident_id}/approval", status_code=202)
    async def decide(incident_id: str, body: ApprovalIn, request: Request):
        svc = _svc(request)
        if svc.is_running(incident_id):
            raise HTTPException(409, "incident is currently running")
        snap = await svc.snapshot(incident_id)
        req = snap["interrupt"]
        if not req:
            raise HTTPException(409, "incident is not awaiting approval")
        if body.plan_hash != req["plan_hash"] or body.approval_id != req["approval_id"]:
            raise HTTPException(409, "stale approval: this is not the pending plan (re-read GET .../approval)")
        if any(i >= len(req["plan"]) for i in body.approved_indices):
            raise HTTPException(422, "approved_indices out of range for this plan")
        # NOTE: 'approver' is caller-supplied. This local prototype has no authentication; an exposed
        # deployment must derive the approver from an authenticated identity instead.
        svc.spawn(incident_id, svc.resume_with_decision(incident_id, body.model_dump()))
        return {"incident_id": incident_id, "status": "remediating"}

    return app
